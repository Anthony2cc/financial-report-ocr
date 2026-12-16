# -*- coding: utf-8 -*-
from src.md_assembly import assemble_fragments, _split_mixed_cash_flow_table
from src.md_parser import (Block, _main_table_valid, _resolve_statement_context_periods,
                           _supplement_valid, compact)
from src.schema import (Column, FinancialReport, FinancialStatement, Scope,
                        SourceLocation, StatementKind)
from src.table_structure import terminal_observed


def _block(rows, page=6):
    table = "<table>" + "".join(
        "<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>"
        for row in rows
    ) + "</table>"
    block = Block("", SourceLocation(original_pdf_page_no=page, sub_pdf_page_no=1), table)
    block.text = block.table_view.text
    return block


def _mixed_rows():
    return [
        ["现金流量表", "2025年度", "补充资料", "2025年度"],
        ["一、经营活动产生的现金流量：", "", "1. 将净利润调节为经营活动产生的现金流量：", ""],
        ["销售商品、提供劳务收到的现金", "100", "净利润", "90"],
        ["经营活动现金流入小计", "100", "固定资产折旧", "4"],
        ["二、投资活动产生的现金流量：", "", "资产减值准备", "2"],
        ["投资活动现金流入小计", "20", "递延所得税资产减少", "3"],
        ["三、筹资活动产生的现金流量：", "", "经营性应收项目的减少", "4"],
        ["现金及现金等价物净增加额", "120", "经营活动产生的现金流量净额", "103"],
        ["期末现金及现金等价物余额", "120", "", ""],
    ]


def _overlapping_manifest():
    statements = [
        {"scope": "standalone", "kind": kind, "source": "manual_group",
         "core_pages": [6], "buffered_pages": [6]}
        for kind in ("balance_sheet", "income_statement", "cash_flow", "equity_changes")
    ]
    statements.append({"scope": "standalone", "kind": "cash_flow_supplement",
                       "source": "manual", "core_pages": [6], "buffered_pages": [6]})
    return {"statements": statements, "user_page_config": {"individual_scope": True}}


def test_side_by_side_cash_flow_and_supplement_split_with_original_grid_coordinates():
    block = _block(_mixed_rows())
    split = _split_mixed_cash_flow_table(block, _main_table_valid, _supplement_valid, compact)
    assert len(split) == 2
    assert "销售商品" in split[0].text
    assert "固定资产折旧" in split[1].text
    assert split[0].table_html == split[1].table_html == block.table_html

    report = FinancialReport(markdown_file="input.md")
    assemble_fragments(report, [block], _overlapping_manifest(), block.text)

    cash = next(item for item in report.statements if item.kind.value == "cash_flow")
    supplement = next(item for item in report.statements if item.kind.value == "cash_flow_supplement")
    assert cash.original_pdf_pages == supplement.original_pdf_pages == [6]
    assert "固定资产折旧" not in {row.subject_normalized for row in cash.rows}
    assert "销售商品、提供劳务收到的现金" not in {row.subject_normalized for row in supplement.rows}
    cash_value = next(cell for row in cash.rows for cell in row.cells
                      if row.subject_normalized == "销售商品、提供劳务收到的现金")
    supplement_value = next(cell for row in supplement.rows for cell in row.cells
                            if row.subject_normalized == "固定资产折旧")
    assert cash_value.source.table_column_index == cash.columns[0].matrix_column_index == 1
    assert supplement_value.source.table_column_index == supplement.columns[0].matrix_column_index == 3
    assert cash_value.source.table_row_index == 2
    assert supplement_value.source.table_row_index == 3
    assert not any(d.code in {"UNRESOLVED_GROUP_TABLE", "UNRESOLVED_CORE_PAGE"}
                   for d in report.structural_diagnostics)


