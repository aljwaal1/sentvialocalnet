from __future__ import annotations

import concurrent.futures
import hashlib
import http.client
import json
import mimetypes
import os
import queue
import shutil
import socket
import stat
import sys
import threading
import time
import tkinter as tk
import urllib.parse
import uuid
import webbrowser
from dataclasses import dataclass, asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

try:
    import qrcode
    from PIL import Image, ImageTk
except Exception:
    qrcode = None
    Image = None
    ImageTk = None

APP_NAME = "SendViaLocalNet"
DISPLAY_NAME = "نقل محلي Pro"
APP_VERSION = "2.1.32"
PORT = 5051
BUFFER_SIZE = 1024 * 256
CLIENT_TIMEOUT = 35
QUEUE_TTL = 24 * 60 * 60
_RECEIVE_LOCKS = [threading.RLock() for _ in range(256)]


def receive_lock(path: Path):
    key = os.path.normcase(str(path.absolute())).casefold()
    return _RECEIVE_LOCKS[hash(key) % len(_RECEIVE_LOCKS)]


def resource_path(relative: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / relative


def app_data_dir() -> Path:
    root = Path(os.getenv("APPDATA") or (Path.home() / ".config"))
    path = root / APP_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


_ACTIVE_RECEIVE_DIR: Optional[Path] = None


def receive_dir_setting() -> Path:
    return app_data_dir() / "receive-folder.json"


def configured_receive_dir() -> Path:
    default = Path.home() / "Downloads" / APP_NAME
    setting = receive_dir_setting()
    if not setting.exists():
        return default
    value = json.loads(setting.read_text(encoding="utf-8"))["path"]
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("Invalid receive directory")
    return path


def save_receive_dir(path: Path) -> None:
    path = path.resolve(strict=True)
    if not path.is_dir():
        raise ValueError("Select an existing folder")
    # Check write access before persisting; do not modify existing user files.
    probe = path / (".svln-write-test-" + uuid.uuid4().hex)
    with probe.open("xb"):
        pass
    probe.unlink()
    setting = receive_dir_setting()
    temp = setting.with_name(setting.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        temp.write_text(json.dumps({"path": str(path)}, ensure_ascii=False), encoding="utf-8")
        temp.replace(setting)
    finally:
        temp.unlink(missing_ok=True)


def active_receive_dir() -> Path:
    return _ACTIVE_RECEIVE_DIR if _ACTIVE_RECEIVE_DIR is not None else configured_receive_dir()


def receive_io_root(path: Path) -> Path:
    # Explicit Win32 extended-length path syntax avoids relying on a global
    # registry change or the executable's longPathAware manifest.
    if os.name != "nt":
        return path
    absolute = os.path.abspath(str(path))
    if absolute.startswith("\\\\?\\"):
        return Path(absolute)
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def downloads_dir() -> Path:
    path = receive_io_root(active_receive_dir())
    path.mkdir(parents=True, exist_ok=True)
    return path


def build_receiver_inventory(root: Path) -> dict:
    """Read-only snapshot of actual receive-folder metadata. Never follow links."""
    entries, folders, errors = [], [], []
    def is_link(info):
        return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    stack = [root]
    while stack:
        directory = stack.pop()
        try:
            with os.scandir(directory) as children:
                for child in children:
                    path = Path(child.path)
                    relative = path.relative_to(root).as_posix()
                    try:
                        info = child.stat(follow_symlinks=False)
                        if is_link(info):
                            errors.append({"path": relative, "reason": "link_or_reparse_point_skipped"})
                        elif stat.S_ISDIR(info.st_mode):
                            folders.append(relative)
                            stack.append(path)
                        elif stat.S_ISREG(info.st_mode):
                            entries.append({"path": relative, "bytes": info.st_size,
                                            "modified_ns": info.st_mtime_ns,
                                            "possible_partial": path.name.endswith(".svln.part")})
                        else:
                            errors.append({"path": relative, "reason": "non_regular_file_skipped"})
                    except OSError as exc:
                        errors.append({"path": relative, "reason": str(exc)})
        except OSError as exc:
            errors.append({"path": directory.relative_to(root).as_posix(), "reason": str(exc)})
    entries.sort(key=lambda x: x["path"])
    folders.sort()
    return {"schema": "svln-inventory-1", "side": "receiver", "version": APP_VERSION,
            "generated_at_unix": time.time(), "scope": "Actual receive-folder contents at scan time; may include pre-existing files",
            "root": str(root), "count": len(entries), "total_bytes": sum(x["bytes"] for x in entries),
            "possible_partial_bytes": sum(x["bytes"] for x in entries if x["possible_partial"]),
            "files": entries, "directories": folders, "scan_errors": errors}


def checked_receive_path(root: Path, target: Path) -> Path:
    """Validate every existing component; never follow a link or junction.
    Missing descendants are safe lexical children of the checked parent.
    Avoid Windows resolve() on a nonexistent deep destination.
    """
    try:
        relative = target.relative_to(root)
    except ValueError:
        raise ValueError("Invalid destination path") from None
    if not relative.parts or any(part in ("", ".", "..") for part in relative.parts):
        raise ValueError("Invalid destination path")
    current = root
    for component in relative.parts:
        current = current / component
        try:
            info = current.lstat()
        except FileNotFoundError:
            break
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        ):
            raise ValueError("Destination link or junction is not allowed")
        if current != target and not stat.S_ISDIR(info.st_mode):
            raise ValueError("Destination parent is not a directory")
    return target


WINDOWS_INVALID_CHARS = set('\\/:*?"<>|')
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
    *(f"{prefix}{i}" for prefix in ("COM", "LPT") for i in "¹²³"),
}
WINDOWS_MAX_COMPONENT = 180


WINDOWS_CHAR_REPLACEMENTS = {
    "\\": "⧵",
    "/": "∕",
    ":": "：",
    "*": "＊",
    "?": "？",
    '"': "＂",
    "<": "＜",
    ">": "＞",
    "|": "｜",
}


def utf16_units(value: str) -> int:
    return len(value.encode("utf-16-le", "surrogatepass")) // 2


def trim_utf16(value: str, limit: int) -> str:
    # Avoid splitting supplementary Unicode characters into invalid surrogates.
    result = []
    used = 0
    for char in value:
        units = utf16_units(char)
        if used + units > limit:
            break
        result.append(char)
        used += units
    return "".join(result)


def safe_filename(name: str) -> str:
    """Keep valid Windows names exactly as-is and minimally repair only invalid ones.

    Invalid ASCII Windows characters are replaced by visually similar Unicode
    characters so names stay recognizable and distinct. Reserved DOS names are
    prefixed with an underscore. Trailing spaces/dots are replaced rather than
    silently removed.
    """
    value = str(name or "")
    if not value or value in (".", ".."):
        raise ValueError("اسم ملف/مجلد غير صالح")

    # Fast path: preserve every already-valid name byte-for-byte.
    stem = value.split(".", 1)[0].upper()
    if (
        not any(ch in WINDOWS_INVALID_CHARS or ord(ch) < 32 for ch in value)
        and not value.endswith((" ", "."))
        and stem not in WINDOWS_RESERVED_NAMES
        and utf16_units(value) <= WINDOWS_MAX_COMPONENT
    ):
        return value

    repaired = "".join(
        WINDOWS_CHAR_REPLACEMENTS.get(ch, "_") if (ch in WINDOWS_INVALID_CHARS or ord(ch) < 32) else ch
        for ch in value
    )

    # Windows forbids a final ASCII space or dot. Preserve the visible intent.
    while repaired.endswith(" "):
        repaired = repaired[:-1] + "␠"
    while repaired.endswith("."):
        repaired = repaired[:-1] + "．"

    if not repaired or repaired in (".", ".."):
        repaired = "_"

    stem = repaired.split(".", 1)[0].upper()
    if stem in WINDOWS_RESERVED_NAMES:
        repaired = "_" + repaired

    # Keep each Windows path component comfortably below filesystem limits.
    # Only overlong/problematic names are changed. Preserve the extension and add
    # a deterministic short hash so two long names do not collapse to one file.
    max_component = WINDOWS_MAX_COMPONENT
    if utf16_units(repaired) > max_component:
        digest = hashlib.sha1(value.encode("utf-8", "surrogatepass")).hexdigest()[:8]
        suffix = "~" + digest
        dot = repaired.rfind(".")
        if 0 < dot and len(repaired) - dot <= 20:
            ext = repaired[dot:]
            keep = max_component - len(suffix) - utf16_units(ext)
            repaired = trim_utf16(repaired, max(1, keep)) + suffix + ext
        else:
            keep = max_component - len(suffix)
            repaired = trim_utf16(repaired, max(1, keep)) + suffix

    return repaired


