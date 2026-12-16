"""Comparative display data cannot block verified reporting-period structure."""
from datetime import date
from decimal import Decimal

import pytest

from src.acceptance import assess_report
from src.logical_tables import assemble_logical_tables
from src.md_parser import Block, _infer_expectations_from_recognized_tables, _parse_table
from src.schema import AmountUnit, FinancialReport, FinancialStatement, Scope, SourceLocation, StatementKind, StructureDiagnostic
from src.semantic_validation import validate_semantics
from src.validation_scope import (active_structure_diagnostics, block_is_comparative,
    column_is_comparative, fragment_is_comparative, logical_structure_blockers, column_period_confirmed)


def fragment(kind, n, labels, *, equity_period=None):
    if equity_period:
        header = '<tr><td rowspan="2">项目</td><td colspan="2">' + equity_period + '</td></tr><tr><td>实收资本</td><td>所有者权益合计</td></tr>'
    else:
        header = '<tr><td>项目</td><td>2025年12月31日</td><td>2024年12月31日</td></tr>' if kind == 'balance_sheet' else '<tr><td>项目</td><td>2025年本期发生额</td><td>2024年上期发生额</td></tr>'
    body = '<table>' + header + ''.join('<tr><td>' + label + '</td><td>10.00</td><td>10.00</td></tr>' for label in labels) + '</table>'
    return _parse_table(Block('', SourceLocation(original_pdf_page_no=n, sub_pdf_page_no=n), body),
        StatementKind(kind), Scope.STANDALONE, kind, AmountUnit.YUAN, '元', n)


def report_fixture():
    report = FinancialReport(markdown_file='synthetic', expected_scopes=[Scope.STANDALONE], expectation_status='confirmed')
    report.basic_info.audit_report_number = 'test2025'
    report.basic_info.audit_date = date(2026, 1, 1)
    report.statements = [
        fragment('balance_sheet', 1, ['货币资金', '资产总计', '负债合计', '所有者权益合计']),
        fragment('income_statement', 2, ['营业收入', '净利润']),
        fragment('cash_flow', 3, ['经营活动产生的现金流量净额', '期末现金及现金等价物余额']),
        fragment('equity_changes', 4, ['一、上年年末余额', '三、本年增减变动金额', '四、本年年末余额'], equity_period='2025年本年金额'),
        fragment('equity_changes', 5, ['一、上年年末余额', '三、本年增减变动金额', '四、本年年末余额'], equity_period='2024年上年金额'),
    ]
    report.page_map = {str(i): i for i in range(1, 6)}
    assemble_logical_tables(report)
    return report


def assess(report):
    return assess_report(report, {'user_page_config': {'require_cash_flow_supplement': False}},
        {'expectation_status': 'confirmed', 'expected_scopes': ['standalone']})


def test_comparative_fragment_remains_visible_without_gating_current():
    report = report_fixture()
    assert assess(report)['phase2_ready']
    prior = report.statements[-1]
    assert fragment_is_comparative(report, prior)
    prior.rows.pop()  # Comparative table is truncated; current is complete.
    prior.unit = AmountUnit.UNKNOWN
    for row in prior.rows:
        for cell in row.cells:
            cell.unit = AmountUnit.UNKNOWN
            cell.source.original_pdf_page_no = None
            cell.raw_text = 'unreadable comparative amount'
            cell.value = None
    assemble_logical_tables(report)
    diagnostic = StructureDiagnostic(code='TRUNCATED_STATEMENT', message='比较期结构截断',
        fragment_ids=[prior.statement_id], original_pdf_pages=[5])
    report.structural_diagnostics.append(diagnostic)
    report.diagnostics.append('[STRUCTURE_BLOCK] TRUNCATED_STATEMENT: 比较期结构截断')
    report.logical_statements[-1].status = 'blocked'  # Legacy aggregate status.
    assert not validate_semantics(report)
    assert not active_structure_diagnostics(report)
    assert not logical_structure_blockers(report)
    assert assess(report)['phase2_ready']
    assert prior in report.statements
    assert any(b.period_role == 'prior' for b in report.logical_statements[-1].period_blocks)


def test_mixed_table_prior_cell_error_does_not_hide_current_error():
    report = report_fixture()
    income = report.statements[1]
    prior = next(c for c in income.columns if c.period_role == 'prior')
    current = next(c for c in income.columns if c.period_role == 'current')
    assert column_is_comparative(report, income, prior)
    prior_cell = next(c for c in income.rows[0].cells if c.column_identifier == prior.identifier)
    prior_cell.column_label = 'wrong comparative OCR label'
    prior_cell.unit = AmountUnit.UNKNOWN
    prior_cell.source.original_pdf_page_no = None
    assemble_logical_tables(report)
    assert not validate_semantics(report)
    assert assess(report)['phase2_ready']
    current_cell = next(c for c in income.rows[0].cells if c.column_identifier == current.identifier)
    current_cell.column_label = 'wrong current OCR label'
    assert any(e['code'] == 'SEMANTIC_SOURCE_COLUMN' for e in validate_semantics(report))
    assert not assess(report)['phase2_ready']


