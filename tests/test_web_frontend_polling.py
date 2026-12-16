"""Exercise the actual polling functions with network/DOM stubs, without a browser."""
from pathlib import Path
import shutil
import subprocess

import pytest


def test_detail_polling_refreshes_only_changed_content_and_keeps_drafts():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required for frontend polling contracts')
    script = r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert');
let source=fs.readFileSync('webapp/static/app.js','utf8');
source=source.split('\n').filter(line=>!line.startsWith('(async()=>')).join('\n');
const controls={};
const context=vm.createContext({console,URLSearchParams,setTimeout,clearTimeout,
 location:{pathname:'/jobs/'+'0'.repeat(32)},window:{addEventListener(){}},
 document:{querySelector:s=>s.startsWith('#task-log')?null:(controls[s]??={disabled:false}),querySelectorAll:()=>[]}});
vm.runInContext(source,context);
vm.runInContext(`
globalThis.renders=0;globalThis.messages=[];
renderDetail=()=>{renders++};toast=message=>messages.push(message);
globalThis.paths=[];globalThis.responses=[];
api=async path=>{paths.push(path);const next=responses.shift();return typeof next==='function'?await next():next};
state.detail={job:{id:'0'.repeat(32),revision:1,requested_revision:1,state:'review',updated_at:'one'},
content_version:'v1',event_cursor:1,events:[{seq:1}],tables:['original']};
`,context);
async function run(code){return await vm.runInContext('(async()=>{'+code+'})()',context)}
(async()=>{
 await run(`responses.push({job:{...state.detail.job},content_version:'v1',event_cursor:1,events:[]});await refreshDetail();`);
 assert.equal(vm.runInContext('renders',context),0);
 assert.equal(vm.runInContext('paths.length',context),1);
 assert(vm.runInContext('paths[0].includes("/state?")',context));
 await run(`responses.push({job:{...state.detail.job,progress:'new progress',updated_at:'two'},content_version:'v1',event_cursor:2,events:[{seq:2,message:'progress'}]});await refreshDetail();`);
 assert.equal(vm.runInContext('state.detail.job.progress',context),'new progress');
 assert.equal(vm.runInContext('renders',context),0); // progress updates do not rebuild the table DOM
 await run(`responses.push({job:{...state.detail.job,revision:2,requested_revision:2},content_version:'v2',event_cursor:3,events:[{seq:3}]});responses.push({job:{revision:2,requested_revision:2,state:'failed',updated_at:'three',error:{code:'failed'}},content_version:'v2',event_cursor:3,events:[{seq:3}],tables:['updated']});await refreshDetail();`);
 assert.equal(vm.runInContext('state.detail.tables[0]',context),'updated');
 assert.equal(vm.runInContext('state.detail.job.error.code',context),'failed');
 await run(`state.drafts.set('cell','123');responses.push({job:{...state.detail.job,requested_revision:3},content_version:'v2',event_cursor:4,events:[{seq:4}]});await refreshDetail();`);
 assert.equal(vm.runInContext('state.detail.job.requested_revision',context),2);
 assert.equal(vm.runInContext("state.drafts.get('cell')",context),'123');
 assert.equal(vm.runInContext('state.conflict',context),true);
 assert.equal(controls['#revalidate'].disabled,true);
 // A draft entered while a changed full response is in flight also survives.
 await run(`state.drafts.clear();responses.push({job:{...state.detail.job},content_version:'v3',event_cursor:4,events:[]});responses.push(()=>{state.drafts.set('late','456');return {tables:['wrong'],job:{revision:3}}});await refreshDetail();`);
 assert.equal(vm.runInContext('state.detail.tables[0]',context),'updated');
 assert.equal(vm.runInContext("state.drafts.get('late')",context),'456');
})().catch(error=>{console.error(error);process.exitCode=1});
"""
    subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1], check=True,
                   capture_output=True, text=True)


def test_job_pagination_ignores_out_of_order_search_results():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required for frontend polling contracts')
    script = r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert');
let source=fs.readFileSync('webapp/static/app.js','utf8');
source=source.split('\n').filter(line=>!line.startsWith('(async()=>')).join('\n');
const controls={'#search':{value:''},'#job-list':{},'#job-pagination':{},'#jobs-next':{},'#jobs-prev':{}};
const context=vm.createContext({console,URLSearchParams,setTimeout,clearTimeout,
 location:{pathname:'/'},window:{addEventListener(){}},
 document:{querySelector:s=>controls[s]||null,querySelectorAll:()=>[]}});
vm.runInContext(source,context);
vm.runInContext(`globalThis.paths=[];globalThis.pending=[];api=path=>{paths.push(path);return new Promise(resolve=>pending.push(resolve))};renderJobs=()=>{};toast=()=>{};`,context);
async function run(code){return await vm.runInContext('(async()=>{'+code+'})()',context)}
(async()=>{
 const first=run('await loadJobs()');
 controls['#search'].value='query';
 const second=run('await loadJobs()');
 vm.runInContext("pending[1]({jobs:[{id:'new'}],counts:{total:2},next_cursor:'next'})",context);
 await second;
 vm.runInContext("pending[0]({jobs:[{id:'stale'}],counts:{total:1},next_cursor:null})",context);
 await first;
 assert.equal(vm.runInContext('state.jobs[0].id',context),'new');
 assert(vm.runInContext("paths[1].includes('q=query')",context));
 controls['#jobs-next'].onclick();
 assert.equal(controls['#jobs-next'].disabled,true);
 assert.equal(vm.runInContext('state.pageCursor',context),'next');
 assert(vm.runInContext("paths[2].includes('cursor=next')",context));
 vm.runInContext("pending[2]({jobs:[],counts:{total:2},next_cursor:null})",context);
 await new Promise(resolve=>setTimeout(resolve,0));
 controls['#jobs-prev'].onclick();
 assert.equal(vm.runInContext('state.pageCursor',context),null);
 vm.runInContext("pending[3]({jobs:[],counts:{total:2},next_cursor:null})",context);
 await new Promise(resolve=>setTimeout(resolve,0));
})().catch(error=>{console.error(error);process.exitCode=1});
"""
    subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1], check=True,
                   capture_output=True, text=True)


