'use strict';
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const test = require('node:test');
const root = path.resolve(__dirname, '..');
const source = fs.readFileSync(path.join(root, 'webapp/static/app.js'), 'utf8')
  .split('\n').filter(line => !line.startsWith('(async()=>')).join('\n');

function node(extra = {}) {
  const classes = new Set();
  return {value: '', checked: false, disabled: false, hidden: false, innerHTML: '', textContent: '',
    tagName: 'DIV', dataset: {}, attributes: {}, listeners: {}, parentElement: null,
    classList: {add: name => classes.add(name), remove: name => classes.delete(name),
      contains: name => classes.has(name), toggle(name, on) { if (on ?? !classes.has(name)) classes.add(name); else classes.delete(name); }},
    setAttribute(key, value) { this.attributes[key] = value; },
    setCustomValidity(value) { this.validationMessage = value; },
    addEventListener(event, listener) { this.listeners[event] = listener; },
    focus() { this.focused = true; }, scrollIntoView() { this.scrolled = true; },
    matches(selector) { return selector === 'input' && this.tagName === 'INPUT'; },
    querySelector() { return null; }, ...extra};
}
function fixture() {
  const controls = {}, collections = {};
  for (const id of ['app','back-top','revalidate','retry','discard','view-source','dirty-count','draft-summary',
    'primary-scope','include-parent','primary-none','parent-none','primary-title','parent-toggle-label','parent-group',
    'page-preview','upload-submit','stats','job-count','search','job-list','job-pagination','start-queue','retry-failed','clear-queue']) controls['#' + id] = node();
  const detailBrandName=node();
  controls['.detail-appbar .brand'] = node({querySelector:selector=>selector==='.brandname'?detailBrandName:null});
  controls['#primary-group .range-title label.check'] = node();
  const ranges = [];
  for (const range of ['primary','parent']) for (const kind of ['main','cash_flow_supplement']) {
    const el = node({tagName: 'INPUT', dataset: {range,kind}});
    controls[`[data-range="${range}"][data-kind="${kind}"]`] = el; ranges.push(el);
  }
  collections['[data-range]'] = ranges;
  const context = vm.createContext({console, URLSearchParams, setTimeout, clearTimeout,
    location: {pathname: '/jobs/' + 'a'.repeat(32)}, window: {addEventListener() {}, scrollTo() {}, scrollY: 0},
    document: {querySelector: s => controls[s] || null, querySelectorAll: s => collections[s] || []}});
  vm.runInContext(source, context);
  const run = code => vm.runInContext(code, context);
  const result = code => JSON.parse(run(`JSON.stringify(${code})`));
  run('globalThis.messages=[];toast=message=>messages.push(message);groupFourMainStatements=()=>{};');
  return {controls, collections, context, run, result, detailBrandName,
    range: (group,kind) => controls[`[data-range="${group}"][data-kind="${kind}"]`]};
}
function makeRow(fragment, subject, index = 0) {
  return {id: fragment + '/row/' + index, subject, subject_ids: [JSON.stringify([fragment,index])],
    subject_editable: true, type: 'account', folded: true, cells: {amount: {
      id: fragment + '-cell', value: '10', raw_text: '10', unit: '元', editable: true,
      page: 8, period_role: 'current'}}};
}
function detail() {
  return {job: {id: 'a'.repeat(32), filename: 'fixture.pdf', state: 'review', status_label: '待确认',
    download_available: false, revision: 1, requested_revision: 1, config: {ui: {}}, workbooks: []},
    scopes: ['consolidated','parent'], tables: ['consolidated','parent'].map((scope,index) => ({
      id: 'table-' + scope, scope, kind: 'income_statement', title: '利润表', subtype: 'main',
      columns: [{id: 'amount',label: '本期金额'}], rows: [makeRow('f' + index, '利润总额')],
      fold_default: true, fold_count: 11, pages: [8]})),
    diagnostics: [], repair_logs: [], subject_repair_logs: [], manual_subjects: [], manual_cells: [],
    manual_metadata: [], structural_blockers: [], export_warnings: [], basic_info: {},
    summary: {all_balanced: true, validation_period: 'current', equation_count: 4}};
}
function setDetail(f, d = detail()) { f.context.d = d; f.run('state.detail=d'); return d; }
function preview(f, config) { f.context.config = config; return f.result('pageSelectionPreview(config)'); }

