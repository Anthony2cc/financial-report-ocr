from copy import deepcopy
from html import escape

import pytest

from src.header_recovery import prove_equity_component_header_recovery
from src.logical_tables import assemble_logical_tables
from src.md_parser import (Block, _apply_latest_scope_period_roles, _parse_table,
                           _prove_equity_period_roles, _recover_equity_headers,
                           _resolve_statement_context_periods)
from src.schema import AmountUnit, FinancialReport, Scope, SourceLocation, StatementKind
from src.semantic_validation import validate_semantics
from src.validation_scope import column_is_comparative, column_period_confirmed


COMPONENTS = ['实收资本(或股本)', '资本公积', '减：库存股', '其他综合收益',
              '专项储备', '盈余公积', '一般风险准备', '未分配利润', '所有者权益合计']


def html_table(rows):
    return '<table>' + ''.join('<tr>' + ''.join('<td>' + escape(str(value)) + '</td>'
                                               for value in row) + '</tr>' for row in rows) + '</table>'


def parse(body, page, kind=StatementKind.EQUITY_CHANGES):
    return _parse_table(Block('', SourceLocation(original_pdf_page_no=page), body), kind,
                        Scope.STANDALONE, '所有者权益变动表' if kind == StatementKind.EQUITY_CHANGES
                        else kind.value, AmountUnit.YUAN, '元', page)


def equity(page, *, prior_values=False, caption='本年金额', damaged=False):
    headings = list(COMPONENTS)
    if damaged:
        headings[2], headings[6] = '误识别文字', '△ 费险准备'
    opening = [90, 20, 0, 0, 0, 0, 0, 25, 135] if prior_values else [100, 20, 0, 0, 0, 0, 0, 30, 150]
    ending = [100, 20, 0, 0, 0, 0, 0, 30, 150] if prior_values else [110, 20, 0, 0, 0, 0, 0, 40, 170]
    income = 5 if prior_values else 10
    rows = [['项目'] + [caption] * len(headings), ['项目'] + headings,
            ['一、上年年末余额'] + opening,
            ['二、本年年初余额'] + opening,
            ['（一）综合收益总额'] + [0] * 7 + [income, income],
            ['四、本年年末余额'] + ending]
    return parse(html_table(rows), page)


def proof_report(*, unknown=False, damaged=False):
    current = equity(7, caption='无法识别期间' if unknown else '本年金额', damaged=damaged)
    prior = equity(8, prior_values=True, caption='上年金额' if unknown else '本年金额')
    balance = parse(html_table([
        ['项目', '2028年12月31日', '2027年12月31日'], ['实收资本', 110, 100],
        ['资本公积', 20, 20], ['未分配利润', 40, 30], ['所有者权益合计', 170, 150],
    ]), 3, StatementKind.BALANCE_SHEET)
    income = parse(html_table([
        ['项目', '2028年度', '2027年度'], ['净利润', 10, 5], ['综合收益总额', 10, 5],
    ]), 5, StatementKind.INCOME_STATEMENT)
    return FinancialReport(markdown_file='synthetic', statements=[balance, income, current, prior])


def source_snapshot(fragment):
    return fragment.raw_table_html, [(cell.raw_text, cell.value, cell.source.model_dump())
                                     for row in fragment.rows for cell in row.cells]


@pytest.mark.parametrize('unknown', [False, True])
def test_cross_statement_period_proof_requires_balance_income_and_rollforward(unknown):
    report = proof_report(unknown=unknown)
    current, prior = report.statements[-2:]
    snapshots = [source_snapshot(fragment) for fragment in (current, prior)]

    _prove_equity_period_roles(report)

    for fragment, role, year in [(current, 'current', '2028'), (prior, 'prior', '2027')]:
        assert {column.period_role for column in fragment.columns} == {role}
        assert {column.period[:4] for column in fragment.columns} == {year}
        assert all(not column.period_inferred for column in fragment.columns)
        assert all(any(evidence.startswith('EQUITY_PERIOD_PROOF:') for evidence in column.period_evidence)
                   for column in fragment.columns)
    assert snapshots == [source_snapshot(fragment) for fragment in (current, prior)]
    assert all(column_is_comparative(report, prior, column) for column in prior.columns)
    assemble_logical_tables(report)
    assert not validate_semantics(report)


