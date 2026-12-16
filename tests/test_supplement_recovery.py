from decimal import Decimal

from src.logical_tables import assemble_logical_tables
from src.md_assembly import assemble_fragments
from src.md_parser import Block, _compatible_columns, _inherit_continuation_columns
from src.periods import period_key
from src.schema import (
    AmountUnit, Column, FinancialCell, FinancialReport, FinancialStatement,
    Scope, SourceLocation, StatementKind, StatementRow,
)


def _manual_group_manifest(*, supplement_pages=None, no_supplement=False):
    kinds = ("balance_sheet", "income_statement", "cash_flow", "equity_changes")
    statements = [
        {"scope": "standalone", "kind": kind, "source": "manual_group",
         "core_pages": [7], "buffered_pages": [7]}
        for kind in kinds
    ]
    if supplement_pages:
        statements.append({"scope": "standalone", "kind": "cash_flow_supplement",
                          "source": "manual", "core_pages": supplement_pages,
                          "buffered_pages": supplement_pages})
    user_config = {"individual_scope": True}
    if no_supplement:
        user_config["no_cash_flow_supplement_scopes"] = ["standalone"]
    return {"statements": statements, "user_page_config": user_config}


def test_grouped_cash_supplement_is_admitted_or_ignored_without_main_table_blocker(monkeypatch):
    import src.md_parser as parser

    # The page also contains enough words to be mistaken for a primary table;
    # an explicit supplement marker must take precedence.
    monkeypatch.setattr(parser, "_main_table_valid", lambda *_: True)
    monkeypatch.setattr(parser, "_parse_table", lambda *_args, **_kwargs: None)
    report = FinancialReport(markdown_file="input.md")
    block = Block(
        text="净利润调节；不涉及现金收支的等价物净变动",
        source=SourceLocation(original_pdf_page_no=7, sub_pdf_page_no=1),
        table_html="<table><tr><td>净利润调节</td></tr></table>",
    )

    assemble_fragments(report, [block], _manual_group_manifest(), block.text)

    assert not any(d.code == "UNRESOLVED_GROUP_TABLE" for d in report.structural_diagnostics)


def test_explicit_supplement_pages_win_over_grouped_duplicate():
    report = FinancialReport(markdown_file="input.md")
    block = Block(
        text="现金流量表补充资料：净利润调节为经营活动现金流量",
        source=SourceLocation(original_pdf_page_no=7, sub_pdf_page_no=1),
        table_html="<table><tr><td>现金流量表补充资料</td></tr></table>",
    )

    assemble_fragments(report, [block], _manual_group_manifest(supplement_pages=[21, 22]), block.text)

    assert not report.statements
    assert all(d.code == "SUPPLEMENT_CORE_PAGE_UNRESOLVED" for d in report.structural_diagnostics)
    assert all(d.original_pdf_pages in ([21], [22]) for d in report.structural_diagnostics)
    assert "单独指定" in report.excluded_tables[0].reason


def test_missing_selected_supplement_stays_optional_without_any_supplement_fragments():
    from src.validation_scope import diagnostic_is_supplement_only, supplement_issue_scopes

    report = FinancialReport(markdown_file="input.md")
    assemble_fragments(report, [], _manual_group_manifest(supplement_pages=[21, 22]), "")
    assert len(report.structural_diagnostics) == 2
    assert all(diagnostic_is_supplement_only(report, issue) for issue in report.structural_diagnostics)
    assert supplement_issue_scopes(report, report.structural_diagnostics) == {'standalone'}


def test_user_declared_absence_ignores_supplement_in_grouped_range():
    report = FinancialReport(markdown_file="input.md")
    block = Block(
        text="不涉及现金收支的等价物净变动",
        source=SourceLocation(original_pdf_page_no=7, sub_pdf_page_no=1),
        table_html="<table><tr><td>不涉及现金收支的等价物净变动</td></tr></table>",
    )

    assemble_fragments(report, [block], _manual_group_manifest(no_supplement=True), block.text)

    assert not report.statements
    assert not report.structural_diagnostics
    assert "已标记" in report.excluded_tables[0].reason


