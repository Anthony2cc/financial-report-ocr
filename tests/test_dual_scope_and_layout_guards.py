"""Generic side-by-side scopes, metadata banners and supplement-page membership."""
from decimal import Decimal
from html import escape
import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest

from scripts.self_evolve import evaluate_report
from src.acceptance import assess_report
from src.logical_tables import assemble_logical_tables
from src.md_assembly import _infer_report_scopes, assemble_fragments
from src.md_parser import (Block, _header_boundary, _is_note_reference, _make_columns, _scope, _split_scope_columns,
                           _structure_type, parse_document)
from src.schema import (AmountUnit, FinancialReport, Scope, SourceLocation, StatementKind, StatementRow, FinancialStatement,
                        Column)
from src.xls_adapter import export_reports

ROOT = Path(__file__).resolve().parents[1]


def block(rows, page, *, banner=None):
    head = ''
    if banner:
        text = escape(banner)
        head = f'<tr><td rowspan="2" colspan="{len(rows[0])}">{text}</td></tr><tr></tr>'
    html = '<table>' + head + ''.join(
        '<tr>' + ''.join('<td>' + escape(str(cell)) + '</td>' for cell in row) + '</tr>'
        for row in rows) + '</table>'
    result = Block('', SourceLocation(original_pdf_page_no=page, sub_pdf_page_no=page), html)
    result.text = result.table_view.text
    return result


def text(value, page):
    return Block(value, SourceLocation(original_pdf_page_no=page, sub_pdf_page_no=page))


def headers(current, prior):
    return [['项目', current, current, prior, prior],
            ['项目', '合并', '公司', '合并', '公司']]


def scope_rows(kind):
    if kind == 'balance_sheet':
        return [['货币资金', 10, 8, 9, 7], ['其他流动资产', 5, 7, 3, 2],
                ['流动资产合计', 15, 15, 12, 9], ['非流动资产合计', 0, 0, 0, 0],
                ['资产总计', 15, 15, 12, 9], ['流动负债合计', 0, 0, 0, 0],
                ['负债合计', 0, 0, 0, 0], ['实收资本', 15, 15, 12, 9],
                ['所有者权益合计', 15, 15, 12, 9], ['负债和所有者权益总计', 15, 15, 12, 9]]
    if kind == 'income_statement':
        return [['营业收入', 100, 80, 90, 70], ['营业成本', 60, 50, 55, 45],
                ['营业利润', 40, 30, 35, 25], ['利润总额', 40, 30, 35, 25],
                ['净利润', 30, 24, 26, 20]]
    return [['经营活动现金流入小计', 100, 80, 90, 70],
            ['经营活动现金流出小计', 60, 50, 55, 45],
            ['经营活动产生的现金流量净额', 40, 30, 35, 25],
            ['现金及现金等价物净增加额', 40, 30, 35, 25]]


@pytest.mark.parametrize(('kind', 'title', 'name'), [
    ('balance_sheet', '合并及公司资产负债表', '资产负债表'),
    ('income_statement', '并及公司利润表', '利润表'),
    ('cash_flow', '及公司现金流量表', '现金流量表'),
])
def test_dual_scope_columns_split_without_altering_source(kind, title, name):
    rows = headers('期末余额', '期初余额') + scope_rows(kind)
    if kind == 'income_statement':
        rows = headers('本期金额', '上期金额') + scope_rows(kind)
    elif kind == 'cash_flow':
        rows = headers('本期金额', '上期金额') + scope_rows(kind)
    source = block(rows, 1)
    report = FinancialReport(markdown_file='synthetic')
    assemble_fragments(report, [text(title + ' 单位：元', 1), source], {'full_document': True}, '')
    assert {fragment.scope for fragment in report.statements} == {Scope.CONSOLIDATED, Scope.PARENT}
    assert {fragment.title.split(' 单位')[0] for fragment in report.statements} == {'合并' + name, '母公司' + name}
    assert len(report.statements) == 2
    for fragment in report.statements:
        assert fragment.kind.value == kind
        assert fragment.original_pdf_pages == [1]
        assert fragment.raw_table_html == source.table_html
        assert len(fragment.columns) == 2
        assert {column.scope for column in fragment.columns} == {fragment.scope}
        assert all(cell.scope == fragment.scope for row in fragment.rows for cell in row.cells)
    consolidated = next(f for f in report.statements if f.scope == Scope.CONSOLIDATED)
    parent = next(f for f in report.statements if f.scope == Scope.PARENT)
    expected_consolidated = {(row_index, column_index, str(rows[row_index][column_index]))
                             for row_index in range(2, len(rows))
                             for column_index in (1, 3) if str(rows[row_index][column_index])}
    expected_parent = {(row_index, column_index, str(rows[row_index][column_index]))
                       for row_index in range(2, len(rows))
                       for column_index in (2, 4) if str(rows[row_index][column_index])}
    assert {(cell.source.table_row_index, cell.source.table_column_index, cell.raw_text)
            for row in consolidated.rows for cell in row.cells} == expected_consolidated
    assert {(cell.source.table_row_index, cell.source.table_column_index, cell.raw_text)
            for row in parent.rows for cell in row.cells} == expected_parent
    assert all(cell.source.table_column_index in (1, 3)
               for row in consolidated.rows for cell in row.cells)
    assert all(cell.source.table_column_index in (2, 4)
               for row in parent.rows for cell in row.cells)
    assert not any(issue.code == 'SCOPE_TITLE_CONFLICT' for issue in report.structural_diagnostics)


