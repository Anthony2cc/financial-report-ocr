"""Reporting intervals and multi-row headers remain source-distinct."""
import pytest

from src.md_parser import (
    Block, _body_ordinal_indices, _classify, _extract_basic_info, _is_period_heading,
    _make_columns, _parse_table, _structure_type,
    _period_token, _resolve_relative_flow_periods, _resolve_statement_context_periods,
    _scope_year_roles, _apply_latest_scope_period_roles,
)
from src.logical_tables import assemble_logical_tables
from src.schema import (
    AmountUnit, Column, FinancialReport, FinancialStatement, Scope, SourceLocation,
    StatementKind, TextEvidence,
)


def statement(body, kind=StatementKind.INCOME_STATEMENT, number=1):
    block = Block(text="", table_html=body, source=SourceLocation(original_pdf_page_no=number))
    return _parse_table(block, kind, Scope.STANDALONE, "测试报表", AmountUnit.YUAN, "元", number)


@pytest.mark.parametrize("source, expected", [
    ("2025年1-6月", "2025-01-01/2025-06-30"),
    ("2024年1月至9月", "2024-01-01/2024-09-30"),
    ("2025年半年度", "2025-01-01/2025-06-30"),
    ("2025年下半年", "2025-07-01/2025-12-31"),
    ("2025年第三季度", "2025-07-01/2025-09-30"),
    ("2025年前三季度", "2025-01-01/2025-09-30"),
    ("2025年第3季度累计", "2025-01-01/2025-09-30"),
    ("2025年1月1日至2025年6月30日", "2025-01-01/2025-06-30"),
    ("2025-01-01/2025-09-30", "2025-01-01/2025-09-30"),
    ("2024年12月31日", "2024-12-31"),
    ("2022年度", "2022"),
    ("2025年13-15月", None),
    ("2025年6月", None),
])
def test_complete_period_token(source, expected):
    assert _period_token(source) == expected


@pytest.mark.parametrize('source, expected', [
    ('截至2024年12月31日止年度', '2024'),
    ('截至2025年9月30日止三个月期间', '2025-07-01/2025-09-30'),
    ('截至2025年9月30日止六个月期间', '2025-04-01/2025-09-30'),
    ('截至2025年9月30日止九个月期间', '2025-01-01/2025-09-30'),
    ('2024年末', '2024-12-31'),
    ('2024年2月末', '2024-02-29'),
    ('2024.12.31', '2024-12-31'),
    ('2024.01.01-2024.09.30', '2024-01-01/2024-09-30'),
    ('2025年1~9月', '2025-01-01/2025-09-30'),
    ('2024年度金额', '2024'),
    ('2025年1-9月发生额', '2025-01-01/2025-09-30'),
    ('2024年末余额', '2024-12-31'),
])
def test_audit_and_abbreviated_period_headings(source, expected):
    assert _period_token(source) == expected
    assert _is_period_heading(source)


@pytest.mark.parametrize('source', [
    '0000年12月31日止年度', '0000年末', '0000年2月末', '0000年1-9月',
    '截至0001年1月31日止十二个月期间',
])
def test_invalid_gregorian_year_periods_are_rejected_without_raising(source):
    from src.periods import parse_period
    assert parse_period(source) is None


def test_blank_or_dash_column_number_row_with_small_jumps_is_structural():
    for leading in ('', '-', '—'):
        row = [leading, *map(str, [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 13])]
        assert _structure_type(row, [row], 0, StatementKind.EQUITY_CHANGES) == 'column_numbers'


def test_equity_body_amounts_2_to_5_are_not_mistaken_for_an_ordinal_column():
    matrix = [
        ['项目', '', '上年金额'],
        ['一、上年年末余额', '2', '10'],
        ['二、综合收益总额', '3', '11'],
        ['三、所有者投入和减少资本', '4', '12'],
        ['四、本年年末余额', '5', '13'],
    ]
    assert _body_ordinal_indices(matrix, 1) == []
    columns, _, notes = _make_columns(matrix, 1, StatementKind.EQUITY_CHANGES)
    assert 1 not in notes
    assert any(column.matrix_column_index == 1 for column in columns)