@pytest.mark.parametrize('failure', ['income', 'balance', 'rollforward', 'nonadjacent', 'scope', 'user', 'no_annual_period'])
def test_period_proof_rejects_unproven_or_conflicting_assignments(failure):
    report = proof_report()
    balance, income, current, prior = report.statements
    if failure == 'income':
        income.rows[-1].cells[0].value += 1
    elif failure == 'balance':
        balance.rows[0].cells[0].value += 1
    elif failure == 'rollforward':
        current.rows[0].cells[0].value += 1
    elif failure == 'nonadjacent':
        prior.original_pdf_pages = [10]
    elif failure == 'scope':
        prior.scope = Scope.PARENT
    elif failure == 'user':
        current.columns[0].period_evidence.append('USER_PERIOD_SELECTION:explicit')
    else:
        for column in income.columns:
            column.period = column.period[:4] + '-12-31'
    before = [(column.period, column.period_role, column.period_inferred)
              for fragment in (current, prior) for column in fragment.columns]

    _prove_equity_period_roles(report)

    assert before == [(column.period, column.period_role, column.period_inferred)
                      for fragment in (current, prior) for column in fragment.columns]
    assert not any('EQUITY_PERIOD_PROOF:' in evidence for fragment in (current, prior)
                   for column in fragment.columns for evidence in column.period_evidence)


def test_latest_period_convergence_preserves_numeric_equity_disambiguation():
    report = proof_report()
    for fragment in report.statements[-2:]:
        for column in fragment.columns:
            column.period = '2028'
    _apply_latest_scope_period_roles(report)
    assert {column.period_role for column in report.statements[-1].columns} == {'prior'}
    assert all(column_is_comparative(report, report.statements[-1], column)
               for column in report.statements[-1].columns)


@pytest.mark.parametrize('heading', ['所有者权益变动表\n2028年12月', '所有者权益变动表\n2028年12月31日'])
@pytest.mark.parametrize('after', [False, True])
def test_same_page_equity_caption_confirms_rotated_table_period(heading, after):
    fragment = equity(7, caption='无法识别期间')
    table = Block('', SourceLocation(original_pdf_page_no=7), fragment.raw_table_html)
    text = Block(heading, SourceLocation(original_pdf_page_no=7))
    blocks = [table, text] if after else [text, table]
    report = FinancialReport(markdown_file='synthetic', statements=[fragment])
    _resolve_statement_context_periods(report, blocks)
    assert {column.period for column in fragment.columns} == {'2028'}
    assert {column.period_role for column in fragment.columns} == {'current'}
    assert all(column_period_confirmed(report, fragment, column) for column in fragment.columns)


@pytest.mark.parametrize(('heading', 'expected'), [
    ('所有者权益变动表\n2028年7月1日至2028年12月31日', '2028-07-01/2028-12-31'),
    ('合并所有者权益变动表\n2028年7-12月', '2028-07-01/2028-12-31'),
    ('所有者权益变动表\n截至2028年12月31日止六个月期间', '2028-07-01/2028-12-31'),
    ('所有者权益变动表\n2028年1月1日至2028年12月31日', '2028'),
])
@pytest.mark.parametrize('after', [False, True])
def test_equity_caption_preserves_explicit_reporting_interval(heading, expected, after):
    fragment = equity(7, caption='无法识别期间')
    if heading.startswith('合并'):
        fragment.scope = Scope.CONSOLIDATED
    source = SourceLocation(original_pdf_page_no=7)
    table, text = Block('', source, fragment.raw_table_html), Block(heading, source)
    report = FinancialReport(markdown_file='synthetic', statements=[fragment])

    _resolve_statement_context_periods(report, [table, text] if after else [text, table])

    assert {column.period for column in fragment.columns} == {expected}
    assert {column.period_role for column in fragment.columns} == {'current'}
    assert all(column_period_confirmed(report, fragment, column) for column in fragment.columns)


@pytest.mark.parametrize('date_text', ['2028年12月20日', '2028年12月3日', '2028-12-31'])
@pytest.mark.parametrize('after', [False, True])
def test_equity_caption_cannot_annualize_an_explicit_nonannual_point_date(date_text, after):
    fragment = equity(7, caption='无法识别期间')
    source = SourceLocation(original_pdf_page_no=7)
    table = Block('', source, fragment.raw_table_html)
    text = Block('所有者权益变动表\n' + date_text, source)
    report = FinancialReport(markdown_file='synthetic', statements=[fragment])

    _resolve_statement_context_periods(report, [table, text] if after else [text, table])

    assert all(column.period is None and column.period_role == 'unknown'
               for column in fragment.columns)


