"""Exact physical slicing and one automatically classified non-group report."""
import json

import fitz
import pytest

from src.expectations import MAIN_KINDS, derive_expectations
from src.md_parser import Block, parse_document
from src.md_assembly import assemble_fragments
from src.pdf_processor import process_pdf, has_complete_manual_page_config, PDFSelectionError
from src.schema import FinancialReport, Scope, SourceLocation
from webapp.app import UploadConfig
from test_grouped_main_pages import financial_table


def pdf(path, pages=90, supplement=None):
    with fitz.open() as document:
        for number in range(1, pages + 1):
            page = document.new_page()
            if supplement == number:
                page.insert_text((40, 60), '现金流量表补充资料\n将净利润调节为经营活动现金流量\n净利润 100.00\n资产减值准备 20.00\n固定资产折旧 10.00\n经营活动产生的现金流量净额 130.00',
                                 fontname='china-s', fontsize=12)
        document.save(path)


def fail_probe(*args):
    pytest.fail('manual main-page selection must never run local OCR')


def test_manual_ranges_are_exact_even_with_large_buffer_arguments(tmp_path):
    source = tmp_path/'source.pdf'; pdf(source)
    config = UploadConfig(primary_scope='consolidated', main_pages={'consolidated':'7-11'},
                          pages={'consolidated':{'cash_flow_supplement':'80'}}).engine_config(90)
    assert has_complete_manual_page_config(config)
    selection = process_pdf(source, tmp_path/'out', config, probe=fail_probe,
                            main_buffer_before=6, main_buffer_after=6, supplement_buffer=8)
    assert selection.manifest['selected_original_pages'] == list(range(1, 12)) + [80]
    assert selection.manifest['audit_pages'] == list(range(1, 7))
    assert selection.page_map == {str(i): page for i, page in enumerate(list(range(1, 12)) + [80], 1)}
    assert all(s['core_pages'] == s['buffered_pages'] for s in selection.manifest['statements'])
    assert selection.manifest['manual_selection_fast_path']
    with fitz.open(selection.merged_pdf_path) as sliced:
        assert len(sliced) == 12


@pytest.mark.parametrize('first,last', [(1, 4), (25, 28)])
def test_entire_preamble_included_without_first_five_page_cap(tmp_path, first, last):
    source = tmp_path/'source.pdf'; pdf(source, 35)
    config = UploadConfig(primary_scope='single', main_pages={'single':f'{first}-{last}'},
                          no_primary_supplement=True, audit_pages='1').engine_config(35)
    assert 'audit_pages' not in config
    config['audit_pages'] = '1'  # Legacy selector cannot truncate the new preamble.
    selection = process_pdf(source, tmp_path/'out', config, probe=fail_probe)
    assert selection.manifest['selected_original_pages'] == list(range(1, last + 1))
    assert selection.manifest['audit_pages'] == list(range(1, first))


def test_blank_supplement_on_scanned_pdf_never_invokes_probe(tmp_path):
    source = tmp_path/'source.pdf'; pdf(source)
    config = UploadConfig(primary_scope='auto', main_pages={'auto':'7-11'}).engine_config(90)
    selected = process_pdf(source, tmp_path/'out', config, probe=fail_probe)
    assert selected.manifest['selected_original_pages'] == list(range(1, 12))
    assert selected.manifest['probed_pages'] == []


def test_native_supplement_after_main_is_found_without_local_ocr(tmp_path):
    source = tmp_path/'source.pdf'; pdf(source, supplement=80)
    config = UploadConfig(primary_scope='consolidated', main_pages={'consolidated':'7-11'}).engine_config(90)
    selected = process_pdf(source, tmp_path/'out', config, probe=fail_probe, supplement_buffer=0)
    assert selected.manifest['selected_original_pages'] == list(range(1, 12)) + [80]
    assert any(item['source'] == 'native_text' and item['core_pages'] == [80]
               for item in selected.manifest['statements'])
    assert selected.manifest['probed_pages'] == []


