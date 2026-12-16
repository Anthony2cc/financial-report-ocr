import hashlib
import json
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.biff8_writer import SHEETS, address, build_workbook
from src.digit_transposition_repair import search_swaps
from src.md_parser import (Block, _make_columns, _period_token, _continuation_column_mapping,
                            _resolve_relative_flow_periods)
from src.numeric_token import parse_numeric_token
from src.periods import parse_period
from src.phase3_input import AdapterError, load_phase2_bundle
from src.reconciler import Cell, Graph, _Block, _Builder, evaluate, load_rules
from src.schema import AmountUnit, Column, FinancialReport, FinancialStatement, Scope, SourceLocation, StatementKind
from src.table_structure import clean_subject_variants, generic_text_continuation, terminal_observed
from src.xls_adapter import _rows
from src.xls_validation import validate_workbook
from src.glyph_repair import GlyphConfig, _numeric_text


def test_period_boundaries_and_chinese_ocr_dates_are_lossless():
    assert parse_period("截至2024年12月31日止1个月期间").start.isoformat() == "2024-12-01"
    assert parse_period("截至2025年5月31日止6个月期间").start.isoformat() == "2024-12-01"
    chinese = parse_period("截至二〇二四年十二月三十一日止三个月期间")
    assert chinese.start.isoformat() == "2024-10-01"
    assert chinese.end.isoformat() == "2024-12-31"
    assert _period_token("截至2024年12月31日止13个月期间") is None
    assert _period_token("截至二〇二四年十二月三十一日止十三个月期间") is None


def test_income_terminal_uses_last_nonempty_subject_and_continuation_amount_evidence():
    assert not terminal_observed("income_statement", ["净利润", "其他综合收益"])
    assert terminal_observed("income_statement", ["其他综合收益", "综合收益总额"])
    assert generic_text_continuation("利润表 本期金额 上期金额", "利润表续表 本期金额 上期金额 1,000 2,000", "income_statement")
    assert generic_text_continuation("利润表 本期金额 上期金额", "利润表续表 本期金额 上期金额 (100) -200", "income_statement")
    assert not generic_text_continuation("利润表 本期金额 上期金额", "项目 本期金额 上期金额 12", "income_statement")
    assert not generic_text_continuation("利润表 本期金额", "项目 本期金额 -1", "income_statement")


def test_two_explicit_scopes_never_receive_default_period_roles():
    columns, _, _ = _make_columns(
        [["项目", "合并", "母公司"], ["货币资金", "1", "2"]],
        1, StatementKind.BALANCE_SHEET)
    assert [column.period_role for column in columns] == ["unknown", "unknown"]


def test_bare_prior_same_period_is_not_inferred_as_quarter_or_cumulative():
    closing = FinancialStatement(
        statement_id="bs", kind=StatementKind.BALANCE_SHEET, scope=Scope.STANDALONE,
        title="资产负债表", columns=[Column(identifier="close", label="期末", matrix_column_index=1,
                                           period_role="current", period="2025-09-30")])
    flow = FinancialStatement(
        statement_id="is", kind=StatementKind.INCOME_STATEMENT, scope=Scope.STANDALONE,
        title="利润表", columns=[Column(identifier="prior", label="上年同期", matrix_column_index=1,
                                         period_role="prior")])
    report = FinancialReport(markdown_file="synthetic", statements=[closing, flow])
    _resolve_relative_flow_periods(report)
    assert flow.columns[0].period is None


def test_non_equity_continuation_maps_unique_roles_despite_physical_offset():
    previous = FinancialStatement(
        statement_id="p", kind=StatementKind.INCOME_STATEMENT, scope=Scope.STANDALONE,
        title="利润表", columns=[
            Column(identifier="p-current", label="本期", matrix_column_index=1,
                   period_role="current", period="2025-01-01/2025-12-31"),
            Column(identifier="p-prior", label="上期", matrix_column_index=2,
                   period_role="prior", period="2024-01-01/2024-12-31"),
        ])
    current = previous.model_copy(deep=True)
    current.statement_id = "c"
    current.columns[0].identifier, current.columns[0].matrix_column_index = "c-current", 2
    current.columns[1].identifier, current.columns[1].matrix_column_index = "c-prior", 3
    mapping = _continuation_column_mapping(previous, current)
    assert mapping == {"c-current": previous.columns[0], "c-prior": previous.columns[1]}
    headerless = current.model_copy(deep=True)
    for column in headerless.columns:
        column.period_role = "unknown"
        column.period = None
    assert {key: value.identifier for key, value in _continuation_column_mapping(previous, headerless).items()} == {
        "c-current": "p-current", "c-prior": "p-prior"}