def unique_path(directory: Path, name: str) -> Path:
    # Compatibility helper: preserve the exact name; conflict handling is explicit.
    return directory / safe_filename(name)


def format_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{size} B"


def local_ip() -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    finally:
        sock.close()
    try:
        return socket.gethostbyname(socket.gethostname())
    except OSError:
        return "127.0.0.1"


@dataclass
class DirectDevice:
    name: str
    ip: str
    selected: bool = True
    id: str = ""
    type: str = "device"


class PersistentStore:
    def __init__(self) -> None:
        self.base = app_data_dir()
        self.config_path = self.base / "config.json"
        self.queue_path = self.base / "queue.json"
        self.queue_files = self.base / "queue_files"
        self.queue_files.mkdir(exist_ok=True)
        self.lock = threading.RLock()
        self.config: Dict[str, Any] = self._read_json(self.config_path, {})
        self.transfers: Dict[str, Dict[str, Any]] = self._read_json(self.queue_path, {})

    @staticmethod
    def _read_json(path: Path, fallback: Any) -> Any:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return fallback

    @staticmethod
    def _write_json(path: Path, value: Any) -> None:
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(path)

    def get_device_name(self) -> str:
        return str(self.config.get("device_name") or socket.gethostname() or "كمبيوتر Windows")

    def get_device_id(self) -> str:
        with self.lock:
            value = str(self.config.get("device_id") or "").strip()
            if value:
                return value
            value = "windows-" + str(uuid.uuid4())
            self.config["device_id"] = value
            self._write_json(self.config_path, self.config)
            return value

    def set_device_name(self, name: str) -> None:
        with self.lock:
            self.config["device_name"] = name.strip() or "كمبيوتر Windows"
            self._write_json(self.config_path, self.config)

    def get_devices(self) -> List[DirectDevice]:
        result: List[DirectDevice] = []
        for item in self.config.get("devices", []):
            try:
                result.append(DirectDevice(
                    str(item["name"]),
                    str(item["ip"]),
                    bool(item.get("selected", True)),
                    str(item.get("id", "")),
                    str(item.get("type", "device")),
                ))
            except Exception:
                continue
        return result

    def save_devices(self, devices: Iterable[DirectDevice]) -> None:
        with self.lock:
            self.config["devices"] = [asdict(item) for item in devices]
            self._write_json(self.config_path, self.config)

    def queue_file(self, source: Path, recipients: List[str], sender_name: str, original_name: Optional[str] = None) -> str:
        transfer_id = uuid.uuid4().hex
        target = self.queue_files / f"{transfer_id}.bin"
        shutil.copyfile(str(source), str(target))
        with self.lock:
            self.transfers[transfer_id] = {
                "id": transfer_id,
                "filename": str(original_name or source.name),
                "path": str(target),
                "size": target.stat().st_size,
                "sender_name": sender_name,
                "recipients": list(dict.fromkeys(recipients)),
                "downloaded_by": [],
                "created_at": time.time(),
            }
            self._write_json(self.queue_path, self.transfers)
        return transfer_id

    def queue_stream(self, source, size: int, recipients: List[str], sender_name: str, filename: str) -> str:
        transfer_id = uuid.uuid4().hex
        target = self.queue_files / f"{transfer_id}.bin"
        remaining = size
        with target.open("wb") as output:
            while remaining > 0:
                chunk = source.read(min(BUFFER_SIZE, remaining))
                if not chunk:
                    raise IOError("انقطع رفع الملف قبل اكتماله")
                output.write(chunk)
                remaining -= len(chunk)
        with self.lock:
            self.transfers[transfer_id] = {
                "id": transfer_id,
                "filename": str(filename),
                "path": str(target),
                "size": size,
                "sender_name": sender_name,
                "recipients": list(dict.fromkeys(recipients)),
                "downloaded_by": [],
                "created_at": time.time(),
            }
            self._write_json(self.queue_path, self.transfers)
        return transfer_id

    def inbox(self, device_id: str) -> List[Dict[str, Any]]:
        self.cleanup()
        with self.lock:
            values = []
            for transfer in self.transfers.values():
                if device_id in transfer.get("recipients", []) and device_id not in transfer.get("downloaded_by", []):
                    values.append({
                        "id": transfer["id"],
                        "filename": transfer["filename"],
                        "size": transfer["size"],
                        "sender_name": transfer["sender_name"],
                        "created_at": transfer["created_at"],
                    })
            return sorted(values, key=lambda item: item["created_at"], reverse=True)

    def get_transfer(self, transfer_id: str, device_id: str) -> Optional[Dict[str, Any]]:
        with self.lock:
            transfer = self.transfers.get(transfer_id)
            if not transfer or device_id not in transfer.get("recipients", []):
                return None
            return dict(transfer)

    def mark_downloaded(self, transfer_id: str, device_id: str) -> None:
        with self.lock:
            transfer = self.transfers.get(transfer_id)
            if not transfer:
                return
            downloaded = transfer.setdefault("downloaded_by", [])
            if device_id not in downloaded:
                downloaded.append(device_id)
            if set(downloaded) >= set(transfer.get("recipients", [])):
                try:
                    Path(transfer["path"]).unlink(missing_ok=True)
                except OSError:
                    pass
                self.transfers.pop(transfer_id, None)
            self._write_json(self.queue_path, self.transfers)

    def cleanup(self) -> None:
        cutoff = time.time() - QUEUE_TTL
        changed = False
        with self.lock:
            for transfer_id, transfer in list(self.transfers.items()):
                if float(transfer.get("created_at", 0)) < cutoff:
                    try:
                        Path(transfer.get("path", "")).unlink(missing_ok=True)
                    except OSError:
                        pass
                    self.transfers.pop(transfer_id, None)
                    changed = True
            if changed:
                self._write_json(self.queue_path, self.transfers)


class HubState:
    def __init__(self, store: PersistentStore, event_queue: "queue.Queue[Tuple[str, Any]]") -> None:
        self.store = store
        self.event_queue = event_queue
        self.clients: Dict[str, Dict[str, Any]] = {}
        self.lock = threading.RLock()

    def register(self, device_id: str, name: str, kind: str) -> Dict[str, Any]:
        with self.lock:
            self.clients[device_id] = {
                "id": device_id,
                "name": (name or "iPhone / Web")[:80],
                "type": (kind or "web")[:30],
                "last_seen": time.time(),
            }
            result = dict(self.clients[device_id])
        self.event_queue.put(("clients", None))
        return result

    def active_clients(self, excluding: str = "") -> List[Dict[str, Any]]:
        cutoff = time.time() - CLIENT_TIMEOUT
        with self.lock:
            for key, value in list(self.clients.items()):
                if value["last_seen"] < cutoff:
                    self.clients.pop(key, None)
            return sorted(
                [dict(value) for key, value in self.clients.items() if key != excluding],
                key=lambda item: item["name"].lower(),
            )


# Bounded in-memory diagnostics for the current chunk.
_UPLOAD_TRACE = {}
_UPLOAD_TRACE_LOCK = threading.Lock()