def test_dual_scope_continuation_links_only_same_scope():
    first = block(headers('期末余额', '期初余额') + scope_rows('balance_sheet'), 1)
    second = block(headers('期末余额', '期初余额') + scope_rows('balance_sheet'), 2)
    report = FinancialReport(markdown_file='synthetic')
    assemble_fragments(report, [text('合并及公司资产负债表 单位：元', 1), first, second],
                       {'full_document': True}, '')
    consolidated = [f for f in report.statements if f.scope == Scope.CONSOLIDATED]
    parent = [f for f in report.statements if f.scope == Scope.PARENT]
    assert len(consolidated) == len(parent) == 2
    assert consolidated[1].continuation_of == consolidated[0].statement_id
    assert parent[1].continuation_of == parent[0].statement_id
    assert consolidated[1].continuation_of not in {f.statement_id for f in parent}


def test_headerless_main_table_inherits_matching_explicit_scope_sibling_columns():
    income = block([['项目', '本期金额', '上期金额'], ['营业收入', 100, 90],
                    ['营业成本', 60, 50], ['营业利润', 40, 40], ['净利润', 30, 30]], 1)
    cash_flow = block([['经营活动现金流入小计', 100, 90],
                       ['经营活动现金流出小计', 60, 50],
                       ['经营活动产生的现金流量净额', 40, 40],
                       ['现金及现金等价物净增加额', 40, 40]], 2)
    report = FinancialReport(markdown_file='synthetic', expected_scopes=[Scope.PARENT])
    assemble_fragments(report, [text('公司利润表 单位：元', 1), income,
                                text('公司现金流量表 单位：元', 2), cash_flow],
                       {'full_document': True}, '')

    result = next(statement for statement in report.statements
                  if statement.kind == StatementKind.CASH_FLOW)
    assert result.scope == Scope.PARENT
    assert [column.matrix_column_index for column in result.columns] == [1, 2]
    assert [column.header_path for column in result.columns] == [['本期金额'], ['上期金额']]
    assert [(column.period_role, column.role) for column in result.columns] == [
        ('current', 'current'), ('prior', 'prior')]
    assert all(cell.column_label == result.columns[index].label
               for row in result.rows for index, cell in enumerate(row.cells))
    assert all(cell.scope == Scope.PARENT for row in result.rows for cell in row.cells)
    assert any('参考同一报告其他主表' in warning for warning in result.extraction_warnings)


def test_headerless_joint_scope_table_inherits_split_sibling_header_by_source_index():
    income_rows = headers('本期金额', '上期金额') + scope_rows('income_statement')
    income = block(income_rows, 1)
    cash_flow = block([['经营活动现金流入小计', 100, 80, 90, 70],
                       ['经营活动现金流出小计', 60, 50, 55, 45],
                       ['经营活动产生的现金流量净额', 40, 30, 35, 25],
                       ['现金及现金等价物净增加额', 40, 30, 35, 25]], 2)
    report = FinancialReport(markdown_file='synthetic', expected_scopes=[Scope.CONSOLIDATED, Scope.PARENT])
    assemble_fragments(report, [text('合并及公司利润表 单位：元', 1), income,
                                text('合并及公司现金流量表 单位：元', 2), cash_flow],
                       {'full_document': True}, '')

    results = [statement for statement in report.statements
               if statement.kind == StatementKind.CASH_FLOW]
    assert {statement.scope for statement in results} == {Scope.CONSOLIDATED, Scope.PARENT}
    assert all({column.matrix_column_index for column in statement.columns}
               == ({1, 3} if statement.scope == Scope.CONSOLIDATED else {2, 4})
               for statement in results)
    assert all(all(column.scope == statement.scope for column in statement.columns)
               for statement in results)
    assert all(any('参考同一报告其他主表' in warning
               for warning in statement.extraction_warnings) for statement in results)


