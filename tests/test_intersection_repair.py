from copy import deepcopy
from decimal import Decimal, localcontext

import pytest

from src import glyph_repair as repair
from src.diagnostics import generate_diagnostics, resolve_repaired_inputs
from src.reconciler import Cell, Equation, Graph


def graph_for(values, equations):
    graph = Graph()
    for name, value in values.items():
        graph.cells[name] = Cell(name, None if value is None else Decimal(value),
                                'unreadable' if value is None else str(value), Decimal(1), name, {})
    for name, coefficients, constant in equations:
        graph.equations.append(Equation(name, name, name, {i: Decimal(c) for i, c in coefficients.items()},
                                       next(iter(coefficients)), constant=Decimal(constant)))
    return graph


@pytest.mark.parametrize('second', [1, 2, -3])
def test_single_variable_duplicate_rows_do_not_establish_independence(second):
    graph = graph_for({'x': '27'}, [('a', {'x': 1}, '25'), ('b', {'x': second}, str(25 * second))])
    assert not repair.intersection_locks(*graph.equations, 'x')
    assert not repair.repair_dual_rule_intersections(graph).overrides


def test_independent_rows_with_proportional_shared_columns_do_not_lock_a_cell():
    graph = graph_for({'x': '27', 'y': '10', 'a': '35', 'b': '35'}, [
        ('a', {'x': 1, 'y': 1, 'a': -1}, '0'), ('b', {'x': 1, 'y': 1, 'b': -1}, '0')])
    assert repair.independent_equations(*graph.equations)
    assert not repair.intersection_locks(*graph.equations, 'x')
    assert not repair.repair_dual_rule_intersections(graph).overrides


def test_nonproportional_shared_columns_can_uniquely_lock():
    graph = graph_for({'x': '27', 'y': '10'}, [
        ('a', {'x': 1, 'y': 1}, '35'), ('b', {'x': 1, 'y': 2}, '45')])
    assert repair.intersection_locks(*graph.equations, 'x')
    assert repair.repair_dual_rule_intersections(graph).overrides == {'x': Decimal(25)}


@pytest.mark.parametrize('coefficient,multiplier', [('3', '1'), ('1', '3')])
def test_nonterminating_yuan_or_source_units_cannot_be_rounded_into_a_proof(coefficient, multiplier):
    graph = graph_for({'x': '27', 'a': '1', 'b': '1'}, [
        ('a', {'x': coefficient, 'a': -1}, '0'), ('b', {'x': coefficient, 'b': -1}, '0')])
    graph.cells['x'].unit_multiplier = Decimal(multiplier)
    assert not repair.repair_dual_rule_intersections(graph).overrides


def test_finite_decimal_proof_is_exact_beyond_default_decimal_precision():
    wanted = '12345678901234567890123456789012345678901234567890.1234567890123456789'
    graph = graph_for({'x': '1', 'a': wanted, 'b': wanted}, [
        ('a', {'x': 1, 'a': -1}, '0'), ('b', {'x': 1, 'b': -1}, '0')])
    with localcontext() as ctx:
        ctx.prec = 8
        result = repair.repair_dual_rule_intersections(graph)
    assert result.overrides == {'x': Decimal(wanted)}
    assert all(repair._residual(graph, eq, result.overrides) == 0 for eq in graph.equations)


def test_near_agreement_is_not_exact_consensus():
    graph = graph_for({'x': '27', 'a': '25', 'b': '25.000000001'}, [
        ('a', {'x': 1, 'a': -1}, '0'), ('b', {'x': 1, 'b': -1}, '0')])
    assert not repair.repair_dual_rule_intersections(graph).overrides


def test_two_different_locked_consensuses_are_ambiguous():
    graph = graph_for({'x': '27', 'a': '25', 'b': '25', 'c': '30', 'd': '30'}, [
        (name, {'x': 1, name: -1}, '0') for name in 'abcd'])
    result = repair.repair_dual_rule_intersections(graph)
    assert not result.overrides
    assert result.ambiguities[0]['reason'] == 'conflicting_expected_values'


def test_conflicting_hypotheses_remain_competitors_for_neighbouring_cells():
    graph = graph_for({'x': '27', 'y': '27', 'a': '25', 'b': '25', 'c': '30', 'd': '30', 'e': '25'}, [
        *((name, {'x': 1, name: -1}, '0') for name in 'abcd'),
        ('shared', {'x': 1, 'y': 1}, '52'), ('e', {'y': 1, 'e': -1}, '0')])
    result = repair.repair_dual_rule_intersections(graph)
    assert not result.overrides
    assert {item['reason'] for item in result.ambiguities} == {
        'conflicting_expected_values', 'multiple_intersection_candidates'}


