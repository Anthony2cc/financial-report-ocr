"""Exercise the production page-range form and missing-table guidance in JS."""
from pathlib import Path
import shutil
import subprocess

import pytest


PRELUDE = r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const source=fs.readFileSync('webapp/static/app.js','utf8').split('\n').filter(line=>!line.startsWith('(async()=>')).join('\n');
const controls={};
function element(id,extra={}){return controls[id]={value:'',checked:false,hidden:false,disabled:false,
 textContent:'',innerHTML:'',listeners:{},addEventListener(kind,callback){this.listeners[kind]=callback},
 classList:{toggle(){}},setAttribute(){},setCustomValidity(message){this.validationMessage=message},
 focus(){this.focused=true},scrollIntoView(){this.scrolled=true},...extra}}
for(const id of ['primary-scope','include-parent','primary-none','parent-none','page-preview',
 'primary-title','parent-toggle-label','parent-group','app','back-top','revalidate','retry','retry-config','fill-main-pages'])element('#'+id);
element('#primary-group .range-title label.check');
controls['#primary-scope'].value='consolidated';
const ranges=[];
for(const range of ['primary','parent'])for(const kind of ['main','cash_flow_supplement']){
 const key=`[data-range="${range}"][data-kind="${kind}"]`;
 ranges.push(element(key,{dataset:{range,kind}}));
}
const context=vm.createContext({console,URLSearchParams,setTimeout,clearTimeout,
 location:{pathname:'/jobs/'+'0'.repeat(32)},window:{addEventListener(){}},
 document:{querySelector:s=>controls[s]||null,querySelectorAll:s=>s==='[data-range]'?ranges:[]}});
vm.runInContext(source,context);
const run=code=>vm.runInContext(code,context);
const result=expression=>JSON.parse(run('JSON.stringify('+expression+')'));
const range=(name,kind)=>controls[`[data-range="${name}"][data-kind="${kind}"]`];
"""


def run_node(body):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required for page-form behavior tests')
    result = subprocess.run([node, '-e', PRELUDE + '\n' + body],
                            cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize('old_scope', ['standalone', 'parent', 'individual', 'single'])
def test_legacy_individual_scope_and_separate_supplement_migrate(old_scope):
    run_node(r"""
const oldScope='OLD_SCOPE';
context.initial={primary_scope:oldScope,include_parent:false,no_primary_supplement:false,no_parent_supplement:false,
 audit_pages:' 1-4 ',pages:{[oldScope]:{balance_sheet:' 5-6 ',income_statement:'7',cash_flow:'8',
 equity_changes:'9-10',cash_flow_supplement:'40-41'}}};
run('bindConfig(initial)');
const selectedScope='single';
assert.equal(controls['#primary-scope'].value,selectedScope);
assert.equal(controls['#parent-toggle-label'].hidden,true);
assert.equal(controls['#parent-group'].hidden,true);
assert.equal(range('primary','main').value,'5-6,7,8,9-10');
assert.equal(range('primary','cash_flow_supplement').value,'40-41');
const output=result('readConfig()');
assert.equal(output.primary_scope,selectedScope);
assert.deepEqual(output.main_pages,{[selectedScope]:'5-6,7,8,9-10'});
assert.deepEqual(output.pages,{[selectedScope]:{cash_flow_supplement:'40-41'}});
assert(!Object.hasOwn(output,'audit_pages'));
assert.equal(output.include_parent,false);
if(oldScope==='standalone')assert(!Object.hasOwn(output.main_pages,oldScope));
""".replace('OLD_SCOPE', old_scope))


def test_absent_parent_supplement_moves_to_individual_primary_checkbox():
    run_node(r"""
context.initial={primary_scope:'parent',include_parent:false,no_primary_supplement:false,no_parent_supplement:true,
 main_pages:{parent:' 5-13 '},pages:{parent:{cash_flow_supplement:'',balance_sheet:'1-2'}}};
run('bindConfig(initial)');
assert.equal(controls['#primary-none'].checked,true);
assert.equal(range('primary','cash_flow_supplement').disabled,true);
assert.equal(range('primary','main').value,' 5-13 ');
const output=result('readConfig()');
assert.deepEqual(output.main_pages,{single:'5-13'});
assert.equal(output.no_primary_supplement,true);
assert.deepEqual(output.pages,{single:{cash_flow_supplement:''}});
// Clearing the absence checkbox re-enables supplement entry independently.
controls['#primary-none'].checked=false;controls['#primary-none'].listeners.change();
range('primary','cash_flow_supplement').value=' 20-21 ';
assert.equal(result('readConfig()').pages.single.cash_flow_supplement,'20-21');
assert.equal(range('primary','main').value,' 5-13 ');
""")


def test_read_config_keeps_main_ranges_supplements_and_scopes_separate():
    run_node(r"""
