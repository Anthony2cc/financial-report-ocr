from collections import Counter
from copy import deepcopy
from decimal import Decimal
from fractions import Fraction
import hashlib
from pathlib import Path
import random
from types import SimpleNamespace

import fitz
import pytest

from scripts import self_evolve
from src import glyph_repair as repair
from src.reconciler import Cell, Equation, Graph
from src import semantic_validation


def graph_with(values, coefficients, constant="0"):
    graph = Graph()
    for identifier, value in values.items():
        graph.cells[identifier] = Cell(identifier, None if value is None else Decimal(value),
                                       "unreadable" if value is None else value, Decimal(1), identifier, {})
    graph.equations.append(Equation("eq", "eq", "eq", {i: Decimal(v) for i, v in coefficients.items()},
                                    next(iter(coefficients)), constant=Decimal(constant)))
    return graph


def test_exact_cache_matches_uncached_arithmetic_and_in_place_overlay_changes():
    randomizer = random.Random(1831)
    for _ in range(50):
        names = ["a", "b", "c", "d"]
        values = {i: None if randomizer.randrange(6) == 0 else str(randomizer.randrange(-10000, 10000) / 100)
                  for i in names}
        graph = graph_with(values, {i: str(randomizer.choice([-2, -1, 0, 1, 3])) for i in names}, "3.125")
        graph.cells["d"].metadata["assumed_zero"] = True
        eq = graph.equations[0]
        arithmetic = repair._ExactArithmetic(graph)
        overrides = {}
        for step in range(8):
            if step % 3 == 0:
                overrides.clear()
            else:
                overrides[randomizer.choice(names)] = Decimal(randomizer.randrange(-10000, 10000)) / 100
            expected = (repair._residual(graph, eq, overrides), repair._status(graph, eq, overrides),
                        [repair._expected(graph, eq, i, overrides) for i in names])
            token = repair._ARITHMETIC.set(arithmetic)
            try:
                actual = (repair._residual(graph, eq, overrides), repair._status(graph, eq, overrides),
                          [repair._expected(graph, eq, i, overrides) for i in names])
            finally:
                repair._ARITHMETIC.reset(token)
            assert actual == expected


def test_exact_cache_handles_single_unknown_and_evicts_trial_overlays():
    graph = graph_with({"x": None, "a": "1.25"}, {"x": "-2", "a": "3"}, "0.5")
    eq = graph.equations[0]
    arithmetic = repair._ExactArithmetic(graph)
    token = repair._ARITHMETIC.set(arithmetic)
    try:
        assert repair._expected(graph, eq, "x", {}) == Fraction(13, 8)
        assert repair._expected(graph, eq, "a", {}) is None
        assert repair._residual(graph, eq, {}) is None
        for number in range(100):
            assert repair._residual(graph, eq, {"x": Decimal(number)}) == Fraction(2 * number) - Fraction(13, 4)
        assert len(arithmetic.states) == 64
        assert repair._expected(graph, eq, "x", {}) == Fraction(13, 8)
    finally:
        repair._ARITHMETIC.reset(token)


class NoCacheContext:
    """Exercise the retained uncached exact-arithmetic path for comparison."""
    def get(self):
        return None

    def set(self, value):
        return None

    def reset(self, token):
        pass


@pytest.mark.parametrize("raw, current, wanted", [
    ("48,000,000.00", "48000000", "40000000"),
    ("123.87", "123.87", "123.78"),
    ("1,234,56,789.00", None, "1234567890.00"),
    ("765432.10", "765432.10", "456312.00"),
])
def test_repair_proofs_and_rejections_identical_without_cache(monkeypatch, raw, current, wanted):
    graph = graph_with({"x": current, "a": wanted, "b": wanted}, {"x": "-1", "a": "1"})
    graph.cells["x"].raw_text = raw
    if current is None:
        graph.cells["x"].metadata["missing_reason"] = "unparseable"
    graph.equations.append(Equation("eq2", "eq2", "eq2", {"x": Decimal(-1), "b": Decimal(1)}, "x"))
    original = deepcopy(graph)
    cached = repair.repair_graph(graph)
    assert repair._ARITHMETIC.get() is None
    with monkeypatch.context() as patch:
        patch.setattr(repair, "_ARITHMETIC", NoCacheContext())
        uncached = repair.repair_graph(graph)
    assert cached == uncached
    assert graph == original
    # A later invocation must compile a fresh graph, even at the same identity.
    graph.cells["a"].value = graph.cells["b"].value = Decimal(current or "0")
    graph.equations[0].constant = Decimal("100")
    changed = repair.repair_graph(graph)
    with monkeypatch.context() as patch:
        patch.setattr(repair, "_ARITHMETIC", NoCacheContext())
        assert changed == repair.repair_graph(graph)


