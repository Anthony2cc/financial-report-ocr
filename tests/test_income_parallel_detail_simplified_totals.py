from decimal import Decimal
import json
from pathlib import Path
from types import SimpleNamespace

from src.reconciler import Cell, Graph, _Block, _Builder, evaluate, load_rules
from src.xls_adapter import Mapper, _cell_id, _rows, normalize


def test_income_statement_sums_parallel_details_without_combined_totals():
    config = load_rules()
    wanted = {
        "income.revenue_details",
        "income.cost_details",
        "income.operating_profit",
    }
    config["rules"] = [rule for rule in config["rules"] if rule["id"] in wanted]
    graph = Graph()
    builder = _Builder(graph, config)
    rows = []
    for label, amount, identifier in [
        ("营业收入", "100", "revenue"),
        ("其中：主营业务收入", "80", "main_revenue"),
        ("其他业务收入", "20", "other_revenue"),
        ("营业成本", "70", "cost"),
        ("其中：主营业务成本", "60", "main_cost"),
        ("其他业务成本", "10", "other_cost"),
        ("营业利润", "30", "operating_profit"),
    ]:
        value = Decimal(amount)
        graph.cells[identifier] = Cell(identifier, value, amount, Decimal(1), label, {}, {})
        rows.append({"key": builder.subject(label), "raw": label, "row_type": "account",
                     "row_id": identifier, "cells": {"current": identifier}})
    builder.blocks = [_Block("standalone", "income_statement", "main", "income_statement",
                             "2025", "current", rows, {}, "income_statement")]

    builder.apply()

    results = {item["rule_id"]: item for item in evaluate(graph)}
    assert "income.operating_profit" in results, [item["reason"] for item in graph.skipped]
    assert results["income.operating_profit"]["status"] == "balanced"
    assert results["income.revenue_details.parallel_details"]["status"] == "balanced"
    assert results["income.cost_details.parallel_details"]["status"] == "balanced"
    assert not any(item["status"] == "blocked" for item in graph.skipped)


def test_simplified_revenue_details_do_not_block_xls_mapping():
    mapper = Mapper.__new__(Mapper)
    mapper.config = json.loads(Path("rules/cas_mapping.json").read_text())
    mapper.aliases = {normalize(key): normalize(value) for key, value in mapper.config["aliases"].items()}
    mapper.used, mapper.diagnostics, mapper.entries = set(), [], []
    mapper.scope = "standalone"
    rows, amounts = [], {}
    for index, (subject, amount) in enumerate([
        ("营业收入", "100"),
        ("其中：主营业务收入", "80"),
        ("其他业务收入", "20"),
    ]):
        source = SimpleNamespace(fragment_id="source", fragment_row_index=index,
                                 cell=SimpleNamespace(column_identifier="current", row_subject=subject,
                                                      missing_reason=None,
                                                      source=SimpleNamespace(table_column_index=2,
                                                                             table_row_index=index)))
        identity = _cell_id(source)
        amounts[identity] = Decimal(amount)
        rows.append(SimpleNamespace(subject_raw=subject, row_type="account", cells={"current": source}))
    block = SimpleNamespace(rows=rows)
    mapper.blocks = {("income_statement", "main"): block}
    mapper.rows = {("income_statement", "main"): _rows(block, "income_statement", mapper.aliases)}
    mapper.value = lambda source, dimension="yuan": amounts[_cell_id(source)]
    mapper.provenance = lambda source, coefficient: {
        "cell_id": _cell_id(source), "coefficient": str(coefficient),
        "subject_raw": source.cell.row_subject, "effective_value_yuan": str(amounts[_cell_id(source)]),
    }

    mapper.map_rules()
    mapper.unmapped()

    assert any(entry["sheet"] == "利润表" and entry["address"] == "C4"
               and entry["value"] == "100.00" for entry in mapper.entries)
    assert not any(item["code"] == "UNMAPPED_AMOUNT" for item in mapper.diagnostics)


def test_plain_operating_cost_without_parallel_details_is_not_treated_as_total():
    config = load_rules()
    wanted = {"income.cost_details", "income.operating_profit"}
    config["rules"] = [rule for rule in config["rules"] if rule["id"] in wanted]
    graph = Graph()
    builder = _Builder(graph, config)
    rows = []
    for label, amount, identifier in [
        ("营业收入", "100", "revenue"),
        ("营业成本", "60", "cost"),
        ("管理费用", "10", "admin"),
        ("营业利润", "30", "operating_profit"),
    ]:
        value = Decimal(amount)
        graph.cells[identifier] = Cell(identifier, value, amount, Decimal(1), label, {}, {})
        rows.append({"key": builder.subject(label), "raw": label, "row_type": "account",
                     "row_id": identifier, "cells": {"current": identifier}})
    builder.blocks = [_Block("standalone", "income_statement", "main", "income_statement",
                             "2025", "current", rows, {}, "income_statement")]

    builder.apply()

    results = {item["rule_id"]: item for item in evaluate(graph)}
    assert "income.cost_details" not in results
    assert results["income.operating_profit"]["status"] == "balanced"
    assert not any(item["status"] == "blocked" for item in graph.skipped)
