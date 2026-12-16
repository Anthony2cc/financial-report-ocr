"""Cash composition is excluded before amounts, without losing cash changes."""
from src.md_parser import Block, _parse_table
from src.md_assembly import assemble_fragments
from src.logical_tables import assemble_logical_tables
from src.schema import AmountUnit, FinancialReport, Scope, SourceLocation, StatementKind
from src.semantic_validation import validate_semantics
from src.supplement_filter import filter_cash_composition_rows, is_pure_cash_composition


def table(labels, *, malformed=False):
    header = '<tr><td>项目</td><td>2025年本年金额</td><td>2024年上年金额</td></tr>'
    body = ''.join('<tr><td>' + label + '</td><td>10.00</td><td>8.00</td></tr>' for label in labels)
    if malformed:
        body += '<tr><td rowspan="70" colspan="20">损坏的组成表</td></tr>' + '<tr><td></td></tr>' * 20
    return '<table>' + header + body + '</table>'


def block(html, page):
    return Block('', SourceLocation(original_pdf_page_no=page, sub_pdf_page_no=page), html)


def parse(html):
    return _parse_table(block(html, 1), StatementKind.CASH_FLOW_SUPPLEMENT,
        Scope.STANDALONE, '现金流量表补充资料', AmountUnit.YUAN, '元', 1)


def assemble(items):
    report = FinancialReport(markdown_file='synthetic')
    pages = sorted({item.source.original_pdf_page_no for item in items})
    manifest = {'statements': [{'kind': 'cash_flow_supplement', 'scope': 'standalone',
        'core_pages': pages, 'buffered_pages': pages}]}
    for item in items:
        if item.table_html:
            item.text = item.table_view.text
    assemble_fragments(report, items, manifest, '单位：元')
    assemble_logical_tables(report)
    return report


COMPOSITION = ['现金及现金等价物的构成', '一、现金', '其中：库存现金',
               '可随时用于支付的银行存款', '二、现金等价物', '三、期末现金及现金等价物余额']
CASH_CHANGE = ['现金及现金等价物净变动情况', '现金的期末余额', '减：现金的期初余额',
               '加：现金等价物的期末余额', '减：现金等价物的期初余额', '现金及现金等价物净增加额']
INDIRECT = ['将净利润调节为经营活动现金流量', '净利润', '固定资产折旧', '经营活动产生的现金流量净额']
NON_CASH = ['不涉及现金收支的重大投资和筹资活动', '债务转为资本']


def test_pure_composition_excluded_with_or_without_caption():
    for labels in (COMPOSITION, COMPOSITION[1:]):
        html = table(labels)
        assert is_pure_cash_composition(html)
        assert parse(html) is None
    # Similar words from cash changes never trigger the composition exclusion.
    assert not is_pure_cash_composition(table(CASH_CHANGE))
    assert [r.subject_raw for r in parse(table(CASH_CHANGE)).rows] == CASH_CHANGE


def test_mixed_composition_rows_never_become_amounts_and_keep_source_positions(monkeypatch):
    from src import md_parser
    labels = INDIRECT + COMPOSITION + NON_CASH + CASH_CHANGE
    html = table(labels)
    # A distinctive invalid amount exists only inside the excluded region.
    html = html.replace('<td>一、现金</td><td>10.00</td>', '<td>一、现金</td><td>EXCLUDED</td>')
    original = md_parser.parse_amount
    def amount(text):
        assert text != 'EXCLUDED'
        return original(text)
    monkeypatch.setattr(md_parser, 'parse_amount', amount)
    result = parse(html)
    assert [r.subject_raw for r in result.rows] == INDIRECT + NON_CASH + CASH_CHANGE
    assert result.raw_table_html == html
    cash = next(row for row in result.rows if row.subject_raw == '现金的期末余额')
    assert cash.cells[0].source.table_row_index == labels.index('现金的期末余额') + 1
    report = assemble([block(html, 1)])
    assert {s.subtable_type for s in report.logical_statements[0].subtables} == {'indirect_reconciliation', 'non_cash', 'cash_change'}
    assert all(not key.endswith('/cash_composition') for key in report.expected_subtable_keys)
    assert not validate_semantics(report)