def test_shared_numeric_parser_handles_signs_and_repair_engines():
    token = parse_numeric_token("(1,234.50)")
    assert token is not None and token.value == Fraction(-2469, 2)
    config = GlyphConfig({"1": ("2",)}, 1, 2, 32, 2, "test")
    numeric = _numeric_text("1,234.50", config)
    assert numeric is not None and numeric.value == Fraction(2469, 2)
    transposition = SimpleNamespace(
        enabled=True, divisor=9, max_decimal_places=2, max_position_distance=None,
        allow_cross_decimal_point=True, max_position_pairs=100, max_candidates_per_equation=100)
    assert search_swaps("1,234.50", Fraction(900), transposition).original_value == numeric.value


def test_subject_cleaning_covers_shared_ocr_variants():
    assert clean_subject_variants(" 其它（附注：填列） ") == "其他"
    assert clean_subject_variants("所收到现金") == "收到现金"
    assert clean_subject_variants("所支付现金") == "支付现金"


def test_unparseable_cash_direction_is_blocking_not_silently_dropped():
    rules = load_rules()
    rules["rules"] = [rule for rule in rules["rules"] if rule["id"] == "cash.operating_net"]
    graph = Graph()
    builder = _Builder(graph, rules)
    rows = []
    for label, value, identifier, missing_reason in [
        ("经营活动产生的现金流量", None, "section", "blank"),
        ("销售商品收到的现金", 100, "receipt", None),
        ("无法识别的现金项目", None, "unknown", "unparseable"),
        ("经营活动产生的现金流量净额", 100, "net", None),
    ]:
        graph.cells[identifier] = Cell(identifier, None if value is None else Decimal(value),
                                        "" if value is None else str(value), Decimal(1), label, {},
                                        {"missing_reason": missing_reason})
        rows.append({"key": builder.subject(label), "raw": label, "row_type": "account",
                     "row_id": identifier, "cells": {"current": identifier}})
    builder.blocks = [_Block("standalone", "cash_flow", "main", "cash", "2025", "current", rows, {}, "cash")]
    builder.apply()
    assert not graph.equations
    assert graph.skipped and graph.skipped[0]["status"] == "blocked"
    assert "无法识别的现金项目" in graph.skipped[0]["reason"]


def test_tax_refund_is_cash_inflow_not_unknown_direction():
    graph = Graph()
    builder = _Builder(graph, load_rules())
    rows = []
    for index, (label, value) in enumerate([
        ("经营活动产生的现金流量", None),
        ("收到的税费返还", 100),
        ("经营活动产生的现金流量净额", 100),
    ]):
        identifier = f"cash-{index}"
        graph.cells[identifier] = Cell(identifier, None if value is None else Decimal(value),
                                        "" if value is None else str(value), Decimal(1), label, {})
        rows.append({"key": builder.subject(label), "raw": label, "row_type": "section" if value is None else "account",
                     "row_id": identifier, "cells": {"current": identifier}})
    block = _Block("standalone", "cash_flow", "main", "cash", "2025", "current", rows, {}, "cash")
    selected, unknown = builder._cash_activity_detail_rows(block, "operating", "inflow")
    assert [row["raw"] for row in selected] == ["收到的税费返还"]
    assert unknown == []


def test_balance_sheet_cross_page_classification_preserves_single_panel_but_not_other_panel():
    def row(subject, lane):
        cell = SimpleNamespace(cell=SimpleNamespace(source=SourceLocation(table_column_index=lane)))
        return SimpleNamespace(subject_raw=subject, row_type="section", cells={"c": cell})

    single = SimpleNamespace(rows=[row("流动资产项目", 1), row("货币资金", 2)])
    classified = _rows(single, "balance_sheet")
    assert classified[1]["classification"] == "current_asset"

    dual = SimpleNamespace(rows=[row("流动资产项目", 1), row("非流动资产项目", 2), row("续页项目", 3)])
    isolated = _rows(dual, "balance_sheet")
    assert isolated[2]["classification"] is None


