#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "desktop" / "app.py"

spec = importlib.util.spec_from_file_location("svln_app_for_tests", APP)
assert spec and spec.loader
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)

safe_filename = module.safe_filename

valid = [
    "photo.jpg",
    "ملف عربي.pdf",
    "name with spaces.txt",
    "a.b.c",
    "fullwidth？already-valid.png",
]
for name in valid:
    assert safe_filename(name) == name, (name, safe_filename(name))

cases = {
    "thumb.png?1591494522": "thumb.png？1591494522",
    "Closure: test?.pdf": "Closure： test？.pdf",
    "bad|name*.txt": "bad｜name＊.txt",
    "trail.": "trail．",
    "trail ": "trail␠",
    "CON": "_CON",
}
for source, expected in cases.items():
    assert safe_filename(source) == expected, (source, safe_filename(source), expected)

long_name = "x" * 260 + ".txt"
a = safe_filename(long_name)
b = safe_filename(long_name)
assert a == b
assert len(a) <= 180
assert a.endswith(".txt")
assert "~" in a

long_name_2 = "x" * 259 + "y.txt"
assert safe_filename(long_name_2) != a

assert safe_filename("COM¹.txt") == "_COM¹.txt"
assert module.utf16_units(safe_filename("😀" * 150 + ".pdf")) <= 180
assert safe_filename("😀" * 150 + ".pdf").endswith(".pdf")
print("TRANSFER SAFETY TESTS OK")


# HTTP receiver regression: exact offsets, conflicts, and finalization.
import http.client
import tempfile
import threading
import queue
from types import SimpleNamespace
from urllib.parse import urlencode, quote

