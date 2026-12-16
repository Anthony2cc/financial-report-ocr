"""Common note footers and full-document continuations stay structural."""
from html import escape

import pytest

from src.logical_tables import assemble_logical_tables
from src.md_assembly import assemble_fragments
from src.md_parser import Block, _resolve_statement_context_periods
from src.schema import FinancialReport, Scope, SourceLocation, StatementKind
from src.validation_scope import column_period_confirmed


def _table(rows, page):
    html = '<table>' + ''.join(
        '<tr>' + ''.join('<td>' + escape(str(value)) + '</td>' for value in row) + '</tr>'
        for row in rows) + '</table>'
    block = Block('', SourceLocation(original_pdf_page_no=page, sub_pdf_page_no=page), html)
    block.text = block.table_view.text
    return block


def _text(value, page):
    return Block(value, SourceLocation(original_pdf_page_no=page, sub_pdf_page_no=page))


def _assemble(blocks, *, full_document=True):
    report = FinancialReport(markdown_file='synthetic', expected_scopes=[Scope.STANDALONE])
    assemble_fragments(report, blocks, {'full_document': True} if full_document else {}, '')
    assemble_logical_tables(report)
    _resolve_statement_context_periods(report, blocks)
    return report


@pytest.mark.parametrize('footer', [
    '载于第10页至第35页的财务报表附注是本财务报表的组成部分',
    '后附财务报表附注为本财务报表的组成部分',
    '详见财务报表附注',
])
@pytest.mark.parametrize('heading', [None, '单体利润表'])
def test_standard_statement_note_footer_does_not_start_note_boundary(footer, heading):
    table = _table([
        ['项目', '本年金额', '上年金额'], ['营业收入', 200, 180],
        ['营业成本', 150, 140], ['营业利润', 50, 40],
        ['利润总额', 50, 40], ['净利润', 40, 30],
    ], 9)
    blocks = ([_text(heading, 9)] if heading else []) + [_text(footer, 9), table]
    report = _assemble(blocks)
    assert len(report.statements) == 1
    assert report.statements[0].kind == StatementKind.INCOME_STATEMENT
    assert report.statements[0].original_pdf_pages == [9]
    assert not report.excluded_tables


def test_real_note_section_still_blocks_titleless_statement_signature():
    table = _table([
        ['项目', '本年金额', '上年金额'], ['营业收入', 200, 180],
        ['营业成本', 150, 140], ['营业利润', 50, 40],
        ['利润总额', 50, 40], ['净利润', 40, 30],
    ], 10)
    report = _assemble([_text('财务报表附注\n（二）利润表项目说明', 10), table])
    assert not report.statements
    assert report.excluded_tables[0].raw_table_html == table.table_html


def test_full_document_links_unterminated_supplement_using_repeated_header():
    first = _table([
        ['项目', '2025年度', '2024年度'],
        ['净利润', 40, 30], ['资产减值准备', 2, 1],
    ], 31)
    continuation = _table([
        ['补充资料', '本期发生额', '上期发生额'],
        ['固定资产折旧', 5, 4], ['经营活动产生的现金流量净额', 47, 35],
    ], 32)
    report = _assemble([
        _text('单体现金流量表补充资料', 31), first, continuation,
    ])

    assert len(report.statements) == 2
    previous, current = report.statements
    assert previous.kind == current.kind == StatementKind.CASH_FLOW_SUPPLEMENT
    assert current.continuation_of == previous.statement_id
    assert current.original_pdf_pages == [32]
    assert any(row.subject_normalized == '固定资产折旧' for row in current.rows)
    assert any(row.subject_normalized == '经营活动产生的现金流量净额' for row in current.rows)
    assert current.columns[0].period == '2025'
    assert not current.columns[0].period_inferred
    assert column_period_confirmed(report, current, current.columns[0])