def test_unknown_selected_scope_falls_back_to_prior_title_context():
    equity = block([['项目', '本年金额'], ['一、上年年末余额', 10],
                    ['二、本年年初余额', 10], ['三、本年增减变动金额', 1],
                    ['四、本年年末余额', 11]], 2)
    report = FinancialReport(markdown_file='synthetic', expected_scopes=[Scope.PARENT])
    manifest = {'statements': [{'scope': 'unknown', 'kind': 'equity_changes',
                                'core_pages': [2], 'buffered_pages': []}]}
    assemble_fragments(report, [text('公司所有者权益变动表', 1), equity], manifest, '单位：元')

    assert len(report.statements) == 1
    assert report.statements[0].kind == StatementKind.EQUITY_CHANGES
    assert report.statements[0].scope == Scope.PARENT


def test_dual_scope_each_balance_and_export_independently(tmp_path):
    rules = tmp_path / 'rules'
    shutil.copytree(ROOT / 'rules', rules)
    accounting = json.loads((rules / 'accounting_rules.json').read_text())
    accounting['rules'] = [
        {'id': 'assets', 'description': '流动资产明细合计', 'kind': 'balance_sheet', 'type': 'section_sum',
         'start': 'current_assets_section', 'end': 'current_assets_total', 'target': 'current_assets_total'},
        {'id': 'balance', 'description': '资产等于负债及权益', 'kind': 'balance_sheet', 'type': 'linear',
         'target': 'assets_total', 'terms': [{'subject': 'liabilities_total'}, {'subject': 'equity_total'}]}]
    (rules / 'accounting_rules.json').write_text(json.dumps(accounting, ensure_ascii=False))
    rows = headers('期末余额', '期初余额') + [['流动资产', '', '', '', '']] + scope_rows('balance_sheet')
    source = block(rows, 1)
    report = FinancialReport(markdown_file='synthetic', expected_scopes=[Scope.CONSOLIDATED, Scope.PARENT])
    assemble_fragments(report, [text('合并及公司资产负债表 单位：元', 1), source],
                       {'full_document': True}, '金额单位：元')
    assemble_logical_tables(report)
    assert {f.scope for f in report.statements} == {Scope.CONSOLIDATED, Scope.PARENT}
    phase1 = tmp_path / 'phase1'
    phase1.mkdir()
    (phase1 / 'financial_report.json').write_text(report.model_dump_json())
    (phase1 / 'run_summary.json').write_text('{}')
    result = evaluate_report(phase1 / 'financial_report.json', rules, output=tmp_path / 'phase2')
    assert result['summary']['all_balanced'], result['diagnostics']
    exported = export_reports(tmp_path / 'phase2', tmp_path / 'xls', template=ROOT / '报表模板.xls',
                              mapping_path=rules / 'cas_mapping.json', rules_dir=rules)
    assert {item['scope'] for item in exported['workbooks']} == {'consolidated', 'parent'}, exported
    assert all(item['verified'] for item in exported['workbooks'])


def test_equity_component_header_is_not_a_scope_column():
    matrix = [['项目', '行次', '本年金额', '本年金额', '本年金额'],
              ['项目', '行次', '实收资本', '归属于母公司所有者权益', '所有者权益合计'],
              ['一、上年年末余额', '1', '100', '100', '100']]
    columns, _, _ = _make_columns(matrix, 2, StatementKind.EQUITY_CHANGES)
    assert all(column.scope is None for column in columns)
    assert _split_scope_columns(FinancialStatement(statement_id='e', kind=StatementKind.EQUITY_CHANGES,
        scope=Scope.UNKNOWN, title='合并所有者权益变动表',
        columns=[Column(identifier='x', label='x', matrix_column_index=1, scope=Scope.CONSOLIDATED),
                 Column(identifier='y', label='y', matrix_column_index=2, scope=Scope.PARENT)]))[0].kind == StatementKind.EQUITY_CHANGES