def test_atomic_repair_keeps_identical_linked_equation_proofs(monkeypatch):
    graph = graph_with({"x": "48", "y": "48", "a": "40", "b": "40"}, {"x": "-1", "a": "1"})
    graph.equations.extend([
        Equation("eq2", "eq2", "eq2", {"y": Decimal(-1), "b": Decimal(1)}, "y"),
        Equation("linked", "linked", "linked", {"x": Decimal(-1), "y": Decimal(1)}, "x"),
    ])
    cached = repair.repair_graph(graph)
    assert cached.overrides == {"x": Decimal(40), "y": Decimal(40)}
    assert len({log["atomic_batch_id"] for log in cached.logs}) == 1
    with monkeypatch.context() as patch:
        patch.setattr(repair, "_ARITHMETIC", NoCacheContext())
        assert cached == repair.repair_graph(graph)


def test_solver_context_resets_after_exception(tmp_path):
    graph = graph_with({"x": "48", "a": "40"}, {"x": "-1", "a": "1"})
    with pytest.raises(FileNotFoundError):
        repair.repair_graph(graph, rules_dir=tmp_path)
    assert repair._ARITHMETIC.get() is None


def test_semantic_checks_use_parsed_column_references_not_html_replay(monkeypatch):
    from src.md_parser import Block, _parse_table
    from src.logical_tables import assemble_logical_tables
    from src.schema import FinancialReport, SourceLocation, StatementKind, Scope, AmountUnit
    html = '<table><tr><td>项目</td><td>本期金额</td><td>上期金额</td></tr><tr><td>货币资金</td><td>10</td><td>9</td></tr></table>'
    fragment = _parse_table(Block('', SourceLocation(), html), StatementKind.BALANCE_SHEET,
                            Scope.STANDALONE, '资产负债表', AmountUnit.YUAN, '元', 1)
    report = FinancialReport(markdown_file='synthetic', statements=[fragment])
    assemble_logical_tables(report)
    import bs4
    monkeypatch.setattr(bs4, 'BeautifulSoup', lambda *a, **k: pytest.fail('Semantic validation reparsed HTML'))
    expected = semantic_validation.validate_semantics(report)
    fragment.raw_table_html = '<broken historical html>'
    assert semantic_validation.validate_semantics(report) == expected
    fragment.rows[0].cells[0].column_identifier = 'missing-source-column'
    assert any(e['code']=='SEMANTIC_SOURCE_COLUMN' for e in semantic_validation.validate_semantics(report))


def test_streaming_sha_matches_digest_without_reading_entire_file(tmp_path, monkeypatch):
    path = tmp_path / "large.bin"
    content = b"chunked-source" * 200000
    path.write_bytes(content)
    monkeypatch.setattr(Path, "read_bytes", lambda self: pytest.fail("Whole file allocated"))
    assert self_evolve.sha256(path) == hashlib.sha256(content).hexdigest()


def test_evidence_hashes_once_per_file_and_rechecks_next_export(tmp_path, monkeypatch):
    source = tmp_path / "source.pdf"
    with fitz.open() as document:
        document.new_page().insert_text((72, 72), "Original evidence")
        document.save(source)
    markdown = tmp_path / "source.md"
    markdown.write_text("original")
    report = SimpleNamespace(statements=[], markdown_file=str(markdown))
    graph = Graph(cells={i: Cell(i, Decimal(1), "1", Decimal(1), i,
                               {"original_pdf_page_no": 1}) for i in ("a", "b")})
    diagnostics = [{"equation_id": name, "suspect_cells": ["a", "b"]} for name in ("eq1", "eq2")]
    original_hash = self_evolve.sha256
    calls = Counter()
    def counted(path):
        calls[Path(path).resolve()] += 1
        return original_hash(path)
    monkeypatch.setattr(self_evolve, "sha256", counted)
    entries = self_evolve.export_evidence(report, graph, deepcopy(diagnostics), tmp_path / "first", source)
    assert calls[source] == calls[markdown] == 1
    assert sum(count for path, count in calls.items() if path.suffix == ".png") == 1
    assert entries[0]["images"][0]["cell_ids"] == ["a", "b"]
    assert entries[0]["images"][0]["sha256"] == entries[1]["images"][0]["sha256"]
    markdown.write_text("changed")
    later = self_evolve.export_evidence(report, graph, deepcopy(diagnostics), tmp_path / "second", source)
    assert calls[source] == calls[markdown] == 2
    assert later[0]["markdown_sha256"] != entries[0]["markdown_sha256"]