def test_subject_rules_reload_when_rule_files_change(monkeypatch, tmp_path):
    import src.subject_corrections as corrections

    root = tmp_path
    rules = root / "rules"; rules.mkdir()
    sequences = {"sequences": {"balance_sheet": [["流动资产", "货币资金"]]},
                 "contextual_confusions": {"货币资金": ["应收资金"]}}
    mapping = {"aliases": {}, "rules": []}
    sequence_path = rules / "subject_sequences.json"
    mapping_path = rules / "cas_mapping.json"
    sequence_path.write_text(json.dumps(sequences, ensure_ascii=False), encoding="utf-8")
    mapping_path.write_text(json.dumps(mapping, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(corrections, "ROOT", root)
    corrections._rules_cached.cache_clear()
    first = corrections._rules()
    assert "应收资金" in first[3]["货币资金"]
    sequences["contextual_confusions"]["货币资金"].append("贷币资金")
    sequence_path.write_text(json.dumps(sequences, ensure_ascii=False), encoding="utf-8")
    second = corrections._rules()
    assert "贷币资金" in second[3]["货币资金"]


def test_phase2_registration_hash_and_summary_are_gated(tmp_path):
    report_path = tmp_path / "financial_report.json"
    report_path.write_text(FinancialReport(markdown_file="x").model_dump_json(), encoding="utf-8")
    (tmp_path / "effective_values.json").write_text("[]", encoding="utf-8")
    digest = hashlib.sha256(report_path.read_bytes()).hexdigest()
    (tmp_path / "run.json").write_text(json.dumps({
        "summary": {}, "input_registration": {
            "financial_report_path": "financial_report.json",
            "financial_report_sha256": digest,
        }}), encoding="utf-8")
    assert load_phase2_bundle(tmp_path).report.markdown_file.endswith("/x")
    report_path.write_text(report_path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    with pytest.raises(AdapterError) as error:
        load_phase2_bundle(tmp_path)
    assert error.value.code == "INPUT_REJECTED"
    (tmp_path / "run.json").write_text(json.dumps({"summary": [], "input_registration": {"financial_report_path": "financial_report.json"}}), encoding="utf-8")
    with pytest.raises(AdapterError, match="summary"):
        load_phase2_bundle(tmp_path)


@pytest.mark.skipif(not Path("报表模板.xls").exists(), reason="Local BIFF8 template is not installed")
def test_check_only_without_formula_is_a_blocking_missing_formula(tmp_path):
    output_bytes, _ = build_workbook(Path("报表模板.xls"), {})
    output = tmp_path / "output.xls"
    output.write_bytes(output_bytes)
    plan = {"entries": [{
        "sheet": SHEETS[3], "address": address(0, 0), "value": None,
        "sources": [], "status": "check_formula", "check_only": True,
    }], "metadata": [], "source_all_balanced": True, "tolerance_yuan": "0.01"}
    checked = validate_workbook(Path("报表模板.xls"), output, plan)
    assert any("Missing formula at check_only target" in error for error in checked["errors"])
    assert checked["formula_comparisons"][0]["status"] == "missing_formula"


def test_unit_registry_contains_all_five_scales():
    from src.schema import UNIT_MULTIPLIERS
    config = json.loads(Path("rules/accounting_rules.json").read_text(encoding="utf-8"))
    assert {str(unit.value): str(value) for unit, value in UNIT_MULTIPLIERS.items()} == config["unit_multipliers"]


def test_layout_markdown_dedup_consumes_one_table_per_match(monkeypatch, tmp_path):
    import src.md_parser as parser

    def make_block(index):
        html = "<table><tr><td>项目</td><td>本期金额</td></tr><tr><td>净利润</td><td>0</td></tr></table>"
        return Block("", SourceLocation(original_pdf_page_no=1, table_index=index), html)

    captured = []
    monkeypatch.setattr(parser, "_load_page_local_tables", lambda *args, **kwargs: [make_block(0)])
    monkeypatch.setattr(parser, "_load_markdown_blocks", lambda *args, **kwargs: [make_block(1), make_block(2)])
    monkeypatch.setattr("src.md_assembly.assemble_fragments",
                        lambda report, blocks, *args, **kwargs: captured.extend(blocks))
    markdown = tmp_path / "report.md"; markdown.write_text("ignored", encoding="utf-8")
    page_map = tmp_path / "pages.json"; page_map.write_text('{"1": 1}', encoding="utf-8")
    layout = tmp_path / "layout.json"; layout.write_text("{}", encoding="utf-8")
    parser.parse_document(markdown, page_map, layout_path=layout)
    assert len([block for block in captured if block.table_html]) == 2