def test_lone_disagreeing_neighbour_does_not_veto_a_locked_consensus():
    graph = graph_for({'x': '27', 'a': '25', 'b': '25', 'c': '30'}, [
        (name, {'x': 1, name: -1}, '0') for name in 'abc'])
    result = repair.repair_dual_rule_intersections(graph)
    assert result.overrides == {'x': Decimal(25)}


def test_competing_cells_do_not_win_by_order():
    graph = graph_for({'x': '27', 'y': '27', 'a': '25', 'b': '25'}, [
        ('shared', {'x': 1, 'y': 1}, '52'), ('a', {'x': 1, 'a': -1}, '0'),
        ('b', {'y': 1, 'b': -1}, '0')])
    result = repair.repair_dual_rule_intersections(graph)
    assert not result.overrides
    assert result.ambiguities[0]['reason'] == 'multiple_intersection_candidates'
    graph.equations.reverse()
    assert not repair.repair_dual_rule_intersections(graph).overrides


def test_single_and_atomic_candidates_compete_before_either_applies():
    graph = graph_for({'x': '27', 'y': '27', 'z': '27', 'a': '25', 'b': '25', 'c': '25'}, [
        ('shared', {'x': 1, 'z': 1}, '52'), ('a', {'x': 1, 'a': -1}, '0'),
        ('b', {'y': 1, 'b': -1}, '0'), ('c', {'z': 1, 'c': -1}, '0'),
        ('linked', {'x': 1, 'y': -1}, '0')])
    result = repair.repair_dual_rule_intersections(graph)
    assert not result.overrides
    assert any(item['reason'] == 'multiple_joint_candidates' for item in result.ambiguities)


@pytest.mark.parametrize('atomic', [False, True])
def test_exact_balanced_rule_cannot_be_perturbed_even_within_tolerance(atomic):
    graph = graph_for({'x': '27', 'y': '27', 'a': '25', 'b': '25', 'p': '0'}, [
        ('a', {'x': 1, 'a': -1}, '0'),
        ('b', {'y' if atomic else 'x': 1, 'b': -1}, '0'),
        ('guard', {'p': 1, 'x': '.0001'}, '.0027')])
    if atomic:
        graph.equations.append(Equation('linked', '', '', {'x': Decimal(1), 'y': Decimal(-1)}, 'x'))
    assert not repair.repair_dual_rule_intersections(graph).overrides


def test_atomic_link_used_as_lock_must_be_exact_not_merely_balanced():
    graph = graph_for({'x': '27', 'y': '27', 'a': '25', 'b': '25.005'}, [
        ('a', {'x': 1, 'a': -1}, '0'), ('b', {'y': 1, 'b': -1}, '0'),
        ('linked', {'x': 1, 'y': -1}, '0')])
    assert not repair.repair_dual_rule_intersections(graph).overrides


def test_blank_member_cannot_be_filled_through_atomic_path():
    graph = graph_for({'x': '0', 'y': '0', 'a': '25', 'b': '25'}, [
        ('a', {'x': 1, 'a': -1}, '0'), ('b', {'y': 1, 'b': -1}, '0'),
        ('linked', {'x': 1, 'y': -1}, '0')])
    graph.cells['y'].raw_text = '-'
    assert not repair.repair_dual_rule_intersections(graph).overrides


def test_unparseable_input_resolution_requires_exact_locking_equations():
    graph = graph_for({'x': None, 'a': '25', 'b': '25'}, [
        ('a', {'x': 1, 'a': -1}, '0'), ('b', {'x': 1, 'b': -1}, '0')])
    graph.cells['x'].metadata.update(missing_reason='unparseable', unit='元')
    graph.skipped = [{'rule_id': 'input.amount', 'status': 'blocked', 'suspect_cells': ['x']}]
    original = deepcopy(graph)
    result = repair.repair_dual_rule_intersections(graph)
    resolved, resolutions = resolve_repaired_inputs(graph, result.overrides, result.logs)
    assert resolved.skipped[0]['status'] == 'resolved_by_repair'
    assert len(resolutions) == 1
    forged = deepcopy(result.logs)
    forged[0]['intersection_lock_equation_ids'] = []
    assert not resolve_repaired_inputs(graph, result.overrides, forged)[1]
    graph.equations[1].constant = Decimal('.000001')
    assert not resolve_repaired_inputs(graph, result.overrides, result.logs)[1]
    graph.equations[1].constant = Decimal(0)
    assert graph == original


def test_blank_diagnostic_requires_independent_exact_intersection():
    graph = graph_for({'x': None}, [('a', {'x': 1}, '25'), ('b', {'x': 2}, '50')])
    graph.cells['x'].raw_text = ''
    assert all(not item['intersection_candidates'] for item in generate_diagnostics(graph))
