// Exercise the actual inline Safari upload functions using a mock HTTP receiver.
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync('desktop/web/index.html','utf8');
const js=html.match(/<script>([\s\S]*?)<\/script>/)[1];
new vm.Script(js); // Parse the complete UI.
const groupStart=js.indexOf('function relPath('),groupEnd=js.indexOf('function addFolderFiles(');
const groupCtx={};vm.createContext(groupCtx);vm.runInContext(js.slice(groupStart,groupEnd),groupCtx);
const selections=[{name:'a.pdf',webkitRelativePath:'Downloads/Books/a.pdf',size:12},{name:'a.pdf',webkitRelativePath:'Documents/a.pdf',size:20},{name:'b.png',webkitRelativePath:'Downloads/b.png',size:8}];
assert(groupCtx.findSelectionConflict(selections)===null);assert(groupCtx.findSelectionConflict([selections[0],{name:'A.PDF',webkitRelativePath:'downloads/books/A.PDF'}]));assert(groupCtx.folderPathsAvailable(selections));assert(!groupCtx.folderPathsAvailable([{name:'a.pdf',size:12}]));assert(!groupCtx.folderPathsAvailable([]));assert(!groupCtx.folderPathsAvailable([{name:'a.pdf',webkitRelativePath:'Downloads/../a.pdf'}]));assert(!groupCtx.folderPathsAvailable([{name:'a.pdf',webkitRelativePath:'Downloads/b.pdf'}]));assert.equal(JSON.stringify(groupCtx.folderGroups(selections)),JSON.stringify([{name:'Downloads',count:2,size:20},{name:'Documents',count:1,size:20}]));
const inventoryCtx={relPath:groupCtx.relPath,Date};
vm.createContext(inventoryCtx);vm.runInContext(js.slice(js.indexOf('function buildSenderInventory('),js.indexOf('function downloadSenderInventory(')),inventoryCtx);
const inv=inventoryCtx.buildSenderInventory(selections,{files:[{status:'completed_acknowledged'}]});
assert.equal(inv.count,3);assert.equal(inv.total_bytes,40);assert.equal(inv.files[0].path,'Downloads/Books/a.pdf');assert.equal(inv.last_transfer.files[0].status,'completed_acknowledged');
const planCtx={};vm.createContext(planCtx);vm.runInContext(js.slice(js.indexOf('function missingSelectionPlan('),js.indexOf('async function sendMissingOnly(')),planCtx);
const plan=planCtx.missingSelectionPlan([{key:'a',status:'missing'},{key:'b',status:'existing_unverified'},{key:'c',status:'partial'},{key:'a',status:'missing'},{key:'d',status:'conflict'},{key:'e',status:'missing'},{key:'e/f',status:'missing'},{key:'g',status:'missing'}]);
assert.equal(JSON.stringify(plan),JSON.stringify({missing:[7],partial:[2],existing:[1],blocked:[0,3,4,5,6]}));
const block=js.slice(js.indexOf('function readChunkBuffer('),js.indexOf('async function sendFiles('));
let uploaded=[],state={offset:0,completed:false},progress=[],failNext=false;
class MockXHR {
  constructor(){this.upload={};this.headers={};}
  open(method,url){this.url=url;}
  setRequestHeader(k,v){this.headers[k]=v;}
  send(body){
    const size=body.byteLength??body.size;
    uploaded.push({size,offset:this.headers['X-Transfer-Offset']});
    if(failNext){failNext=false;this.onerror();return;}
    this.upload.onprogress({loaded:size});this.upload.onload();
    this.status=200;const offset=Number(this.headers['X-Transfer-Offset']||0);
    state.offset=offset+size;state.completed=state.offset===Number(this.headers['X-File-Size']);
    this.responseText=JSON.stringify({received:state.offset,completed:state.completed});this.onload();
  }
  abort(){this.onabort();}
}
class MockFileReader {readAsArrayBuffer(slice){this.result=new ArrayBuffer(slice.size);this.onload();}abort(){this.onabort();}}
const ctx={FileReader:MockFileReader,XMLHttpRequest:MockXHR,activeControllers:new Set(),transferCancelled:false,transferPhase:'primary',
 Date,navigator:{userAgent:'iPhone',platform:'iPhone',maxTouchPoints:1},relPath:f=>f.name,
 recordWindowsRename(){},getResumeState:async()=>state,isPermanentTransferError:()=>false,
 setTimeout,clearTimeout,setInterval,clearInterval,Error,Number,Math,Promise,JSON,encodeURIComponent};
vm.createContext(ctx);vm.runInContext(block,ctx);
function file(size){return {name:'test.pdf',size,slice:(a,b)=>({size:b-a})};}
(async()=>{
  assert.equal(await ctx.postRaw('',file(35*1024*1024),n=>progress.push(n)),true);
  assert.equal(uploaded.length,1);assert.equal(uploaded[0].size,35*1024*1024);
  assert.equal(progress.at(-1),35*1024*1024);
  assert.equal(ctx.nextChunkSize(32*1024*1024,32*1024*1024,1000),64*1024*1024);
  assert.equal(ctx.nextChunkSize(32*1024*1024,32*1024*1024,120000),16*1024*1024);
  assert.equal(ctx.nextChunkSize(4*1024*1024,0,0,true),4*1024*1024);
  uploaded=[];state={offset:7*1024*1024,completed:false};
  assert.equal(await ctx.postRaw('',file(80*1024*1024)),true);
  assert.equal(Number(uploaded[0].offset),7*1024*1024);
  assert.equal(state.offset,80*1024*1024);
  let expected=7*1024*1024;
  for(const part of uploaded){assert.equal(Number(part.offset),expected);expected+=part.size;assert(part.size<=8*1024*1024);}
  assert.equal(expected,80*1024*1024);
  uploaded=[];state={offset:0,completed:false};failNext=true;
  assert.equal(await ctx.postRaw('',file(80*1024*1024)),true);
  assert.equal(uploaded[0].size,4*1024*1024);
  assert.equal(uploaded[1].size,4*1024*1024);
  assert.equal(Number(uploaded[1].offset),0);
  assert.equal(state.offset,80*1024*1024);
  uploaded=[];state={offset:2*1024*1024,completed:false};
  assert.equal(await ctx.postRaw('',file(10*1024*1024)),true);
  assert.equal(Number(uploaded[0].offset),2*1024*1024);
  uploaded=[];state={offset:0,completed:true};
  assert.equal(await ctx.postRaw('',file(10*1024*1024)),'existing');assert.equal(uploaded.length,0);
  console.log('WEB UPLOAD TESTS OK');
})().catch(e=>{console.error(e);process.exitCode=1});
