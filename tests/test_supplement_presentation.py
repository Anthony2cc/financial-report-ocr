from decimal import Decimal
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import fitz
import pytest

from src.schema import (AmountUnit, FinancialCell, FinancialReport, LogicalCell, LogicalRow,
                        LogicalStatement, PeriodBlock, Scope, SourceLocation, StatementKind, SupplementSubtable)
from src.xls_adapter import Mapper, _cell_id
from webapp.config import Settings
from webapp.views import combine_supplement_tables, detail_view


def table(subtype, *, scope='standalone', period='2025-01-01/2025-09-30', role='current', suffix=''):
    identifier = '/'.join((scope, str(period), role, subtype, suffix))
    key = subtype + ':amount'
    cell = {'id': identifier, 'value': '10', 'value_yuan': '10', 'raw_text': '10', 'unit': '元',
            'page': 3, 'editable': True, 'missing_reason': None}
    return {'id': identifier, 'kind': 'cash_flow_supplement', 'title': '现金流量表补充资料',
            'subtype': subtype, 'subtype_label': {'indirect_reconciliation': '间接法调节', 'non_cash': '非现金事项',
                                               'cash_change': '现金变动', 'cash_composition': '现金构成'}[subtype],
            'scope': scope, 'period': period, 'period_role': role, 'validation_included': role == 'current',
            'columns': [{'id': key, 'label': '本期金额'}],
            'rows': [{'id': identifier, 'subject': subtype, 'type': 'account', 'cells': {key: cell}}]}


def test_three_sections_share_one_card_without_losing_ids_or_cell_objects():
    originals = [table('cash_change'), table('cash_composition'), table('non_cash'), table('indirect_reconciliation')]
    grouped = combine_supplement_tables(originals)
    assert len(grouped) == 1
    group = grouped[0]
    assert [s['subtype'] for s in group['sections']] == ['indirect_reconciliation', 'non_cash', 'cash_change']
    assert len(group['rows']) == 3
    assert group['rows'][0] is originals[3]['rows'][0]
    assert group['rows'][1] is originals[2]['rows'][0]
    assert group['rows'][2] is originals[0]['rows'][0]
    assert 'cash_composition' not in json.dumps(group)


def test_scope_full_period_role_and_unknown_dates_never_mix():
    inputs = [table('indirect_reconciliation'), table('non_cash'),
              table('cash_change', period='2025-07-01/2025-09-30'),
              table('cash_change', scope='parent'), table('cash_change', role='prior'),
              table('cash_change', period=None), table('non_cash', period=None),
              table('cash_change', period='2025-09-30'), table('non_cash', period='2025-09-30')]
    result = combine_supplement_tables(inputs)
    assert len(result) == 8
    assert [len(group['sections']) for group in result] == [2, 1, 1, 1, 1, 1, 1, 1]
    annual = combine_supplement_tables([table('non_cash', period='2025'),
                                       table('cash_change', period='2025-01-01/2025-12-31')])
    assert len(annual) == 1


def test_legacy_composition_is_hidden_and_requires_reprocessing(tmp_path):
    phase1, phase2 = tmp_path / 'phase1', tmp_path / 'phase2'
    phase1.mkdir(); phase2.mkdir()
    cell = FinancialCell(raw_text='10', value=Decimal(10), unit=AmountUnit.YUAN,
        unit_multiplier_to_yuan=Decimal(1), table_kind=StatementKind.CASH_FLOW_SUPPLEMENT,
        table_name='现金构成', scope=Scope.STANDALONE, row_subject='现金', column_identifier='amount',
        column_label='金额', source=SourceLocation(original_pdf_page_no=1))
    ref = LogicalCell(fragment_id='composition', fragment_row_index=0, semantic_column_identifier='amount', cell=cell)
    block = PeriodBlock(identifier='composition', period='2025', period_role='current',
        rows=[LogicalRow(row_id='row', subject_raw='现金', subject_normalized='现金', cells={'amount': ref})])
    logical = LogicalStatement(logical_statement_id='supplement', scope=Scope.STANDALONE,
        kind=StatementKind.CASH_FLOW_SUPPLEMENT,
        subtables=[SupplementSubtable(identifier='composition', subtable_type='cash_composition', period_blocks=[block])])
    report = FinancialReport(markdown_file='synthetic', logical_statements=[logical])
    (phase1 / 'financial_report.json').write_text(report.model_dump_json())
    (phase1 / 'run_summary.json').write_text('{}')
    cid = _cell_id(ref)
    (phase2 / 'run.json').write_text(json.dumps({'summary': {'validation_period': 'current', 'validation_policy_version': 1},
        'diagnostics': [{'metadata': {'subtable_type': 'cash_composition'}, 'suspect_cells': [cid]}],
        'repair_logs': [{'cell_id': cid}], 'source_review': {'facts': [{'cell_id': cid, 'review_origin': 'user_web_review'}]}}))
    source = tmp_path / 'jobs/test/source.pdf'; source.parent.mkdir(parents=True)
    with fitz.open() as pdf:
        pdf.new_page(); pdf.save(source)
    job = {'id': 'test', 'state': 'review', 'result': {'phase1': str(phase1), 'phase2': str(phase2)}}
    view = detail_view(job, Settings(data=tmp_path))
    assert view['requires_revalidation']
    assert view['tables'] == view['diagnostics'] == view['repair_logs'] == view['manual_cells'] == []