def test_equity_body_ordinal_column_without_a_financial_header_is_notes():
    matrix = [
        ['项目', '', '2024年度', '2024年度'],
        ['', '', '实收资本', '所有者权益合计'],
        ['一、上年年末余额', '1', '10', '15'],
        ['二、综合收益总额', '2', '3', '4'],
        ['三、所有者投入和减少资本', '3', '4', '5'],
        ['四、本年年末余额', '4', '14', '24'],
    ]
    columns, _, notes = _make_columns(matrix, 2, StatementKind.EQUITY_CHANGES)
    assert _body_ordinal_indices(matrix, 2) == [1]
    assert [column.matrix_column_index for column in columns] == [2, 3]
    assert 1 in notes


def test_equity_body_ordinal_row_number_31_is_filtered():
    matrix = [['项目', '金额']] + [
        ['项目%d' % number, str(number)] for number in range(1, 32)]
    assert _body_ordinal_indices(matrix, 1) == [1]


def test_body_ordinal_column_allows_small_ocr_gap_in_row_numbers():
    matrix = [['项目', '金额']] + [
        ['项目%d' % number, str(number)] for number in (1, 2, 4, 5, 6, 7)]
    assert _body_ordinal_indices(matrix, 1) == [1]


def test_quarter_and_cumulative_columns_share_role_not_identity():
    matrix = [["项目", "2025年7-9月", "2024年7-9月", "2025年1-9月", "2024年1-9月"],
              ["净利润", "10", "9", "30", "24"]]
    columns, _, _ = _make_columns(matrix, 1, StatementKind.INCOME_STATEMENT)
    assert [c.period_role for c in columns] == ["current", "prior", "current", "prior"]
    assert len({c.semantic_identifier for c in columns}) == 4
    report = FinancialReport(markdown_file="synthetic", statements=[statement(
        "<table><tr>" + "".join("<td>" + x + "</td>" for x in matrix[0]) + "</tr>"
        "<tr><td>净利润</td><td>10</td><td>9</td><td>30</td><td>24</td></tr></table>")])
    assemble_logical_tables(report)
    assert len(report.logical_statements[0].period_blocks) == 4
    assert not any(d.code == "AMBIGUOUS_COLUMN" for d in report.structural_diagnostics)


def test_closing_date_with_quarter_and_cumulative_subheaders_produces_distinct_intervals():
    matrix = [["项目", "2025年9月30日", "2025年9月30日"],
              ["项目", "本季度", "本年累计"], ["净利润", "10", "30"]]
    columns, _, _ = _make_columns(matrix, 2, StatementKind.INCOME_STATEMENT)
    assert [c.period for c in columns] == ["2025-07-01/2025-09-30", "2025-01-01/2025-09-30"]
    assert len({c.semantic_identifier for c in columns}) == 2


def test_equity_period_colspan_spacers_do_not_create_money_columns():
    body = ('<table><tr><td rowspan="2">项目</td><td colspan="3">2025年度</td></tr>'
            '<tr><td>实收资本</td><td>所有者权益合计</td><td></td></tr>'
            '<tr><td>四、本年年末余额</td><td>10</td><td>10</td><td></td></tr></table>')
    parsed = statement(body, StatementKind.EQUITY_CHANGES)
    assert len(parsed.columns) == 2


def test_previous_year_end_is_opening_without_false_period_conflict():
    columns, _, _ = _make_columns([
        ["项目", "2025年9月30日期末余额", "2024年12月31日上年年末余额"],
        ["货币资金", "100", "90"],
    ], 1, StatementKind.BALANCE_SHEET)
    assert [c.role for c in columns] == ["ending", "opening"]
    assert not any("PERIOD_CONFLICT" in e for c in columns for e in c.period_evidence)


