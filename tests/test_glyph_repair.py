from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path

import pytest

from src import glyph_repair as repair
from src.reconciler import Cell, Equation, Graph


def make_graph(values, equations):
    graph = Graph()
    for name, value in values.items():
        graph.cells[name] = Cell(name, None if value is None else Decimal(value),
                                 'unreadable' if value is None else str(value), Decimal(1), name, {})
    for name, coefficients, constant in equations:
        graph.equations.append(Equation(name, name, name, {i: Decimal(c) for i, c in coefficients.items()},
                                       next(iter(coefficients)), constant=Decimal(constant)))
    return graph


def glyph_rules(tmp_path, **policy):
    document = json.loads(Path('rules/glyph_rules.json').read_text())
    document['repair_policy'].update(policy)
    (tmp_path / 'glyph_rules.json').write_text(json.dumps(document))
    return tmp_path


def test_single_character_default_and_shipped_policy_apply_without_mutating_source():
    assert repair.GlyphConfig({}, 2, 2, 100, 10, '').single_rule_glyph_evidence == 'apply'
    assert repair.load_glyph_rules().single_rule_glyph_evidence == 'apply'
    graph = make_graph({'x': '48'}, [('eq', {'x': 1}, '40')])
    original = deepcopy(graph)
    result = repair.repair_glyphs(graph)
    assert result.overrides == {'x': Decimal(40)}
    assert len(result.logs[0]['changes']) == 1
    assert result.logs[0]['single_rule_evidence'] is True
    assert graph == original


def test_missing_policy_defaults_apply_and_review_only_remains_configurable(tmp_path):
    rules = glyph_rules(tmp_path)
    document = json.loads((rules / 'glyph_rules.json').read_text())
    del document['repair_policy']['single_rule_glyph_evidence']
    (rules / 'glyph_rules.json').write_text(json.dumps(document))
    assert repair.load_glyph_rules(rules).single_rule_glyph_evidence == 'apply'
    graph = make_graph({'x': '48'}, [('eq', {'x': 1}, '40')])
    first = repair.repair_glyphs(graph, rules)
    assert first.overrides == {'x': Decimal(40)}
    glyph_rules(tmp_path, single_rule_glyph_evidence='leave_for_review')
    second = repair.repair_glyphs(graph, rules)
    assert not second.overrides
    assert first.config_fingerprint != second.config_fingerprint
    assert second.ambiguities[0]['reason'] == 'single_rule_glyph_evidence_needs_review'


def test_two_character_candidate_needs_two_locking_rules():
    graph = make_graph({'x': '88'}, [('eq', {'x': 1}, '33')])
    result = repair.repair_glyphs(graph)
    assert not result.overrides
    assert result.ambiguities[0]['reason'] == 'two_digit_change_needs_two_rules'
    graph.equations.append(Equation('scaled', 'scaled', 'scaled', {'x': Decimal(2)}, 'x', constant=Decimal(66)))
    assert not repair.repair_glyphs(graph).overrides  # duplicate does not add proof
    graph.cells['a'] = Cell('a', Decimal(33), '33', Decimal(1), 'a', {})
    graph.equations.append(Equation('independent', 'independent', 'independent',
                                    {'x': Decimal(-1), 'a': Decimal(1)}, 'x'))
    assert repair.repair_glyphs(graph).overrides == {'x': Decimal(33)}


def test_equal_priority_candidates_connected_only_by_unsettled_bridge_remain_ambiguous():
    graph = make_graph({'x': '48', 'y': '68', 'z': '100'}, [
        ('left', {'x': 1}, '40'), ('right', {'y': 1}, '60'),
        ('bridge', {'x': 1, 'y': 1, 'z': 1}, '200'),
    ])
    result = repair.repair_glyphs(graph)
    assert not result.overrides
    assert result.ambiguities[0]['reason'] == 'multiple_numeric_candidates'
    assert {candidate['cell_id'] for candidate in result.ambiguities[0]['candidates']} == {'x', 'y'}