def test_supplement_inside_four_main_page_range_is_admitted_separately():
    block = _block([
        ["现金流量表补充资料", "2025年度"],
        ["将净利润调节为经营活动产生的现金流量", ""],
        ["净利润", "90"],
        ["固定资产折旧", "4"],
        ["资产减值准备", "2"],
        ["递延所得税资产减少", "3"],
        ["经营活动产生的现金流量净额", "103"],
    ], page=7)
    manifest = {"statements": [
        {"scope": "standalone", "kind": kind, "source": "manual_group",
         "core_pages": [7], "buffered_pages": [7]}
        for kind in ("balance_sheet", "income_statement", "cash_flow", "equity_changes")
    ], "user_page_config": {"individual_scope": True}}
    report = FinancialReport(markdown_file="input.md")

    assemble_fragments(report, [block], manifest, block.text)

    assert [item.kind.value for item in report.statements] == ["cash_flow_supplement"]
    assert report.statements[0].original_pdf_pages == [7]
    assert not any(d.code in {"UNRESOLVED_GROUP_TABLE", "UNRESOLVED_CORE_PAGE"}
                   for d in report.structural_diagnostics)


def test_regular_cash_flow_table_with_no_adjustment_rows_is_not_split():
    block = _block([
        ["现金流量表", "2025年度", "", ""],
        ["销售商品、提供劳务收到的现金", "100", "", ""],
        ["经营活动现金流入小计", "100", "", ""],
        ["投资活动现金流入小计", "20", "", ""],
        ["筹资活动现金流入小计", "30", "", ""],
        ["现金及现金等价物净增加额", "120", "", ""],
    ])
    assert _split_mixed_cash_flow_table(block, _main_table_valid, _supplement_valid, compact) == [block]


def test_mixed_markers_in_same_column_are_left_unmodified_when_split_is_ambiguous():
    block = _block([
        ["现金流量表", "2025年度", "", ""],
        ["销售商品提供劳务收到的现金；资产减值准备", "100", "", ""],
        ["经营活动现金流入小计；固定资产折旧", "100", "", ""],
        ["投资活动现金流入小计；经营性应收项目减少", "20", "", ""],
    ])
    assert _split_mixed_cash_flow_table(block, _main_table_valid, _supplement_valid, compact) == [block]


def test_webui_explains_overlapping_physical_page_configuration():
    from pathlib import Path

    app_js = Path(__file__).parents[1] / "webapp" / "static" / "app.js"
    source = app_js.read_text(encoding="utf-8")
    assert "同一页" in source
    assert "同时填入“\u56db\u5927\u4e3b\u8868”和“现金流量表补充资料”两栏" in source


def test_cash_flow_is_preserved_when_supplement_was_declared_absent():
    block = _block(_mixed_rows())
    manifest = _overlapping_manifest()
    manifest["statements"] = [item for item in manifest["statements"]
                              if item["kind"] != "cash_flow_supplement"]
    manifest["user_page_config"]["no_cash_flow_supplement_scopes"] = ["standalone"]
    report = FinancialReport(markdown_file="input.md")

    assemble_fragments(report, [block], manifest, block.text)

    assert [item.kind.value for item in report.statements] == ["cash_flow"]
    assert "固定资产折旧" not in {row.subject_normalized for row in report.statements[0].rows}
    assert any("已标记" in item.reason for item in report.excluded_tables)


def test_spanning_supplement_heading_is_used_as_split_boundary():
    rows = _mixed_rows()
    html = (
        "<table><tr><td colspan='2'>现金流量表</td><td colspan='2'>补充资料</td></tr>" +
        "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>"
                for row in rows[1:]) + "</table>"
    )
    block = Block("", SourceLocation(original_pdf_page_no=6), html)
    block.text = block.table_view.text

    split = _split_mixed_cash_flow_table(block, _main_table_valid, _supplement_valid, compact)

    assert len(split) == 2
    assert "销售商品" in split[0].text
    assert "固定资产折旧" in split[1].text


def test_split_can_identify_tables_when_ocr_loses_both_titles():
    block = _block([
        ["项目", "2025年度", "项目", "2025年度"],
        ["销售商品、提供劳务收到的现金", "100", "净利润", "90"],
        ["经营活动现金流入小计", "100", "固定资产折旧", "4"],
        ["投资活动现金流入小计", "20", "资产减值准备", "2"],
        ["筹资活动现金流入小计", "30", "递延所得税资产减少", "3"],
        ["现金及现金等价物净增加额", "120", "经营活动产生的现金流量净额", "103"],
    ])
    report = FinancialReport(markdown_file="input.md")

    assemble_fragments(report, [block], _overlapping_manifest(), block.text)

    assert {item.kind.value for item in report.statements} == {"cash_flow", "cash_flow_supplement"}
    assert "固定资产折旧" not in {
        row.subject_normalized for item in report.statements if item.kind.value == "cash_flow"
        for row in item.rows
    }