def test_lost_project_heading_is_recovered_from_body_text():
    matrix = [['栏次', '行次', '本期金额', '本期金额'],
              ['一、上年年末余额', '1', '100', '80'],
              ['二、本年年初余额', '2', '100', '80'],
              ['三、本年增减变动金额', '3', '20', '10'],
              ['四、本年年末余额', '4', '120', '90']]
    columns, labels, notes = _make_columns(matrix, 1, StatementKind.EQUITY_CHANGES)
    assert labels == [0]
    assert notes == [1]
    assert [column.matrix_column_index for column in columns] == [2, 3]


@pytest.mark.parametrize(('damaged_header', 'subjects'), [
    ('项', ['资产总计']),
    ('科', ['应收票据', '固定资产']),
])
def test_damaged_first_subject_header_is_recovered_from_financial_body(damaged_header, subjects):
    matrix = [[damaged_header, '附注编号', '期末余额', '期初余额']]
    references = ['七(一)', '七（十三）']
    for index, subject in enumerate(subjects):
        matrix.append([subject, references[index], str(100 + index), str(90 + index)])
    columns, labels, notes = _make_columns(matrix, 1, StatementKind.BALANCE_SHEET)
    assert labels == [0]
    assert notes == [1]
    assert [column.matrix_column_index for column in columns] == [2, 3]


def test_note_references_and_row_ordinals_do_not_create_a_fake_right_label():
    matrix = [
        ['', '行次', '', '本期金额', '附注编号', '', '本期金额'],
        ['货币资金', '1', '七(一)', '100', '七（十三）', '流动资产', '90'],
        ['应收账款', '2', '六(1)', '80', '五、（二）', '非流动资产', '70'],
        ['存货', '3', '附注七(一)', '60', '七(二)', '资产总计', '50'],
    ]
    columns, labels, notes = _make_columns(matrix, 1, StatementKind.BALANCE_SHEET)
    assert labels == [0, 5]
    assert {1, 2, 4} <= set(notes)
    assert [column.matrix_column_index for column in columns] == [3, 6]


def test_parenthesized_arabic_note_reference_is_not_parsed_as_a_negative_amount():
    assert _is_note_reference('(1)')
    assert _is_note_reference('（1）')
    assert not _is_note_reference('(1.25)')


def test_wide_metadata_banner_is_ignored_but_body_rows_survive():
    assert _structure_type(['合计', '合计', '合计'], [['合计'] * 3], 0) != 'table_metadata'
    rows = [['项目', '附注', '期末余额', '期初余额'],
            ['货币资金', '五、1', '10', '9'], ['资产总计', '', '10', '9']]
    source = block(rows, 3, banner='项目\\编制单位:某企业 金额单位:元')
    boundary = _header_boundary(source.matrix, StatementKind.BALANCE_SHEET)
    assert boundary == 3
    columns, labels, notes = _make_columns(source.matrix, boundary, StatementKind.BALANCE_SHEET)
    assert labels == [0] and notes == [1]
    assert [column.label for column in columns] == ['期末余额', '期初余额']
    report = FinancialReport(markdown_file='synthetic', expected_scopes=[Scope.STANDALONE])
    assemble_fragments(report, [text('单体资产负债表 单位：元', 3), source], {'full_document': True}, '')
    fragment = report.statements[0]
    assert fragment.scope == Scope.STANDALONE
    assert [row.subject_normalized for row in fragment.rows] == ['货币资金', '资产总计']
    assert [cell.value for row in fragment.rows for cell in row.cells] == [
        Decimal('10'), Decimal('9'), Decimal('10'), Decimal('9')]
    assert fragment.unit == AmountUnit.YUAN