def test_diagonal_header_and_compilation_metadata_do_not_truncate_equity_headers():
    for first in (
        '<tr><td rowspan="3">项目\\年度\\项目</td><td colspan="2">2025年1-9月</td></tr>',
        '<tr><td colspan="3">编制单位:示例有限公司 2025年1-9月</td></tr>'
        '<tr><td rowspan="2">项目</td><td colspan="2">本期金额</td></tr>',
    ):
        body = ('<table>' + first + '<tr><td>实收资本</td><td>所有者权益合计</td></tr>'
                '<tr><td></td><td></td></tr>'
                '<tr><td>一、上年年末余额</td><td>10</td><td>15</td></tr>'
                '<tr><td>四、本年年末余额</td><td>11</td><td>16</td></tr></table>')
        parsed = statement(body, StatementKind.EQUITY_CHANGES)
        assert len(parsed.rows) == 2
        assert len(parsed.columns) == 2
        assert [c.semantic_identifier.split(":")[-1] for c in parsed.columns] == ["实收资本", "所有者权益合计"]
        assert {c.period for c in parsed.columns} == {"2025-01-01/2025-09-30"}


def test_engulfed_ocr_header_retains_source_without_manufacturing_accounts():
    body = ('<table><tr><td rowspan="12" colspan="8">项目\\2025年度</td><td></td></tr>'
            + '<tr><td></td></tr>' * 11 + '</table>')
    parsed = statement(body, StatementKind.EQUITY_CHANGES)
    assert not parsed.rows and not parsed.columns
    assert parsed.raw_table_html == body
    assert len(parsed.structure_rows) == 12
    from src.md_assembly import assemble_fragments
    report = FinancialReport(markdown_file='synthetic')
    source = Block('所有者权益变动表', SourceLocation(original_pdf_page_no=1), body)
    manifest = {'statements': [{'kind': 'equity_changes', 'scope': 'standalone',
                               'core_pages': [1], 'buffered_pages': [1]}]}
    assemble_fragments(report, [source], manifest, '单位：元')
    assert not report.statements
    assert report.excluded_tables[0].raw_table_html == body
    assert report.excluded_tables[0].source.original_pdf_page_no == 1


def test_relative_quarter_and_cumulative_are_resolved_by_same_scope_closing_date():
    balance = statement('<table><tr><td>项目</td><td>2025年9月30日</td><td>2024年12月31日</td></tr>'
                        '<tr><td>资产总计</td><td>100</td><td>90</td></tr></table>', StatementKind.BALANCE_SHEET)
    income = statement('<table><tr><td>项目</td><td>本季度</td><td>本年累计</td></tr>'
                       '<tr><td>净利润</td><td>10</td><td>30</td></tr></table>', number=2)
    report = FinancialReport(markdown_file="synthetic", statements=[balance, income])
    _resolve_relative_flow_periods(report)
    assert [c.period for c in income.columns] == ["2025-07-01/2025-09-30", "2025-01-01/2025-09-30"]
    assert all(c.period_role == "current" for c in income.columns)
    balance.scope = Scope.PARENT
    other = statement('<table><tr><td>项目</td><td>本季度</td><td>本年累计</td></tr>'
                      '<tr><td>净利润</td><td>10</td><td>30</td></tr></table>', number=3)
    report.statements = [balance, other]
    _resolve_relative_flow_periods(report)
    assert all(c.period is None for c in other.columns)


@pytest.mark.parametrize("code", ["ABCD/2025XYZ12345", "示例审会【2023】D08-002号", "示例审字［2026］A123号"])
def test_audit_number_formats(code):
    info = _extract_basic_info([Block(text="审计报告\n" + code, table_html=None,
                                     source=SourceLocation(original_pdf_page_no=1))], {"audit_pages": [1]})
    assert info.audit_report_number == code.replace("［", "[").replace("］", "]")