def test_full_document_links_supplement_after_non_cash_section_to_cash_change_end():
    first = _table([
        ['补充资料', '本期发生额', '上期发生额'],
        ['净利润', 40, 30], ['经营活动产生的现金流量净额', 47, 35],
        ['2.不涉及现金收支的重大投资和筹资活动:', '', ''],
        ['债务转为资本', 5, 4],
    ], 18)
    continuation = _table([
        ['补充资料', '本期发生额', '上期发生额'],
        ['一年内到期的可转换公司债券', 6, 5],
        ['3.现金及现金等价物净变动情况:', '', ''],
        ['现金的期末余额', 140, 120],
        ['减:现金的期初余额', 90, 70],
        ['现金及现金等价物净增加额', 50, 50],
    ], 19)
    report = _assemble([
        _text('单体现金流量表补充资料', 18), first, continuation,
    ])

    assert len(report.statements) == 2
    previous, current = report.statements
    assert previous.kind == current.kind == StatementKind.CASH_FLOW_SUPPLEMENT
    assert current.continuation_of == previous.statement_id
    assert current.original_pdf_pages == [19]
    assert any(row.subject_normalized == '现金的期末余额' for row in current.rows)
    assert any(row.subject_normalized == '现金及现金等价物净增加额' for row in current.rows)
    assert previous.terminal_observed is False
    assert current.terminal_observed is True


@pytest.mark.parametrize('full_document', [True, False])
@pytest.mark.parametrize('page_offset', [0, 1])
def test_supplement_context_cannot_admit_unrelated_table_with_matching_period_columns(full_document, page_offset):
    first = _table([
        ['项目', '2028年度', '2027年度'],
        ['净利润', 40, 30], ['固定资产折旧', 5, 4],
        ['经营活动产生的现金流量净额', 45, 34],
    ], 12)
    unrelated = _table([
        ['项目', '本期发生额', '上期发生额'],
        ['担保手续费', 100, 90], ['咨询服务费', 50, 40],
    ], 12 + page_offset)

    report = _assemble([_text('单体现金流量表补充资料', 12), first, unrelated],
                       full_document=full_document)

    assert len(report.statements) == 1
    assert report.statements[0].raw_table_html == first.table_html
    assert any(item.raw_table_html == unrelated.table_html for item in report.excluded_tables)


@pytest.mark.parametrize('subject', [
    '固定资产折旧', '经营性应收项目的减少', '债务转为资本',
    '一年内到期的可转换公司债券', '融资租入固定资产',
    '经营活动产生的现金流量净额', '现金的期末余额',
])
def test_titleless_supplement_continuation_retains_specific_standard_row(subject):
    first = _table([
        ['项目', '2028年度', '2027年度'],
        ['净利润', 40, 30], ['资产减值准备', 2, 1],
    ], 16)
    continuation = _table([
        ['项目', '本期发生额', '上期发生额'], [subject, 5, 4],
    ], 17)

    report = _assemble([_text('单体现金流量表补充资料', 16), first, continuation])

    assert len(report.statements) == 2
    previous, current = report.statements
    assert current.continuation_of == previous.statement_id
    assert current.columns[0].period == '2028'
    assert not current.columns[0].period_inferred
    assert column_period_confirmed(report, current, current.columns[0])


@pytest.mark.parametrize('heading', [
    '3.现金及现金等价物净变动情况:', '3.现金及现金等价物净变动情况',
])
def test_cash_change_section_caption_cannot_terminate_supplement(heading):
    first = _table([
        ['补充资料', '2028年度', '2027年度'],
        ['净利润', 40, 30], ['经营活动产生的现金流量净额', 45, 34],
        [heading, '', ''], ['现金的期末余额', 140, 120],
    ], 22)
    continuation = _table([
        ['补充资料', '本期发生额', '上期发生额'],
        ['减:现金的期初余额', 90, 70],
        ['现金及现金等价物净增加额', 50, 50],
    ], 23)

    report = _assemble([_text('单体现金流量表补充资料', 22), first, continuation])

    assert len(report.statements) == 2
    previous, current = report.statements
    assert previous.terminal_observed is False
    assert current.terminal_observed is True
    assert current.continuation_of == previous.statement_id
    assert column_period_confirmed(report, current, current.columns[0])