@pytest.mark.parametrize(('heading', 'expected', 'warning'), [
    ('单体利润表', AmountUnit.YUAN, '已默认按元处理'),
    ('单体利润表 金额单位：万元', AmountUnit.TEN_THOUSAND_YUAN, None),
])
def test_missing_unit_defaults_to_yuan_only_after_detection(tmp_path, heading, expected, warning):
    body = ('<table><tr><td>项目</td><td>本期金额</td><td>上期金额</td></tr>'
            '<tr><td>营业收入</td><td>100</td><td>90</td></tr>'
            '<tr><td>营业利润</td><td>10</td><td>9</td></tr>'
            '<tr><td>利润总额</td><td>10</td><td>9</td></tr>'
            '<tr><td>净利润</td><td>8</td><td>7</td></tr></table>')
    md = tmp_path / 'full.md'
    md.write_text('<!-- Page 1 -->\n我们审计了某公司财务报表，包括资产负债表、利润表、现金流量表。\n'
                  + heading + '\n' + body)
    page_map = tmp_path / 'page_map.json'
    page_map.write_text('{"1": 1}')
    selection = tmp_path / 'selection.json'
    selection.write_text('{"full_document": true, "user_page_config": {"expected_scopes": ["standalone"]}}')
    report = parse_document(md, page_map, selection_path=selection)
    fragment = report.statements[0]
    assert fragment.unit == expected
    assert fragment.scope == Scope.STANDALONE
    assert all(cell.unit == expected for row in fragment.rows for cell in row.cells)
    assert any(warning in item for item in fragment.extraction_warnings) if warning else not any(
        '已默认按元处理' in item for item in fragment.extraction_warnings)
    quality = assess_report(report, {'full_document': True})
    assert not any(blocker['code'] == 'AMOUNT_UNIT_UNRESOLVED'
                   for blocker in quality['structural_blockers']), quality['structural_blockers']


def test_report_context_infers_parent_and_standalone_without_minority_shortcut():
    consolidated = FinancialStatement(statement_id='e1', kind=StatementKind.EQUITY_CHANGES,
        scope=Scope.CONSOLIDATED, title='合并所有者权益变动表', rows=[StatementRow(subject_raw='净利润', subject_normalized='净利润')])
    parent = FinancialStatement(statement_id='e2', kind=StatementKind.EQUITY_CHANGES,
        scope=Scope.UNKNOWN, title='所有者权益变动表', rows=[StatementRow(subject_raw='净利润', subject_normalized='净利润')])
    report = FinancialReport(markdown_file='synthetic', statements=[consolidated, parent])
    _infer_report_scopes(report, {}, '')
    assert parent.scope == Scope.PARENT
    standalone = FinancialStatement(statement_id='b1', kind=StatementKind.BALANCE_SHEET,
        scope=Scope.UNKNOWN, title='资产负债表', rows=[StatementRow(subject_raw='资产总计', subject_normalized='资产总计')])
    report = FinancialReport(markdown_file='synthetic', expected_scopes=[Scope.STANDALONE], statements=[standalone])
    _infer_report_scopes(report, {}, '')
    assert standalone.scope == Scope.STANDALONE
    assert _scope('公司资产负债表') == Scope.PARENT


def test_frontend_renders_only_report_period_columns_and_equity_matrix():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required for frontend presentation contracts')
    script = r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const source=fs.readFileSync('webapp/static/app.js','utf8').split('\n').filter(l=>!l.startsWith('(async()=>')).join('\n');
const context=vm.createContext({console,URLSearchParams,setTimeout,clearTimeout,
 location:{pathname:'/jobs/'+'0'.repeat(32)},window:{addEventListener(){}},
 document:{querySelector:()=>null,querySelectorAll:()=>[]}});