// Diagnostics and availability are derived from the whole job, never one scope.
test('blocking exports remain expanded amber, distinct issues survive deduplication', () => {
  const f = fixture(), d = setDetail(f);
  const blocker = {code:'ADAPT',message:'科目未匹配',severity:'blocking',scope:'parent',subject:'利润总额',suspect_cells:['f1-cell']};
  d.export_warnings = [blocker,{...blocker,subject:'税金及附加',suspect_cells:['other-cell']}];
  d.structural_blockers = [{...blocker}];
  d.export_scopes = {consolidated:{status:'exported'},parent:{status:'blocked'}};
  const html = f.run('diagnosticsHTML(d)');
  assert(html.includes('表内金额已配平，还需核对 2 项导出科目'));
  assert(html.includes('合并口径：已导出；母公司：待确认'));
  assert(!html.includes('success-banner'));
  assert.equal((html.match(/data-diagnostic=/g) || []).length,2);
  assert(!html.includes('<details'));
  assert(f.run("indexes(d).suspects.has('f1-cell')"));
  assert(f.run("indexes(d).subjectSuspects.has('[\"f1\",0]')"));
  assert.equal(f.run('warningHTML(d)'), '');
});
test('uncompleted structural review never claims arithmetic has balanced', () => {
  const f = fixture(), d = setDetail(f);
  d.summary.all_balanced = false;
  d.structural_blockers = [{severity:'blocking',message:'报告期未确认',scope:'parent'}];
  const html = f.run('diagnosticsHTML(d)');
  assert(html.includes('还有 1 项报表结构或导出科目待核对'));
  assert(!html.includes('表内金额已配平') && !html.includes('success-banner'));
});
test('arithmetic and structural blockers appear together; stale issues are never hidden', () => {
  const f = fixture(), d = setDetail(f);
  d.diagnostics = [{description:'利润合计不符',expected_value:10,actual_value:9,diff_amount:1,suspect_cells:['f0-cell']}];
  d.structural_blockers = [{severity:'blocking',message:'缺少资产负债表',scope:'parent'}];
  d.requires_revalidation = true;
  const html = f.run('diagnosticsHTML(d)');
  assert(html.includes('1 项金额勾稽未平，另有 1 项导出科目待核对'));
  assert(html.includes('历史校验范围'));
  assert.equal((html.match(/data-diagnostic=/g)||[]).length,2);
  assert.equal((html.match(/计算值/g)||[]).length,1);
  assert(!html.includes('success-banner'));
});
test('diagnostic subjects are shown once when the message already names them', () => {
  const frontend = fixture(), report = setDetail(frontend);
  report.diagnostics = [{message:'利润总额与明细合计不一致',subject:'利润总额'}];
  let html = frontend.run('diagnosticsHTML(d)');
  assert(html.includes('利润总额与明细合计不一致'));
  assert(!html.includes('科目：利润总额'));
  report.diagnostics[0].message = '与明细合计不一致';
  html = frontend.run('diagnosticsHTML(d)');
  assert(html.includes('科目：利润总额'));
});
test('green success requires balanced state, current validation and zero blockers', () => {
  const f = fixture(), d = setDetail(f);
  for (const state of ['review','partial','exporting','failed']) {
    d.job.state=state;d.job.download_available=true;
    assert(!f.run('diagnosticsHTML(d)').includes('success-banner'));
    assert(!f.run('downloadButton(d.job)').includes('href='));
  }
  d.job.state='balanced';
  assert(f.run('diagnosticsHTML(d)').includes('success-banner'));
  d.requires_revalidation=true;
  assert(!f.run('diagnosticsHTML(d)').includes('success-banner'));
  d.requires_revalidation=false;d.summary.validation_period='all';
  assert(!f.run('diagnosticsHTML(d)').includes('success-banner'));
  d.summary.validation_period='current';d.export_warnings=[{severity:'blocking',message:'导出未通过'}];
  assert(!f.run('diagnosticsHTML(d)').includes('success-banner'));
});
test('sole top download is balanced-only; list downloads use the same gate', () => {
  const f = fixture(), d = setDetail(f);
  d.job.download_available=true;
  f.run('renderDetail()');
  let html=f.controls['#app'].innerHTML;
  assert.equal((html.match(/id="download-main"/g)||[]).length,1);
  assert(!html.includes('download-links')&&!html.includes('download?scope'));
  assert.match(f.run('downloadButton(d.job)'),/aria-disabled="true" tabindex="-1"/);
  d.job.state='balanced';
  assert.match(f.run('downloadButton(d.job)'),/download-button" href=/);
  d.job.download_available=false;
  assert(!f.run('downloadButton(d.job)').includes('href='));
  f.context.jobs=['balanced','partial','review'].map((state,i)=>({...d.job,id:String(i).repeat(32),state,
    download_available:true,summary:{},scopes:['consolidated'],created_at:'2026-01-01'}));
  f.run('state.jobs=jobs;renderJobs()');html=f.controls['#job-list'].innerHTML;
  assert.equal((html.match(/href="\/api\/jobs\/[^\"]+\/download"/g)||[]).length,1);
  assert.equal((html.match(/download-button disabled/g)||[]).length,2);
});
test('diagnostic handlers locate a folded cell in another scope without any period data', () => {
  const f=fixture(),d=setDetail(f),input=node({tagName:'INPUT',dataset:{cell:'f1-cell'}});
  const row=node({tagName:'TR',hidden:true}),box=node({dataset:{cellView:'f1-cell'},parentElement:row,
    querySelector: selector=>selector==='input'?input:null});input.parentElement=box;
  const button=node({dataset:{diagnostic:'0'}});
  d.export_warnings=[{message:'请确认该科目',severity:'blocking',scope:'parent',suspect_cells:['f1-cell']}];
  f.collections['[data-diagnostic]']=[button];f.collections['[data-cell],[data-cell-view]']=[box,input];
  f.run('state.scope="consolidated";renderDetail=()=>{};bindDetail()');button.listeners.click();
  assert.equal(f.run('state.scope'),'parent');
  assert(f.run('state.foldShowAll.has("table-parent")'));
  assert.equal(row.hidden,false);assert(box.scrolled);assert(input.focused);
  assert(f.controls['#view-source'].href.endsWith('#page=8'));
});
test('locate searches current report-period supplement sections only', () => {
  const f=fixture(),d=setDetail(f),parent=d.tables[1];
  parent.sections=[{...parent,id:'section',sections:undefined,rows:[makeRow('section','补充科目')]}];
  parent.rows=[];
  parent.prior_matrix={columns:parent.columns,rows:[{...makeRow('prior','比较期科目'),subject_editable:false}]};
  f.run('renderDetail=()=>{}');
  f.run('locate(["section-cell"])');assert(f.run('state.foldShowAll.has("section")'));
  assert.equal(f.run('presentationTables().some(table=>table.rows.some(row=>row.subject==="比较期科目"))'),false);
  f.run('locate(["prior-cell"])');
  assert.equal(f.run('state.scope'),'parent');
});
test('required prior formula cells stay editable and locatable in the inspector only', () => {
  const f=fixture(),d=setDetail(f),row={id:'prior-row',subject:'货币资金',subject_ids:['["prior-fragment",0]'],
    subject_editable:false,type:'account',cells:{opening:{id:'prior-opening',column_id:'opening',value:'10',raw_text:'10',
      unit:'万元',editable:true,validation_required:true,page:9,period_role:'prior',column_label:'期初余额'}}};
  d.tables[1].prior_matrix={title:'比较期矩阵',period:'2024',columns:[{id:'opening',label:'期初余额'}],rows:[row]};
  d.validation_dependencies=[{id:'balance/dependency',scope:'parent',kind:'balance_sheet',title:'资产负债表',
    period:'2024-12-31',period_role:'prior',columns:[{id:'opening',label:'期初余额',period_role:'prior'}],rows:[row]}];
  const details=node({tagName:'DETAILS',open:false}),container=node({parentElement:details});
  const input=node({tagName:'INPUT',dataset:{cell:'prior-opening'},parentElement:container});
  const button=node({dataset:{dependencyLocate:'prior-opening'}});
  f.collections['[data-cell]']=[input];f.collections['[data-cell],[data-cell-view]']=[input];
  f.collections['[data-dependency-locate]']=[button];
  f.run('renderDetail()');const html=f.controls['#app'].innerHTML;
  assert(html.includes('class="review-inspector"')&&html.includes('id="source-preview"'));
  assert(html.includes('id="validation-dependencies"')&&html.includes('data-cell="prior-opening"'));
  assert.equal((html.match(/class="financial/g)||[]).length,1);
  assert(!html.includes('比较期矩阵'));
  assert(f.run('findCell("prior-opening").cell.editable'));
  assert.equal(f.run('presentationTables().some(table=>table.id==="prior-matrix")'),false);
  button.listeners.click();
  assert.equal(f.run('state.scope'),'parent');assert.equal(f.run('state.sourcePage'),9);
  assert(details.open&&input.scrolled&&input.focused);
  input.value='11';input.listeners.input();
  assert.equal(f.run('state.drafts.get("prior-opening")'),'11');
  assert.deepEqual(f.result('submittedReview().edits'),[{cell_id:'prior-opening',value:'11'}]);
});
test('subject-only blockers switch scope and focus the subject without a cell or period', () => {
  const f=fixture(),d=setDetail(f),row=d.tables[1].rows[0];
  const input=node({tagName:'INPUT'}),tr=node({tagName:'TR',hidden:true});
  const box=node({dataset:{rowView:JSON.stringify(['table-parent',row.id])},parentElement:tr,querySelector:()=>input});
  f.collections['[data-row-view]']=[box];f.run('renderDetail=()=>{}');
  f.run('locate([],{scope:"parent",kind:"income_statement",subject:"利润总额"})');
  assert.equal(f.run('state.scope'),'parent');assert(box.scrolled);assert(input.focused);assert.equal(tr.hidden,false);
});
test('subjectless structural blockers still locate the matching report', () => {
  const f=fixture(),d=setDetail(f),row=d.tables[1].rows[0];
  const box=node({dataset:{rowView:JSON.stringify(['table-parent',row.id])}});
  f.collections['[data-row-view]']=[box];f.run('renderDetail=()=>{};locate([],{scope:"parent",kind:"income_statement",message:"请确认报表结构"})');
  assert.equal(f.run('state.scope'),'parent');assert(box.focused);assert(box.scrolled);
});

// A merged presentation row must edit every underlying physical source subject.
test('subject edits join amount drafts, survive scope rerenders, and reset together', () => {
  const f=fixture(),d=setDetail(f),row=d.tables[1].rows[0];
  row.subject_ids.push(JSON.stringify(['second-fragment',2]));
  const error=node(),box=node({querySelector:()=>error}),input=node({tagName:'INPUT',dataset:{subject:row.subject_ids[0]},parentElement:box});
  const reset=node({dataset:{resetSubject:row.subject_ids[0]}});
  f.collections['[data-subject]']=[input];f.collections['[data-reset-subject]']=[reset];
  f.run('renderDetail=()=>{};bindDetail()');
  input.value='其他收益';input.listeners.input();
  f.run('state.drafts.set("f0-cell","22")');
  let sent=f.result('submittedReview()');
  assert.deepEqual(sent.subject_overrides,row.subject_ids.map(row_id=>({row_id,value:'其他收益'})));
  assert.deepEqual(sent.edits,[{cell_id:'f0-cell',value:'22'}]);
  assert.equal(f.run('dirty()'),3);assert(f.run('draftBar()').includes('2 处科目名称'));
  f.run('state.scope="consolidated"');
  assert(f.run('tableGridHTML(d.tables[1],indexes(d),d)').includes('value="其他收益"'));
  d.manual_subjects=[...row.subject_ids];reset.listeners.click();sent=f.result('submittedReview()');
  assert.equal(sent.subject_overrides.length,0);assert.deepEqual(sent.reset_subjects,row.subject_ids);
  assert(f.run('savedReviewHTML(d)').includes('取消撤回'));
  reset.listeners.click();assert.equal(f.run('state.resetSubjects.size'),0);
  input.value='新科目';input.listeners.input();f.run('clearDrafts()');assert.equal(f.run('dirty()'),0);
});
test('editing updates the compact pending badge and save-and-revalidate button', () => {
  const frontend = fixture();setDetail(frontend);
  frontend.run('state.drafts.set("f0-cell","11");draftChanged()');
  assert.equal(frontend.controls['#dirty-count'].textContent, '1 处待提交');
  assert.equal(frontend.controls['#dirty-count'].hidden, false);
  assert.equal(frontend.controls['#revalidate'].textContent, '保存并重校验');
  frontend.run('clearDrafts();draftChanged()');
  assert.equal(frontend.controls['#dirty-count'].hidden, true);
  assert.equal(frontend.controls['#revalidate'].textContent, '重新校验');
});
test('draft guidance lists only changed categories and names the saving action', () => {
  const frontend = fixture();setDetail(frontend);
  assert.equal(frontend.run('draftSummary()'), '点击表格中的科目名或金额可直接修改；改完点右上角“保存并重校验”。');
  frontend.run('state.subjectDrafts.set("subject-id","利润总额")');
  assert.equal(frontend.run('draftSummary()'), '已修改 1 处（1 处科目名称），点击右上角“保存并重校验”生效。');
  frontend.run('state.drafts.set("f0-cell","12");state.meta.set("audit_date","2026-01-01")');
  assert.equal(frontend.run('draftSummary()'), '已修改 3 处（1 处金额，1 处科目名称，1 处基本信息），点击右上角“保存并重校验”生效。');
});
test('subject values and saved labels escape HTML; old-period matrices are not rendered', () => {
  const f=fixture(),d=setDetail(f),row=d.tables[0].rows[0];
  row.subject='<img src=x onerror="bad">';
  d.subject_repair_logs=[{row_id:row.subject_ids[0],original_subject:'<old>',subject:row.subject,reason:'<script>bad</script>',scope:'consolidated',pages:[8]}];
  d.manual_subjects=[...row.subject_ids];
  f.run('state.subjectDrafts.set(d.tables[0].rows[0].subject_ids[0],\'" autofocus onfocus="bad\')');
  let html=f.run('tableGridHTML(d.tables[0],indexes(d),d)');
  assert(html.includes('value="&quot; autofocus onfocus=&quot;bad"'));
  assert(html.includes('subject-box repaired manual edited'));
  assert(!html.includes('<img')&&!html.includes('value="" autofocus'));
  html=f.run('repairHTML(d)+savedReviewHTML(d)');
  assert(!html.includes('<script>')&&!html.includes('<img'));
  assert(html.includes('自动科目校正')&&html.includes('科目 1'));
  d.tables[0].prior_matrix={columns:d.tables[0].columns,rows:[row]};
  html=f.run('tableHTML(d.tables[0],0,indexes(d),d)');
  assert.equal((html.match(/data-subject=/g)||[]).length,1);
  assert(!html.includes('比较期矩阵'));
  assert(!html.includes('报告期可编辑，比较期按勾稽依赖开放'));
  row.subject_editable=false;assert(!f.run('tableGridHTML(d.tables[0],indexes(d),d)').includes('data-subject='));
});
test('blank, control and overlong subjects are rejected before any revalidation request', async () => {
  const f=fixture(),d=setDetail(f),id=d.tables[0].rows[0].subject_ids[0];
  f.context.rowId=id;f.run('globalThis.requests=0;post=async()=>{requests++};renderDetail=()=>{};locate=()=>{}');
  for(const value of ['','  ','A\nB','A\u0000B','A\u007fB','A​B','x'.repeat(201)]){
    f.context.value=value;f.run('state.subjectDrafts.set(rowId,value)');await f.run('revalidate()');
    assert.equal(f.run('requests'),0);assert(f.run('messages.length')>0);
  }
  assert.equal(f.run('subjectError("正常科目")'),'');
  assert.equal(f.run('subjectError("科".repeat(200))'),'');
});
test('subject submission snapshots are immutable and later drafts trigger conflict', async () => {
  const f=fixture(),d=setDetail(f),id=d.tables[0].rows[0].subject_ids[0];
  f.context.rowId=id;
  f.run('renderDetail=()=>{};post=(path,payload)=>{globalThis.sent=payload;return new Promise(resolve=>{globalThis.finish=resolve})};state.subjectDrafts.set(rowId,"已提交科目")');
  const pending=f.run('revalidate()');
  assert.equal(f.result('sent').subject_overrides[0].value,'已提交科目');
  f.run('state.subjectDrafts.set(rowId,"提交后又修改");finish({})');await pending;
  assert.equal(f.result('sent').subject_overrides[0].value,'已提交科目');
  assert.equal(f.run('state.subjectDrafts.get(rowId)'),'提交后又修改');assert.equal(f.run('state.conflict'),true);
});
test('subject-only drafts participate in polling conflict protection', async () => {
  const f=fixture(),d=setDetail(f);d.content_version='old';
  f.run('state.subjectDrafts.set(d.tables[0].rows[0].subject_ids[0],"新科目");renderDetail=()=>{throw new Error("must not rerender")};api=async()=>({job:{...d.job,requested_revision:2},content_version:"new",events:[],event_cursor:1})');
  await f.run('refreshDetail()');
  assert.equal(f.run('state.conflict'),true);assert.equal(f.run('state.subjectDrafts.size'),1);
  assert.equal(f.controls['#revalidate'].disabled,true);
});

// Config defaults, legacy aliases, and interval-only page prediction.
test('exactly three primary choices; auto is default with a usable no-supplement checkbox', () => {
  const f=fixture(),html=f.run('configForm()');
  assert.deepEqual([...html.matchAll(/<option value="([^"]+)">([^<]+)<\/option>/g)].map(x=>[x[1],x[2]]),
    [['auto','自动识别'],['consolidated','合并口径'],['single','母公司/单体口径']]);
  assert(!source.includes('audit_pages')&&!source.includes('audit-pages'));
  f.run('bindConfig()');assert.equal(f.controls['#primary-scope'].value,'auto');
  assert.equal(f.controls['#primary-group .range-title label.check'].hidden,false);
  assert.equal(f.controls['#parent-toggle-label'].hidden,true);
  f.controls['#primary-none'].checked=true;f.controls['#primary-none'].listeners.change();
  assert.equal(f.range('primary','cash_flow_supplement').disabled,true);
  assert.equal(f.result('readConfig()').no_primary_supplement,true);
});
test('legacy values and independently legacy page keys all normalize to single', () => {
  for(const old of ['parent','individual','standalone','single'])for(const key of ['parent','individual','standalone','single']){
    const f=fixture();f.context.initial={primary_scope:old,main_pages:{[key]:'7-11'},pages:{[key]:{cash_flow_supplement:'80'}}};
    f.run('bindConfig(initial)');const config=f.result('readConfig()');
    assert.equal(config.primary_scope,'single');assert.deepEqual(config.main_pages,{single:'7-11'});
    assert.deepEqual(config.pages,{single:{cash_flow_supplement:'80'}});
    assert(f.controls['#page-preview'].textContent.includes('共 12 页'));
  }
});
test('first include-parent enable defaults to no supplement; later choices and saved false persist', () => {
  const f=fixture();f.run('bindConfig({primary_scope:"consolidated"})');
  const parent=f.controls['#include-parent'],none=f.controls['#parent-none'];
  parent.checked=true;parent.listeners.change();assert.equal(none.checked,true);
  none.checked=false;none.listeners.change();f.range('parent','cash_flow_supplement').value='80';
  parent.checked=false;parent.listeners.change();parent.checked=true;parent.listeners.change();
  assert.equal(none.checked,false);assert.equal(f.range('parent','cash_flow_supplement').value,'80');
  none.checked=true;none.listeners.change();none.checked=false;none.listeners.change();
  assert.equal(f.range('parent','cash_flow_supplement').value,'80');
  const saved=fixture();saved.run('bindConfig({primary_scope:"consolidated",no_parent_supplement:false})');
  saved.controls['#include-parent'].checked=true;saved.controls['#include-parent'].listeners.change();
  assert.equal(saved.controls['#parent-none'].checked,false);
});
test('preview exactly counts and compresses audit, main and explicit supplement union', () => {
  const f=fixture();const config={primary_scope:'single',main_pages:{single:'7-11'},pages:{single:{cash_flow_supplement:'80'}}};
  let p=preview(f,config);
  assert.equal(p.text,'预计传入 MinerU 的 PDF 切片：第 1-11、80 页（共 12 页，已自动包含主表前第 1-6 页审计正文）');
  assert.equal(p.count,12);
  config.primary_scope='consolidated';config.include_parent=true;
  config.main_pages={consolidated:'7-11, 10:13',parent:'4～6；20~21'};
  config.pages={consolidated:{cash_flow_supplement:'21,80'},parent:{cash_flow_supplement:'80，81'}};
  p=preview(f,config);assert.equal(p.count,17);assert.deepEqual(p.ranges,[[1,13],[20,21],[80,81]]);
  assert(p.text.includes('主表前第 1-3 页审计正文'));
});
test('whole-PDF and first-page modes do not invent audit pages; autodetection stays tentative', () => {
  const f=fixture();let config={primary_scope:'auto',main_pages:{auto:''},pages:{auto:{cash_flow_supplement:'80'}}};
  assert.equal(preview(f,config).text,'当前策略：未指定主表页码，将提交整本 PDF 由 MinerU 自动识别全部报表。');
  config.main_pages.auto='1-4';config.pages.auto.cash_flow_supplement='';
  let p=preview(f,config);assert.equal(p.count,4);assert(!p.text.includes('审计正文'));
  assert(p.text.includes('原生文本自动定位可能追加补充资料页'));
  config.no_primary_supplement=true;p=preview(f,config);assert(!p.text.includes('追加'));
});
test('disabled and hidden supplements cannot change preview or block submission', () => {
  const f=fixture();f.run('bindConfig({primary_scope:"consolidated",main_pages:{consolidated:"7-11",parent:"-1"},pages:{consolidated:{cash_flow_supplement:"80"},parent:{cash_flow_supplement:"bad"}}})');
  assert.equal(f.result('readConfig()').include_parent,false);assert.equal(f.controls['#retry'].disabled,false);
  f.controls['#primary-none'].checked=true;f.controls['#primary-none'].listeners.change();
  assert(f.controls['#page-preview'].textContent.includes('共 11 页'));
  f.range('primary','cash_flow_supplement').value='bad';assert.doesNotThrow(()=>f.run('readConfig()'));
  f.controls['#primary-none'].checked=false;f.controls['#primary-none'].listeners.change();
  assert.equal(f.controls['#retry'].disabled,true);
});
test('malformed ranges immediately show errors and prevent retry; enormous ranges are not enumerated', async () => {
  const f=fixture();setDetail(f);f.run('state.clearChecked=true;state.files=[{}];bindConfig();bindDetail();globalThis.requests=0;post=async()=>{requests++};refreshDetail=async()=>{}');
  const main=f.range('primary','main');
  for(const value of ['11-7','-1','0','1.5','1-2garbage','1/2','1 2','1--2','，；','abc','1-9007199254740992']){
    main.value=value;main.listeners.input();
    assert.equal(f.controls['#retry'].disabled,true,value);assert.equal(f.controls['#upload-submit'].disabled,true,value);
    assert(f.controls['#page-preview'].classList.contains('error'));
    assert.equal(main.attributes['aria-invalid'],'true');
    assert.throws(()=>f.run('readConfig()'));
    await f.controls['#retry'].listeners.click();assert.equal(f.run('requests'),0);
  }
  main.value='1-1000000000';main.listeners.input();
  assert.equal(f.controls['#retry'].disabled,false);assert.equal(f.result('pageSelectionPreview(readConfig())').count,1000000000);
  assert.equal(f.result('pageSelectionPreview(readConfig())').ranges.length,1);
  main.value='7 - 11;80，81～82,83:84';main.listeners.input();
  assert.equal(f.controls['#retry'].disabled,false);assert.equal(f.controls['#upload-submit'].disabled,false);
});
test('download actions are unified while the workbench separates review states', () => {
  const css=fs.readFileSync(path.join(root,'webapp/static/review.css'),'utf8');
  const base=fs.readFileSync(path.join(root,'webapp/static/styles.css'),'utf8');
  assert.match(css,/\.download-button\{[^}]*background:#18363b[^}]*color:#fff[^}]*font-size:14px[^}]*font-weight:650/);
  assert.match(css,/\.download-button\{[^}]*height:40px[^}]*padding:0 15px/);
  assert.match(css,/\.download-button\.disabled\{[^}]*opacity:1/);
  assert.match(css,/\.subject-input\{[^}]*border:2px solid transparent/);
  assert.match(css,/\.subject-box:hover \.subject-input/);
  assert.match(base,/\.home-layout\{display:grid;grid-template-columns/);
  assert.match(base,/\.review-layout\{display:grid;grid-template-columns:206px minmax\(0,1fr\) 320px/);
  assert.match(css,/\.diagnostic-panel\{/);
  assert.match(css,/\.source-preview\{/);
});
test('list and detail downloads are the same component with the same gate', () => {
  const f=fixture(),d=setDetail(f);
  const job={...d.job,id:'b'.repeat(32),summary:{},scopes:['consolidated'],created_at:'2026-01-01'};
  const strip=html=>html.replace(/ (id|href)="[^"]*"/g,'');
  for(const [state,available] of [['review',true],['balanced',false],['partial',true],['balanced',true]]){
    job.state=state;job.download_available=available;
    f.context.job=job;
    f.run('state.jobs=[job];renderJobs()');
    const list=f.controls['#job-list'].innerHTML;
    const detail=f.run("downloadButton(state.jobs[0],'download-main')");
    assert.equal(strip(list.match(/<a class="button download-button[^>]*>[^<]*<\/a>/)[0]),strip(detail));
    assert.equal((list.match(/class="button download-button/g)||[]).length,1);
    assert.equal(/href=/.test(detail),state==='balanced'&&available===true);
    assert.equal(/aria-disabled="true" tabindex="-1"/.test(detail),!(state==='balanced'&&available===true));
  }
  // The detail page still renders exactly one download control, at the top.
  d.job.state='balanced';d.job.download_available=true;
  f.run('renderDetail()');
  const html=f.controls['#app'].innerHTML;
  assert.equal((html.match(/id="download-main"/g)||[]).length,1);
  assert.equal((html.match(/class="button download-button/g)||[]).length,1);
  assert(!html.includes('download-links')&&!html.includes('download?scope'));
  // The secondary action is one component too.
  assert.match(f.controls['#job-list'].innerHTML,/<a class="button detail-button" href="\/jobs\/b{32}">详情 \/ 校准 →<\/a>/);
});
test('home queue is compact, filters by status, shows saved page ranges and offers failed retries', async () => {
  const f=fixture();
  assert.match(source,/财报OCR/);
  assert.match(source,/placeholder="搜索报告"/);
  assert.doesNotMatch(source,/class="home-heading"|class="queue-search"|id="job-count"|最近处理/);
  assert.match(fs.readFileSync(path.join(root,'webapp/static/styles.css'),'utf8'),/grid-template-columns:minmax\(220px,1fr\) auto minmax\(220px,1fr\)/);
  const failed={id:'c'.repeat(32),filename:'failed.pdf',state:'failed',status_label:'失败',
    download_available:false,requested_revision:3,config:{ui:{primary_scope:'consolidated',main_pages:{consolidated:'1-15, 70-71'}}},
    scopes:['consolidated'],created_at:'2026-01-01',error:{message:'网络连接超时'}};
  const staged={...failed,id:'d'.repeat(32),filename:'staged.pdf',state:'staged',status_label:'待开始',error:null};
  f.context.failed=failed;f.context.staged=staged;
  f.run('state.counts={total:2,active:0,staged:1,review:0,failed:1};state.jobs=[failed,staged];renderJobs();renderPagination()');
  const html=f.controls['#job-list'].innerHTML;
  assert.match(html,/已设页码：1-15, 70-71/);
  assert.match(html,/data-retry-job="c{32}"[^>]*>↻ 重新提交<\/button>/);
  assert.match(html,/title="failed\.pdf · 任务 c{32}"/);
  assert(!html.includes('class="task-id'));
  const failedRow=html.match(/<tr>[\s\S]*?data-retry-job="c{32}"[\s\S]*?<\/tr>/)?.[0]||'';
  assert.match(failedRow,/data-retry-job="c{32}"[^>]*>↻ 重新提交<\/button>/);
  assert(!failedRow.includes('download-button'));
  assert.match(f.controls['#stats'].innerHTML,/data-status-filter="failed"[^>]*><b>1<\/b><span>失败/);
  assert.equal(f.controls['#job-pagination'].hidden,true);
  let requested='';
  f.context.fetch=async url=>{requested=String(url);return {ok:true,json:async()=>({jobs:[],counts:{total:1,active:0,staged:0,review:0,failed:1},next_cursor:null})}};
  f.run('state.statusFilter="failed"');
  await f.run('loadJobs()');
  assert.match(requested,/status=failed/);
});
test('detail brand text is unified without changing the three-column workbench', () => {
  const f=fixture();setDetail(f);f.run('renderDetail()');
  assert.equal(f.detailBrandName.textContent,'财报OCR');
  assert.match(fs.readFileSync(path.join(root,'webapp/static/styles.css'),'utf8'),/\.review-layout\{display:grid;grid-template-columns:206px minmax\(0,1fr\) 320px/);
});
test('detail toolbar preserves action widths and keeps the pending badge unconstrained', () => {
  const base = fs.readFileSync(path.join(root,'webapp/static/styles.css'),'utf8');
  const badgeRule = base.match(/\.toolbar-dirty\{([^}]+)\}/)?.[1] || '';
  assert.match(badgeRule,/flex:0 0 auto/);
  assert.match(badgeRule,/max-width:none/);
  assert.match(badgeRule,/padding:3px 9px/);
  assert.match(badgeRule,/border-radius:999px/);
  assert.match(badgeRule,/white-space:nowrap/);
  assert.doesNotMatch(badgeRule,/max-width:120px|overflow:hidden/);
  assert.match(base,/\.report-actions>\*\{[^}]*flex:0 0 auto[^}]*white-space:nowrap/);
  assert.match(base,/\.report-actions\{[^}]*flex:0 0 auto/);
  assert.match(base,/\.report-identity\{[^}]*min-width:0[^}]*flex:1 1 auto/);
  assert.match(base,/\.report-identity h1\{[^}]*overflow:hidden[^}]*text-overflow:ellipsis/);
  assert.match(base,/\[hidden\]\{display:none!important\}/);
});
test('detail toolbar uses readable OCR, issue counts and rerendered edit state', () => {
  const frontend = fixture(), report = setDetail(frontend);
  report.initial_markdown_available = true;
  frontend.run('renderDetail()');
  let html = frontend.controls['#app'].innerHTML;
  assert.match(html,/id="view-initial-markdown" title="查看 MinerU 原始识别文本"[^>]*>OCR 原文<\/a>/);
  assert.match(html,/id="back-top"[^>]*>校验结果<\/button>/);
  assert.match(html,/id="dirty-count" class="toolbar-dirty" hidden/);
  assert.match(html,/id="revalidate"[^>]*>重新校验<\/button>/);
  report.diagnostics = [{message:'金额待核对',subject:'利润总额'}];
  report.structural_blockers = [{severity:'blocking',message:'导出科目待核对',subject:'营业成本'}];
  frontend.run('state.drafts.set("f0-cell","12");renderDetail()');
  html = frontend.controls['#app'].innerHTML;
  assert.match(html,/id="back-top"[^>]*>查看问题 \(2\)<\/button>/);
  assert.match(html,/id="dirty-count" class="toolbar-dirty" >1 处待提交<\/span>/);
  assert.match(html,/id="revalidate"[^>]*>保存并重校验<\/button>/);
});
test('inspector accordions share title-meta structure and concise counts', () => {
  const frontend = fixture(), report = setDetail(frontend);
  report.events = Array.from({length:28}, (_entry, index) => ({seq:index + 1,message:'处理消息'}));
  report.subject_repair_logs = [{row_id:'subject-id',original_subject:'利润总额额',subject:'利润总额'}];
  report.manual_cells = ['f0-cell'];
  report.retained_tables = [{title:'附注明细',source:{original_pdf_page_no:20},rows:[['项目','金额']]}];
  report.page_count = 90;
  frontend.run('renderDetail()');
  const html = frontend.controls['#app'].innerHTML;
  const expected = new Map([
    ['原 PDF 预览','第 8 页'],['处理日志','28 条'],['自动修复记录','金额 0 · 科目 1'],
    ['附注与其他表格','1 张'],['已保存的人工修改','1 处'],['重新识别与页码','90 页']
  ]);
  const summaries = [...html.matchAll(/<summary[^>]*>([\s\S]*?)<\/summary>/g)].map(match=>match[1]);
  for (const [title, metadata] of expected) {
    const summary = summaries.find(value=>value.includes(`class="accordion-title">${title}</span>`));
    assert(summary, title);
    assert.match(summary, new RegExp(`^<span class="accordion-title">${title}</span><span class="accordion-meta"[^>]*>${metadata}</span>$`));
    assert(!summary.includes('北京时间')&&!summary.includes('处理记录已保留')&&!summary.includes('校验未'));
  }
  assert.match(html,/<div class="task-log-header"><h3>北京时间 · 处理记录已保留<\/h3>/);
  assert.match(html,/<p class="help">以下表格来自附注或非主表区域，不参与勾稽校验与 Excel 导出，仅供核对参考。<\/p>/);
  const css = fs.readFileSync(path.join(root,'webapp/static/review.css'),'utf8');
  assert.match(css,/\.accordion-title\{[^}]*flex:1 1 auto[^}]*white-space:nowrap/);
  assert.match(css,/\.accordion-meta\{[^}]*flex:0 0 auto[^}]*white-space:nowrap/);
  assert.match(css,/\.repair-log>summary:after,\.task-log-summary:after,\.source-preview>summary:after\{[^}]*content:"\+"/);
  assert.match(css,/\.repair-log\[open\]>summary:after,\.task-log\[open\]>\.task-log-summary:after,\.source-preview\[open\]>summary:after\{content:"−"/);
});
test('running logs and human corrections add only relevant accordion metadata', () => {
  const frontend = fixture(), report = setDetail(frontend);
  report.events = Array.from({length:28}, (_entry, index) => ({seq:index + 1}));
  report.job.state = 'ocr';
  const log = frontend.run('taskLogHTML(d.job)');
  assert.match(log,/<span class="accordion-meta" id="task-log-count">处理中 · 28 条<\/span>/);
  assert.match(log,/<div class="task-log-header"><h3>北京时间 · 自动更新<\/h3>/);
  let repairs = frontend.run('repairHTML(d)');
  assert.match(repairs,/<span class="accordion-meta">金额 0 · 科目 0<\/span>/);
  assert(!repairs.includes(' · 人工'));
  report.repair_logs = [{cell_id:'f0-cell',repair_type:'source_verified'}];
  repairs = frontend.run('repairHTML(d)');
  assert.match(repairs,/<span class="accordion-meta">金额 0 · 科目 0 · 人工 1<\/span>/);
});
test('detail errors use readable Chinese titles instead of internal exception names', () => {
  const f=fixture();
  assert.deepEqual(f.result('errorDisplay({code:"MinerUError",message:"ProxyError: connection reset"})'), {
    title:'识别服务连接异常', message:'系统未能完成这份报告，请查看处理记录或重新提交。'
  });
  assert.deepEqual(f.result('errorDisplay({code:"STRUCTURE_REJECTED",message:"报表页码未覆盖"})'), {
    title:'报表识别未完成', message:'报表页码未覆盖'
  });
  assert.deepEqual(f.result('errorDisplay({code:"AttributeError",message:"missing field"})'), {
    title:'处理异常', message:'系统未能完成这份报告，请查看处理记录或重新提交。'
  });
});
test('redesigned workbench preserves range configuration and adds a page-linked evidence rail', () => {
  const f=fixture(),d=setDetail(f);
  f.run('bindConfig()');
  assert.equal(f.controls['#page-preview'].textContent,'当前策略：未指定主表页码，将提交整本 PDF 由 MinerU 自动识别全部报表。');
  assert(!source.includes('audit_pages')&&!source.includes('audit-pages'));
  f.run('renderDetail()');
  const html=f.controls['#app'].innerHTML;
  assert(html.includes('class="report-rail"')&&html.includes('class="review-main"')&&html.includes('class="review-inspector"'));
  assert(html.includes('class="source-preview"')&&html.includes('id="source-frame"'));
  assert.match(html,new RegExp(`id="source-frame" src="about:blank" data-src="/api/jobs/${'a'.repeat(32)}/source\\.pdf#page=8"`));
  assert(html.includes('class="review-status-callout pending"'));
  assert(html.includes('data-scope="consolidated"')&&html.includes('data-scope="parent"'));
  f.run('syncSourcePage(9)');assert(f.controls['#view-source'].href.endsWith('#page=9'));
  f.run('syncSourcePage(null)');assert.equal(f.controls['#view-source'].href,`/api/jobs/${'a'.repeat(32)}/source.pdf`);
  d.job.state='balanced';d.job.download_available=true;f.run('renderDetail()');
  assert(f.controls['#app'].innerHTML.includes('class="review-status-callout passed"'));
  const base=fs.readFileSync(path.join(root,'webapp/static/styles.css'),'utf8');
  const css=fs.readFileSync(path.join(root,'webapp/static/review.css'),'utf8');
  assert.match(base,/--control-h:40px/);
  assert.match(base,/\.home-layout\{display:grid/);
  assert.match(base,/\.review-layout\{display:grid/);
  assert.match(base,/@media\(max-width:680px\)/);
  assert.match(css,/\.financial thead th:first-child/);
  assert.match(css,/\.financial td\.subject\{position:sticky/);
  assert.match(css,/@media\(max-width:680px\)/);
  assert.match(css,/\.download-button\{[^}]*height:40px/);
  assert.match(css,/\.download-button\{[^}]*min-height:44px;height:44px/);
});