def test_detail_refresh_ignores_stale_poll_and_full_responses():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required for frontend polling contracts')
    script = r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const source=fs.readFileSync('webapp/static/app.js','utf8').split('\n').filter(l=>!l.startsWith('(async()=>')).join('\n');
const context=vm.createContext({console,URLSearchParams,setTimeout,clearTimeout,
 location:{pathname:'/jobs/'+'0'.repeat(32)},window:{addEventListener(){}},
 document:{querySelector:()=>({}),querySelectorAll:()=>[]}});
vm.runInContext(source,context);
vm.runInContext(`renderDetail=()=>{};toast=()=>{};globalThis.pending=[];
api=()=>new Promise(resolve=>pending.push(resolve));
state.detail={job:{revision:1,requested_revision:1,state:'review',updated_at:'old'},content_version:'v1',events:[],event_cursor:0};`,context);
async function run(code){return await vm.runInContext('(async()=>{'+code+'})()',context)}
(async()=>{
 const poll=run('await refreshDetail()');
 const force=run('await refreshDetail(true)');
 vm.runInContext(`pending[1]({job:{revision:1,requested_revision:2,state:'queued',updated_at:'new'},content_version:'v1',events:[],event_cursor:2})`,context);
 await force;
 vm.runInContext(`pending[0]({job:{revision:1,requested_revision:1,state:'review',updated_at:'old'},content_version:'v1',events:[],event_cursor:1})`,context);
 await poll;
 assert.equal(vm.runInContext('state.detail.job.requested_revision',context),2);
 assert.equal(vm.runInContext('state.detail.job.state',context),'queued');
 assert.equal(vm.runInContext('state.detail.event_cursor',context),2);
 // An older full fetch is also discarded when a newer full fetch wins.
 const older=run('await refreshDetail(true)');const newer=run('await refreshDetail(true)');
 vm.runInContext(`pending[3]({job:{revision:3,requested_revision:3,state:'review'},content_version:'v3'})`,context);await newer;
 vm.runInContext(`pending[2]({job:{revision:2,requested_revision:2,state:'review'},content_version:'v2'})`,context);await older;
 assert.equal(vm.runInContext('state.detail.job.revision',context),3);
})().catch(error=>{console.error(error);process.exitCode=1});
"""
    subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1], check=True,
                   capture_output=True, text=True)


def test_review_submission_freezes_controls_and_preserves_later_drafts():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required for frontend polling contracts')
    script = r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const source=fs.readFileSync('webapp/static/app.js','utf8').split('\n').filter(l=>!l.startsWith('(async()=>')).join('\n');
const controls=[{disabled:false},{disabled:false}];
const context=vm.createContext({console,URLSearchParams,setTimeout,clearTimeout,
 location:{pathname:'/jobs/'+'0'.repeat(32)},window:{addEventListener(){}},
 document:{querySelector:()=>({}),querySelectorAll:()=>controls}});
vm.runInContext(source,context);
vm.runInContext(`renderDetail=()=>{};toast=()=>{};globalThis.resolvePost;globalThis.rejectPost;globalThis.sent;
post=(path,body)=>{sent=body;return new Promise((resolve,reject)=>{resolvePost=resolve;rejectPost=reject})};
state.detail={job:{revision:1,requested_revision:1,state:'review'},content_version:'v1'};
state.reviewer='reviewer';state.reason='reason';state.confirmed=true;
state.drafts.set('first','10');state.meta.set('audit_date',{field:'audit_date',value:'2025-01-01',original_pdf_page_no:1});`,context);
async function run(code){return await vm.runInContext('(async()=>{'+code+'})()',context)}
(async()=>{
 const request=run('await revalidate()');
 assert(controls.every(c=>c.disabled));
 assert.equal(vm.runInContext('state.submitting',context),true);
 assert.equal(vm.runInContext('sent.edits.length',context),1);
 // This simulates a queued input handler or another local edit arriving after
 // the immutable request snapshot. Normal DOM editing is already frozen.
 vm.runInContext(`state.drafts.set('first','11');state.drafts.set('later','20');state.meta.get('audit_date').value='2025-02-01';resolvePost({})`,context);
 await request;
 assert.equal(vm.runInContext('sent.edits[0].value',context),'10');
 assert.equal(vm.runInContext('sent.metadata[0].value',context),'2025-01-01');
 assert.equal(vm.runInContext("state.drafts.get('first')",context),'11');
 assert.equal(vm.runInContext("state.drafts.get('later')",context),'20');
 assert.equal(vm.runInContext('state.conflict',context),true);
 assert.equal(vm.runInContext('state.submitting',context),false);
 // A rejected request never discards the submitted draft either.
 vm.runInContext('state.conflict=false',context);
 const rejected=run('await revalidate()');vm.runInContext("rejectPost(new Error('offline'))",context);await rejected;
 assert.equal(vm.runInContext('state.drafts.size',context),2);
 assert.equal(vm.runInContext('state.submitting',context),false);
})().catch(error=>{console.error(error);process.exitCode=1});
"""
    subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1], check=True,
                   capture_output=True, text=True)
