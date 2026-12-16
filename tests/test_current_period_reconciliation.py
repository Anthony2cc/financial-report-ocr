from decimal import Decimal

from src.glyph_repair import repair_graph
from src.reconciler import (
    Cell, Graph, _Block, _Builder, _set_validation_scope, evaluate, load_rules,
)


def cell(graph, identifier, amount, role):
    value = None if amount is None else Decimal(amount)
    graph.cells[identifier] = Cell(identifier, value, "unreadable" if amount is None else amount,
                                   Decimal(1), identifier, {}, {"period_role": role})
    return {"key": identifier.rsplit(":", 1)[-1], "raw": identifier, "row_type": "account",
            "row_id": identifier, "cells": {role: identifier}}


def test_builder_ignores_prior_activity_but_retains_all_source_cells():
    graph = Graph()
    rules = {"rules": [{"id": "sum", "description": "total", "kind": "income_statement",
                         "type": "linear", "target": "total", "terms": [{"subject": "revenue"}]}]}
    engine = _Builder(graph, rules)
    for role, year, amount in (("current", "2025", "40"), ("prior", "2024", "48")):
        rows = [cell(graph, role + ":total", amount, role), cell(graph, role + ":revenue", "40", role)]
        engine.blocks.append(_Block("standalone", "income_statement", "main", role, year, role,
                                    rows, {}, "income"))
    engine.apply()
    _set_validation_scope(graph)
    assert len(graph.cells) == 4
    assert len(graph.equations) == 1
    assert graph.equations[0].metadata["period_role"] == "current"
    assert evaluate(graph)[0]["status"] == "balanced"
    assert not repair_graph(graph).overrides
    assert graph.cells["prior:total"].value == Decimal(48)
    assert graph.cells["prior:total"].metadata["validation_required"] is False


def test_current_dependency_on_prior_stock_remains_required_and_blocking():
    graph = Graph()
    config = {"rules": [{"id": "opening", "description": "opening balance", "type": "cross",
                         "kind": "cash_flow", "target": "opening", "source": "cash",
                         "other_kind": "balance_sheet", "other_period_role": "prior"}]}
    engine = _Builder(graph, config)
    current = cell(graph, "current:opening", "100", "current")
    prior = cell(graph, "prior:cash", None, "prior")
    unrelated = cell(graph, "prior:unrelated", None, "prior")
    engine.blocks = [
        _Block("standalone", "cash_flow", "main", "cash", "2025", "current", [current], {}, "cash"),
        _Block("standalone", "balance_sheet", "main", "opening", "2024-12-31", "prior", [prior, unrelated], {}, "bs"),
    ]
    graph.skipped = [{"rule_id": "input.amount", "status": "blocked", "suspect_cells": [identifier]}
                     for identifier in ("prior:cash", "prior:unrelated")]
    engine.apply()
    _set_validation_scope(graph)
    assert len(graph.equations) == 1
    assert evaluate(graph)[0]["status"] == "incomplete"
    assert graph.cells["prior:cash"].metadata["validation_required"] is True
    assert graph.cells["prior:unrelated"].metadata["validation_required"] is False
    assert graph.skipped == [{"rule_id": "input.amount", "status": "blocked", "suspect_cells": ["prior:cash"]}]


def test_current_cash_opening_is_checked_with_current_supplement():
    config = load_rules()
    config["rules"] = [r for r in config["rules"] if r["id"] == "cash.opening_supplement_cross"]
    graph = Graph()
    engine = _Builder(graph, config)
    def make(kind, subtype, labels):
        rows = []
        for index, (label, value) in enumerate(labels):
            row = cell(graph, f"{kind}:{index}", value, "current")
            row["key"], row["raw"] = engine.subject(label), label
            rows.append(row)
        return _Block("standalone", kind, subtype, kind, "2025", "current", rows, {}, kind)
    engine.blocks = [make("cash_flow", "main", [("年初现金及现金等价物余额", "150")]),
                     make("cash_flow_supplement", "cash_change", [("减：现金年初余额", "120"),
                                                                   ("减：现金等价物年初余额", "20")])]
    engine.apply()
    _set_validation_scope(graph)
    assert len(graph.equations) == 1
    assert evaluate(graph)[0]["status"] == "unbalanced"
    assert all(c.metadata["validation_required"] for c in graph.cells.values())


def test_unknown_period_amount_is_not_treated_as_exempt_prior():
    graph = Graph()
    cell(graph, "unknown:amount", None, "unknown")
    graph.skipped = [{"rule_id": "input.amount", "status": "blocked", "suspect_cells": ["unknown:amount"]}]
    _set_validation_scope(graph)
    assert graph.cells["unknown:amount"].metadata["validation_required"] is True
    assert graph.skipped