def test_disconnected_unique_candidates_can_both_apply():
    graph = make_graph({'x': '48', 'y': '68'}, [('left', {'x': 1}, '40'), ('right', {'y': 1}, '60')])
    assert repair.repair_glyphs(graph).overrides == {'x': Decimal(40), 'y': Decimal(60)}


@pytest.mark.parametrize('other', ['unbalanced', 'incomplete', 'balanced_exact', 'balanced_tolerance'])
def test_single_rule_never_worsens_a_neighbour_even_inside_tolerance(other):
    graph = make_graph({'x': '48', 'p': '0'}, [('failed', {'x': 1}, '40')])
    if other == 'unbalanced':
        graph.equations.append(Equation('neighbour', '', '', {'x': Decimal(1)}, 'x', constant=Decimal(100)))
    elif other == 'incomplete':
        graph.cells['p'].value = None
        graph.equations.append(Equation('neighbour', '', '', {'x': Decimal(1), 'p': Decimal(1)}, 'x'))
    else:
        constant = '.0048' if other == 'balanced_exact' else '.00481'
        graph.equations.append(Equation('neighbour', '', '', {'p': Decimal(1), 'x': Decimal('.0001')},
                                        'p', constant=Decimal(constant)))
    assert not repair.repair_glyphs(graph).overrides


def test_truncated_search_blocks_entire_connected_failed_group(tmp_path):
    graph = make_graph({'x': '48', 'u': '48', 'v': '68'}, [
        ('left', {'x': 1}, '40'), ('bridge', {'x': 1, 'u': 2, 'v': 2}, '264')])
    rules = glyph_rules(tmp_path, max_candidates_per_equation=1)
    result = repair.repair_glyphs(graph, rules)
    assert not result.overrides
    assert any(item['reason'] == 'candidate_budget_exceeded' for item in result.ambiguities)


@pytest.mark.parametrize('raw,parsed,wanted,multiplier', [
    ('(48.00)', '-48.00', '-40', '1'), ('8.38', '83800', '83600', '10000'),
])
def test_single_character_preserves_sign_and_source_unit_place_values(raw, parsed, wanted, multiplier):
    graph = make_graph({'x': parsed}, [('equation', {'x': 1}, wanted)])
    graph.cells['x'].raw_text = raw
    graph.cells['x'].unit_multiplier = Decimal(multiplier)
    result = repair.repair_glyphs(graph)
    assert result.overrides == {'x': Decimal(wanted)}
    assert len(result.logs[0]['changes']) == 1


def test_exact_elimination_required_not_just_a_tolerance_match():
    graph = make_graph({'x': '48'}, [('eq', {'x': 1}, '40.001')])
    assert not repair.repair_glyphs(graph).overrides


def test_legacy_false_policy_flags_do_not_disable_mathematical_guards(tmp_path):
    rules = glyph_rules(tmp_path, require_exact_balance=False, protect_balanced_rules=False,
                        ambiguous_candidates='reject')
    assert repair.load_glyph_rules(rules)
    graph = make_graph({'x': '48'}, [('failed', {'x': 1}, '40'), ('balanced', {'x': 1}, '48')])
    assert not repair.repair_glyphs(graph, rules).overrides
    graph = make_graph({'x': '48', 'y': '48'}, [('ambiguous', {'x': 1, 'y': 1}, '88')])
    assert not repair.repair_glyphs(graph, rules).overrides
    graph = make_graph({'x': '48'}, [('inexact', {'x': 1}, '40.001')])
    assert not repair.repair_glyphs(graph, rules).overrides


@pytest.mark.parametrize('key,value', [('max_digit_changes', 1.0), ('max_digit_changes', True),
    ('max_digit_changes', 3), ('max_decimal_places', 3), ('max_rounds', 0),
    ('max_candidates_per_equation', 100001), ('require_exact_balance', 1),
    ('protect_balanced_rules', 'false'), ('ambiguous_candidates', 'apply'),
    ('single_rule_glyph_evidence', []), ('single_rule_glyph_evidence', 'yes')])
def test_invalid_policy_types_ranges_and_enums_are_rejected(tmp_path, key, value):
    with pytest.raises(ValueError):
        repair.load_glyph_rules(glyph_rules(tmp_path, **{key: value}))