vm.runInContext(source,context);
vm.runInContext(`
const cell=(id,value,period,editable)=>({id,value,value_yuan:value,raw_text:value||'',unit:'元',missing_reason:value==null?'blank':null,
 page:7,source:{original_pdf_page_number:7},editable,period_role:period,validation_required:editable});
const table={id:'t',title:'资产负债表',scope:'consolidated',kind:'balance_sheet',unit:'元',pages:[7],
 period_role:'current',equity:false,fold_count:12,fold_default:true,has_prior:true,
 columns:[{id:'c1',label:'期末余额'},{id:'p1',label:'期初余额'}],
 header_rows:[[{label:'期末余额',span:1},{label:'期初余额',span:1}]],
 rows:[
  {id:'s',subject:'流动资产:',type:'section',note:null,cells:{c1:cell('c-s','', 'current',false),p1:cell('p-s','', 'prior',false)}},
  {id:'r1',subject:'货币资金',type:'account',note:'注释1',cells:{c1:cell('c1','10','current',true),p1:cell('p1','9','prior',false)}},
  {id:'r2',subject:'空白科目',type:'account',note:null,folded:true,cells:{c1:cell('c2',null,'current',true),p1:cell('p2',null,'prior',false)}}]};
const ix={suspects:new Map(),repairs:new Map()};
const d={manual_cells:[],job:{state:'review'},diagnostics:[],repair_logs:[]};
globalThis.html=tableGridHTML(table,ix,d);
globalThis.fold=foldToggle(table,d);
globalThis.equity=tableHTML({...table,equity:true,fold_count:0,columns:[{id:'e1',label:'实收资本'}],
 header_rows:[[{label:'2025年9月30日',span:1}],[{label:'实收资本',span:1}]],
 rows:[{id:'er',subject:'一、上年年末余额',type:'account',note:null,cells:{e1:cell('e1','5','current',true)}}],
 prior_matrix:{title:'合并所有者权益变动表',period:'2024年度',columns:[{id:'p1',label:'实收资本'}],
 header_rows:[[{label:'2024年度',span:1}],[{label:'实收资本',span:1}]],
 rows:[{id:'pr',subject:'一、上年年末余额',type:'account',note:null,cells:{p1:cell('pm','4','prior',false)}}]}},0,ix,d);
`,context);
const [html,fold,equity]=vm.runInContext('[html,fold,equity]',context);
assert(html.includes('data-cell="c1"'));
assert(!html.includes('data-cell="p1"'));
assert(html.includes('amount-static'));
assert(html.includes('注释1'));
assert(/<tr class="[^"]*folded-row[^"]*" hidden/.test(html));
assert(fold.includes('显示全部原表行（已折叠 12 行空值科目）'));
assert(!html.includes('归并'));
assert(!equity.includes('比较期矩阵'));
assert(!equity.includes('<details'));
assert(equity.includes('colspan="1"'));
assert(!equity.includes('归并此格'));
"""
    subprocess.run([node, '-e', script], cwd=ROOT, check=True, capture_output=True, text=True)


def supplement_manifest():
    return {'statements': [{'scope': 'consolidated', 'kind': 'cash_flow_supplement',
                            'source': 'manual', 'core_pages': [10], 'buffered_pages': []}],
            'user_page_config': {}}


def note_rows():
    return [['项目', '本期金额', '计入当期非经常性损益的金额'],
            ['营业外收入', 5, 5], ['营业外支出', 2, 2]]


def supplement_rows():
    return [['项目', '本期金额', '上期金额'], ['净利润', 40, 30], ['固定资产折旧', 10, 10],
            ['经营活动产生的现金流量净额', 50, 40]]


def test_manual_supplement_page_excludes_earlier_note_tables():
    note = block(note_rows(), 10)
    supplement = block(supplement_rows(), 10)
    report = FinancialReport(markdown_file='synthetic', expected_scopes=[Scope.CONSOLIDATED])
    assemble_fragments(report, [text('（五）营业外收支明细表', 10), note,
                                text('（1）现金流量表补充资料 单位：元', 10), supplement],
                       supplement_manifest(), '')
    assert len(report.statements) == 1 and report.statements[0].kind == StatementKind.CASH_FLOW_SUPPLEMENT
    assert {row.subject_normalized for row in report.statements[0].rows} >= {'净利润', '固定资产折旧'}
    retained = next(item for item in report.excluded_tables if item.raw_table_html == note.table_html)
    assert retained.raw_cells == [list(row) for row in note.matrix]
    assert '补充资料' not in retained.reason or '未' in retained.reason
    assert not any(issue.code == 'SUPPLEMENT_CORE_PAGE_UNRESOLVED'
                   for issue in report.structural_diagnostics)


def test_selected_supplement_page_without_valid_table_only_warns():
    note = block(note_rows(), 10)
    report = FinancialReport(markdown_file='synthetic', expected_scopes=[Scope.CONSOLIDATED])
    assemble_fragments(report, [text('（五）营业外收支明细表', 10), note], supplement_manifest(), '')
    assert not report.statements
    assert report.excluded_tables and report.excluded_tables[0].raw_table_html == note.table_html
    assert any(issue.code == 'SUPPLEMENT_CORE_PAGE_UNRESOLVED'
               and issue.severity == 'warning' for issue in report.structural_diagnostics)
