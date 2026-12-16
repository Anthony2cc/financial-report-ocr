"""Arithmetic authorization is independent of optional OCR-pattern explanations."""
from copy import deepcopy
from decimal import Decimal

import pytest

from src import glyph_repair as repair
from src.diagnostics import generate_diagnostics
from src.reconciler import Cell, Equation, Graph


def consensus_graph(raw, value, expected, reason=None):
    graph = Graph()
    graph.cells['x'] = Cell('x', None if value is None else Decimal(value), raw, Decimal(1), 'source', {},
                            {'missing_reason': reason, 'assumed_zero': reason in ('blank', 'dash')})
    for name in ['a', 'b']:
        graph.cells[name] = Cell(name, Decimal(expected), expected, Decimal(1), name, {})
        graph.equations.append(Equation(name, name, name, {'x': Decimal(-1), name: Decimal(1)}, 'x'))
    return graph


@pytest.mark.parametrize('raw, original, expected', [
    ('765432.10', '765432.10', '456312.00'),
    ('1000200.50', '1000200.50', '700100.40'),
    ('1234.00', '1234.00', '12.34'),
    ('1234.00', '1234.00', '-1234.00'),
    ('12.34', '12.34', '1234.00'),
    ('27.00', '27.00', '25.00'),  # unregistered 7 -> 5
    ('1,234,56,789.00', None, '1234567890.00'),
    ('OCR?', None, '175.32'),
])
def test_exact_locked_consensus_repairs_any_nonblank_source(raw, original, expected):
    graph = consensus_graph(raw, original, expected, 'unparseable' if original is None else None)
    before = deepcopy(graph)
    result = repair.repair_graph(graph)
    assert result.overrides == {'x': Decimal(expected)}
    assert result.logs[0]['repair_type'] == 'dual_rule_intersection'
    assert result.logs[0]['ocr_candidate_evidence'] == {'kind': 'arithmetic_consensus'}
    assert len(result.logs[0]['intersection_lock_equation_ids']) == 2
    assert graph == before


@pytest.mark.parametrize('raw, expected, kind', [('48,000,000.00', '40000000.00', 'glyph_confusion'),
                                              ('123.87', '123.78', 'digit_transposition')])
def test_configured_ocr_pattern_is_explanatory_log_only(raw, expected, kind):
    graph = consensus_graph(raw, raw.replace(',', ''), expected)
    result = repair.repair_dual_rule_intersections(graph)
    assert result.overrides['x'] == Decimal(expected)
    assert result.logs[0]['ocr_candidate_evidence']['kind'] == kind


def test_missing_ocr_explanation_cannot_veto_single_or_atomic_intersections(monkeypatch):
    monkeypatch.setattr(repair, 'dual_rule_source_evidence', lambda *args: None)
    graph = consensus_graph('48', '48', '40')
    assert repair.repair_dual_rule_intersections(graph).overrides == {'x': Decimal(40)}
    graph.cells['y'] = Cell('y', Decimal(48), '48', Decimal(1), 'source y', {})
    graph.equations[1].coefficients = {'y': Decimal(-1), 'b': Decimal(1)}
    graph.equations[1].target_id = 'y'
    graph.equations.append(Equation('linked', 'linked', 'linked', {'x': Decimal(-1), 'y': Decimal(1)}, 'x'))
    result = repair.repair_dual_rule_intersections(graph)
    assert result.overrides == {'x': Decimal(40), 'y': Decimal(40)}
    assert all(log['ocr_candidate_evidence']['kind'] == 'arithmetic_consensus' for log in result.logs)


@pytest.mark.parametrize('raw, reason', [('', 'blank'), ('-', 'dash'), ('', None), (' — – ', None),
                                        ('－', 'unparseable'), ('N/A', None), ('   ', 'unparseable'),
                                        ('48', 'blank')])
@pytest.mark.parametrize('parsed', [None, '0'])
def test_blank_or_dash_never_autofills_even_with_inconsistent_metadata(raw, reason, parsed):
    graph = consensus_graph(raw, parsed, '175.32', reason)
    before = deepcopy(graph)
    result = repair.repair_graph(graph)
    assert 'x' not in result.overrides
    diagnostics = generate_diagnostics(graph, overrides=result.overrides)
    assert all(item['intersection_candidates'][0]['candidate_value_yuan'] == '175.32' for item in diagnostics)
    assert all(item['intersection_candidates'][0]['automatic_repair'] is False for item in diagnostics)
    assert graph == before


def test_atomic_group_repairs_scale_errors_with_two_exact_proofs_per_member():
    graph = consensus_graph('12.34', '12.34', '1234')
    graph.cells['y'] = Cell('y', Decimal('12.34'), '12.34', Decimal(1), 'source y', {})
    graph.equations[1].coefficients = {'y': Decimal(-1), 'b': Decimal(1)}
    graph.equations[1].target_id = 'y'
    graph.equations.append(Equation('linked', 'linked', 'linked', {'x': Decimal(-1), 'y': Decimal(1)}, 'x'))
    result = repair.repair_dual_rule_intersections(graph)
    assert result.overrides == {'x': Decimal(1234), 'y': Decimal(1234)}
    assert len({log['atomic_batch_id'] for log in result.logs}) == 1
    for log in result.logs:
        assert len(log['independent_equation_ids']) >= 2
        assert len(log['expected_values_yuan']) == len(log['independent_equation_ids'])
        assert 'linked' in log['intersection_lock_equation_ids']
        assert log['atomic_system_rank'] == 2
    assert all(repair._residual(graph, eq, result.overrides) == 0 for eq in graph.equations)


def test_source_observation_remains_a_veto_not_an_ocr_pattern_gate():
    graph = consensus_graph('27', '27', '25')
    graph.cells['x'].metadata['source_review'] = {'permitted_effective_value_yuan': '27'}
    assert 'x' not in repair.repair_graph(graph).overrides
    graph.cells['x'].metadata['source_review']['permitted_effective_value_yuan'] = '25'
    assert repair.repair_graph(graph).overrides['x'] == Decimal(25)
