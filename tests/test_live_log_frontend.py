"""Exercise event polling without replacing financial inputs or log nodes."""
from pathlib import Path
import shutil
import subprocess

import pytest


def test_live_log_appends_safely_preserves_scrolling_and_updates_during_draft_conflicts():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is needed for the browser logic regression')
    script = r'''
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('webapp/static/app.js','utf8').split('\n(async()=>{')[0];
const nodes={};
function element(){return {textContent:'',attributes:{},listeners:{},setAttribute(k,v){this.attributes[k]=v},addEventListener(k,f){this.listeners[k]=f}}}
const list=element();list.children=[];list.nativeAnchoring=false;
list.insertAdjacentHTML=function(_,html){for(const match of html.matchAll(/<li data-log-seq="([^"]+)">/g)){const row={dataset:{logSeq:match[1]},height:20,getBoundingClientRect(){const offset=list.children.slice(0,list.children.indexOf(row)).reduce((sum,item)=>sum+item.height,0);return {top:100+offset-box.scrollTop,bottom:100+offset+row.height-box.scrollTop}},remove(){const above=row.getBoundingClientRect().bottom<=100;list.children.splice(list.children.indexOf(row),1);if(list.nativeAnchoring&&above)box.scrollTop-=row.height}};list.children.push(row)}};
const box=element();box.clientHeight=100;let top=0;
box.getBoundingClientRect=()=>({top:100,bottom:200});
Object.defineProperty(box,'scrollHeight',{get(){return list.children.reduce((sum,row)=>sum+row.height,0)}});
Object.defineProperty(box,'scrollTop',{get(){return top},set(value){top=Math.max(0,Math.min(value,box.scrollHeight-box.clientHeight))}});
Object.assign(nodes,{'#task-log-lines':list,'#task-log-scroll':box,'#task-log-current':element(),'#task-log-count':element(),'#task-log-follow':element(),'#detail-job-meta':element(),'#processing-progress':element(),'#revalidate':element()});
const context={console,location:{pathname:'/jobs/'+'a'.repeat(32)},document:{querySelector:s=>nodes[s]||null,querySelectorAll:()=>[]},window:{addEventListener(){}},setTimeout,clearTimeout};
vm.createContext(context);vm.runInContext(source,context);
const run=code=>vm.runInContext(code,context);
run(`state.detail={job:{id:'${'a'.repeat(32)}',state:'ocr',progress:'正在上传',revision:0,requested_revision:1},events:[],event_cursor:0,content_version:'same'};`);
const html=run(`taskLogEventHTML({seq:1,revision:'<b>',message:'<img src=x onerror=alert(1)>',created_at:'2026-11-25T09:40:00Z'})`);
assert(!html.includes('<img'));assert(html.includes('&lt;img'));assert(html.includes('17:40:00'));
assert(!html.includes('V<b>'));
run(`state.detail.events=Array.from({length:30},(_,i)=>({seq:i+1,revision:1,message:'日志 '+i,created_at:'2026-11-25T09:40:00Z'}));updateTaskLog();`);
assert.equal(box.scrollTop,500);const first=list.children[0];
run(`state.logFollow=false;`);box.scrollTop=100;
run(`mergeTaskEvents({event_cursor:31,events:[{seq:31,revision:1,message:'上传完成',created_at:'2026-11-25T09:40:01Z'}],job:{state:'ocr',progress:'<script>literal</script>'}});`);
assert.equal(box.scrollTop,100);assert.equal(list.children[0],first);assert.equal(list.children.length,31);
assert.equal(nodes['#task-log-current'].textContent,'<script>literal</script>');
run(`mergeTaskEvents({event_cursor:31,events:[{seq:31,revision:1,message:'上传完成',created_at:'2026-11-25T09:40:01Z'}],job:{state:'ocr'}});`);
assert.equal(list.children.length,31);
run(`state.logFollow=true;updateTaskLog();`);assert.equal(box.scrollTop,520);
// A tab/revision render reconstructs an empty list; restore its saved scroll
// only after adding rows (setting scrollTop on the empty list loses it).
run(`state.logFollow=false;state.logScrollTop=140;`);list.children=[];box.scrollTop=0;
run('bindTaskLog()');assert.equal(box.scrollTop,140);
run(`globalThis.renderCount=0;renderDetail=()=>{renderCount++};api=async()=>({content_version:'same',event_cursor:32,events:[{seq:32,revision:1,message:'识别中',created_at:'2026-11-25T09:40:02Z'}],job:{...state.detail.job,updated_at:'new',progress:'识别中'}});`);
(async()=>{
 await run('refreshDetail()');assert.equal(run('renderCount'),0);assert.equal(list.children.length,32);
 assert.equal(nodes['#processing-progress'].textContent,'识别中。可返回列表继续添加任务，当前处理会在后台继续。');
 run(`state.drafts.set('cell','123.45');toast=()=>{};api=async()=>({content_version:'new-content',event_cursor:33,events:[{seq:33,revision:2,message:'新版本完成',created_at:'2026-11-25T09:40:03Z'}],job:{...state.detail.job,requested_revision:2}});`);
 await run('refreshDetail()');assert.equal(run('renderCount'),0);assert.equal(run('state.drafts.get("cell")'),'123.45');
 assert.equal(run('state.detail.event_cursor'),33);assert.equal(list.children.length,33);assert.equal(nodes['#revalidate'].disabled,true);
 // Trimming the rolling window must preserve the visible text, not its old
 // scrollTop. Variable heights model wrapped log messages; repeat with the
 // browser's own scroll anchoring to guard against double compensation.
 for(const nativeAnchoring of [false,true]){
  list.nativeAnchoring=nativeAnchoring;
  run(`state.logFollow=true;state.detail.events=Array.from({length:500},(_,i)=>({seq:i+1,revision:1,message:'历史日志 '+i,created_at:'2026-11-25T09:40:00Z'}));updateTaskLog();`);
  [55,35,50].forEach((height,index)=>{list.children[index].height=height});
  run('state.logFollow=false');box.scrollTop=151;
  const visible=list.children[3],visibleTop=visible.getBoundingClientRect().top;
  run(`mergeTaskEvents({event_cursor:503,events:Array.from({length:3},(_,i)=>({seq:501+i,revision:1,message:'新日志',created_at:'2026-11-25T09:40:00Z'})),job:{state:'ocr'}});`);
  assert.equal(list.children.length,500);assert.equal(list.children[0],visible);
  assert.equal(visible.getBoundingClientRect().top,visibleTop);assert.equal(box.scrollTop,11);
  assert.equal(run('state.logScrollTop'),11);assert.equal(run('state.logFollow'),false);
  // Once the text being read ages out, stay at the earliest available row.
  run(`mergeTaskEvents({event_cursor:513,events:Array.from({length:10},(_,i)=>({seq:504+i,revision:1,message:'新日志',created_at:'2026-11-25T09:40:00Z'})),job:{state:'ocr'}});`);
  assert.equal(box.scrollTop,0);assert.equal(list.children[0].dataset.logSeq,'14');
  box.scrollTop=80;
  run(`mergeTaskEvents({event_cursor:1500,events:Array.from({length:500},(_,i)=>({seq:1001+i,revision:1,message:'替换窗口',created_at:'2026-11-25T09:40:00Z'})),job:{state:'ocr'}});`);
  assert.equal(box.scrollTop,0);assert.equal(list.children[0].dataset.logSeq,'1001');
  run(`state.logFollow=true;mergeTaskEvents({event_cursor:1501,events:[{seq:1501,revision:1,message:'最新日志',created_at:'2026-11-25T09:40:00Z'}],job:{state:'ocr'}});`);
  assert.equal(box.scrollTop,box.scrollHeight-box.clientHeight);
 }
})().catch(error=>{console.error(error);process.exitCode=1});
'''
    result = subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1],
                            text=True, capture_output=True)
    assert result.returncode == 0, result.stdout + result.stderr