@pytest.mark.parametrize('amount, expected_terminal', [
    ('-', True), ('—', True), ('', False), ('  ', False),
])
def test_cash_change_terminal_distinguishes_dash_amounts_from_empty_cells(amount, expected_terminal):
    table = _table([
        ['补充资料', '2028年度', '2027年度'],
        ['净利润', 40, 30], ['经营活动产生的现金流量净额', 45, 34],
        ['3.现金及现金等价物净变动情况:', '', ''],
        ['现金的期末余额', 140, 120],
        ['减:现金的期初余额', 140, 120],
        ['现金及现金等价物净增加额', amount, amount],
    ], 24)

    report = _assemble([_text('单体现金流量表补充资料', 24), table])

    assert len(report.statements) == 1
    fragment = report.statements[0]
    assert fragment.terminal_observed is expected_terminal
    closing_row = next(row for row in fragment.rows
                       if row.subject_normalized == '现金及现金等价物净增加额')
    assert not closing_row.is_section
    assert all(cell.value is None for cell in closing_row.cells)
    assert {cell.missing_reason for cell in closing_row.cells} == {
        'dash' if expected_terminal else 'blank'}


def test_unrelated_note_columns_cannot_be_admitted_as_supplement_continuation():
    first = _table([
        ['项目', '2025年度', '2024年度'],
        ['净利润', 40, 30], ['资产减值准备', 2, 1],
    ], 41)
    unrelated = _table([
        ['补充资料', '本期发生额', '上期发生额', '关联方'],
        ['固定资产折旧', 5, 4, 1], ['经营活动产生的现金流量净额', 47, 35, 2],
    ], 42)
    report = _assemble([_text('单体现金流量表补充资料', 41), first, unrelated])
    assert len(report.statements) == 1
    assert report.statements[0].original_pdf_pages == [41]
    assert any(item.raw_table_html == unrelated.table_html for item in report.excluded_tables)


@pytest.mark.parametrize('full_document', [True, False])
@pytest.mark.parametrize('header', ['非经常性损益', '关联方', '账龄'])
def test_unrelated_column_cannot_inherit_stale_supplement_context(full_document, header):
    first = _table([
        ['项目', '2025年度', '2024年度'],
        ['净利润', 40, 30], ['固定资产折旧', 5, 4],
    ], 6)
    unrelated = _table([
        ['项目', header, '上期发生额'],
        ['资产减值准备', 1, 2], ['财务费用', 2, 3], ['投资损失', 3, 4],
    ], 7)
    report = _assemble([_text('单体现金流量表补充资料', 6), first, unrelated],
                       full_document=full_document)
    assert len(report.statements) == 1
    assert report.statements[0].raw_table_html == first.table_html
    assert any(item.raw_table_html == unrelated.table_html for item in report.excluded_tables)


@pytest.mark.parametrize('full_document', [True, False])
@pytest.mark.parametrize('heading', ['非经常性损益', '关联方及关联交易', '（三）固定资产'])
def test_intervening_note_heading_breaks_supplement_continuation(full_document, heading):
    first = _table([
        ['项目', '2025年度', '2024年度'],
        ['净利润', 40, 30], ['固定资产折旧', 5, 4],
    ], 14)
    unrelated = _table([
        ['补充资料', '本期发生额', '上期发生额'],
        ['资产减值准备', 1, 2], ['财务费用', 2, 3], ['投资损失', 3, 4],
    ], 15)
    report = _assemble([_text('单体现金流量表补充资料', 14), first,
                        _text(heading, 15), unrelated], full_document=full_document)
    assert len(report.statements) == 1
    assert any(item.raw_table_html == unrelated.table_html for item in report.excluded_tables)
