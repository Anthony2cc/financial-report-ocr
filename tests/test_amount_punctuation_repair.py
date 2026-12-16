from decimal import Decimal

import pytest

from src.diagnostics import resolve_repaired_inputs
from src.glyph_repair import punctuation_amount_candidate, repair_dual_rule_intersections
from src.md_parser import _column_number_grid, _structure_type, parse_amount
from src.reconciler import Cell, Equation, Graph


@pytest.mark.parametrize("raw, expected", [
    ("¥ 1,234,567.890.12", Decimal("1234567890.12")),
    ("RMB (1,234,567.890.12)", Decimal("-1234567890.12")),
])
def test_parse_amount_restores_misread_thousands_punctuation(raw, expected):
    assert parse_amount(raw) == (expected, None)


def test_amount_with_decimal_comma_requires_a_proved_reconciliation():
    graph = Graph()
    graph.cells["ocr"] = Cell("ocr", None, "1,234,567,89", Decimal(1), "项目", {},
                              {"missing_reason": "unparseable", "unit": "元"})
    graph.cells["expected"] = Cell("expected", Decimal("1234567.89"), "1234567.89",
                                   Decimal(1), "合计", {})
    graph.cells["unrelated_a"] = Cell("unrelated_a", Decimal("1"), "1", Decimal(1), "A", {})
    graph.cells["unrelated_b"] = Cell("unrelated_b", Decimal("1"), "1", Decimal(1), "B", {})
    graph.equations = [
        Equation("punctuation-proof", "subtotal", "明细等于合计",
                 {"ocr": Decimal(1), "expected": Decimal(-1)}, "ocr"),
        Equation("protected", "unrelated", "其他已配平方程",
                 {"unrelated_a": Decimal(1), "unrelated_b": Decimal(-1)}, "unrelated_a"),
    ]
    graph.skipped.append({"rule_id": "input.amount", "status": "blocked", "suspect_cells": ["ocr"]})

    repairs = repair_dual_rule_intersections(graph)

    assert repairs.overrides == {"ocr": Decimal("1234567.89")}
    assert repairs.logs[0]["repair_type"] == "punctuation_repair"
    assert repairs.logs[0]["repaired_raw_text"] == "1234567.89"
    coverage, resolutions = resolve_repaired_inputs(graph, repairs.overrides, repairs.logs)
    assert coverage.skipped[0]["status"] == "resolved_by_repair"
    assert resolutions[0]["resolution_basis"] == "source_punctuation_normalization"
    assert graph.cells["ocr"].value is None
    assert punctuation_amount_candidate("1,234,567,89") == (
        Decimal("1234567.89"), "1234567.89")
    assert punctuation_amount_candidate("123,45") is None


def test_column_number_row_filters_multiple_dash_placeholders():
    cells = ["", "-"] + [str(number) for number in range(1, 15)]
    assert _column_number_grid(cells)
    assert _structure_type(["", "—"] + [str(number) for number in range(1, 15)]) == "column_numbers"