run("bindConfig({primary_scope:'consolidated'})");
controls['#include-parent'].checked=true;controls['#include-parent'].listeners.change();
assert.equal(controls['#parent-group'].hidden,false);
assert.equal(controls['#parent-none'].checked,true);
controls['#parent-none'].checked=false;controls['#parent-none'].listeners.change();
range('primary','main').value=' 5-12 ';
range('primary','cash_flow_supplement').value=' 51-52 ';
range('parent','main').value=' 13-20 ';
range('parent','cash_flow_supplement').value=' 61 ';
let output=result('readConfig()');
assert.deepEqual(output.main_pages,{consolidated:'5-12',parent:'13-20'});
assert.deepEqual(output.pages,{consolidated:{cash_flow_supplement:'51-52'},parent:{cash_flow_supplement:'61'}});
assert.equal(output.include_parent,true);
controls['#include-parent'].checked=false;controls['#include-parent'].listeners.change();
output=result('readConfig()');
assert.deepEqual(output.main_pages,{consolidated:'5-12'});
assert.deepEqual(output.pages,{consolidated:{cash_flow_supplement:'51-52'}});
assert.equal(controls['#parent-group'].hidden,true);
const html=run('configForm()');
assert(html.includes('value="single"'));
assert(!html.includes('value="standalone"')&&!html.includes('value="individual"')&&!html.includes('value="parent"'));
assert(html.includes('value="consolidated"')&&html.includes('value="auto"'));
assert.equal((html.match(/<option /g)||[]).length,3);
assert(!html.includes('audit-pages'));
assert.equal((html.match(/data-kind="main"/g)||[]).length,2);
assert.equal((html.match(/data-kind="cash_flow_supplement"/g)||[]).length,2);
assert(!html.includes('data-kind="balance_sheet"'));
""")


def test_missing_main_tables_are_named_and_retry_panel_opens():
    run_node(r"""
context.detail={needs_page_input:true,missing_tables:{consolidated:['income_statement','equity_changes','cash_flow_supplement'],
 parent:['balance_sheet'],standalone:['<unsafe>']},tables:[],scopes:[],summary:{},diagnostics:[],repair_logs:[],
 manual_cells:[],manual_metadata:[],export_warnings:[],structural_blockers:[],
 job:{id:'0'.repeat(32),filename:'report.pdf',state:'failed',status_label:'失败',revision:1,requested_revision:1,
 config:{ui:{primary_scope:'consolidated',include_parent:true,pages:{},main_pages:{consolidated:'5-10'}}},workbooks:[]}};
let html=run('missingTablesHTML(detail)');
assert(html.includes('合并口径：利润表、所有者权益变动表'));
assert(html.includes('母公司：资产负债表'));
assert(!html.includes('现金流量表补充资料'));
assert(html.includes('&lt;unsafe&gt;')&&!html.includes('<unsafe>'));
assert(html.includes('href="#retry-config"'));
run('state.detail=detail;groupFourMainStatements=()=>{};renderDetail()');
html=controls['#app'].innerHTML;
assert(/id="retry-config"\s+open/.test(html));
assert.equal(range('primary','main').value,'5-10');
assert.equal(controls['#parent-group'].hidden,false);
// A user may collapse the automatically opened panel; the guidance link must
// reopen it and focus the one combined range field instead of a hidden anchor.
controls['#retry-config'].open=false;
controls['#fill-main-pages'].listeners.click();
assert.equal(controls['#retry-config'].open,true);
assert.equal(controls['#retry-config'].scrolled,true);
assert.equal(range('primary','main').focused,true);
context.detail.job.state='ocr';
assert.equal(run('missingTablesHTML(detail)'),'');
run('renderDetail()');
assert(!controls['#app'].innerHTML.includes('id="retry-config"'));
context.detail.job.state='failed';context.detail.needs_page_input=false;
assert.equal(run('missingTablesHTML(detail)'),'');
""")


def test_retry_submits_the_combined_range_and_independent_supplement():
    run_node(r"""
context.initial={primary_scope:'standalone',include_parent:false,pages:{standalone:{balance_sheet:'5-6',
 income_statement:'7',cash_flow:'8',equity_changes:'9',cash_flow_supplement:'20'}},audit_pages:'1-4'};
run(`state.detail={job:{requested_revision:4}};bindConfig(initial);bindDetail();
globalThis.sent=null;post=async(path,payload)=>{sent={path,payload}};
refreshDetail=async()=>{};toast=()=>{};`);
range('primary','main').value=' 5-12 ';
range('primary','cash_flow_supplement').value=' 24-25 ';
(async()=>{
 await controls['#retry'].listeners.click();
 const sent=result('sent');
 assert(sent.path.endsWith('/retry'));
 assert.equal(sent.payload.base_revision,4);
 assert.equal(sent.payload.config.primary_scope,'single');
 assert.deepEqual(sent.payload.config.main_pages,{single:'5-12'});
 assert.deepEqual(sent.payload.config.pages,{single:{cash_flow_supplement:'24-25'}});
})().catch(error=>{console.error(error);process.exitCode=1});
""")