def test_damaged_standalone_composition_does_not_block_other_supplements():
    report = assemble([block(table(INDIRECT + NON_CASH + CASH_CHANGE), 1),
                       block(table(COMPOSITION, malformed=True), 2)])
    assert len(report.statements) == 1
    assert not report.structural_diagnostics
    assert not validate_semantics(report)
    assert any('现金构成' in e.reason for e in report.excluded_tables)


def test_composition_cross_page_continuation_stops_at_new_cash_change():
    first = block(table(INDIRECT + COMPOSITION[:3]), 1)
    second = block(table(COMPOSITION[3:]), 2)
    third = block(table(CASH_CHANGE), 3)
    report = assemble([first, second, third])
    assert len(report.statements) == 2
    assert [r.subject_raw for r in report.statements[0].rows] == INDIRECT
    assert [r.subject_raw for r in report.statements[1].rows] == CASH_CHANGE
    assert not report.structural_diagnostics
    assert not validate_semantics(report)


def test_external_composition_title_excludes_broken_table_but_not_same_page_cash_change():
    title = Block('现金及现金等价物的构成', SourceLocation(original_pdf_page_no=2, sub_pdf_page_no=2))
    broken = '<table><tr><td rowspan="20" colspan="8">项目</td><td></td></tr>' + '<tr><td></td></tr>' * 19 + '</table>'
    assert is_pure_cash_composition(broken, title.text)
    report = assemble([block(table(INDIRECT), 1), title, block(broken, 2), block(table(CASH_CHANGE), 2)])
    assert len(report.statements) == 2
    assert [r.subject_raw for r in report.statements[1].rows] == CASH_CHANGE
    assert not report.structural_diagnostics


def test_malformed_composition_tail_cannot_change_retained_period_columns():
    html = table(INDIRECT + COMPOSITION, malformed=True)
    result = parse(html)
    assert len(result.columns) == 2
    assert [r.subject_raw for r in result.rows] == INDIRECT
    assert [c.period for c in result.columns] == ['2025', '2024']
    assert not is_pure_cash_composition(html)


def test_engulfed_excluded_composition_row_cannot_veto_retained_rows():
    # The ignored region spans most of this mixed table. The retained cash
    # supplement begins afterwards with its own undamaged column heading.
    retained = table(INDIRECT + ['调整项目%d' % i for i in range(8)])
    html = ('<table><tr><td rowspan="50" colspan="8">项目</td></tr>' + '<tr></tr>' * 49
            + retained.removeprefix('<table>').removesuffix('</table>') + '</table>')
    source = block(html, 1)
    result = _parse_table(source, StatementKind.CASH_FLOW_SUPPLEMENT, Scope.STANDALONE,
        '补充资料', AmountUnit.YUAN, '元', 1, retained_matrix_rows=tuple(range(50, len(source.table_view.rows))))
    assert result is not None
    assert result.rows[0].subject_normalized == '将净利润调节为经营活动现金流量'
    assert result.rows[0].cells[0].source.table_row_index == 51


def test_filter_only_uses_positive_composition_evidence():
    result = filter_cash_composition_rows([['现金的期末余额'], ['现金等价物的期末余额'], ['现金及现金等价物净增加额']])
    assert result.excluded_indices == () and result.tail_subtype == 'cash_change'
    result = filter_cash_composition_rows([['库存现金'], ['other ambiguous row']])
    assert result.excluded_indices == ()


def test_lettered_cash_composition_is_excluded_but_cash_change_is_retained():
    composition = filter_cash_composition_rows([
        ['(c) 现金'], ['库存现金'], ['可随时用于支付的银行存款'],
    ])
    assert composition.excluded_indices == (0, 1, 2)
    assert composition.pure_composition

    change = filter_cash_composition_rows([
        ['(b) 现金净变动情况'], ['现金的净增加额'],
    ])
    assert change.excluded_indices == ()
    assert change.first_subtype == 'cash_change'
    assert change.tail_subtype == 'cash_change'