def test_parent_blank_supplement_does_not_borrow_consolidated_native_note(tmp_path):
    source = tmp_path/'source.pdf'; pdf(source, supplement=80)
    config = UploadConfig(primary_scope='consolidated', include_parent=True,
                          main_pages={'consolidated':'7-11', 'parent':'12-16'},
                          pages={'consolidated':{'cash_flow_supplement':'80'}}).engine_config(90)
    selected = process_pdf(source, tmp_path/'out', config, probe=fail_probe, supplement_buffer=0)
    assert not any(item['scope'] == 'parent' and item['kind'] == 'cash_flow_supplement'
                   for item in selected.manifest['statements'])


def test_auto_no_supplement_is_honoured_and_no_main_still_sends_whole_pdf(tmp_path):
    source = tmp_path/'source.pdf'; pdf(source, supplement=80)
    config = UploadConfig(primary_scope='auto', main_pages={'auto':'7-11'}, no_primary_supplement=True).engine_config(90)
    assert set(config['no_cash_flow_supplement_scopes']) == {'consolidated', 'parent', 'standalone'}
    assert has_complete_manual_page_config(config)
    assert process_pdf(source, tmp_path/'out', config, probe=fail_probe).manifest['selected_original_pages'] == list(range(1, 12))
    full = process_pdf(source, tmp_path/'full', UploadConfig(no_primary_supplement=True).engine_config(90), probe=fail_probe)
    assert full.manifest['selected_original_pages'] == list(range(1, 91))
    assert full.merged_pdf_path == source.resolve()


@pytest.mark.parametrize('spec', ['11-7', 'x', '0', '-1', '1.5', '7-999999999999'])
def test_bad_page_ranges_are_rejected_before_enumeration(spec):
    with pytest.raises(PDFSelectionError):
        UploadConfig(main_pages={'auto':spec}).engine_config(90)


@pytest.mark.parametrize('old_scope', ['single', 'parent', 'individual', 'standalone'])
def test_legacy_single_choices_normalize_and_preserve_page_ranges(old_scope):
    upload = UploadConfig(primary_scope=old_scope, main_pages={old_scope:'7-11'},
                          pages={old_scope:{'cash_flow_supplement':'80'}})
    assert upload.primary_scope == 'single'
    engine = upload.engine_config(90)
    assert engine['single_scope'] is True
    assert engine['main_pages'] == {'standalone':'7-11'}
    assert engine['standalone']['cash_flow_supplement'] == '80'
    assert derive_expectations(engine)['expected_scopes'] == ['standalone']
    assert derive_expectations(engine, '我们审计了母公司财务报表，包括母公司资产负债表、利润表和现金流量表。')['expected_scopes'] == ['parent']


@pytest.mark.parametrize('prefix,expected', [
    ('母公司', 'parent'), ('本公司', 'standalone'), ('公司', 'standalone'),
    ('', 'standalone'), ('单体', 'standalone'), ('个别', 'standalone'),
])
def test_single_mode_accepts_all_nonconsolidated_heading_variants(prefix, expected):
    config = UploadConfig(primary_scope='single', main_pages={'single':'3-6'}).engine_config(10)
    blocks = []
    for page, (kind, label) in enumerate(zip(MAIN_KINDS, ['资产负债表','利润表','现金流量表','所有者权益变动表']), 3):
        title = prefix + label
        body = financial_table(title, kind)
        block = Block(title, SourceLocation(original_pdf_page_no=page), body)
        blocks.append(block)
    manifest = {'user_page_config':config, 'statements':[{'scope':'standalone', 'kind':kind,
                'core_pages':[3,4,5,6], 'buffered_pages':[3,4,5,6], 'source':'manual_group'} for kind in MAIN_KINDS]}
    report = FinancialReport(markdown_file='test')
    assemble_fragments(report, blocks, manifest, '单位：元')
    assert report.coverage() == {expected:list(MAIN_KINDS)}
    assert [scope.value for scope in report.expected_scopes] == [expected]
    assert not any(issue.code in ('SCOPE_TITLE_CONFLICT','SCOPE_CONTENT_CONFLICT') for issue in report.structural_diagnostics)
    assert all(cell.scope.value == expected for f in report.statements for row in f.rows for cell in row.cells)