def test_shared_source_table_blocks_keep_the_same_page_period_context():
    html = "<table><tr><td>现金流量表</td><td>本期金额</td></tr><tr><td>现金及现金等价物净增加额</td><td>1</td></tr></table>"
    fragment = FinancialStatement(
        statement_id="cash_flow:1", kind=StatementKind.CASH_FLOW, scope=Scope.STANDALONE,
        title="现金流量表", original_pdf_pages=[6], raw_table_html=html,
        columns=[Column(identifier="current", label="本期金额", header_path=["本期金额"],
                        matrix_column_index=1, period_role="current",
                        semantic_identifier="current:unknown:amount")],
    )
    report = FinancialReport(markdown_file="input.md", statements=[fragment])
    blocks = [
        Block("2025年度", SourceLocation(original_pdf_page_no=6)),
        # Both logical panels are projections of one physical MinerU table.
        Block("", SourceLocation(original_pdf_page_no=6), html),
    ]

    _resolve_statement_context_periods(report, blocks)

    assert fragment.columns[0].period == "2025"
    assert any("相邻表头期间原文" in item for item in fragment.columns[0].period_evidence)


def test_single_amount_cash_flow_and_supplement_inherit_explicit_same_page_year():
    html = "<table><tr><td>项目</td><td>金额</td></tr><tr><td>现金及现金等价物净增加额</td><td>1</td></tr></table>"
    fragments = [
        FinancialStatement(
            statement_id=f"{kind.value}:1", kind=kind, scope=Scope.STANDALONE,
            title=kind.value, original_pdf_pages=[6], raw_table_html=html,
            columns=[Column(identifier="amount", label="金额", header_path=["金额"],
                            role="current", matrix_column_index=1, period_role="current",
                            semantic_identifier="current:current:amount", period_inferred=True,
                            period_evidence=["无期间证据，按列顺序推断"])],
        )
        for kind in (StatementKind.CASH_FLOW, StatementKind.CASH_FLOW_SUPPLEMENT)
    ]
    report = FinancialReport(markdown_file="input.md", statements=fragments)
    blocks = [
        Block("2025年度", SourceLocation(original_pdf_page_no=6)),
        # Both logical panels are projections of one physical MinerU table.
        Block("", SourceLocation(original_pdf_page_no=6), html),
    ]

    _resolve_statement_context_periods(report, blocks)

    for fragment in fragments:
        column = fragment.columns[0]
        assert column.period == "2025"
        assert column.period_role == "current"
        assert column.period_inferred is False
        assert "无期间证据，按列顺序推断" not in column.period_evidence
        assert any("相邻表头期间原文" in evidence for evidence in column.period_evidence)


def test_multi_amount_inferred_columns_do_not_borrow_one_same_page_year():
    html = "<table><tr><td>项目</td><td>金额</td><td>金额</td></tr></table>"
    fragment = FinancialStatement(
        statement_id="cash_flow:1", kind=StatementKind.CASH_FLOW, scope=Scope.STANDALONE,
        title="现金流量表", original_pdf_pages=[6], raw_table_html=html,
        columns=[
            Column(identifier="current", label="金额", matrix_column_index=1,
                   role="current", period_role="current", period_inferred=True),
            Column(identifier="prior", label="金额", matrix_column_index=2,
                   role="prior", period_role="prior", period_inferred=True),
        ],
    )
    report = FinancialReport(markdown_file="input.md", statements=[fragment])
    blocks = [Block("2025年度", SourceLocation(original_pdf_page_no=6)),
              Block("", SourceLocation(original_pdf_page_no=6), html)]

    _resolve_statement_context_periods(report, blocks)

    assert [column.period for column in fragment.columns] == [None, None]
    assert all(column.period_inferred for column in fragment.columns)


def test_cash_flow_may_end_with_net_increase_without_closing_cash_balance():
    assert terminal_observed("cash_flow", [
        "经营活动产生的现金流量净额",
        "五、现金及现金等价物净增加额",
    ])
    assert not terminal_observed("cash_flow", [
        "现金及现金等价物净增加额",
        "后续未识别金额行",
    ])
