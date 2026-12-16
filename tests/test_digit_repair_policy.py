from decimal import Decimal
from fractions import Fraction
import json
from pathlib import Path

import pytest

from src.digit_transposition_repair import load_transposition_rules, search_swaps
from src.glyph_repair import dual_rule_source_evidence, load_glyph_rules, repair_digit_transpositions
from src.reconciler import Cell, Equation, Graph


def config_dir(tmp_path, features=None, policy=None, enabled=True):
    data = json.loads(Path('rules/digit_transposition_rules.json').read_text())
    data['candidate_features'].update(features or {})
    data['repair_policy'].update(policy or {})
    data['enabled'] = enabled
    (tmp_path / 'digit_transposition_rules.json').write_text(json.dumps(data))
    (tmp_path / 'glyph_rules.json').write_bytes(Path('rules/glyph_rules.json').read_bytes())
    return tmp_path


def test_single_rule_transposition_remains_distinct_from_two_glyph_substitutions():
    graph = Graph(cells={'x': Cell('x', Decimal('123.87'), '123.87', Decimal(1), 'x', {})},
                  equations=[Equation('eq', 'eq', 'eq', {'x': Decimal(1)}, 'x', constant=Decimal('123.78'))])
    result = repair_digit_transpositions(graph)
    assert result.overrides == {'x': Decimal('123.78')}
    assert result.logs[0]['repair_type'] == 'digit_transposition'
    assert len(result.logs[0]['changes']) == 2


def test_valid_strategy_changes_load_and_take_effect_without_restart(tmp_path):
    directory = config_dir(tmp_path, features={'max_position_distance': None, 'allow_cross_decimal_point': False},
                           policy={'require_exact_balance': False, 'protect_balanced_rules': False,
                                   'ambiguous_candidates': 'reject', 'max_position_pairs': 10})
    config = load_transposition_rules(directory)
    swaps = search_swaps('123', Fraction(198), config)
    assert swaps.candidates[0].repaired_raw_text == '321'
    cell = Cell('x', Decimal(123), '123', Decimal(1), 'x', {})
    assert dual_rule_source_evidence(cell, Decimal(321), load_glyph_rules(directory), config)['kind'] == 'digit_transposition'
    config_dir(tmp_path, features={'max_position_distance': 1}, enabled=False)
    updated = load_transposition_rules(directory)
    assert updated.fingerprint != config.fingerprint
    assert not search_swaps('123', Fraction(198), updated).candidates


def test_false_flags_do_not_permit_inexact_or_balanced_breaking_swap(tmp_path):
    directory = config_dir(tmp_path, policy={'require_exact_balance': False, 'protect_balanced_rules': False})
    graph = Graph(cells={'x': Cell('x', Decimal('123.87'), '123.87', Decimal(1), 'x', {})},
                  equations=[Equation('eq', '', '', {'x': Decimal(1)}, 'x', constant=Decimal('123.78001'))])
    assert not repair_digit_transpositions(graph, directory).overrides
    graph.equations[0].constant = Decimal('123.78')
    graph.equations.append(Equation('guard', '', '', {'x': Decimal(1)}, 'x', constant=Decimal('123.87')))
    assert not repair_digit_transpositions(graph, directory).overrides


@pytest.mark.parametrize('section,key,value', [('features', 'max_decimal_places', True),
    ('features', 'max_decimal_places', 3), ('features', 'max_position_distance', 0),
    ('features', 'max_position_distance', 1.5), ('features', 'allow_cross_decimal_point', 'true'),
    ('features', 'decimal_radix', 10.0), ('features', 'digit_count', 3),
    ('features', 'difference_divisor', 8), ('policy', 'max_position_pairs', 0),
    ('policy', 'max_candidates_per_equation', True), ('policy', 'require_exact_balance', 'false'),
    ('policy', 'protect_balanced_rules', 1), ('policy', 'ambiguous_candidates', 'apply')])
def test_invalid_strategy_values_are_rejected(tmp_path, section, key, value):
    directory = config_dir(tmp_path, **{section: {key: value}})
    with pytest.raises(ValueError):
        load_transposition_rules(directory)