def test_single_flow_period_propagates_to_cash_equity_and_supplement():
    pairs = [contextual_statement(StatementKind.BALANCE_SHEET, 1, "2024年12月31日"),
             contextual_statement(StatementKind.INCOME_STATEMENT, 2, "2024年度"),
             contextual_statement(StatementKind.CASH_FLOW, 3),
             contextual_statement(StatementKind.EQUITY_CHANGES, 4),
             contextual_statement(StatementKind.CASH_FLOW_SUPPLEMENT, 5)]
    report = FinancialReport(markdown_file="synthetic", statements=[f for f, _ in pairs])
    _resolve_statement_context_periods(report, [b for _, bs in pairs for b in bs])
    for fragment in report.statements[1:]:
        assert [c.period for c in fragment.columns] == ["2024", "2023"]


def test_audit_opinion_supplies_annual_interval_only_with_matching_balance_date():
    pairs = [contextual_statement(StatementKind.BALANCE_SHEET, 2, "2024年12月31日"),
             contextual_statement(StatementKind.CASH_FLOW, 3),
             contextual_statement(StatementKind.CASH_FLOW_SUPPLEMENT, 4)]
    opinion = Block(text="我们审计了某公司财务报表，包括2024年12月31日的资产负债表，2024年度的利润表、现金流量表、所有者权益变动表以及财务报表附注。",
                    table_html=None, source=SourceLocation(original_pdf_page_no=1))
    blocks = [opinion] + [b for _, bs in pairs for b in bs]
    report = FinancialReport(markdown_file="synthetic", statements=[f for f, _ in pairs])
    _resolve_statement_context_periods(report, blocks)
    assert pairs[0][0].columns[1].period == "2023-12-31"
    for fragment in [pairs[1][0], pairs[2][0]]:
        assert [c.period for c in fragment.columns] == [
            "2024-01-01/2024-12-31", "2023-01-01/2023-12-31"]
    mismatched_pairs = [contextual_statement(StatementKind.BALANCE_SHEET, 2, "2023年12月31日"),
                        contextual_statement(StatementKind.CASH_FLOW, 3),
                        contextual_statement(StatementKind.CASH_FLOW_SUPPLEMENT, 4)]
    mismatched_blocks = [opinion] + [b for _, bs in mismatched_pairs for b in bs]
    mismatched_report = FinancialReport(markdown_file="synthetic",
                                        statements=[f for f, _ in mismatched_pairs])
    _resolve_statement_context_periods(mismatched_report, mismatched_blocks)
    assert all(c.period is None for c in mismatched_pairs[1][0].columns
               + mismatched_pairs[2][0].columns)


def test_merged_audit_inventory_names_each_flow_statement_scope():
    pairs = [contextual_statement(StatementKind.BALANCE_SHEET, 2, "2022年12月31日"),
             contextual_statement(StatementKind.INCOME_STATEMENT, 3),
             contextual_statement(StatementKind.CASH_FLOW, 4),
             contextual_statement(StatementKind.EQUITY_CHANGES, 5)]
    for fragment, _ in pairs:
        fragment.scope = Scope.CONSOLIDATED
    inventory = TextEvidence(
        raw_text="2022年12月31日的合并资产负债表，2022 年度的合并利润表、合并现金流量表",
        source=SourceLocation(original_pdf_page_no=1))
    report = FinancialReport(markdown_file="synthetic", statements=[f for f, _ in pairs],
                             expectation_evidence=[inventory])
    _resolve_statement_context_periods(report, [b for _, blocks in pairs for b in blocks])
    _resolve_relative_flow_periods(report)
    _apply_latest_scope_period_roles(report)

    assert [column.period for column in pairs[0][0].columns] == ["2022-12-31", "2021-12-31"]
    for fragment, _ in pairs[1:]:
        assert [column.period for column in fragment.columns] == ["2022", "2021"]
        assert [column.period_role for column in fragment.columns] == ["current", "prior"]


