"""Cash-flow supplement periods must not inherit comparative running headers."""

from src.md_parser import Block, _parse_table, _resolve_statement_context_periods
from src.schema import AmountUnit, FinancialReport, Scope, SourceLocation, StatementKind


def _statement(kind, page, heading=None, prior="上期金额"):
    if kind == StatementKind.BALANCE_SHEET:
        headers, subject = ["期末余额", "年初余额"], "资产总计"
    else:
        headers, subject = ["本期金额", prior], "净利润"
    body = ('<table><tr><td>项目</td>' + ''.join('<td>' + h + '</td>' for h in headers)
            + '</tr><tr><td>' + subject + '</td><td>100</td><td>90</td></tr></table>')
    table = Block(text="", table_html=body, source=SourceLocation(original_pdf_page_no=page))
    fragment = _parse_table(table, kind, Scope.STANDALONE, "测试报表", AmountUnit.YUAN, "元", page)
    blocks = []
    if heading:
        blocks.append(Block(text=heading, table_html=None,
                            source=SourceLocation(original_pdf_page_no=page, content_block_index=page * 10)))
    blocks.append(table)
    return fragment, blocks


def test_standalone_supplement_uses_primary_flow_period_instead_of_running_header():
    pairs = [
        _statement(StatementKind.BALANCE_SHEET, 1, "2025年9月30日"),
        _statement(StatementKind.INCOME_STATEMENT, 2, "2025年1-9月", "上年同期金额"),
        _statement(StatementKind.CASH_FLOW, 3, "2025年1-9月", "上年同期金额"),
        _statement(StatementKind.CASH_FLOW_SUPPLEMENT, 4, "2024年1月1日至2025年9月30日"),
    ]
    report = FinancialReport(markdown_file="synthetic", statements=[fragment for fragment, _ in pairs])

    _resolve_statement_context_periods(report, [block for _, blocks in pairs for block in blocks])

    supplement_periods = [column.period for column in pairs[-1][0].columns]
    assert supplement_periods[0] == "2025-01-01/2025-09-30"
    assert "2024-01-01/2025-09-30" not in supplement_periods
