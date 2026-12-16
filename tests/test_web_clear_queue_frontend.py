"""Run the actual queue clearing UI functions with controlled network ordering."""
from pathlib import Path
import shutil
import subprocess

import pytest


PRELUDE = r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const source=fs.readFileSync('webapp/static/app.js','utf8').split('\n').filter(l=>!l.startsWith('(async()=>')).join('\n');
const controls={};
function control(selector){return controls[selector]??={value:'',disabled:false,hidden:false,textContent:'',
 classList:{toggle(){}},setAttribute(){}}}
let confirmed=true,confirmation='';
const context=vm.createContext({console,URLSearchParams,setTimeout,clearTimeout,
 location:{pathname:'/'},window:{addEventListener(){},confirm:text=>{confirmation=text;return confirmed}},
 document:{querySelector:control,querySelectorAll:selector=>selector==='#job-pagination button'?[control('#jobs-prev'),control('#jobs-next')]:[]}});
vm.runInContext(source,context);
vm.runInContext(`globalThis.pending=[];globalThis.paths=[];globalThis.posts=[];globalThis.messages=[];
api=path=>{paths.push(path);return new Promise((resolve,reject)=>pending.push({resolve,reject}))};
post=(path,body)=>{posts.push({path,body});return api(path)};
renderJobs=()=>{};renderPagination=()=>{};toast=message=>messages.push(message);
state.clearChecked=true;state.files=[{name:'new.pdf'}];state.clearStatus={status:'idle'};
`,context);
async function run(code){return await vm.runInContext('(async()=>{'+code+'})()',context)}
const turn=()=>new Promise(resolve=>setTimeout(resolve,0));
"""


def run_node(body):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required for queue UI contracts')
    script = PRELUDE + '\n(async()=>{\n' + body + '\n})().catch(error=>{console.error(error);process.exitCode=1});'
    subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1], check=True,
                   capture_output=True, text=True)


def test_clear_confirmation_covers_all_jobs_and_cancel_never_posts():
    run_node(r"""
confirmed=false;await run('await clearQueue()');
assert.equal(vm.runInContext('posts.length',context),0);
assert(confirmation.includes('全部任务')&&confirmation.includes('已完成任务')&&confirmation.includes('运行中的任务会先停止'));
for(const term of ['上传 PDF','OCR','修复记录','XLS','无法撤销'])assert(confirmation.includes(term));
assert(source.indexOf('id="search"')<source.indexOf('id="start-queue"'));
assert(source.indexOf('id="start-queue"')<source.indexOf('id="retry-failed"'));
assert(source.indexOf('id="retry-failed"')<source.indexOf('id="clear-queue"'));
""")


def test_clearing_freezes_upload_and_rejects_old_list_responses():
    run_node(r"""
control('#search').value='filtered';
vm.runInContext("state.pageCursor='old-page';state.pageHistory=['older'];",context);
const oldList=run('await loadJobs()');
const clearing=run('await clearQueue()');
assert.equal(control('#upload-submit').disabled,true);
assert.equal(control('#pdf-files').disabled,true);
assert.equal(control('#clear-queue').disabled,true);
assert.equal(control('#search').disabled,true);
assert(control('#queue-clear-status').textContent.includes('停止当前任务'));
assert.equal(vm.runInContext('posts.length',context),1);
assert.equal(vm.runInContext('posts[0].path',context),'/api/jobs/clear');
assert.equal(vm.runInContext('JSON.stringify(posts[0].body)',context),'{}');
await run('await clearQueue()');assert.equal(vm.runInContext('posts.length',context),1);
vm.runInContext("pending[1].resolve({status:'clearing',operation_id:'op1',deleted_count:0})",context);
await clearing;
const blocked=vm.runInContext('paths.length',context);await run('await loadJobs()');
assert.equal(vm.runInContext('paths.length',context),blocked);
const poll=run('await pollClearStatus()');
vm.runInContext("pending[2].resolve({status:'complete',operation_id:'op1',deleted_count:8,remaining_count:0,errors:[]})",context);
await turn();
assert.equal(control('#search').value,'');
assert.equal(vm.runInContext('state.pageCursor',context),null);
assert.equal(vm.runInContext('state.pageHistory.length',context),0);
vm.runInContext("pending[3].resolve({jobs:[],counts:{total:0,active:0,review:0},next_cursor:null})",context);
await poll;
vm.runInContext("pending[0].resolve({jobs:[{id:'deleted'}],counts:{total:8},next_cursor:'old'})",context);
await oldList;
assert.equal(vm.runInContext('state.jobs.length',context),0);
assert.equal(vm.runInContext('state.counts.total',context),0);
assert.equal(control('#clear-queue').disabled,false);
assert.equal(control('#upload-submit').disabled,false);
assert(control('#queue-clear-status').textContent.includes('已清除 8 个任务'));
""")


def test_partial_failure_reports_counts_and_loads_remaining_jobs():
    run_node(r"""
const request=run('await clearQueue()');
vm.runInContext("pending[0].resolve({status:'failed',operation_id:'op2',deleted_count:3,remaining_count:2,errors:[{job_id:'x',message:'目录无写权限'}]})",context);
await turn();
vm.runInContext("pending[1].resolve({jobs:[{id:'remaining'}],counts:{total:2},next_cursor:null})",context);
await request;
assert.equal(vm.runInContext('state.jobs[0].id',context),'remaining');
assert.equal(vm.runInContext('state.clearing',context),false);
assert.equal(control('#clear-queue').disabled,false);
const text=control('#queue-clear-status').textContent;
assert(text.includes('未全部完成')&&text.includes('已清除 3')&&text.includes('剩余 2')&&text.includes('目录无写权限'));
""")


def test_ambiguous_network_failure_keeps_controls_locked_until_status_known():
    run_node(r"""
const request=run('await clearQueue()');
vm.runInContext("pending[0].reject(new Error('network interrupted'))",context);
await turn();
assert.equal(control('#upload-submit').disabled,true);
assert(control('#queue-clear-status').textContent.includes('状态尚未确认'));
vm.runInContext("pending[1].resolve({status:'clearing',operation_id:'op3',deleted_count:0})",context);
await request;
assert.equal(vm.runInContext('state.clearing',context),true);
assert.equal(control('#clear-queue').disabled,true);
// Reloading a page while another tab clears restores the same lock state.
vm.runInContext("state.clearing=false;state.clearChecked=false;state.clearStatus=null;applyClearStatus({status:'clearing',operation_id:'op3'})",context);
assert.equal(control('#upload-submit').disabled,true);
assert.equal(vm.runInContext('state.clearChecked',context),true);
""")


def test_completed_clear_from_another_tab_resets_stale_filters():
    run_node(r"""
control('#search').value='old query';
vm.runInContext("state.pageCursor='stale';state.pageHistory=['old'];",context);
const poll=run('await pollClearStatus()');
vm.runInContext("pending[0].resolve({status:'complete',operation_id:'other-tab',deleted_count:6,remaining_count:0})",context);
await turn();
assert.equal(control('#search').value,'');
assert.equal(vm.runInContext('state.pageCursor',context),null);
vm.runInContext("pending[1].resolve({jobs:[],counts:{total:0},next_cursor:null})",context);
await poll;
assert.equal(vm.runInContext('state.jobs.length',context),0);
""")