def test_multiple_explicit_flow_periods_do_not_propagate_to_undated_tables():
    pairs = [contextual_statement(StatementKind.BALANCE_SHEET, 1, "2025年9月30日"),
             contextual_statement(StatementKind.INCOME_STATEMENT, 2, "2025年1-9月"),
             contextual_statement(StatementKind.CASH_FLOW, 3),
             contextual_statement(StatementKind.CASH_FLOW_SUPPLEMENT, 4)]
    pairs[1][0].columns[0].period = "2025-07-01/2025-09-30"
    pairs[1][0].columns[1].period_role = "current"
    pairs[1][0].columns[1].period = "2025-01-01/2025-09-30"
    report = FinancialReport(markdown_file="synthetic", statements=[f for f, _ in pairs])
    _resolve_statement_context_periods(report, [b for _, bs in pairs for b in bs])
    assert all(c.period is None for c in pairs[2][0].columns + pairs[3][0].columns)


@pytest.mark.parametrize(("text", "expected"), [
    ("注册会计师签字：张三 2025年1O月二O日", (2025, 10, 20)),
    ("注册会计师签字：张三 二〇二五年十月二十九日", (2025, 10, 29)),
    ("注册会计师签字：张三 2025-10-29", (2025, 10, 29)),
    ("注册会计师签字：张三 2025年2月30日", None),
])
def test_audit_date_normalizes_ocr_digits_and_rejects_invalid_calendar_dates(text, expected):
    from datetime import date
    block = Block(text=text, table_html=None, source=SourceLocation(original_pdf_page_no=1))
    parsed = _extract_basic_info([block], {}).audit_date
    assert parsed == (date(*expected) if expected else None)


@pytest.mark.parametrize("code, expected", [
    ("示例审会【2023】D08-002号", "示例审会【2023】D08-002号"),
    ("示例审字【2023】第D08-002号", "示例审字【2023】第D08-002号"),
    ("示例（2025）审字 21100289 号", "示例(2025)审字21100289号"),
    ("示例审字［2025］第 A123 号", "示例审字[2025]第A123号"),
])
def test_audit_number_supports_year_on_either_side_of_document_type(code, expected):
    from src.xls_adapter import audit_number_line
    evidence = TextEvidence(raw_text=code, source=SourceLocation(original_pdf_page_no=1))
    info = _extract_basic_info([Block(text=code, table_html=None, source=SourceLocation(original_pdf_page_no=1))], {})
    assert info.audit_report_number == expected
    assert audit_number_line(info.audit_report_number, evidence, {})[0] == expected
    assert info.audit_report_number_evidence.raw_text == code


def test_parenthesized_equity_title():
    assert _classify("所有者权益（股东权益）变动表") == StatementKind.EQUITY_CHANGES


def test_missing_project_header_does_not_turn_ordinal_column_into_money():
    parsed = statement('<table><tr><td colspan="4">编制单位:示例有限公司</td></tr>'
                       '<tr><td></td><td>行次</td><td>本期金额</td><td>上年同期金额</td></tr>'
                       '<tr><td>营业收入</td><td>1</td><td>100</td><td>90</td></tr>'
                       '<tr><td>净利润</td><td>2</td><td>20</td><td>15</td></tr></table>')
    assert len(parsed.columns) == 2
    assert [c.matrix_column_index for c in parsed.columns] == [2, 3]
    assert [c.period_role for c in parsed.columns] == ["current", "prior"]
    assert [str(c.value) for c in parsed.rows[0].cells] == ["100", "90"]


def test_equity_current_and_prior_number_headers_are_not_components():
    matrix = [["项目", "本期数", "上年同期数"], ["项目", "实收资本", "实收资本"],
              ["四、本年期末余额", "100", "90"]]
    columns, _, _ = _make_columns(matrix, 2, StatementKind.EQUITY_CHANGES)
    assert [c.period_role for c in columns] == ["current", "prior"]
    assert [c.semantic_identifier.split(":")[-1] for c in columns] == ["实收资本", "实收资本"]