def test_mapper_ignores_removed_composition_container():
    stock = PeriodBlock(identifier='balance', period='2025-09-30', period_role='current')
    balance = LogicalStatement(logical_statement_id='balance', scope=Scope.STANDALONE,
        kind=StatementKind.BALANCE_SHEET, period_blocks=[stock])
    composition = LogicalStatement(logical_statement_id='supplement', scope=Scope.STANDALONE,
        kind=StatementKind.CASH_FLOW_SUPPLEMENT, subtables=[SupplementSubtable(identifier='composition',
            subtable_type='cash_composition', period_blocks=[PeriodBlock(identifier='old', period='1999', period_role='current')])])
    bundle = SimpleNamespace(run={'repair_logs': []}, report=SimpleNamespace(logical_statements=[balance, composition]))
    mapper = Mapper(bundle, {'aliases': {}}, 'standalone')
    assert set(mapper.blocks) == {('balance_sheet', 'main')}


def test_merged_card_renders_three_sections_and_preserves_locating_and_edits():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required for frontend presentation contracts')
    grouped = combine_supplement_tables([table(s) for s in ('indirect_reconciliation', 'non_cash', 'cash_change')])
    payload = json.dumps(grouped, ensure_ascii=False)
    script = r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const source=fs.readFileSync('webapp/static/app.js','utf8').split('\n').filter(l=>!l.startsWith('(async()=>')).join('\n');
const controls={'#app':{},'#primary-scope':null};
const context=vm.createContext({console,URLSearchParams,setTimeout,clearTimeout,
 location:{pathname:'/jobs/'+'0'.repeat(32)},window:{addEventListener(){}},
 document:{querySelector:s=>controls[s]||null,querySelectorAll:()=>[]},tables:JSON.parse(process.argv[1])});
vm.runInContext(source,context);
vm.runInContext(`
groupFourMainStatements=()=>{};bindDetail=()=>{};
const cid=tables[0].rows[1].cells['non_cash:amount'].id;
state.drafts.set(cid,'99');
state.detail={tables,scopes:['standalone'],manual_cells:[],manual_metadata:[],structural_blockers:[],export_warnings:[],
summary:{validation_period:'current',all_balanced:false},
diagnostics:[{suspect_cells:[cid],description:'check',diff_amount:'1'}],
repair_logs:[{cell_id:cid,repair_type:'dual_rule_intersection',original_raw_text:'1',repaired_value:'10'}],
job:{id:'0'.repeat(32),filename:'report',revision:1,state:'review',status_label:'复核',config:{ui:{}},workbooks:[]}};
renderDetail();
globalThis.found=findCell(cid);
`,context);
const html=controls['#app'].innerHTML;
assert.equal((html.match(/class="panel sheet"/g)||[]).length,1);
assert.equal((html.match(/href="#sheet-0"/g)||[]).length,1);
for(const label of ['间接法调节','非现金事项','现金变动'])assert(html.includes('<h3>'+label+'</h3>'));
assert.equal((html.match(/data-cell=/g)||[]).length,3);
assert(html.includes('value="99"'));
assert(html.includes('repaired')&&html.includes('suspect')&&html.includes('#page=3'));
assert.equal(vm.runInContext('found.table.subtype',context),'non_cash');
assert.equal(vm.runInContext('found.cell.editable',context),true);
"""
    subprocess.run([node, '-e', script, payload], cwd=Path(__file__).resolve().parents[1], check=True,
                   capture_output=True, text=True)
