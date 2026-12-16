"""Primary-statement detection must not absorb independent note disclosures."""
from html import escape

import pytest

from src.logical_tables import assemble_logical_tables
from src.md_assembly import assemble_fragments
from src.md_parser import Block
from src.schema import FinancialReport, Scope, SourceLocation, StatementKind
from src.table_signatures import main_table_signatures


def block(rows, page):
    html = '<table>' + ''.join('<tr>' + ''.join('<td>' + escape(str(c)) + '</td>' for c in row)
                              + '</tr>' for row in rows) + '</table>'
    result = Block('', SourceLocation(original_pdf_page_no=page, sub_pdf_page_no=page), html)
    result.text = result.table_view.text
    return result


def text(value, page):
    return Block(value, SourceLocation(original_pdf_page_no=page, sub_pdf_page_no=page))


def assemble(blocks, mode='full'):
    pages = sorted({b.source.original_pdf_page_no for b in blocks})
    manifest = {'full_document': True} if mode == 'full' else {
        'statements': [{'scope': 'standalone', 'kind': kind, 'source': 'manual_group',
                        'core_pages': pages, 'buffered_pages': pages} for kind in (
            'balance_sheet', 'income_statement', 'cash_flow', 'equity_changes')],
        'user_page_config': {'individual_scope': True}}
    report = FinancialReport(markdown_file='synthetic', expected_scopes=[Scope.STANDALONE])
    assemble_fragments(report, blocks, manifest, '金额单位：元')
    assemble_logical_tables(report)
    return report


def primary_rows():
    return [['项目', '附注', '本年金额', '上年金额'], ['营业收入', '', 200, 180],
            ['营业成本', '', 150, 140], ['营业利润', '', 50, 40],
            ['利润总额', '', 50, 40], ['净利润', '', 40, 30]]


def segment_rows(names=('产品甲', '产品乙'), with_segment_label=True):
    return [['项目', *names, '抵销', '合计'], ['营业收入', 80, 120, 0, 200],
            ['分部间交易收入' if with_segment_label else '对外交易收入', 0, 0, 0, 0],
            ['利润总额', 20, 30, 0, 50], ['净利润', 16, 24, 0, 40],
            ['资产总额', 90, 110, 0, 200], ['负债总额', 40, 50, 0, 90]]


@pytest.mark.parametrize('mode', ['full', 'group'])
@pytest.mark.parametrize('page', [3, 27])
@pytest.mark.parametrize('note_title', ['', '（六）分部信息', '财务报表附注\n（二）经营分部', '财务报告附注\n利润表项目说明'])
def test_segment_notes_are_retained_without_merging_into_primary(mode, page, note_title):
    main = block(primary_rows(), 1)
    note = block(segment_rows(), page)
    report = assemble([text('单体利润表 单位：元', 1), main, text(note_title, page), note], mode)
    income = [f for f in report.statements if f.kind == StatementKind.INCOME_STATEMENT]
    assert len(income) == 1 and income[0].original_pdf_pages == [1]
    retained = next(t for t in report.excluded_tables if t.raw_table_html == note.table_html)
    assert '分部' in retained.reason
    assert retained.source.original_pdf_page_no == page
    assert retained.raw_cells == [list(r) for r in note.matrix]
    assert len(report.logical_statements[0].fragment_ids) == 1


@pytest.mark.parametrize('names', [('甲地区', '乙地区'), ('制造业务', '服务业务'), ('业务一', '业务二')])
@pytest.mark.parametrize('with_segment_label', [True, False])
def test_segment_axis_blocks_false_signature_without_fixed_names(names, with_segment_label):
    assert StatementKind.INCOME_STATEMENT not in main_table_signatures(segment_rows(names, with_segment_label))


def test_multirow_segment_header_and_period_labels_remain_note():
    rows = [['项目', '北区', '北区', '南区', '南区', '合计', '合计'],
            ['项目', '本年', '上年', '本年', '上年', '本年', '上年'],
            ['营业收入', 80, 70, 120, 110, 200, 180],
            ['分部间收入', 10, 9, 20, 18, 30, 27],
            ['利润总额', 20, 15, 30, 25, 50, 40], ['净利润', 16, 12, 24, 18, 40, 30]]
    note = block(rows, 12)
    assert not main_table_signatures(note.matrix)
    report = assemble([note])
    assert not report.statements and report.excluded_tables


@pytest.mark.parametrize('heading', ['财务报表附注\n（十）主要财务指标', '（五）利润表项目说明'])
def test_row_signature_alone_does_not_override_explicit_note_context(heading):
    note = block(primary_rows(), 4)
    report = assemble([text(heading, 4), note])
    assert not report.statements
    assert report.excluded_tables[0].raw_table_html == note.table_html


def test_titleless_primary_with_note_reference_column_still_identifies():
    report = assemble([block(primary_rows(), 5)])
    assert len(report.statements) == 1
    assert report.statements[0].kind == StatementKind.INCOME_STATEMENT


def test_explicit_primary_title_after_note_text_is_not_vetoed():
    report = assemble([text('一、财务报表附注\n单体利润表 单位：元', 7), block(primary_rows(), 7)])
    assert len(report.statements) == 1


def test_consolidated_parent_columns_are_not_segment_note_evidence():
    rows = [['项目', '合并', '合并', '母公司', '母公司'],
            ['项目', '本年金额', '上年金额', '本年金额', '上年金额'],
            ['营业收入', 200, 180, 120, 110], ['营业利润', 50, 40, 30, 25],
            ['利润总额', 50, 40, 30, 25], ['净利润', 40, 30, 25, 20]]
    assert StatementKind.INCOME_STATEMENT in main_table_signatures(rows)


def test_cash_flow_supplement_inside_notes_stays_recognized():
    rows = [['项目', '本年金额', '上年金额'], ['将净利润调节为经营活动现金流量', '', ''],
            ['净利润', 40, 30], ['固定资产折旧', 10, 10], ['经营活动产生的现金流量净额', 50, 40]]
    report = assemble([text('财务报表附注\n（十二）现金流量表补充资料', 15), block(rows, 15)])
    assert len(report.statements) == 1
    assert report.statements[0].kind == StatementKind.CASH_FLOW_SUPPLEMENT


def test_note_on_same_page_does_not_absorb_or_delete_explicit_primary():
    note = block(segment_rows(), 6)
    main = block(primary_rows(), 6)
    report = assemble([text('（七）分部信息', 6), note, text('单体利润表', 6), main])
    assert len(report.statements) == 1
    assert report.statements[0].raw_table_html == main.table_html
    assert report.excluded_tables[0].raw_table_html == note.table_html