def test_audit_cover_title_is_not_part_of_document_number():
    info = _extract_basic_info([Block(text="示例有限公司 2022 年度审计报告书 示例审会【2023】D08-002号",
                                     table_html=None, source=SourceLocation(original_pdf_page_no=1))], {})
    assert info.audit_report_number == "示例审会【2023】D08-002号"


def contextual_statement(kind, number, heading=None, prior="上期金额"):
    if kind == StatementKind.BALANCE_SHEET:
        headers, subject = ["期末余额", "年初余额"], "资产总计"
    elif kind == StatementKind.EQUITY_CHANGES:
        headers, subject = ["本期金额 / 所有者权益合计", "上期金额 / 所有者权益合计"], "四、本年年末余额"
    else:
        headers, subject = ["本期金额", prior], "净利润"
    body = ('<table><tr><td>项目</td>' + ''.join('<td>' + h + '</td>' for h in headers)
            + '</tr><tr><td>' + subject + '</td><td>100</td><td>90</td></tr></table>')
    f = statement(body, kind, number)
    blocks = []
    if heading:
        blocks.append(Block(text=heading, table_html=None,
                            source=SourceLocation(original_pdf_page_no=number, content_block_index=number * 10)))
    blocks.append(Block(text="", table_html=body, source=SourceLocation(original_pdf_page_no=number)))
    return f, blocks


def test_context_years_are_corroborated_without_using_audit_signing_year():
    pairs = [contextual_statement(StatementKind.BALANCE_SHEET, 2, "2022年12月31日"),
             contextual_statement(StatementKind.INCOME_STATEMENT, 3, "2022年度"),
             contextual_statement(StatementKind.CASH_FLOW, 4, "2022年度"),
             contextual_statement(StatementKind.EQUITY_CHANGES, 5),
             contextual_statement(StatementKind.CASH_FLOW_SUPPLEMENT, 6)]
    blocks = [Block(text="2023年4月16日", table_html=None, source=SourceLocation(original_pdf_page_no=1))]
    blocks += [b for _, bs in pairs for b in bs]
    report = FinancialReport(markdown_file="synthetic", statements=[f for f, _ in pairs])
    _resolve_statement_context_periods(report, blocks)
    assert [c.period for c in report.statements[0].columns] == ["2022-12-31", "2021-12-31"]
    for f in report.statements[1:]:
        assert [c.period for c in f.columns] == ["2022", "2021"]
    evidence = " ".join(report.statements[3].columns[0].period_evidence)
    assert '"raw_text": "2022年度"' in evidence
    assert '"original_pdf_page_no": 3' in evidence
    assert "2023年4月16日" not in evidence


def test_interim_prior_same_period_retains_half_year_start_and_end():
    f, blocks = contextual_statement(StatementKind.INCOME_STATEMENT, 1, "2025年1-6月", prior="上年同期金额")
    report = FinancialReport(markdown_file="synthetic", statements=[f])
    _resolve_statement_context_periods(report, blocks)
    assert [c.period for c in f.columns] == ["2025-01-01/2025-06-30", "2024-01-01/2024-06-30"]
    f, blocks = contextual_statement(StatementKind.INCOME_STATEMENT, 1, "2025年1-6月")
    report.statements = [f]
    _resolve_statement_context_periods(report, blocks)
    assert f.columns[1].period is None  # Bare 上期 does not establish last year's duration.


def test_conflicting_headings_and_audit_pages_cannot_fill_periods():
    f, blocks = contextual_statement(StatementKind.INCOME_STATEMENT, 2)
    report = FinancialReport(markdown_file="synthetic", statements=[f])
    unrelated = Block(text="2025年度", table_html=None, source=SourceLocation(original_pdf_page_no=1))
    _resolve_statement_context_periods(report, [unrelated] + blocks)
    assert all(c.period is None for c in f.columns)
    conflicts = [Block(text=t, table_html=None, source=SourceLocation(original_pdf_page_no=2))
                 for t in ("2024年度", "2025年度")]
    _resolve_statement_context_periods(report, conflicts + blocks)
    assert all(c.period is None for c in f.columns)


