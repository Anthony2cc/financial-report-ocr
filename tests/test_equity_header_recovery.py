"""Small header span errors need an independent, intact comparison page."""
from copy import deepcopy

from src.header_recovery import prove_equity_header_recovery
from src.logical_tables import assemble_logical_tables
from src.md_parser import Block, _parse_table, _recover_equity_headers
from src.schema import AmountUnit, FinancialReport, Scope, SourceLocation, StatementKind
from src.semantic_validation import validate_semantics


def table(*, damaged=False, prior=False, extra_body=False, different_component=False):
    body = ('<tr><td>一、上年年末余额</td><td>10</td><td>-</td><td>-</td><td>-</td><td>20</td><td>30</td></tr>'
            '<tr><td>四、本年年末余额</td><td>11</td><td>-</td><td>-</td><td>-</td><td>21</td><td>32</td>'
            + ('<td>999</td>' if extra_body else '') + '</tr></table>')
    header = ('<table><tr><td rowspan="3">项目</td><td colspan="6">'
              + ('2024年度上期金额' if prior else '2025年度本期金额')
              + '</td></tr><tr><td rowspan="2">实收资本</td><td colspan="'
              + ('2' if damaged else '3') + '">其他权益工具</td><td'
              + ('' if damaged else ' rowspan="2"') + '>资本公积</td>'
              '<td rowspan="2">所有者权益合计</td></tr><tr><td>优先股</td><td>永续债</td><td>其他</td></tr>')
    return (header + body).replace('资本公积', '专项储备') if different_component else header + body


def parsed(body, page):
    return _parse_table(Block(text='', source=SourceLocation(original_pdf_page_no=page), table_html=body),
                        StatementKind.EQUITY_CHANGES, Scope.STANDALONE, '所有者权益变动表', AmountUnit.YUAN, '元', page)


def test_unique_span_recovery_keeps_every_source_amount_and_coordinate():
    damaged, reference = table(damaged=True), table(prior=True)
    proof = prove_equity_header_recovery(damaged, reference)
    assert proof is not None
    assert proof['changes'] == [{'row': 1, 'cell': 1, 'attribute': 'colspan', 'before': 2, 'after': 3}]
    current, prior = parsed(damaged, 1), parsed(reference, 2)
    report = FinancialReport(markdown_file='synthetic', statements=[current, prior])
    original = [(c.raw_text, c.value, c.source.model_dump()) for row in current.rows for c in row.cells]
    _recover_equity_headers(report)
    assert current.raw_table_html == damaged
    assert original == [(c.raw_text, c.value, c.source.model_dump()) for row in current.rows for c in row.cells]
    assert current.columns[3].semantic_identifier.endswith(':其他权益工具/其他')
    assert current.columns[4].semantic_identifier.endswith(':资本公积')
    assert all(any('HEADER_SPAN_PROOF:' in e for e in c.header_alignment_evidence) for c in current.columns)
    assemble_logical_tables(report)
    assert not validate_semantics(report)


def test_width_mismatch_and_different_source_words_are_not_repaired():
    assert prove_equity_header_recovery(table(damaged=True, extra_body=True), table(prior=True)) is None
    assert prove_equity_header_recovery(table(damaged=True), table(prior=True, different_component=True)) is None
    assert prove_equity_header_recovery(table(damaged=True), table(damaged=True, prior=True)) is None


def test_comparison_must_be_adjacent_and_same_scope():
    for page, scope in [(4, Scope.STANDALONE), (2, Scope.PARENT)]:
        current, prior = parsed(table(damaged=True), 1), parsed(table(prior=True), page)
        prior.scope = scope
        report = FinancialReport(markdown_file='synthetic', statements=[current, prior])
        _recover_equity_headers(report)
        assert not any(c.header_alignment_evidence for c in current.columns)


def test_semantics_checks_parsed_columns_without_replaying_source_html(monkeypatch):
    current, prior = parsed(table(damaged=True), 1), parsed(table(prior=True), 2)
    report = FinancialReport(markdown_file='synthetic', statements=[current, prior])
    _recover_equity_headers(report)
    assemble_logical_tables(report)
    assert not validate_semantics(report)
    from src import header_recovery, md_parser
    def no_dom_replay(*args, **kwargs):
        raise AssertionError('Header proof/HTML must not be replayed during semantic validation')
    monkeypatch.setattr(header_recovery, 'prove_equity_header_recovery', no_dom_replay)
    monkeypatch.setattr(md_parser, 'BeautifulSoup', no_dom_replay)
    historical = deepcopy(report)
    historical.statements[1].raw_table_html = table(prior=True, different_component=True)
    assert not validate_semantics(historical)
    broken = deepcopy(report)
    broken.statements[0].rows[0].cells[0].column_label = 'not its declared column'
    assert any(d['code'] == 'SEMANTIC_SOURCE_COLUMN' for d in validate_semantics(broken))


def test_first_equity_component_recovers_from_nonadjacent_prior_statement():
    damaged = parsed(
        '<table><tr><td rowspan="2">项目</td><td colspan="2">2024年度本期金额</td></tr>'
        '<tr><td></td><td>资本公积</td></tr>'
        '<tr><td>一、上年年末余额</td><td>90</td><td>10</td></tr>'
        '<tr><td>四、本年年末余额</td><td>100</td><td>20</td></tr></table>', 1)
    prior = parsed(
        '<table><tr><td rowspan="2">项目</td><td colspan="2">2023年度本期金额</td></tr>'
        '<tr><td>实收资本</td><td>资本公积</td></tr>'
        '<tr><td>一、上年年末余额</td><td>80</td><td>10</td></tr>'
        '<tr><td>四、本年年末余额</td><td>90</td><td>20</td></tr></table>', 8)
    balance_sheet = _parse_table(
        Block(text='', source=SourceLocation(original_pdf_page_no=2),
              table_html='<table><tr><td>项目</td><td>期末余额</td><td>年初余额</td></tr>'
                         '<tr><td>实收资本</td><td>100</td><td>90</td></tr>'
                         '<tr><td>资产总计</td><td>1000</td><td>900</td></tr></table>'),
        StatementKind.BALANCE_SHEET, Scope.STANDALONE, '资产负债表', AmountUnit.YUAN, '元', 3)
    damaged.columns[0].label = '未识别列2'
    report = FinancialReport(markdown_file='synthetic',
                             statements=[damaged, prior, balance_sheet])

    _recover_equity_headers(report)

    assert damaged.columns[0].label.endswith('实收资本(或股本)')
    assert any('EQUITY_FIRST_HEADER_PROOF:' in evidence
               for evidence in damaged.columns[0].header_alignment_evidence)
