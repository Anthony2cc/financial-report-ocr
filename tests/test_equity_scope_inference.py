from html import escape

import pytest

from src.md_assembly import _infer_report_scopes, assemble_fragments
from src.md_parser import Block
from src.schema import Column, FinancialReport, FinancialStatement, Scope, SourceLocation, StatementKind


def equity_block():
    rows = [
        ['项目', '行次', '本年金额', '本年金额', '本年金额', '本年金额', '本年金额'],
        ['项目', '行次', '归属于母公司所有者权益', '归属于母公司所有者权益',
         '归属于母公司所有者权益', '少数股东权益', '所有者权益合计'],
        ['项目', '行次', '实收资本(或股本)', '资本公积', '未分配利润', '少数股东权益', '所有者权益合计'],
        ['一、上年年末余额', '1', '100', '20', '30', '', '150'],
        ['二、本年年初余额', '2', '100', '20', '30', '', '150'],
        ['三、本年增减变动金额', '3', '', '', '10', '', '10'],
        ['（一）综合收益总额', '4', '', '', '10', '', '10'],
        ['四、本年年末余额', '5', '100', '20', '40', '', '160'],
    ]
    html = '<table>' + ''.join(
        '<tr>' + ''.join(f'<td>{escape(str(value))}</td>' for value in row) + '</tr>'
        for row in rows) + '</table>'
    block = Block('', SourceLocation(original_pdf_page_no=1, sub_pdf_page_no=1), html)
    block.text = block.table_view.text
    return block


def equity_statement(statement_id, scope):
    return FinancialStatement(
        statement_id=statement_id,
        kind=StatementKind.EQUITY_CHANGES,
        scope=scope,
        title="所有者权益变动表",
        columns=[Column(
            identifier="share_capital",
            label="实收资本(或股本)",
            header_path=["归属于母公司所有者权益", "实收资本(或股本)"],
            role="equity_component",
            period="2023-01-01/2023-12-31",
            period_role="current",
            matrix_column_index=0,
        )],
    )


@pytest.mark.parametrize('scope', [Scope.STANDALONE, Scope.PARENT])
def test_single_nonconsolidated_report_does_not_promote_template_equity_header(scope):
    report = FinancialReport(markdown_file='synthetic', expected_scopes=[scope])
    manifest = {
        'full_document': True,
        'statements': [{
            'scope': scope.value,
            'kind': 'equity_changes',
            'core_pages': [1],
            'buffered_pages': [],
            'source': 'manual',
        }],
    }

    assemble_fragments(report, [equity_block()], manifest, '')

    assert len(report.statements) == 1
    assert report.statements[0].scope == scope


def test_same_period_unknown_equity_tables_do_not_prove_consolidation_in_single_scope_report():
    report = FinancialReport(
        markdown_file="synthetic",
        expected_scopes=[Scope.STANDALONE],
        statements=[equity_statement("equity_a", Scope.UNKNOWN),
                    equity_statement("equity_b", Scope.UNKNOWN)],
    )

    _infer_report_scopes(report, {}, "")

    assert [statement.scope for statement in report.statements] == [
        Scope.STANDALONE, Scope.STANDALONE]


def test_confirmed_same_period_consolidated_equity_partner_is_parent_scope():
    report = FinancialReport(
        markdown_file="synthetic",
        expected_scopes=[Scope.CONSOLIDATED, Scope.PARENT],
        statements=[equity_statement("equity_consolidated", Scope.CONSOLIDATED),
                    equity_statement("equity_parent", Scope.UNKNOWN)],
    )

    _infer_report_scopes(report, {}, "")

    assert report.statements[1].scope == Scope.PARENT


def test_first_confirmed_equity_table_does_not_promote_its_same_period_partner():
    report = FinancialReport(
        markdown_file="synthetic",
        expected_scopes=[Scope.CONSOLIDATED, Scope.PARENT],
        statements=[equity_statement("equity_first", Scope.UNKNOWN),
                    equity_statement("equity_second", Scope.UNKNOWN)],
    )

    _infer_report_scopes(report, {}, "")

    assert [statement.scope for statement in report.statements] == [
        Scope.CONSOLIDATED, Scope.PARENT]