with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    module.downloads_dir = lambda: root
    server = module.ThreadingHTTPServer(('127.0.0.1', 0), module.TransferHandler)
    server.state = SimpleNamespace(event_queue=queue.Queue())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    def req(method, url, body=None, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
        try:
            conn.request(method, url, body=body, headers=headers or {})
            res = conn.getresponse()
            return res.status, module.json.loads(res.read())
        finally:
            conn.close()
    def upload(name, total, offset, data):
        return req('POST', '/upload', data, {'X-File-Name': quote(name), 'X-File-Size': str(total), 'X-Transfer-Offset': str(offset), 'X-Conflict-Policy': 'skip'})
    def status(name, size):
        return req('GET', '/api/resume-status?' + urlencode({'filename': name, 'size': size}))[1]
    try:
        conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
        conn.request('GET', '/')
        res = conn.getresponse()
        assert res.status == 302 and res.getheader('Location') == '/?v=' + module.APP_VERSION
        assert 'no-store' in res.getheader('Cache-Control')
        res.read(); conn.close()
        trace = 'a' * 32
        reply = req('POST', '/upload?trace=' + trace, b'abc', {'X-File-Name': 'trace.bin', 'X-File-Size': '10', 'X-Transfer-Offset': '0'})
        assert reply[0] == 200
        trace_state = req('GET', '/api/upload-state?id=' + trace)[1]
        assert trace_state['phase'] == 'response' and trace_state['response']['received'] == 3
        # Exercise actual Windows extended path handling, with a path >260 units.
        old_downloads = module.downloads_dir
        long_root = module.receive_io_root(root)
        module.downloads_dir = lambda: long_root
        try:
            nested = '/'.join(['مجلد' + str(i) + '-' + 'a' * 65 for i in range(5)] + ['document.pdf'])
            assert len(str(long_root / nested)) > 260
            reply = req('POST', '/upload', b'long-path', {'X-File-Name': 'document.pdf', 'X-Relative-Path': quote(nested), 'X-File-Size': '9'})
            assert reply[0] == 200 and reply[1]['completed'], reply
            assert (long_root / nested).read_bytes() == b'long-path'
        finally:
            module.downloads_dir = old_downloads
        assert upload('test%20.bin', 10, 0, b'abc')[1]['received'] == 3
        assert status('test%20.bin', 10)['offset'] == 3
        legacy = req('POST', '/upload', b'abcdefghij', {'X-File-Name': quote('test%20.bin'), 'X-File-Size': '10'})
        assert legacy[0] == 409 and legacy[1]['error'] == 'RESUME_REQUIRED'
        assert (root / 'test%20.bin.svln.part').read_bytes() == b'abc'
        assert req('GET', '/api/resume-status?' + urlencode({'filename':'test%20.bin','size':2}))[0] == 409
        assert (root / 'test%20.bin.svln.part').read_bytes() == b'abc'
        assert upload('test%20.bin', 10, 7, b'xyz')[0] == 409
        assert upload('test%20.bin', 10, 3, b'defghij')[1]['completed']
        assert (root / 'test%20.bin').read_bytes() == b'abcdefghij'
        (root / "partial.svln.part").write_bytes(b"abc")
        comparison = [{"name": n, "path": p, "bytes": z} for n,p,z in [
            ("test%20.bin","test%20.bin",10), ("test%20.bin","test%20.bin",11),
            ("new.pdf","new.pdf",7), ("partial","partial",9), ("bad","../bad",1),
            ("thumb.png?123","cache/https:/thumb.png?123",3)]]
        result = req("POST","/api/compare-selection",module.json.dumps({"files":comparison}).encode(),{"Content-Type":"application/json"})
        assert result[0] == 200
        assert [x["status"] for x in result[1]["results"]] == ["existing_unverified","conflict","missing","partial","error","missing"], result
        assert result[1]["results"][3]["stored_bytes"] == 3
        assert result[1]["results"][5]["saved_path"] == "cache/https：/thumb.png？123"
        assert (root / "partial.svln.part").read_bytes() == b"abc"
        assert not (root / "new.pdf").exists()
        assert status('test%20.bin', 10)['completed']
        assert upload('test%20.bin', 10, 0, b'XXXXXXXXXX')[1]['skipped']
        assert (root / 'test%20.bin').read_bytes() == b'abcdefghij'
        assert not status('test%20.bin', 11)['completed']
        assert upload('test%20.bin', 11, 0, b'abcdefghijk')[0] == 409
        assert (root / 'test%20.bin').read_bytes() == b'abcdefghij'
        assert upload('invalid.bin', 2, 0, b'abc')[0] == 422
        assert not (root / 'invalid.bin').exists()
        (root / 'final.bin.svln.part').write_bytes(b'abc')
        assert upload('final.bin', 3, 3, b'')[1]['completed']
        assert (root / 'final.bin').read_bytes() == b'abc'
        # Actual paths rejected in the user's transfer report (plus signs and .nib folders).
        paths = [
            'Downloads/Payload 3/ost.app/Base.lproj/Main.storyboardc/BYZ-38-t0r-view-8bC-Xf-vdC.nib/objects-14.0+.nib',
            'Downloads/Payload 2/ost.app/Base.lproj/Main.storyboardc/BYZ-38-t0r-view-8bC-Xf-vdC.nib/objects-14.0+.nib',
            'Downloads/Payload 2/ost.app/Base.lproj/Main.storyboardc/GP9-Xx-FOr-view-7UG-vu-ifu.nib/objects-14.0+.nib',
            'Downloads/Payload/ost.app/Base.lproj/Main.storyboardc/BYZ-38-t0r-view-8bC-Xf-vdC.nib/objects-14.0+.nib',
        ]
        for relative in paths:
            payload = b'nib-test'
            result = req('POST', '/upload', payload, {'X-File-Name': quote('objects-14.0+.nib'), 'X-Relative-Path': quote(relative), 'X-File-Size': str(len(payload))})
            assert result[0] == 200 and result[1]['completed'], (relative, result)
            assert (root / relative).read_bytes() == payload
        bad = req('POST', '/upload', b'x', {'X-File-Name': 'test.bin', 'X-Relative-Path': '../test.bin', 'X-File-Size': '1'})
        assert bad[0] == 422
        with tempfile.TemporaryDirectory() as outside:
            link = root / 'outside-link'
            try:
                link.symlink_to(outside, target_is_directory=True)
            except OSError:
                pass  # Windows CI can lack the permission to create a symlink.
            else:
                bad = req('POST', '/upload', b'x', {'X-File-Name': 'test.bin', 'X-Relative-Path': 'outside-link/test.bin', 'X-File-Size': '1'})
                assert bad[0] == 422 and not (Path(outside) / 'test.bin').exists()
        assert upload('empty.bin', 0, 0, b'')[1]['completed']
        assert (root / 'empty.bin').stat().st_size == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
print('HTTP RESUME AND CONFLICT TESTS OK')

with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    (root / "مجلد").mkdir()
    (root / "مجلد" / "a.pdf").write_bytes(b"abc")
    (root / "empty").mkdir()
    (root / "empty.txt").touch()
    (root / "large.svln.part").write_bytes(b"1234")
    report = module.build_receiver_inventory(module.receive_io_root(root))
    assert report["count"] == 3 and report["total_bytes"] == 7
    assert report["possible_partial_bytes"] == 4
    assert "empty" in report["directories"]
    assert {x["path"]:x["bytes"] for x in report["files"]}["مجلد/a.pdf"] == 3
    assert report["scan_errors"] == []
print("RECEIVER INVENTORY TESTS OK")


# Receive folder preference must persist without changing the active transfer root.
with tempfile.TemporaryDirectory() as folder:
    base = Path(folder)
    settings = base / "settings"
    settings.mkdir()
    old = base / "old"
    new = base / "new"
    old.mkdir()
    new.mkdir()
    module.app_data_dir = lambda: settings
    module._ACTIVE_RECEIVE_DIR = old
    module.save_receive_dir(new)
    assert module.configured_receive_dir() == new.resolve()
    assert module.active_receive_dir() == old
    module._ACTIVE_RECEIVE_DIR = None
    assert module.active_receive_dir() == new.resolve()
    assert not list(new.iterdir()), "Write probe must be cleaned up"
print("RECEIVE FOLDER SETTINGS TESTS OK")