@pytest.mark.parametrize('label,scope', [('母公司', 'parent'), ('公司', 'standalone')])
def test_single_mode_extracts_only_nonconsolidated_columns_from_a_combined_table(label, scope):
    html = f'''<table><tr><td rowspan="2">项目</td><td colspan="2">合并</td><td colspan="2">{label}</td></tr>
    <tr><td>期末余额</td><td>期初余额</td><td>期末余额</td><td>期初余额</td></tr>
    <tr><td>货币资金</td><td>100</td><td>90</td><td>20</td><td>15</td></tr>
    <tr><td>资产总计</td><td>100</td><td>90</td><td>20</td><td>15</td></tr></table>'''
    block = Block(f'合并及{label}资产负债表', SourceLocation(original_pdf_page_no=3), html)
    config = UploadConfig(primary_scope='single').engine_config(10)
    report = FinancialReport(markdown_file='test')
    assemble_fragments(report, [block], {'full_document':True, 'user_page_config':config}, '单位：元')
    assert report.coverage() == {scope:['balance_sheet']}
    assert len(report.statements) == 1
    fragment = report.statements[0]
    assert all(column.scope.value == scope for column in fragment.columns)
    assert fragment.raw_table_html == html
    assert [cell.value for cell in fragment.rows[0].cells] == [20,15]
    assert [cell.source.table_column_index for cell in fragment.rows[0].cells] == [3,4]


def test_parent_references_in_notes_do_not_reclassify_single_report():
    main = Block('公司资产负债表', SourceLocation(original_pdf_page_no=3),
                 financial_table('公司资产负债表', 'balance_sheet'))
    note = Block('关联方资料：参见母公司资产负债表披露', SourceLocation(original_pdf_page_no=8),
                 '<table><tr><td>关联方</td><td>关系</td><td>余额</td></tr>'
                 '<tr><td>控股股东</td><td>母公司</td><td>10</td></tr></table>')
    report = FinancialReport(markdown_file='test')
    config = UploadConfig(primary_scope='single').engine_config(10)
    assemble_fragments(report, [main, note], {'full_document':True, 'user_page_config':config}, '单位：元')
    assert report.expected_scopes == [Scope.STANDALONE]
    assert {fragment.scope for fragment in report.statements} == {Scope.STANDALONE}


def test_single_mode_keeps_only_parent_equity_column_group():
    html = '''<table><tr><td rowspan="3">项目</td><td colspan="2">合并</td><td colspan="2">母公司</td></tr>
    <tr><td colspan="2">2025年度</td><td colspan="2">2025年度</td></tr>
    <tr><td>实收资本</td><td>所有者权益合计</td><td>实收资本</td><td>所有者权益合计</td></tr>
    <tr><td>一、上年年末余额</td><td>100</td><td>100</td><td>20</td><td>20</td></tr>
    <tr><td>三、本年增减变动金额</td><td>10</td><td>10</td><td>2</td><td>2</td></tr>
    <tr><td>四、本年年末余额</td><td>110</td><td>110</td><td>22</td><td>22</td></tr></table>'''
    block = Block('合并及母公司所有者权益变动表', SourceLocation(original_pdf_page_no=3), html)
    config = UploadConfig(primary_scope='single').engine_config(10)
    report = FinancialReport(markdown_file='test')
    assemble_fragments(report, [block], {'full_document':True, 'user_page_config':config}, '单位：元')
    assert report.coverage() == {'parent':['equity_changes']}
    fragment = report.statements[0]
    assert fragment.raw_table_html == html
    assert [cell.value for cell in fragment.rows[-1].cells] == [22,22]
    assert [cell.source.table_column_index for cell in fragment.rows[-1].cells] == [3,4]


def test_audit_parent_evidence_applies_to_plain_headings(tmp_path):
    markdown = tmp_path/'full.md'; pages = tmp_path/'page_map.json'; selection = tmp_path/'selection.json'
    markdown.write_text('我们审计了母公司财务报表，包括资产负债表。\n\n<!-- page: 1 -->\n资产负债表\n单位：元\n' + financial_table('资产负债表','balance_sheet'))
    pages.write_text('{"1":1}')
    selection.write_text(json.dumps({'full_document':True, 'user_page_config':UploadConfig(primary_scope='single').engine_config(1)}))
    report = parse_document(markdown, pages, selection_path=selection)
    assert report.statements and {f.scope for f in report.statements} == {Scope.PARENT}
    assert report.basic_info.scope_mode == 'parent_only'
    assert not any(item.code == 'SCOPE_TITLE_CONFLICT' for item in report.structural_diagnostics)