@pytest.mark.parametrize('mode', ['unknown', 'inferred', 'conflict', 'invalid_date'])
def test_unconfirmed_prior_is_never_exempt(mode):
    report = report_fixture()
    prior = report.statements[-1]
    for c in prior.columns:
        if mode == 'unknown': c.period_role = 'unknown'
        elif mode == 'inferred': c.period_inferred = True
        elif mode == 'conflict': c.period_evidence.append('PERIOD_CONFLICT')
        else: c.period = 'not a period'
    prior.rows.pop()
    assemble_logical_tables(report)
    assert not fragment_is_comparative(report, prior)
    assert not assess(report)['phase2_ready']


def test_balance_sheet_opening_is_comparative_for_source_validation():
    report = report_fixture()
    balance = report.statements[0]
    opening = next(c for c in balance.columns if c.period_role == 'prior')
    assert column_is_comparative(report, balance, opening)
    logical = next(item for item in report.logical_statements if item.kind == StatementKind.BALANCE_SHEET)
    prior_block = next(block for block in logical.period_blocks if block.period_role == 'prior')
    assert block_is_comparative(report, logical, prior_block)
    cell = next(c for c in balance.rows[0].cells if c.column_identifier == opening.identifier)
    cell.column_label = 'broken comparative source heading'
    assert not any(d['code'] == 'SEMANTIC_SOURCE_COLUMN' for d in validate_semantics(report))
    assert assess(report)['phase2_ready']


def test_prior_label_cannot_hide_current_reference_or_missing_current():
    report = report_fixture()
    income = next(s for s in report.logical_statements if s.kind == StatementKind.INCOME_STATEMENT)
    current = next(b for b in income.period_blocks if b.period_role == 'current')
    current.period_role = 'prior'
    assert not block_is_comparative(report, income, current)
    assert validate_semantics(report)
    assert any(d['code'] == 'CURRENT_PERIOD_MISSING' for d in logical_structure_blockers(report))
    assert not assess(report)['phase2_ready']


def test_current_truncation_still_blocks_with_complete_comparative():
    report = report_fixture()
    report.statements[-2].rows.pop()
    assemble_logical_tables(report)
    # A missing familiar footer is a recognition warning, not proof that the
    # actual report is incomplete. Phase-two required equations still block it.
    assert not logical_structure_blockers(report)
    assert any(d.code == 'TABLE_END_UNRECOGNIZED' for d in report.structural_diagnostics)
    from src.reconciler import build_graph
    assert any(d.get('status') == 'blocked' for d in build_graph(report).skipped)


def test_inferred_flag_requires_reproducible_continuation_identity():
    report = report_fixture()
    previous = report.statements[1]
    current = previous.model_copy(deep=True)
    current.statement_id += ':continued'
    current.original_pdf_pages = [3]
    current.continuation_of = previous.statement_id
    for c in current.columns:
        c.period_inferred = True
    report.statements.append(current)
    assert all(column_period_confirmed(report, current, c) for c in current.columns)
    inherited_prior = next(c for c in current.columns if c.period_role == 'prior')
    assert column_is_comparative(report, current, inherited_prior)
    current.columns[0].period = '2023'
    assert not column_period_confirmed(report, current, current.columns[0])
    current.columns[0].period = previous.columns[0].period
    current.continuation_of = current.statement_id
    assert not column_period_confirmed(report, current, current.columns[0])


def test_complete_explicitly_scoped_statements_supply_automatic_inventory():
    statements = [FinancialStatement(statement_id=kind, kind=StatementKind(kind),
        scope=Scope.CONSOLIDATED, title='合并' + kind) for kind in (
            'balance_sheet', 'income_statement', 'cash_flow', 'equity_changes')]
    report = FinancialReport(markdown_file='synthetic', statements=statements)
    _infer_expectations_from_recognized_tables(report)
    assert report.expected_scopes == [Scope.CONSOLIDATED]
    assert report.expected_statement_keys == [
        'consolidated/balance_sheet', 'consolidated/cash_flow',
        'consolidated/equity_changes', 'consolidated/income_statement']
    assert report.expectation_status == 'confirmed'

    partial = FinancialReport(markdown_file='synthetic', statements=statements[:3])
    _infer_expectations_from_recognized_tables(partial)
    assert partial.expected_scopes == [Scope.CONSOLIDATED]
    assert partial.expected_statement_keys == []