@pytest.mark.parametrize('interference', ['other_table', 'company', 'unrelated_section', 'two_years'])
def test_rotated_equity_caption_cannot_use_interrupted_or_seal_dates(interference):
    fragment = equity(7, caption='无法识别期间')
    source = SourceLocation(original_pdf_page_no=7)
    blocks = [Block('', source, fragment.raw_table_html)]
    if interference == 'other_table':
        blocks.append(Block('', source, '<table><tr><td>无关表格</td></tr></table>'))
        blocks.append(Block('所有者权益变动表\n2028年12月', source))
    elif interference == 'company':
        blocks += [Block('所有者权益变动表', source), Block('示例有限公司\n2019年12月31日', source)]
    elif interference == 'unrelated_section':
        blocks += [Block('所有者权益变动表', source), Block('附注三、会计政策', source), Block('2019年度', source)]
    else:
        blocks.append(Block('所有者权益变动表\n2028年12月\n2027年12月', source))
    report = FinancialReport(markdown_file='synthetic', statements=[fragment])
    _resolve_statement_context_periods(report, blocks)
    assert all(column.period is None and column.period_role == 'unknown' for column in fragment.columns)


def test_positional_component_proof_preserves_source_and_passes_semantic_validation():
    report = proof_report(unknown=True, damaged=True)
    current, prior = report.statements[-2:]
    snapshot = source_snapshot(current)
    proof = prove_equity_component_header_recovery(current, prior)
    assert proof is not None
    assert proof['matching_columns'] == 7
    assert len(proof['changed_columns']) == 2

    _recover_equity_headers(report)
    _prove_equity_period_roles(report)

    assert snapshot == source_snapshot(current)
    assert current.columns[2].header_path[-1] == '减:库存股'
    assert current.columns[6].header_path[-1] == '一般风险准备'
    changed = {column.matrix_column_index: column for column in current.columns}
    assert all(any(evidence.startswith('HEADER_COMPONENT_PROOF:')
                   for evidence in changed[index].header_alignment_evidence)
               for index in (3, 7))
    assert not any(evidence.startswith('HEADER_COMPONENT_PROOF:')
                   for column in current.columns if column.matrix_column_index not in (3, 7)
                   for evidence in column.header_alignment_evidence)
    assemble_logical_tables(report)
    assert not validate_semantics(report)


@pytest.mark.parametrize('failure', ['known_component', 'too_many_errors', 'positions', 'scope', 'nonadjacent'])
def test_component_recovery_rejects_unsafe_reference_alignment(failure):
    current, prior = equity(7, damaged=True), equity(8, prior_values=True, caption='上年金额')
    if failure == 'known_component':
        current.columns[2].header_path[-1] = '盈余公积'
    elif failure == 'too_many_errors':
        current.columns[0].header_path[-1] = '无法识别'
    elif failure == 'positions':
        prior.columns[0].matrix_column_index += 30
    elif failure == 'scope':
        prior.scope = Scope.PARENT
    else:
        prior.original_pdf_pages = [11]
    report = FinancialReport(markdown_file='synthetic', statements=[current, prior])
    _recover_equity_headers(report)
    assert not any(evidence.startswith('HEADER_COMPONENT_PROOF:') for column in current.columns
                   for evidence in column.header_alignment_evidence)


def test_confirmed_older_prior_overrides_literal_current_header_only_with_proof():
    report = proof_report()
    current, prior = report.statements[-2:]
    for column in prior.columns:
        column.period_role, column.period = 'prior', '2027'
    assert all(column_is_comparative(report, prior, column) for column in prior.columns)
    prior.columns[0].period_inferred = True
    assert not column_is_comparative(report, prior, prior.columns[0])
    prior.columns[0].period_inferred = False
    prior.columns[0].period = '2028'
    assert not column_is_comparative(report, prior, prior.columns[0])


def test_continuation_period_confirmation_accepts_only_explicit_label_inheritance_chain():
    first = parse(html_table([['项目', '2028年度'], ['净利润', 4]]), 4, StatementKind.INCOME_STATEMENT)
    second, third = deepcopy(first), deepcopy(first)
    second.statement_id, third.statement_id = 'second', 'third'
    second.original_pdf_pages, third.original_pdf_pages = [5], [6]
    second.continuation_of, third.continuation_of = first.statement_id, second.statement_id
    for fragment, previous, label in [(second, first, '本期发生额'), (third, second, '补充资料')]:
        column = fragment.columns[0]
        column.period_inferred, column.label = True, label
        column.period_evidence = ['相邻确认续表仅补充缺失期间：' + previous.statement_id + '/' + previous.columns[0].identifier]
    report = FinancialReport(markdown_file='synthetic', statements=[first, second, third])
    assert column_period_confirmed(report, third, third.columns[0])
    second.columns[0].period_evidence = []
    assert not column_period_confirmed(report, third, third.columns[0])
