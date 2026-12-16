"""Blank preprinted rows, printed synonyms, and cross-page supplement admission."""
from decimal import Decimal
import json
from pathlib import Path

import pytest

from src.logical_tables import assemble_logical_tables
from src.md_assembly import assemble_fragments
from src.md_parser import Block, _supplement_valid
from src.reconciler import Cell, Graph, _Block, _Builder, load_rules
from src.schema import FinancialReport, Scope, SourceLocation
from src.xls_adapter import Mapper, normalize


def coverage_graph(raw, *, missing_reason="blank", amount=None):
    config = load_rules()
    rule = next(rule for rule in config["rules"] if rule["id"] == "income.operating_profit")
    config["rules"] = [rule]
    graph = Graph()
    engine = _Builder(graph, config)
    entries = [("revenue", 10), ("cost_total", 3), ("operating_profit", 7)]
    if raw:
        entries.insert(2, (raw, amount))
    rows = []
    for index, (key, value) in enumerate(entries):
        identifier = str(index)
        reason = missing_reason if value is None else None
        graph.cells[identifier] = Cell(identifier, Decimal(value) if value is not None else None,
            "" if value is None else str(value), Decimal(1), key, {}, {"missing_reason": reason})
        rows.append({"key": key, "raw": raw or key, "row_type": "account",
                     "row_id": identifier, "cells": {"current": identifier}})
    block = _Block("standalone", "income_statement", "main", "income", "2024", "current", rows, {}, "income")
    engine.linear(rule, block)
    return graph


@pytest.mark.parametrize("reason", ["blank", "dash"])
def test_all_blank_or_dash_unknown_preprinted_row_does_not_fuse_intersection(reason):
    graph = coverage_graph("未配置预印项目", missing_reason=reason)
    assert not graph.skipped
    assert graph.equations[0].metadata["ignored_blank_unknown_subjects"] == ["未配置预印项目"]


@pytest.mark.parametrize("raw, missing_reason, amount", [
    ("新增披露项目", None, 1),
    ("待识别金额", "unparseable", None),
    ("部分空白预印行", None, 0),
])
def test_nonblank_or_unparseable_unknown_row_still_blocks(raw, missing_reason, amount):
    graph = coverage_graph(raw, missing_reason=missing_reason, amount=amount)
    assert not graph.equations
    assert "未归入标准分类" in graph.skipped[0]["reason"]


@pytest.mark.parametrize("rule_id, subjects", [
    ("balance_sheet.main.C47", ["资产总计", "资产合计", "资产总额"]),
    ("balance_sheet.main.F32", ["负债合计", "负债总计", "负债总额"]),
    ("balance_sheet.main.F44", ["归属于母公司股东权益合计", "归属于母公司所有者权益总计", "归属于母公司所有者权益(或股东权益)总计"]),
    ("balance_sheet.main.F46", ["股东权益合计", "所有者权益总计", "股东权益总计", "所有者权益(或股东权益)总计"]),
    ("balance_sheet.main.F47", ["负债和所有者权益合计", "负债及所有者权益总计", "负债及所有者权益合计", "负债和股东权益总计", "负债和股东权益合计", "负债及股东权益总计", "负债及股东权益合计", "负债和所有者权益(或股东权益)合计"]),
    ("cash_flow.main.C42", ["期末现金及现金等价物余额", "年末现金及现金等价物余额", "现金及现金等价物期末余额", "现金及现金等价物年末余额"]),
])
def test_check_only_total_synonyms_align_between_mapping_and_reconciler(rule_id, subjects):
    mapping = json.loads(Path("rules/cas_mapping.json").read_text())
    config = load_rules()
    engine = _Builder(Graph(), config)
    rule = next(rule for rule in mapping["rules"] if rule["id"] == rule_id)
    configured = {normalize(subject) for term in rule["terms"] for subject in term["subjects"]}
    for subject in subjects:
        assert normalize(subject) in configured
        assert engine.subject(subject) != normalize(subject)


def test_printed_typo_is_an_alias_of_existing_exchange_income():
    config = load_rules()
    assert _Builder(Graph(), config).subject("汇总收益") == "exchange_income"
    mapping = json.loads(Path("rules/cas_mapping.json").read_text())
    mapper = Mapper.__new__(Mapper)
    mapper.aliases = {normalize(key): normalize(value) for key, value in mapping["aliases"].items()}
    rule = next(rule for rule in mapping["rules"] if rule["id"] == "income_statement.main.C15")
    assert mapper.canonical("汇总收益") in {mapper.canonical(subject)
        for term in rule["terms"] for subject in term["subjects"]}