def test_cross_statement_period_confirmation_stays_within_scope():
    pairs = [contextual_statement(StatementKind.BALANCE_SHEET, 1, "2025年12月31日"),
             contextual_statement(StatementKind.INCOME_STATEMENT, 2, "2025年度"),
             contextual_statement(StatementKind.CASH_FLOW, 3, "2025年度"),
             contextual_statement(StatementKind.EQUITY_CHANGES, 4)]
    pairs[0][0].scope = Scope.PARENT
    report = FinancialReport(markdown_file="synthetic", statements=[f for f, _ in pairs])
    _resolve_statement_context_periods(report, [b for _, bs in pairs for b in bs])
    assert all(c.period is None for c in pairs[-1][0].columns)


def test_supplement_running_header_is_not_its_flow_duration():
    pairs = [contextual_statement(StatementKind.BALANCE_SHEET, 1, "2025年9月30日"),
             contextual_statement(StatementKind.INCOME_STATEMENT, 2, "2025年1-9月", prior="上年同期金额"),
             contextual_statement(StatementKind.CASH_FLOW, 3, "2025年1-9月", prior="上年同期金额"),
             contextual_statement(StatementKind.CASH_FLOW_SUPPLEMENT, 4, "2024年1月1日至2025年9月30日")]
    report = FinancialReport(markdown_file="synthetic", statements=[f for f, _ in pairs])
    _resolve_statement_context_periods(report, [b for _, bs in pairs for b in bs])
    assert pairs[-1][0].columns[0].period == "2025-01-01/2025-09-30"
    assert not any("2024-01-01/2025-09-30" == c.period for f in report.statements for c in f.columns)


def test_three_year_scope_roles_mark_every_older_period_prior():
    fragments = [statement('<table><tr><td>项目</td><td>' + year + '年度</td></tr>'
                           '<tr><td>净利润</td><td>100</td></tr></table>', number=index)
                 for index, year in enumerate(('2024', '2023', '2022'), 1)]
    assert [fragment.columns[0].period_role for fragment in fragments] == ['current'] * 3
    assert _scope_year_roles(fragments, Scope.STANDALONE) == {
        '2024': 'current', '2023': 'prior', '2022': 'prior'}
    report = FinancialReport(markdown_file='synthetic', statements=fragments)
    _apply_latest_scope_period_roles(report)
    assert [fragment.columns[0].period_role for fragment in fragments] == ['current', 'prior', 'prior']
    assert [fragment.columns[0].role for fragment in fragments] == ['current', 'prior', 'prior']
    assert [fragment.columns[0].semantic_identifier.split(':', 1)[0]
            for fragment in fragments] == ['current', 'prior', 'prior']


def test_unlabeled_equity_column_in_single_prior_period_table_inherits_prior():
    latest = statement('<table><tr><td>项目</td><td>2024年度</td></tr>'
                       '<tr><td>净利润</td><td>100</td></tr></table>')
    single_prior = FinancialStatement(
        statement_id='equity:prior', kind=StatementKind.EQUITY_CHANGES,
        scope=Scope.STANDALONE, title='所有者权益变动表',
        columns=[
            Column(identifier='column_2', label='2023年度本期金额', header_path=['2023年度本期金额'],
                   role='current', period='2023', period_role='current', matrix_column_index=1,
                   semantic_identifier='current:2023:实收资本'),
            Column(identifier='column_3', label='未识别列3', role='equity_component',
                   matrix_column_index=2, period_role='current',
                   semantic_identifier='current:current:资本公积'),
        ], original_pdf_pages=[9])
    report = FinancialReport(markdown_file='synthetic', statements=[latest, single_prior])

    _apply_latest_scope_period_roles(report)

    inherited = single_prior.columns[1]
    assert inherited.period == '2023'
    assert inherited.period_role == inherited.role == 'prior'
    assert inherited.period_inferred
    assert inherited.semantic_identifier == 'prior:2023:资本公积'