def test_supplement_continuation_maps_visible_columns_by_grid_and_inherits_period():
    previous = FinancialStatement(
        statement_id="supplement:1", kind=StatementKind.CASH_FLOW_SUPPLEMENT,
        scope=Scope.STANDALONE, title="现金流量表补充资料", original_pdf_pages=[21],
        columns=[
            Column(identifier="current", label="2023年度", header_path=["2023年度"],
                   matrix_column_index=1, period_role="current", period="2023",
                   semantic_identifier="current:2023:amount", period_evidence=["2023年度"]),
            Column(identifier="prior", label="2022年度", header_path=["2022年度"],
                   matrix_column_index=2, period_role="prior", period="2022",
                   semantic_identifier="prior:2022:amount", period_evidence=["2022年度"]),
        ],
    )
    image_html = "<table>" + "".join(
        "<tr><td>调整项目 {0}</td><td>{0}</td><td><img src='ignored.png'></td></tr>".format(i)
        for i in range(3)
    ) + "</table>"
    current = FinancialStatement(
        statement_id="supplement:2", kind=StatementKind.CASH_FLOW_SUPPLEMENT,
        scope=Scope.STANDALONE, title="现金流量表补充资料", original_pdf_pages=[22],
        raw_table_html=image_html,
        columns=[Column(identifier="current", label="未识别列2", matrix_column_index=1,
                        period_role="current", period="current", period_inferred=True,
                        semantic_identifier="current:current:amount")],
    )

    assert _compatible_columns(previous, current)
    _inherit_continuation_columns(previous, current)
    assert current.columns[0].period_role == "current"
    assert current.columns[0].period == "2023"
    assert current.columns[0].label == "2023年度"
    assert any("相邻确认续表" in evidence for evidence in current.columns[0].period_evidence)

    # If the visible amount shifts to a different grid position, the map is
    # rejected even though only one period column was recognized.
    shifted = current.model_copy(deep=True)
    shifted.columns[0].matrix_column_index = 2
    assert not _compatible_columns(previous, shifted)


def test_annual_and_explicit_full_year_periods_form_one_logical_block():
    def fragment(statement_id, page, period, subject):
        column = Column(identifier="amount", label="本年金额", header_path=["本年金额"],
                        matrix_column_index=1, period_role="current", period=period,
                        semantic_identifier="current:" + period + ":amount",
                        period_evidence=["原文期间"])
        cell = FinancialCell(
            raw_text="1", value=Decimal("1"), unit=AmountUnit.YUAN,
            unit_multiplier_to_yuan=Decimal("1"), table_kind=StatementKind.CASH_FLOW_SUPPLEMENT,
            table_name="现金流量表补充资料", scope=Scope.STANDALONE,
            row_subject=subject, column_identifier="amount", column_label=column.label,
            source=SourceLocation(original_pdf_page_no=page, sub_pdf_page_no=page,
                                  table_row_index=1, table_column_index=1),
        )
        row = StatementRow(subject_raw=subject, subject_normalized=subject,
                           cells=[cell])
        return FinancialStatement(
            statement_id=statement_id, kind=StatementKind.CASH_FLOW_SUPPLEMENT,
            scope=Scope.STANDALONE, title="现金流量表补充资料", original_pdf_pages=[page],
            columns=[column], rows=[row], subtable_type="indirect_reconciliation",
        )

    report = FinancialReport(markdown_file="input.md", statements=[
        fragment("supplement:1", 21, "2023", "资产减值准备"),
        fragment("supplement:2", 22, "2023-01-01/2023-12-31", "经营活动产生的现金流量净额"),
    ])

    assemble_logical_tables(report)

    assert not any(d.code == "PERIOD_CONFLICT" for d in report.structural_diagnostics)
    subtable = report.logical_statements[0].subtables[0]
    assert len(subtable.period_blocks) == 1
    assert subtable.period_blocks[0].period == period_key("2023")
    assert len(subtable.period_blocks[0].rows) == 2