def table(rows, page):
    body = "<table>" + "".join("<tr>" + "".join("<td>" + cell + "</td>" for cell in row) + "</tr>" for row in rows) + "</table>"
    return Block("", SourceLocation(original_pdf_page_no=page), body)


def manifest():
    return {"statements": [{"scope": "standalone", "kind": "cash_flow_supplement", "source": "manual",
                             "core_pages": [1, 2], "buffered_pages": [1, 2]}],
            "user_page_config": {"individual_scope": True}}


def test_unfinished_supplement_merges_adjacent_continuation_and_subtables():
    start = [["补充资料", "本期金额", "上期金额"], ["将净利润调节为经营活动现金流量", "", ""],
             ["净利润", "20", "18"], ["资产减值准备", "1", "2"]]
    continuation = [["补充资料", "本期金额", "上期金额"], ["存货的减少", "2", "3"],
        ["经营活动产生的现金流量净额", "23", "23"], ["二、不涉及现金收支的重大投资和筹资活动:", "", ""],
        ["债务转为资本", "", ""], ["三、现金及现金等价物净变动情况:", "", ""],
        ["现金的年末余额", "30", "28"], ["减:现金的年初余额", "28", "26"],
        ["加:现金等价物的年末余额", "", ""], ["减:现金等价物的年初余额", "", ""],
        ["现金及现金等价物净增加额", "2", "2"]]
    report = FinancialReport(markdown_file="synthetic")
    assemble_fragments(report, [table(start, 1), table(continuation, 2)], manifest(), "单位：元")
    assert len(report.statements) == 2
    assert report.statements[0].terminal_observed is False
    assert report.statements[1].continuation_of == report.statements[0].statement_id
    assert report.statements[1].raw_table_html == table(continuation, 2).table_html
    assemble_logical_tables(report)
    logical = report.logical_statements[0]
    assert {sub.subtable_type for sub in logical.subtables} == {
        "indirect_reconciliation", "non_cash", "cash_change"}
    # Current and prior columns intentionally remain independent source blocks.
    assert [len(sub.period_blocks) for sub in logical.subtables] == [2, 2, 2]
    for subtable in logical.subtables:
        assert {block.period_role for block in subtable.period_blocks} == {"current", "prior"}


def test_nonrecurring_note_headers_cannot_bypass_supplement_admission():
    start = [["补充资料", "本期金额", "上期金额"], ["净利润", "20", "18"], ["资产减值准备", "1", "2"]]
    note = [["项目", "本期金额", "上期金额", "计入当期非经常性损益的金额"],
            ["固定资产处置利得", "1", "2", "1"]]
    report = FinancialReport(markdown_file="synthetic")
    assemble_fragments(report, [table(start, 1), table(note, 2)], manifest(), "单位：元")
    assert len(report.statements) == 1
    assert len(report.excluded_tables) == 1


def test_unrelated_note_columns_cannot_inherit_supplement_continuation():
    start = [["补充资料", "本期金额", "上期金额"], ["净利润", "20", "18"], ["资产减值准备", "1", "2"]]
    note = [["补充资料", "客户名称", "关联方本期金额", "账龄上期金额"], ["采购额", "甲", "10", "20"]]
    report = FinancialReport(markdown_file="synthetic")
    assemble_fragments(report, [table(start, 1), table(note, 2)], manifest(), "单位：元")
    assert len(report.statements) == 1
    assert len(report.excluded_tables) == 1
    assert not _supplement_valid("补充资料 客户名称 关联方本期金额 账龄上期金额", note)


def test_composition_only_page_remains_excluded():
    rows = [["补充资料", "本期金额", "上期金额"], ["现金及现金等价物的构成", "", ""],
            ["一、现金", "10", "8"], ["其中：库存现金", "1", "1"],
            ["三、期末现金及现金等价物余额", "10", "8"]]
    report = FinancialReport(markdown_file="synthetic")
    assemble_fragments(report, [table(rows, 1)], manifest(), "单位：元")
    assert not report.statements
    assert "现金构成" in report.excluded_tables[0].reason