class TransferHandler(BaseHTTPRequestHandler):
    def _trace(self, **values):
        token = getattr(self, "_trace_token", "")
        if not token:
            return
        with _UPLOAD_TRACE_LOCK:
            if token not in _UPLOAD_TRACE:
                if len(_UPLOAD_TRACE) >= 128:
                    _UPLOAD_TRACE.pop(next(iter(_UPLOAD_TRACE)), None)
                _UPLOAD_TRACE[token] = {}
            _UPLOAD_TRACE[token].update(values, updated=time.monotonic())

    server_version = f"SendViaLocalNet/{APP_VERSION}"

    @property
    def state(self) -> HubState:
        return self.server.state  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-File-Name, X-File-Size, X-Relative-Path, X-Entry-Type, X-Conflict-Policy, X-Transfer-Offset")

    def _json(self, value: Any, status: int = 200) -> None:
        if getattr(self, "_trace_token", "") and isinstance(value, dict):
            self._trace(phase="response", response={k: value[k] for k in ("ok", "received", "completed", "partial", "skipped") if k in value}, status=status)
        data = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _text(self, value: str, status: int = 200) -> None:
        data = value.encode("utf-8")
        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _serve_file(self, path: Path, content_type: Optional[str] = None, download_name: Optional[str] = None) -> None:
        if not path.is_file():
            self.send_error(404)
            return
        self.send_response(200)
        self._cors()
        self.send_header("Content-Type", content_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(path.stat().st_size))
        if not download_name:
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
        if download_name:
            encoded = urllib.parse.quote(download_name)
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{encoded}")
        self.end_headers()
        with path.open("rb") as source:
            shutil.copyfileobj(source, self.wfile, BUFFER_SIZE)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        web_root = resource_path("web")
        if path in ("/", "/index.html") and query.get("v", [""])[0] != APP_VERSION:
            self.send_response(302)
            self.send_header("Location", f"/?v={APP_VERSION}")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path in ("/", "/index.html"):
            self._serve_file(web_root / "index.html", "text/html; charset=utf-8")
        elif path == "/manifest.webmanifest":
            self._serve_file(web_root / "manifest.webmanifest", "application/manifest+json")
        elif path == "/sw.js":
            self._serve_file(web_root / "sw.js", "application/javascript; charset=utf-8")
        elif path == "/icon.svg":
            self._serve_file(web_root / "icon.svg", "image/svg+xml")
        elif path == "/upload":
            self._text(f"SVLN|{self.state.store.get_device_name()}|windows|{self.state.store.get_device_id()}")
        elif path == "/api/upload-state":
            token = query.get("id", [""])[0]
            with _UPLOAD_TRACE_LOCK:
                entry = dict(_UPLOAD_TRACE.get(token, {}))
            if entry:
                entry["age_seconds"] = round(time.monotonic() - entry.pop("updated"), 1)
            self._json({"ok": bool(entry), **entry})
        elif path == "/api/resume-status":
            self._handle_resume_status(query)
        elif path == "/api/info":
            self._json({
                "name": self.state.store.get_device_name(),
                "ip": local_ip(),
                "port": PORT,
                "version": APP_VERSION,
            })
        elif path == "/api/devices":
            current_id = query.get("current_id", [""])[0]
            self._json({"devices": self.state.active_clients(current_id)})
        elif path.startswith("/api/inbox/"):
            device_id = urllib.parse.unquote(path.split("/", 3)[3])
            self._json({"files": self.state.store.inbox(device_id)})
        elif path.startswith("/api/download/"):
            parts = path.split("/")
            if len(parts) < 5:
                self.send_error(404)
                return
            transfer_id, device_id = parts[3], urllib.parse.unquote(parts[4])
            transfer = self.state.store.get_transfer(transfer_id, device_id)
            if not transfer:
                self.send_error(404)
                return
            self._serve_file(Path(transfer["path"]), download_name=transfer["filename"])
            self.state.store.mark_downloaded(transfer_id, device_id)
            self.state.event_queue.put(("log", f"تم تنزيل {transfer['filename']} بواسطة جهاز ويب"))
        else:
            self.send_error(404)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/api/register", "/api/heartbeat"):
            self._handle_registration()
        elif parsed.path == "/api/compare-selection":
            self.connection.settimeout(30)
            self._compare_selection()
        elif parsed.path == "/upload":
            token = urllib.parse.parse_qs(parsed.query).get("trace", [""])[0]
            self._trace_token = token if len(token) == 32 and all(c in "0123456789abcdef" for c in token) else ""
            self._trace(phase="request", bytes_read=0)
            self._handle_direct_upload()
        elif parsed.path == "/api/hub-upload":
            self._handle_hub_upload(parsed)
        else:
            self.send_error(404)

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0 or length > 1024 * 1024:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return {}

    def _handle_registration(self) -> None:
        data = self._read_json()
        device_id = str(data.get("id") or "").strip() or uuid.uuid4().hex
        device = self.state.register(device_id, str(data.get("name") or "iPhone / Web"), str(data.get("type") or "web"))
        self._json({"ok": True, "device": device})

    def _resolve_receive_target(self, filename: str, relative: str) -> Tuple[Path, str]:
        base_dir = downloads_dir()
        if relative:
            raw_parts = relative.replace("\\", "/").split("/")
            if any(part in ("", ".", "..") for part in raw_parts):
                raise ValueError("Invalid relative path")
            parts = [safe_filename(part) for part in raw_parts]
            if len(parts) > 1:
                base_dir = base_dir.joinpath(*parts[:-1])
                filename = parts[-1]
            elif len(parts) == 1:
                filename = parts[0]
        filename = safe_filename(filename)
        target = base_dir / filename
        return checked_receive_path(downloads_dir(), target), filename

    def _compare_selection(self) -> None:
        # Read metadata only. Resolve exactly as the upload handler does.
        payload = self._read_json()
        rows = payload.get("files") if isinstance(payload, dict) else None
        if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
            self._json({"ok": False, "error": "INVALID_BATCH"}, 400)
            return
        root = downloads_dir()
        results = []
        for row in rows:
            result = {"status": "error"}
            try:
                if not isinstance(row, dict):
                    raise ValueError("Invalid entry")
                name, relative, size = row.get("name"), row.get("path"), row.get("bytes")
                if not isinstance(name, str) or not isinstance(relative, str) or type(size) is not int or size < 0:
                    raise ValueError("Invalid entry")
                target, _ = self._resolve_receive_target(name, relative)
                result["saved_path"] = target.relative_to(root).as_posix()
                result["key"] = result["saved_path"].casefold()
                part = checked_receive_path(root, target.with_name(target.name + ".svln.part"))
                with receive_lock(target):
                    def stat_or_none(p):
                        try:
                            return p.stat()
                        except FileNotFoundError:
                            return None
                    final = stat_or_none(target)
                    partial = stat_or_none(part)
                    if target.name.casefold().endswith(".svln.part"):
                        result["status"] = "conflict"
                    elif final is not None:
                        result["stored_bytes"] = final.st_size
                        result["status"] = "existing_unverified" if stat.S_ISREG(final.st_mode) and final.st_size == size else "conflict"
                    elif partial is not None:
                        result["stored_bytes"] = partial.st_size
                        result["status"] = "partial" if stat.S_ISREG(partial.st_mode) and partial.st_size <= size else "conflict"
                    else:
                        result["status"] = "missing"
            except (OSError, ValueError, TypeError) as exc:
                result["status"] = "error"
                result["error"] = str(exc)
            results.append(result)
        self._json({"ok": True, "results": results})

    def _handle_resume_status(self, query: Dict[str, List[str]]) -> None:
        try:
            # parse_qs already decoded these values.
            filename = query.get("filename", [""])[0]
            relative = query.get("relative", [""])[0]
            target, _ = self._resolve_receive_target(filename, relative)
            with receive_lock(target):
                self._resume_status_locked(query, filename, relative)
        except ValueError as exc:
            self._json({"ok": False, "error": str(exc), "code": "INVALID_NAME"}, 422)
        except Exception as exc:
            self._json({"ok": False, "error": str(exc)}, 500)

    def _resume_status_locked(self, query, filename, relative):
        try:
            total = int(query.get("size", ["0"])[0] or 0)
            force = str(query.get("force", ["0"])[0]).lower() in ("1", "true", "yes")
            target, _ = self._resolve_receive_target(filename, relative)
            part = target.with_name(target.name + ".svln.part")
            checked_receive_path(downloads_dir(), part)

            # Move mode must not trust a same-size pre-existing destination as proof
            # that the bytes are identical. Force starts a fresh transfer.
            if force and part.exists():
                part.unlink(missing_ok=True)
            if total < 0:
                raise ValueError("Invalid file size")
            completed = (not force) and target.is_file() and target.stat().st_size == total
            offset = 0
            if not completed and part.exists():
                offset = part.stat().st_size
                if offset > total:
                    self._json({"ok": False, "error": "DESTINATION_CONFLICT", "received": offset}, 409)
                    return
            self._json({
                "ok": True,
                "offset": offset,
                "completed": completed,
                "filename": target.name,
            })
        except ValueError as exc:
            self._json({"ok": False, "error": str(exc), "code": "INVALID_NAME"}, 422)
        except Exception as exc:
            self._json({"ok": False, "error": str(exc)}, 500)

    def _handle_direct_upload(self) -> None:
        # Serialize writes for the same destination; bound idle sockets.
        # Chunked requests time out promptly so the next resume query can acquire the lock.
        self.connection.settimeout(20 if self.headers.get("X-Transfer-Offset") is not None else 90)
        try:
            raw_name = self.headers.get("X-File-Name", "")
            filename = urllib.parse.unquote(raw_name) if raw_name else f"received_{int(time.time())}.bin"
            relative = urllib.parse.unquote(self.headers.get("X-Relative-Path", ""))
            target, _ = self._resolve_receive_target(filename, relative)
            self._trace(phase="waiting_lock")
            with receive_lock(target):
                self._direct_upload_locked()
        except ValueError as exc:
            self._json({"ok": False, "error": str(exc), "code": "INVALID_NAME"}, 422)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass

    def _direct_upload_locked(self) -> None:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length < 0:
            self._json({"ok": False, "error": "حجم الملف غير معروف"}, 411)
            return

        raw_name = self.headers.get("X-File-Name", "")
        filename = urllib.parse.unquote(raw_name) if raw_name else f"received_{int(time.time())}.bin"
        raw_relative = self.headers.get("X-Relative-Path", "")
        relative = urllib.parse.unquote(raw_relative) if raw_relative else ""
        entry_type = (self.headers.get("X-Entry-Type", "file") or "file").strip().lower()
        conflict = (self.headers.get("X-Conflict-Policy", "skip") or "skip").strip().lower()
        if conflict not in ("skip", "overwrite", "cancel"):
            conflict = "skip"

        try:
            if entry_type == "directory":
                target_dir, _ = self._resolve_receive_target(filename, relative)
                target_dir.mkdir(parents=True, exist_ok=True)
                self.state.event_queue.put(("log", f"تم إنشاء المجلد {target_dir}"))
                self._json({"ok": True, "directory": str(target_dir), "saved_name": target_dir.name})
                return

            original_filename = filename
            target, filename = self._resolve_receive_target(filename, relative)
            renamed_for_windows = (filename != original_filename) or (
                bool(relative) and str(target.relative_to(downloads_dir())).replace("\\", "/") != relative.replace("\\", "/")
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            total_size = int(self.headers.get("X-File-Size", str(length)) or length)
            offset_header = self.headers.get("X-Transfer-Offset")
            resumable = offset_header is not None
            offset = int(offset_header or 0)
            if total_size < 0 or offset < 0 or offset > total_size or length > total_size - offset:
                self._json({"ok": False, "error": "INVALID_RANGE"}, 422)
                return
            if not resumable and length != total_size:
                self._json({"ok": False, "error": "INVALID_LENGTH"}, 422)
                return

            if target.exists():
                if conflict == "skip":
                    if not target.is_file() or target.stat().st_size != total_size:
                        self._json({"ok": False, "error": "DESTINATION_CONFLICT", "filename": target.name}, 409)
                        return
                    remaining = length
                    while remaining > 0:
                        chunk = self.rfile.read(min(BUFFER_SIZE, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                    self._json({"ok": True, "skipped": True, "completed": True, "filename": target.name, "received": total_size, "renamed_for_windows": renamed_for_windows, "original_filename": original_filename, "saved_filename": target.name})
                    return
                if conflict == "cancel":
                    self._json({"ok": False, "error": "الملف موجود مسبقًا", "filename": target.name}, 409)
                    return

            temp = target.with_name(target.name + ".svln.part")
            checked_receive_path(downloads_dir(), temp)
            current = temp.stat().st_size if temp.exists() else 0

            if resumable:
                if offset != current:
                    self._json({"ok": False, "error": "OFFSET_MISMATCH", "received": current}, 409)
                    return
                mode = "ab"
            else:
                if current and conflict == "skip":
                    self._json({"ok": False, "error": "RESUME_REQUIRED", "received": current}, 409)
                    return
                offset = 0
                mode = "wb"

            remaining = length
            self._trace(phase="opening", expected=length, bytes_read=0)
            with temp.open(mode) as output:
                while remaining > 0:
                    self._trace(phase="reading", bytes_read=length-remaining)
                    chunk = self.rfile.read1(min(BUFFER_SIZE, remaining))
                    if not chunk:
                        raise IOError("انقطع الإرسال")
                    self._trace(phase="writing", bytes_read=length-remaining+len(chunk))
                    output.write(chunk)
                    remaining -= len(chunk)
                self._trace(phase="closing", bytes_read=length)

            received = temp.stat().st_size
            if received < total_size:
                self._json({"ok": True, "partial": True, "received": received, "filename": target.name, "renamed_for_windows": renamed_for_windows, "original_filename": original_filename, "saved_filename": target.name})
                return
            if received > total_size:
                self._json({"ok": False, "error": "حجم الملف المستلم أكبر من المتوقع", "received": received}, 409)
                return

            # Atomic replacement; never delete a destination before rename.
            temp.replace(target)
            self.state.event_queue.put(("received", str(target)))
            self._json({"ok": True, "completed": True, "received": received, "filename": target.name, "size": received, "renamed_for_windows": renamed_for_windows, "original_filename": original_filename, "saved_filename": target.name})
        except ValueError as exc:
            self._json({"ok": False, "error": str(exc), "code": "INVALID_NAME"}, 422)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            # Retain partial bytes, release the lock and close the stalled socket.
            self._trace(phase="socket_closed")
            self.close_connection = True
        except Exception as exc:
            # Keep .svln.part for resume after Wi-Fi/app interruption.
            self._json({"ok": False, "error": str(exc)}, 500)

    def _handle_hub_upload(self, parsed: urllib.parse.ParseResult) -> None:
        query = urllib.parse.parse_qs(parsed.query)
        recipients = [item for item in query.get("recipients", [""])[0].split(",") if item]
        filename = urllib.parse.unquote(query.get("filename", [f"file_{int(time.time())}.bin"])[0])
        sender_name = urllib.parse.unquote(query.get("sender_name", ["جهاز ويب"])[0])
        length = int(self.headers.get("Content-Length", "0") or 0)
        active_ids = {item["id"] for item in self.state.active_clients()}
        recipients = [item for item in recipients if item in active_ids]
        if not recipients:
            self._json({"ok": False, "error": "لا يوجد جهاز مستقبل متصل"}, 400)
            return
        try:
            transfer_id = self.state.store.queue_stream(self.rfile, length, recipients, sender_name, filename)
            self.state.event_queue.put(("log", f"تمت إضافة {filename} إلى صندوق {len(recipients)} جهاز"))
            self._json({"ok": True, "transfer_id": transfer_id, "recipient_count": len(recipients)})
        except Exception as exc:
            self._json({"ok": False, "error": str(exc)}, 500)


class TransferServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: Tuple[str, int], state: HubState):
        self.state = state
        super().__init__(address, TransferHandler)


class DesktopApp:
    def __init__(self, root: tk.Tk) -> None:
        global _ACTIVE_RECEIVE_DIR
        self.root = root
        try:
            _ACTIVE_RECEIVE_DIR = configured_receive_dir()
        except (OSError, ValueError, KeyError, TypeError) as exc:
            _ACTIVE_RECEIVE_DIR = Path.home() / "Downloads" / APP_NAME
            messagebox.showwarning("مجلد الاستقبال", f"تعذر قراءة إعداد المجلد؛ سيتم استخدام المجلد الافتراضي.\n{exc}", parent=root)
        self.store = PersistentStore()
        self.events: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
        self.state = HubState(self.store, self.events)
        self.server: Optional[TransferServer] = None
        self.server_thread: Optional[threading.Thread] = None
        self.executor = concurrent.futures.ThreadPoolExecutor(max_workers=8)
        self.devices = self.store.get_devices()
        self.files: List[Path] = []
        self.file_relative_paths: Dict[str, str] = {}
        self.folder_entries: List[str] = []
        self.direct_selected: Set[str] = {item.ip for item in self.devices if item.selected}
        self.web_selected: Set[str] = set()
        self.qr_photo = None

        self.root.title(f"{DISPLAY_NAME} — v{APP_VERSION}")
        self.root.geometry("1180x760")
        self.root.minsize(930, 650)
        self.root.configure(bg="#F4F6FC")
        self._configure_style()
        self._build_ui()
        self._start_server()
        self._render_devices()
        self._refresh_web_clients()
        self.root.after(250, self._process_events)
        self.root.after(4000, self._periodic_refresh)
        self.root.protocol("WM_DELETE_WINDOW", self._close)

    def _configure_style(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background="#F4F6FC")
        style.configure("Card.TFrame", background="#FFFFFF")
        style.configure("Title.TLabel", background="#FFFFFF", foreground="#101828", font=("Segoe UI", 16, "bold"))
        style.configure("Sub.TLabel", background="#FFFFFF", foreground="#667085", font=("Segoe UI", 10))
        style.configure("Hero.TLabel", background="#4338CA", foreground="#FFFFFF", font=("Segoe UI", 24, "bold"))
        style.configure("HeroSub.TLabel", background="#4338CA", foreground="#E0E7FF", font=("Segoe UI", 11))
        style.configure("Primary.TButton", font=("Segoe UI", 10, "bold"), padding=(14, 10))
        style.configure("Soft.TButton", font=("Segoe UI", 10, "bold"), padding=(12, 9))
        style.configure("Treeview", rowheight=32, font=("Segoe UI", 10))
        style.configure("Treeview.Heading", font=("Segoe UI", 10, "bold"))

    def _build_ui(self) -> None:
        container = ttk.Frame(self.root, padding=16)
        container.pack(fill="both", expand=True)

        hero = tk.Frame(container, bg="#4338CA", padx=22, pady=18)
        hero.pack(fill="x", pady=(0, 14))
        left = tk.Frame(hero, bg="#4338CA")
        left.pack(side="left", fill="both", expand=True)
        title_row = tk.Frame(left, bg="#4338CA")
        title_row.pack(fill="x")
        ttk.Label(title_row, text="نقل محلي Pro", style="Hero.TLabel").pack(side="left", anchor="w")
        tk.Label(title_row, text=f"v{APP_VERSION}", bg="#FFFFFF", fg="#3730A3", padx=12, pady=5, font=("Segoe UI", 14, "bold")).pack(side="right")
        ttk.Label(left, text="إرسال واستقبال بين Windows وAndroid وiPhone داخل الشبكة المحلية", style="HeroSub.TLabel").pack(anchor="w", pady=(3, 10))
        self.url_var = tk.StringVar(value="جاري تشغيل الاستقبال...")
        tk.Label(left, textvariable=self.url_var, bg="#4338CA", fg="white", font=("Segoe UI", 11, "bold")).pack(anchor="w")

        right = tk.Frame(hero, bg="#4338CA")
        right.pack(side="right", padx=(20, 0))
        self.qr_label = tk.Label(right, bg="white", width=118, height=118)
        self.qr_label.pack()
        ttk.Button(right, text="فتح نسخة الهاتف", command=self._open_web_app, style="Soft.TButton").pack(fill="x", pady=(8, 0))

        receive_bar = ttk.Frame(container, style="Card.TFrame", padding=8)
        receive_bar.pack(fill="x", pady=(0, 10))
        ttk.Label(receive_bar, text="مجلد الاستقبال", style="Title.TLabel").pack(side="left", padx=(0, 8))
        ttk.Button(receive_bar, text="تغيير المجلد", command=self._choose_receive_dir, style="Soft.TButton").pack(side="right")
        ttk.Button(receive_bar, text="فتح المجلد", command=self._open_receive_dir, style="Soft.TButton").pack(side="right", padx=6)
        ttk.Button(receive_bar, text="تقرير المستلم", command=self._export_receiver_inventory, style="Soft.TButton").pack(side="right", padx=6)
        self.receive_path_var = tk.StringVar(value=str(active_receive_dir()))
        ttk.Entry(receive_bar, textvariable=self.receive_path_var, state="readonly").pack(side="left", fill="x", expand=True)

        body = ttk.Panedwindow(container, orient="horizontal")
        body.pack(fill="both", expand=True)
        left_panel = ttk.Frame(body, style="Card.TFrame", padding=16)
        right_panel = ttk.Frame(body, style="Card.TFrame", padding=16)
        body.add(left_panel, weight=1)
        body.add(right_panel, weight=1)

        ttk.Label(left_panel, text="الأجهزة", style="Title.TLabel").pack(anchor="w")
        ttk.Label(left_panel, text="احفظ IP باسم اختياري أو اختر جهاز iPhone المتصل", style="Sub.TLabel").pack(anchor="w", pady=(2, 10))

        name_row = ttk.Frame(left_panel, style="Card.TFrame")
        name_row.pack(fill="x", pady=(0, 8))
        self.my_name_var = tk.StringVar(value=self.store.get_device_name())
        ttk.Entry(name_row, textvariable=self.my_name_var).pack(side="left", fill="x", expand=True)
        ttk.Button(name_row, text="حفظ اسم الكمبيوتر", command=self._save_computer_name, style="Soft.TButton").pack(side="left", padx=(8, 0))

        add_row = ttk.Frame(left_panel, style="Card.TFrame")
        add_row.pack(fill="x", pady=(0, 8))
        self.device_name_var = tk.StringVar()
        self.device_ip_var = tk.StringVar()
        ttk.Entry(add_row, textvariable=self.device_name_var).pack(side="left", fill="x", expand=True)
        ttk.Entry(add_row, textvariable=self.device_ip_var, width=18).pack(side="left", padx=8)
        self.device_name_var.set("اسم الجهاز")
        self.device_ip_var.set("192.168.1.20")
        ttk.Button(add_row, text="حفظ", command=self._add_device, style="Primary.TButton").pack(side="left")

        action_row = ttk.Frame(left_panel, style="Card.TFrame")
        action_row.pack(fill="x", pady=(0, 8))
        ttk.Button(action_row, text="بحث تلقائي", command=self._scan_network, style="Soft.TButton").pack(side="left")
        ttk.Button(action_row, text="تحديد الكل", command=self._select_all_targets, style="Soft.TButton").pack(side="left", padx=6)
        ttk.Button(action_row, text="حذف المحدد", command=self._delete_selected_direct, style="Soft.TButton").pack(side="left")

        self.targets = ttk.Treeview(left_panel, columns=("selected", "name", "kind", "address"), show="headings", selectmode="browse")
        self.targets.heading("selected", text="اختيار")
        self.targets.heading("name", text="الجهاز")
        self.targets.heading("kind", text="النوع")
        self.targets.heading("address", text="العنوان")
        self.targets.column("selected", width=62, anchor="center")
        self.targets.column("name", width=180)
        self.targets.column("kind", width=90, anchor="center")
        self.targets.column("address", width=150)
        self.targets.pack(fill="both", expand=True)
        self.targets.bind("<Double-1>", self._toggle_target)

        ttk.Label(right_panel, text="الملفات والمجلدات", style="Title.TLabel").pack(anchor="w")
        ttk.Label(right_panel, text="أرسل ملفات أو مجلدًا كاملًا أو عدة مجلدات مع الحفاظ على البنية", style="Sub.TLabel").pack(anchor="w", pady=(2, 10))

        file_buttons = ttk.Frame(right_panel, style="Card.TFrame")
        file_buttons.pack(fill="x")
        ttk.Button(file_buttons, text="اختيار ملفات", command=self._choose_files, style="Primary.TButton").pack(side="left")
        ttk.Button(file_buttons, text="إضافة مجلد", command=self._choose_folder, style="Soft.TButton").pack(side="left", padx=6)
        ttk.Button(file_buttons, text="مسح القائمة", command=self._clear_files, style="Soft.TButton").pack(side="left", padx=6)
        ttk.Button(file_buttons, text="إرسال الآن", command=self._send, style="Primary.TButton").pack(side="right")

        self.file_list = tk.Listbox(right_panel, height=8, font=("Segoe UI", 10), bd=0, highlightthickness=1, highlightbackground="#E4E7EC")
        self.file_list.pack(fill="x", pady=10)

        self.progress = ttk.Progressbar(right_panel, mode="determinate", maximum=100)
        self.progress.pack(fill="x")
        self.status_var = tk.StringVar(value="جاهز. الاستقبال يعمل تلقائيًا.")
        ttk.Label(right_panel, textvariable=self.status_var, style="Sub.TLabel", wraplength=500).pack(anchor="w", pady=(8, 10))

        ttk.Label(right_panel, text="سجل النشاط", style="Title.TLabel").pack(anchor="w", pady=(4, 6))
        self.log_text = tk.Text(right_panel, height=12, font=("Segoe UI", 9), bg="#F8FAFC", fg="#344054", bd=0, padx=10, pady=10, state="disabled")
        self.log_text.pack(fill="both", expand=True)

    def _choose_receive_dir(self) -> None:
        selected = filedialog.askdirectory(parent=self.root, title="اختر مجلدًا مخصصًا لاستقبال الملفات", initialdir=str(active_receive_dir()) if active_receive_dir().is_dir() else str(Path.home()), mustexist=True)
        if not selected:
            return
        try:
            path = Path(selected).resolve(strict=True)
            if path == Path(path.anchor) or path == Path.home().resolve():
                messagebox.showwarning("مجلد الاستقبال", "اختر مجلدًا مخصصًا للملفات، وليس جذر القرص أو مجلد المستخدم بالكامل.", parent=self.root)
                return
            save_receive_dir(path)
            messagebox.showinfo("مجلد الاستقبال", f"تم حفظ المجلد الجديد:\n{path}\n\nسيتم استخدامه بعد إغلاق البرنامج وإعادة فتحه. لا تغلق البرنامج أثناء نقل الملفات.", parent=self.root)
            self.status_var.set("تم حفظ مجلد الاستقبال الجديد — أعد تشغيل البرنامج بعد انتهاء النقل.")
        except (OSError, ValueError) as exc:
            messagebox.showerror("مجلد الاستقبال", f"تعذر حفظ المجلد: {exc}", parent=self.root)

    def _open_receive_dir(self) -> None:
        try:
            path = active_receive_dir()
            receive_io_root(path).mkdir(parents=True, exist_ok=True)
            if os.name == "nt":
                os.startfile(str(path))
            else:
                webbrowser.open(path.as_uri())
        except (OSError, ValueError) as exc:
            messagebox.showerror("مجلد الاستقبال", f"تعذر فتح المجلد: {exc}", parent=self.root)

    def _start_server(self) -> None:
        try:
            self.server = TransferServer(("0.0.0.0", PORT), self.state)
            self.server_thread = threading.Thread(target=self.server.serve_forever, name="svln-server", daemon=True)
            self.server_thread.start()
            url = f"http://{local_ip()}:{PORT}/?v={APP_VERSION}"
            self.url_var.set(url)
            self._make_qr(url)
            self._log(f"تم تشغيل الاستقبال: {url}")
        except OSError as exc:
            self.status_var.set(f"تعذر تشغيل المنفذ {PORT}: {exc}")
            self._log(f"خطأ تشغيل الاستقبال: {exc}")

    def _make_qr(self, url: str) -> None:
        if qrcode is None or ImageTk is None:
            self.qr_label.configure(text="QR", fg="#4338CA")
            return
        image = qrcode.make(url).resize((118, 118))
        self.qr_photo = ImageTk.PhotoImage(image)
        self.qr_label.configure(image=self.qr_photo, width=118, height=118)

    def _export_receiver_inventory(self) -> None:
        destination = filedialog.asksaveasfilename(parent=self.root, title="حفظ تقرير الملفات المستلمة",
            initialdir=str(Path.home() / "Downloads"), initialfile="SVLN-Windows.json", defaultextension=".json",
            filetypes=[("JSON", "*.json")])
        if not destination:
            return
        root = downloads_dir()
        try:
            output = receive_io_root(Path(destination))
            output.resolve().relative_to(root.resolve())
        except ValueError:
            pass
        except OSError as exc:
            messagebox.showerror(DISPLAY_NAME, str(exc))
            return
        else:
            messagebox.showwarning(DISPLAY_NAME, "احفظ التقرير خارج مجلد الاستقبال حتى لا يُحسب ضمن الملفات.")
            return
        def work():
            try:
                report = build_receiver_inventory(root)
                with output.open("w", encoding="utf-8") as stream:
                    json.dump(report, stream, ensure_ascii=True, indent=2)
                self.events.put(("log", f"تم حفظ تقرير المستلم: {destination} — {report['count']} ملف"))
            except Exception as exc:
                self.events.put(("log", f"تعذر حفظ تقرير المستلم: {exc}"))
        self.executor.submit(work)

    def _open_web_app(self) -> None:
        webbrowser.open(f"http://{local_ip()}:{PORT}/?v={APP_VERSION}")

    def _save_computer_name(self) -> None:
        self.store.set_device_name(self.my_name_var.get())
        self._log("تم حفظ اسم الكمبيوتر")

    @staticmethod
    def _valid_ip(ip: str) -> bool:
        try:
            socket.inet_aton(ip)
            return ip.count(".") == 3
        except OSError:
            return False

    def _add_device(self) -> None:
        name = self.device_name_var.get().strip()
        ip = self.device_ip_var.get().strip()
        if not self._valid_ip(ip):
            messagebox.showerror(DISPLAY_NAME, "عنوان IP غير صحيح")
            return
        if not name or name == "اسم الجهاز":
            name = f"جهاز {ip}"
        existing = next((item for item in self.devices if item.ip == ip), None)
        if existing:
            existing.name = name
            existing.selected = True
        else:
            self.devices.insert(0, DirectDevice(name, ip, True))
        self.direct_selected.add(ip)
        self.store.save_devices(self.devices)
        self._render_devices()

    def _render_devices(self) -> None:
        current_web = {item["id"]: item for item in self.state.active_clients()}
        for row in self.targets.get_children():
            self.targets.delete(row)
        for device in self.devices:
            chosen = device.ip in self.direct_selected
            identity = device.id or device.ip
            kind = device.type if device.type and device.type != "device" else "محفوظ"
            self.targets.insert("", "end", iid=f"direct:{identity}", values=("☑" if chosen else "☐", device.name, kind, f"{device.ip}:{PORT}"))
        for device_id, client in current_web.items():
            chosen = device_id in self.web_selected
            self.targets.insert("", "end", iid=f"web:{device_id}", values=("☑" if chosen else "☐", client["name"], "iPhone/Web", "متصل الآن"))

    def _toggle_target(self, _event=None) -> None:
        item = self.targets.focus()
        if not item:
            return
        kind, value = item.split(":", 1)
        if kind == "direct":
            device = next((d for d in self.devices if (d.id or d.ip) == value), None)
            if device is None:
                return
            current_ip = device.ip
            if current_ip in self.direct_selected:
                self.direct_selected.remove(current_ip)
            else:
                self.direct_selected.add(current_ip)
        else:
            if value in self.web_selected:
                self.web_selected.remove(value)
            else:
                self.web_selected.add(value)
        for device in self.devices:
            device.selected = device.ip in self.direct_selected
        self.store.save_devices(self.devices)
        self._render_devices()

    def _select_all_targets(self) -> None:
        direct_all = {item.ip for item in self.devices}
        web_all = {item["id"] for item in self.state.active_clients()}
        if self.direct_selected >= direct_all and self.web_selected >= web_all and (direct_all or web_all):
            self.direct_selected.clear()
            self.web_selected.clear()
        else:
            self.direct_selected = direct_all
            self.web_selected = web_all
        self._render_devices()

    def _delete_selected_direct(self) -> None:
        if not self.direct_selected:
            return
        self.devices = [item for item in self.devices if item.ip not in self.direct_selected]
        self.direct_selected.clear()
        self.store.save_devices(self.devices)
        self._render_devices()

    def _choose_files(self) -> None:
        selected = filedialog.askopenfilenames(title="اختر الملفات")
        known = {str(item) for item in self.files}
        for value in selected:
            if value not in known:
                path = Path(value)
                self.files.append(path)
                self.file_relative_paths.pop(str(path), None)
                known.add(value)
        self._render_files()

    def _choose_folder(self) -> None:
        selected = filedialog.askdirectory(title="اختر مجلدًا — يمكنك الضغط مرة أخرى لإضافة مجلد آخر")
        if not selected:
            return
        root = Path(selected)
        known = {str(item) for item in self.files}
        known_dirs = set(self.folder_entries)
        added = 0
        added_dirs = 0

        root_rel = root.name
        if root_rel not in known_dirs:
            self.folder_entries.append(root_rel)
            known_dirs.add(root_rel)
            added_dirs += 1

        for path in root.rglob("*"):
            try:
                relative = Path(root.name) / path.relative_to(root)
                relative_text = "/".join(relative.parts)
            except Exception:
                relative_text = f"{root.name}/{path.name}"

            if path.is_dir():
                if relative_text not in known_dirs:
                    self.folder_entries.append(relative_text)
                    known_dirs.add(relative_text)
                    added_dirs += 1
                continue
            if not path.is_file():
                continue
            key = str(path)
            if key not in known:
                self.files.append(path)
                known.add(key)
                added += 1
            self.file_relative_paths[key] = relative_text

        self.status_var.set(f"تمت إضافة {root.name}: {added} ملف و{added_dirs} مجلد. يمكنك إضافة مجلد آخر.")
        self._render_files()

    def _clear_files(self) -> None:
        self.files.clear()
        self.file_relative_paths.clear()
        self.folder_entries.clear()
        self._render_files()

    def _render_files(self) -> None:
        self.file_list.delete(0, "end")
        for folder in self.folder_entries:
            self.file_list.insert("end", f"📁 {folder}")
        for path in self.files:
            try:
                relative = self.file_relative_paths.get(str(path), "")
                label = relative if relative else path.name
                self.file_list.insert("end", f"{label}    ({format_size(path.stat().st_size)})")
            except OSError:
                self.file_list.insert("end", path.name)

    def _refresh_web_clients(self) -> None:
        active = {item["id"] for item in self.state.active_clients()}
        self.web_selected.intersection_update(active)
        self._render_devices()

    def _periodic_refresh(self) -> None:
        self._refresh_web_clients()
        self.root.after(4000, self._periodic_refresh)

    def _scan_network(self) -> None:
        ip = local_ip()
        if ip.count(".") != 3:
            messagebox.showerror(DISPLAY_NAME, "تعذر معرفة شبكة الكمبيوتر")
            return
        subnet = ip.rsplit(".", 1)[0]
        self.status_var.set(f"جاري البحث في {subnet}.x ...")
        self.executor.submit(self._scan_worker, subnet)

    def _scan_worker(self, subnet: str) -> None:
        def probe(host: str) -> Optional[Tuple[str, str, str, str]]:
            try:
                connection = http.client.HTTPConnection(host, PORT, timeout=0.65)
                connection.request("GET", "/upload")
                response = connection.getresponse()
                body = response.read(512).decode("utf-8", "replace")
                connection.close()
                if 200 <= response.status < 300 and body.startswith("SVLN|"):
                    parts = body.split("|")
                    name = parts[1] if len(parts) > 1 and parts[1] else f"جهاز {host}"
                    kind = parts[2] if len(parts) > 2 and parts[2] else "device"
                    device_id = parts[3].strip() if len(parts) > 3 else ""
                    return host, name, kind, device_id
            except Exception:
                return None
            return None

        hosts = [f"{subnet}.{index}" for index in range(1, 255)]
        found: List[Tuple[str, str, str, str]] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=32) as pool:
            for result in pool.map(probe, hosts):
                if result:
                    found.append(result)

        for host, name, kind, device_id in found:
            existing = None
            if device_id:
                existing = next((item for item in self.devices if item.id == device_id), None)
            if existing is None:
                existing = next((item for item in self.devices if item.ip == host), None)

            if existing:
                old_ip = existing.ip
                was_selected = old_ip in self.direct_selected or existing.selected
                existing.name = name or existing.name
                existing.type = kind or existing.type
                if device_id:
                    existing.id = device_id
                existing.ip = host
                if old_ip != host:
                    self.direct_selected.discard(old_ip)
                    if was_selected:
                        self.direct_selected.add(host)
            else:
                existing = DirectDevice(name or f"جهاز {host}", host, True, device_id, kind)
                self.devices.append(existing)
                self.direct_selected.add(host)

        # Remove duplicates once a stable device ID is known.
        deduped: List[DirectDevice] = []
        seen_ids: Set[str] = set()
        seen_ips: Set[str] = set()
        for item in self.devices:
            if item.id:
                if item.id in seen_ids:
                    continue
                seen_ids.add(item.id)
            elif item.ip in seen_ips:
                continue
            seen_ips.add(item.ip)
            deduped.append(item)
        self.devices = deduped

        for item in self.devices:
            item.selected = item.ip in self.direct_selected
        self.store.save_devices(self.devices)
        self.events.put(("scan_done", len(found)))

    def _send(self) -> None:
        direct = [item for item in self.devices if item.ip in self.direct_selected]
        web_ids = [item["id"] for item in self.state.active_clients() if item["id"] in self.web_selected]
        if not direct and not web_ids:
            messagebox.showwarning(DISPLAY_NAME, "حدد جهازًا واحدًا على الأقل")
            return
        files = [item for item in self.files if item.is_file()]
        if not files:
            messagebox.showwarning(DISPLAY_NAME, "اختر ملفًا واحدًا على الأقل")
            return
        entries_per_target = len(files) + len(self.folder_entries)
        total = entries_per_target * (len(direct) + len(web_ids))
        self.progress["value"] = 0
        self.status_var.set(f"بدء {total} عملية إرسال...")
        self.executor.submit(self._send_worker, files, list(self.folder_entries), direct, web_ids, total)

    def _send_worker(self, files: List[Path], folders: List[str], direct: List[DirectDevice], web_ids: List[str], total: int) -> None:
        jobs = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            for folder in folders:
                for device in direct:
                    jobs.append(pool.submit(self._send_directory, folder, device))
            for path in files:
                for device in direct:
                    jobs.append(pool.submit(self._send_direct, path, device))
                for web_id in web_ids:
                    jobs.append(pool.submit(self._queue_for_web, path, web_id))
            ok = 0
            failed = 0
            completed = 0
            for future in concurrent.futures.as_completed(jobs):
                try:
                    success, message = future.result()
                except Exception as exc:
                    success, message = False, str(exc)
                ok += int(success)
                failed += int(not success)
                completed += 1
                self.events.put(("send_progress", (completed, total, ok, failed, message)))
        self.events.put(("send_done", (ok, failed)))

    def _send_directory(self, relative: str, device: DirectDevice) -> Tuple[bool, str]:
        connection = http.client.HTTPConnection(device.ip, PORT, timeout=30)
        headers = {
            "Content-Type": "application/octet-stream",
            "Content-Length": "0",
            "X-File-Name": urllib.parse.quote(Path(relative).name or "folder"),
            "X-File-Size": "0",
            "X-Relative-Path": urllib.parse.quote(relative),
            "X-Conflict-Policy": "skip",
            "X-Entry-Type": "directory",
        }
        try:
            connection.request("POST", "/upload", body=b"", headers=headers)
            response = connection.getresponse()
            response.read()
            success = 200 <= response.status < 300
            return success, (f"تم إنشاء المجلد {relative} على {device.name}" if success else f"فشل المجلد {relative}: HTTP {response.status}")
        except Exception as exc:
            return False, f"فشل المجلد {relative} إلى {device.name}: {exc}"
        finally:
            connection.close()

    def _resume_status(self, path: Path, device: DirectDevice, relative: str, size: int) -> Optional[Dict[str, Any]]:
        query = urllib.parse.urlencode({
            "filename": path.name,
            "relative": relative,
            "size": str(size),
        })
        connection = http.client.HTTPConnection(device.ip, PORT, timeout=8)
        try:
            connection.request("GET", f"/api/resume-status?{query}")
            response = connection.getresponse()
            body = response.read().decode("utf-8", "replace")
            if not (200 <= response.status < 300):
                return None
            data = json.loads(body)
            if not isinstance(data, dict) or not data.get("ok"):
                return None
            return data
        except Exception:
            return None
        finally:
            connection.close()

    def _send_direct_legacy(self, path: Path, device: DirectDevice, relative: str, size: int) -> Tuple[bool, str]:
        connection = http.client.HTTPConnection(device.ip, PORT, timeout=120)
        headers = {
            "Content-Type": "application/octet-stream",
            "Content-Length": str(size),
            "X-File-Name": urllib.parse.quote(path.name),
            "X-File-Size": str(size),
            "X-Conflict-Policy": "skip",
        }
        if relative:
            headers["X-Relative-Path"] = urllib.parse.quote(relative)
        try:
            connection.putrequest("POST", "/upload")
            for key, value in headers.items():
                connection.putheader(key, value)
            connection.endheaders()
            with path.open("rb") as source:
                while True:
                    chunk = source.read(BUFFER_SIZE)
                    if not chunk:
                        break
                    connection.send(chunk)
            response = connection.getresponse()
            response.read()
            success = 200 <= response.status < 300
            return success, (f"تم إرسال {path.name} إلى {device.name}" if success else f"فشل {path.name} إلى {device.name}: HTTP {response.status}")
        except Exception as exc:
            return False, f"فشل {path.name} إلى {device.name}: {exc}"
        finally:
            connection.close()

    def _send_direct(self, path: Path, device: DirectDevice) -> Tuple[bool, str]:
        size = path.stat().st_size
        relative = self.file_relative_paths.get(str(path), "")
        state = self._resume_status(path, device, relative, size)
        if state is None:
            return self._send_direct_legacy(path, device, relative, size)

        if bool(state.get("completed")):
            return True, f"{path.name} موجود كاملًا على {device.name} — تم التخطي"

        chunk_size = 50 * 1024 * 1024
        offset = max(0, min(size, int(state.get("offset", 0) or 0)))

        try:
            with path.open("rb") as source:
                source.seek(offset)
                while offset < size:
                    to_send = min(chunk_size, size - offset)
                    data = source.read(to_send)
                    if not data:
                        return False, f"تعذر قراءة {path.name} عند {offset}"

                    sent = False
                    for _attempt in range(3):
                        connection = http.client.HTTPConnection(device.ip, PORT, timeout=120)
                        headers = {
                            "Content-Type": "application/octet-stream",
                            "Content-Length": str(len(data)),
                            "X-File-Name": urllib.parse.quote(path.name),
                            "X-File-Size": str(size),
                            "X-Transfer-Offset": str(offset),
                            "X-Conflict-Policy": "skip",
                        }
                        if relative:
                            headers["X-Relative-Path"] = urllib.parse.quote(relative)
                        try:
                            connection.request("POST", "/upload", body=data, headers=headers)
                            response = connection.getresponse()
                            response.read()
                            if 200 <= response.status < 300:
                                sent = True
                                break
                        except Exception:
                            pass
                        finally:
                            connection.close()

                        refreshed = self._resume_status(path, device, relative, size)
                        if refreshed and bool(refreshed.get("completed")):
                            return True, f"تم إرسال {path.name} إلى {device.name}"
                        if refreshed is not None:
                            new_offset = max(0, min(size, int(refreshed.get("offset", offset) or offset)))
                            if new_offset != offset:
                                offset = new_offset
                                source.seek(offset)
                                sent = True
                                break

                    if not sent:
                        return False, f"فشل استكمال {path.name} إلى {device.name}"

                    refreshed = self._resume_status(path, device, relative, size)
                    if refreshed and bool(refreshed.get("completed")):
                        return True, f"تم إرسال {path.name} إلى {device.name}"
                    if refreshed is not None:
                        offset = max(0, min(size, int(refreshed.get("offset", offset + len(data)) or (offset + len(data)))))
                    else:
                        offset += len(data)
                    source.seek(offset)

            final = self._resume_status(path, device, relative, size)
            success = bool(final and final.get("completed"))
            return success, (f"تم إرسال {path.name} إلى {device.name}" if success else f"تعذر إنهاء {path.name} على {device.name}")
        except Exception as exc:
            return False, f"فشل {path.name} إلى {device.name}: {exc}"

    def _queue_for_web(self, path: Path, device_id: str) -> Tuple[bool, str]:
        try:
            self.store.queue_file(path, [device_id], self.store.get_device_name())
            client = next((item for item in self.state.active_clients() if item["id"] == device_id), None)
            return True, f"تم إرسال {path.name} إلى {(client or {}).get('name', 'iPhone/Web')}"
        except Exception as exc:
            return False, f"فشل تجهيز {path.name}: {exc}"

    def _process_events(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "log":
                    self._log(str(payload))
                elif kind == "received":
                    path = Path(str(payload))
                    self._log(f"تم استقبال {path.name} وحفظه في {path.parent}")
                    self.status_var.set(f"تم استقبال: {path.name}")
                elif kind == "clients":
                    self._refresh_web_clients()
                elif kind == "scan_done":
                    self._render_devices()
                    self.status_var.set(f"انتهى البحث. تم العثور على {payload} جهاز.")
                    self._log(f"البحث التلقائي وجد {payload} جهاز")
                elif kind == "send_progress":
                    completed, total, ok, failed, message = payload
                    self.progress["value"] = int(completed * 100 / max(1, total))
                    self.status_var.set(f"اكتمل {completed}/{total} — نجح {ok}، فشل {failed}")
                    self._log(message)
                elif kind == "send_done":
                    ok, failed = payload
                    self.status_var.set(f"انتهى الإرسال — نجح {ok}، فشل {failed}")
        except queue.Empty:
            pass
        self.root.after(250, self._process_events)

    def _log(self, message: str) -> None:
        timestamp = time.strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("1.0", f"[{timestamp}] {message}\n")
        self.log_text.configure(state="disabled")

    def _close(self) -> None:
        try:
            if self.server:
                self.server.shutdown()
                self.server.server_close()
        except Exception:
            pass
        self.executor.shutdown(wait=False, cancel_futures=True)
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    DesktopApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
