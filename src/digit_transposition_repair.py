"""Hot-loaded positional digit swaps, distinct from glyph substitutions.

The multiple-of-nine feature is only a search filter. A candidate must swap
exactly two different existing digits and have the exact requested value delta.
Graph-level proof, ambiguity and protection decisions belong to glyph_repair.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import re
from typing import Optional
import unicodedata
from .numeric_token import parse_numeric_token


@dataclass(frozen=True)
class TranspositionConfig:
    enabled: bool
    divisor: int
    max_decimal_places: int
    max_position_distance: Optional[int]
    allow_cross_decimal_point: bool
    max_position_pairs: int
    max_candidates_per_equation: int
    fingerprint: str


@dataclass(frozen=True)
class SwapCandidate:
    repaired_raw_text: str
    delta: Fraction
    changes: tuple[dict, dict]


@dataclass(frozen=True)
class SwapSearch:
    original_value: Optional[Fraction]
    candidates: tuple[SwapCandidate, ...] = ()
    complete: bool = True


def load_transposition_rules(rules_dir="rules") -> TranspositionConfig:
    path = Path(rules_dir) / "digit_transposition_rules.json"
    raw = path.read_bytes()
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("schema_version") != "1.0" or isinstance(data.get("version"), bool) or not isinstance(data.get("version"), int) or data["version"] < 1:
        raise ValueError("Invalid digit transposition configuration version")
    features = data.get("candidate_features", {})
    policy = data.get("repair_policy", {})
    if not isinstance(features, dict) or not isinstance(policy, dict):
        raise ValueError("Transposition features and policy must be objects")
    for key, required in (("decimal_radix", 10), ("difference_divisor", 9), ("digit_count", 2)):
        # These describe the decimal-swap identity, not an adjustable strategy.
        if type(features.get(key)) is not int or features[key] != required:
            raise ValueError("Decimal transposition requires two digits and divisor radix minus one")
    places = features.get("max_decimal_places", 2)
    if isinstance(places, bool) or not isinstance(places, int) or not 0 <= places <= 2:
        raise ValueError("max_decimal_places must be between zero and two")
    distance = features.get("max_position_distance")
    if distance is not None and (isinstance(distance, bool) or not isinstance(distance, int) or distance < 1):
        raise ValueError("max_position_distance must be null or a positive integer")
    # Legacy flags are type-checked, not pinned to current defaults. Exact
    # deltas, balanced-rule protection and uniqueness remain engine invariants.
    for key in ("require_exact_balance", "protect_balanced_rules"):
        if not isinstance(policy.get(key, True), bool):
            raise ValueError(key + " must be a boolean")
    if policy.get("ambiguous_candidates", "leave_for_review") not in ("leave_for_review", "reject"):
        raise ValueError("ambiguous_candidates must be leave_for_review or reject")
    budgets = [policy.get(k) for k in ("max_position_pairs", "max_candidates_per_equation")]
    if any(isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 100000 for v in budgets):
        raise ValueError("Transposition search budgets must be positive bounded integers")
    enabled = data.get("enabled")
    cross = features.get("allow_cross_decimal_point", True)
    if not isinstance(enabled, bool) or not isinstance(cross, bool):
        raise ValueError("Transposition flags must be booleans")
    return TranspositionConfig(enabled, features["difference_divisor"], places, distance, cross,
                               budgets[0], budgets[1], hashlib.sha256(raw).hexdigest())


def search_swaps(raw_text: str, source_delta: Fraction, config: TranspositionConfig) -> SwapSearch:
    token = parse_numeric_token(raw_text)
    if token is None:
        return SwapSearch(None)
    text, number, original = token.text, token.normalized, token.value
    if not config.enabled or not source_delta:
        return SwapSearch(original)
    # Use source-unit precision; yuan conversion and equation coefficients must
    # already have been removed from the requested cell delta by the caller.
    scaled = source_delta * 10 ** config.max_decimal_places
    if scaled.denominator != 1 or scaled.numerator % config.divisor:
        return SwapSearch(original)
    decimal_index = text.find(".")
    integers = list(token.integer_digits)
    decimals = list(token.decimal_digits)
    positions = [(i, c, len(integers) - offset - 1) for offset, (i, c) in enumerate(integers)]
    positions += [(i, c, -offset - 1) for offset, (i, c) in enumerate(decimals)
                  if offset < config.max_decimal_places]
    sign = token.sign
    candidates, attempts = [], 0
    for offset, (i, a, p) in enumerate(positions):
        for j, b, q in positions[offset+1:]:
            if a == b or (not config.allow_cross_decimal_point and (p < 0) != (q < 0)):
                continue
            if config.max_position_distance is not None and abs(p-q) > config.max_position_distance:
                continue
            attempts += 1
            if attempts > config.max_position_pairs:
                return SwapSearch(original, complete=False)
            place_p = Fraction(10 ** p) if p >= 0 else Fraction(1, 10 ** -p)
            place_q = Fraction(10 ** q) if q >= 0 else Fraction(1, 10 ** -q)
            delta = sign * (int(b) - int(a)) * (place_p - place_q)
            if delta != source_delta:
                continue
            output = list(text)
            output[i], output[j] = b, a
            changes = ({"raw_index": i, "decimal_place": p, "from_char": a, "to_char": b},
                       {"raw_index": j, "decimal_place": q, "from_char": b, "to_char": a})
            candidates.append(SwapCandidate("".join(output), delta, changes))
    return SwapSearch(original, tuple(candidates))