def test_unconfirmed_supplement_is_warning_when_all_four_main_statements_are_ready(monkeypatch):
    from types import SimpleNamespace

    import src.acceptance as acceptance

    main_kinds = ("balance_sheet", "income_statement", "cash_flow", "equity_changes")
    fragments = []
    for index, kind in enumerate(main_kinds, start=1):
        statement_kind = StatementKind(kind)
        column = Column(identifier="current", label="本期", matrix_column_index=1,
                        period_role="current", semantic_identifier="current:current:amount")
        cell = FinancialCell(
            raw_text="1", value=Decimal("1"), unit=AmountUnit.YUAN,
            table_kind=statement_kind, table_name=kind, scope=Scope.STANDALONE,
            row_subject="有效金额", column_identifier="current", column_label="本期",
            source=SourceLocation(original_pdf_page_no=index, sub_pdf_page_no=index),
        )
        fragments.append(FinancialStatement(
            statement_id=f"main:{kind}", kind=statement_kind, scope=Scope.STANDALONE,
            title=kind, original_pdf_pages=[index], columns=[column],
            rows=[StatementRow(subject_raw="有效金额", subject_normalized="有效金额", cells=[cell])],
        ))
    supplement = FinancialStatement(
        statement_id="supplement:1", kind=StatementKind.CASH_FLOW_SUPPLEMENT,
        scope=Scope.STANDALONE, title="现金流量表补充资料", original_pdf_pages=[7],
    )
    fragments.append(supplement)
    diagnostic = {"code": "SEMANTIC_PERIOD_UNKNOWN", "message": "补充资料期间待核实",
                  "fragment_ids": [supplement.statement_id], "original_pdf_pages": [7]}
    monkeypatch.setattr(acceptance, "active_structure_diagnostics", lambda _: [diagnostic])
    monkeypatch.setattr(acceptance, "logical_structure_blockers", lambda _: [diagnostic])
    monkeypatch.setattr(acceptance, "validate_semantics", lambda _: [diagnostic])
    report = SimpleNamespace(
        statements=fragments, structural_diagnostics=[], diagnostics=[],
        page_map={str(i): i for i in range(1, 8)},
        expected_scopes=[Scope.STANDALONE], expected_statement_keys=[],
        expectation_status="confirmed", logical_statements=[], expected_subtable_keys=[],
        coverage=lambda: {"standalone": list(main_kinds) + ["cash_flow_supplement"]},
    )
    manifest = {"statements": [{"scope": "standalone", "kind": kind} for kind in main_kinds],
                "user_page_config": {"require_cash_flow_supplement": True}}

    result = acceptance.assess_report(report, manifest, {
        "expected_scopes": ["standalone"], "expectation_status": "confirmed",
        "expected_statement_keys": [f"standalone/{kind}" for kind in main_kinds],
    })

    assert result["phase1_structure_pass"]
    assert not result["structural_blockers"]
    assert any(warning["code"] == "SEMANTIC_PERIOD_UNKNOWN" for warning in result["supplement_warnings"])


def test_supplement_header_with_overlapping_scopes_keeps_its_raw_grid(monkeypatch):
    import src.md_parser as parser

    monkeypatch.setattr(parser, "_main_table_valid", lambda *_: True)
    manifest = _manual_group_manifest()
    manifest["statements"].extend(
        {"scope": "parent", "kind": item["kind"], "source": "manual_group",
         "core_pages": [7], "buffered_pages": [7]}
        for item in list(manifest["statements"])
    )
    report = FinancialReport(markdown_file="input.md")
    block = Block(
        text="现金流量表补充资料：净利润调节",
        source=SourceLocation(original_pdf_page_no=7, sub_pdf_page_no=1),
        table_html="<table><tr><td>现金流量表补充资料</td></tr></table>",
    )

    assemble_fragments(report, [block], manifest, block.text)

    assert not report.statements
    assert not report.structural_diagnostics
    assert report.excluded_tables[0].raw_table_html == block.table_html
    assert report.excluded_tables[0].raw_cells == [['现金流量表补充资料']]
