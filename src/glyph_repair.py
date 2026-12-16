"""Conservative equation-intersection and numeric-glyph repair.

All amounts in the reconciliation graph are derived yuan Decimals. This module
never changes the graph's cells, raw OCR text, or the phase-one report. It returns
an overlay plus auditable proofs. Arithmetic used for deciding repairs is exact
rational arithmetic; the graph's tolerance only decides which existing equations
are protected, never whether a proposed repair is exact.
"""
from __future__ import annotations

from copy import deepcopy
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from functools import wraps
from hashlib import sha256
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional
from types import MappingProxyType
import json
import re
import unicodedata
from .numeric_token import parse_numeric_token


@dataclass
class RepairResult:
    overrides: dict[str, Decimal] = field(default_factory=dict)
    logs: list[dict[str, Any]] = field(default_factory=list)
    ambiguities: list[dict[str, Any]] = field(default_factory=list)
    config_fingerprint: str = ""


@dataclass(frozen=True)
class GlyphConfig:
    replacements: dict[str, tuple[str, ...]]
    max_digit_changes: int
    max_decimal_places: int
    max_candidates_per_equation: int
    max_rounds: int
    fingerprint: str
    # One-rule, one-character candidates still need global uniqueness and safety.
    single_rule_glyph_evidence: str = "apply"


def load_glyph_rules(rules_dir: str | Path = "rules") -> GlyphConfig:
    """Read and validate on every invocation; no process-wide stale cache."""
    directory = Path(rules_dir)
    path = directory if directory.is_file() else directory / "glyph_rules.json"
    data = path.read_bytes()
    payload = json.loads(data.decode("utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("confusion_pairs"), list):
        raise ValueError("glyph_rules.json must contain a confusion_pairs list")
    replacements: dict[str, set[str]] = {}
    seen = set()
    for entry in payload["confusion_pairs"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("chars"), list):
            raise ValueError("Each glyph confusion pair must have chars")
        pair = entry["chars"]
        if len(pair) != 2 or any(not isinstance(c, str) or not re.fullmatch(r"[0-9]", c) for c in pair) or pair[0] == pair[1]:
            raise ValueError("Glyph pairs must contain two different ASCII digits")
        key = tuple(sorted(pair))
        if key in seen:
            raise ValueError("Duplicate glyph confusion pair")
        seen.add(key)
        if not isinstance(entry.get("enabled", True), bool):
            raise ValueError("Glyph pair enabled must be a boolean")
        if entry.get("enabled", True):
            a, b = pair
            replacements.setdefault(a, set()).add(b)
            replacements.setdefault(b, set()).add(a)
    policy = payload.get("repair_policy", {})
    if not isinstance(policy, dict):
        raise ValueError("repair_policy must be an object")
    changes = policy.get("max_digit_changes", 2)
    places = policy.get("max_decimal_places", 2)
    budget = policy.get("max_candidates_per_equation", 4096)
    rounds = policy.get("max_rounds", 100)
    if isinstance(changes, bool) or not isinstance(changes, int) or changes not in (1, 2):
        raise ValueError("max_digit_changes must be 1 or 2")
    if isinstance(places, bool) or not isinstance(places, int) or not 0 <= places <= 2:
        raise ValueError("max_decimal_places must be between 0 and 2")
    for name, value in (("max_candidates_per_equation", budget), ("max_rounds", rounds)):
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 100000:
            raise ValueError(name + " must be a positive bounded integer")
    # Accept policy revisions, rather than pinning them to today's defaults.
    # Exact proofs, balanced-rule protection and uniqueness remain engine
    # invariants even when a legacy policy flag is false.
    for name in ("require_exact_balance", "protect_balanced_rules"):
        if not isinstance(policy.get(name, True), bool):
            raise ValueError(name + " must be a boolean")
    if policy.get("ambiguous_candidates", "leave_for_review") not in ("leave_for_review", "reject"):
        raise ValueError("ambiguous_candidates must be leave_for_review or reject")
    single_rule = policy.get("single_rule_glyph_evidence", "apply")
    if single_rule not in ("apply", "leave_for_review"):
        raise ValueError("single_rule_glyph_evidence must be apply or leave_for_review")
    return GlyphConfig({c: tuple(sorted(others)) for c, others in replacements.items()},
                       changes, places, budget, rounds, sha256(data).hexdigest(), single_rule_glyph_evidence=single_rule)


def _fraction(value: Any) -> Optional[Fraction]:
    if value is None:
        return None
    if isinstance(value, Fraction):
        return value
    decimal = value if isinstance(value, Decimal) else Decimal(str(value))
    if not decimal.is_finite():
        raise ValueError("Non-finite amount in reconciliation graph")
    return Fraction(decimal)


def _decimal(value: Fraction) -> Optional[Decimal]:
    """Only represent terminating decimals; never silently round a proof."""
    denominator = value.denominator
    twos = fives = 0
    while denominator % 2 == 0:
        denominator //= 2
        twos += 1
    while denominator % 5 == 0:
        denominator //= 5
        fives += 1
    if denominator != 1:
        return None
    places = max(twos, fives)
    numerator = value.numerator * (2 ** (places - twos)) * (5 ** (places - fives))
    sign = 1 if numerator < 0 else 0
    digits = tuple(int(c) for c in str(abs(numerator)))
    return Decimal((sign, digits, -places))


class _ExactArithmetic:
    """One repair invocation's immutable graph and bounded overlay snapshots.

    Graph cells/equations never change during repair. Overlays do change in
    place, so cache by their actual contents, never by dictionary identity.
    A state retains only equations visited under that overlay; temporary trial
    states are evicted while source amounts and coefficients stay compiled.
    """
    def __init__(self, graph):
        self.graph = graph
        self.values = {identifier: Fraction(0) if cell.value is None and cell.metadata.get("assumed_zero")
                       else _fraction(cell.value) for identifier, cell in graph.cells.items()}
        self.coefficients = {id(e): MappingProxyType({i: _fraction(c) for i, c in e.coefficients.items() if c != 0})
                             for e in graph.equations}
        self.constants = {id(e): _fraction(getattr(e, "constant", Decimal("0"))) for e in graph.equations}
        self.tolerances = {id(e): _fraction(e.metadata.get("tolerance_yuan", graph.tolerance))
                           for e in graph.equations}
        self.states = OrderedDict()

    def state(self, overrides):
        key = frozenset(overrides.items())
        if key not in self.states:
            self.states[key] = ({i: _fraction(value) for i, value in overrides.items()}, {})
            if len(self.states) > 64:
                self.states.popitem(last=False)
        else:
            self.states.move_to_end(key)
        return self.states[key]

    def summary(self, equation, overrides):
        values, summaries = self.state(overrides)
        key = id(equation)
        if key not in summaries:
            total, missing = Fraction(0), set()
            for identifier, coefficient in self.coefficients[key].items():
                value = values[identifier] if identifier in values else self.values.get(identifier)
                if value is None:
                    missing.add(identifier)
                else:
                    total += coefficient * value
            summaries[key] = total, frozenset(missing)
        return summaries[key]


_ARITHMETIC = ContextVar("repair_exact_arithmetic", default=None)


def _with_exact_arithmetic(function):
    @wraps(function)
    def run(graph, *args, **kwargs):
        active = _ARITHMETIC.get()
        if active is not None and active.graph is graph:
            return function(graph, *args, **kwargs)
        token = _ARITHMETIC.set(_ExactArithmetic(graph))
        try:
            return function(graph, *args, **kwargs)
        finally:
            _ARITHMETIC.reset(token)
    return run


def _effective(graph: Any, cell_id: str, overrides: dict[str, Decimal]) -> Optional[Fraction]:
    active = _ARITHMETIC.get()
    if active is not None and active.graph is graph:
        if cell_id not in overrides:
            return active.values.get(cell_id)
        return active.state(overrides)[0][cell_id]
    if cell_id in overrides:
        return _fraction(overrides[cell_id])
    cell = graph.cells.get(cell_id)
    if cell is None:
        return None
    if cell.value is None and cell.metadata.get("assumed_zero"):
        return Fraction(0)
    return _fraction(cell.value)


def _coefficients(equation: Any) -> Mapping[str, Fraction]:
    active = _ARITHMETIC.get()
    if active is not None and id(equation) in active.coefficients:
        return active.coefficients[id(equation)]
    return {cell_id: _fraction(value) for cell_id, value in equation.coefficients.items() if value != 0}


def _residual(graph: Any, equation: Any, overrides: dict[str, Decimal]) -> Optional[Fraction]:
    active = _ARITHMETIC.get()
    if active is not None and active.graph is graph and id(equation) in active.coefficients:
        total, missing = active.summary(equation, overrides)
        return None if missing else active.constants[id(equation)] - total
    total = Fraction(0)
    for cell_id, coefficient in _coefficients(equation).items():
        value = _effective(graph, cell_id, overrides)
        if value is None:
            return None
        total += coefficient * value
    return _fraction(getattr(equation, "constant", Decimal("0"))) - total


def _status(graph: Any, equation: Any, overrides: dict[str, Decimal]) -> str:
    residual = _residual(graph, equation, overrides)
    if residual is None:
        return "incomplete"
    target_coefficient = _coefficients(equation).get(equation.target_id)
    if not target_coefficient:
        return "incomplete"
    diff = residual / target_coefficient
    active = _ARITHMETIC.get()
    tolerance = (active.tolerances[id(equation)]
                 if active is not None and active.graph is graph and id(equation) in active.tolerances
                 else _fraction(equation.metadata.get("tolerance_yuan", graph.tolerance)))
    return "balanced" if abs(diff) <= tolerance else "unbalanced"


def _expected(graph: Any, equation: Any, cell_id: str, overrides: dict[str, Decimal]) -> Optional[Fraction]:
    coefficients = _coefficients(equation)
    if not coefficients.get(equation.target_id):
        return None
    coefficient = coefficients.get(cell_id)
    if not coefficient:
        return None
    active = _ARITHMETIC.get()
    if active is not None and active.graph is graph and id(equation) in active.coefficients:
        total, missing = active.summary(equation, overrides)
        if missing and missing != {cell_id}:
            return None
        current = _effective(graph, cell_id, overrides)
        if current is not None:
            total -= coefficient * current
        return (active.constants[id(equation)] - total) / coefficient
    total = Fraction(0)
    for other_id, other_coefficient in coefficients.items():
        if other_id == cell_id:
            continue
        value = _effective(graph, other_id, overrides)
        if value is None:
            return None
        total += other_coefficient * value
    return (_fraction(getattr(equation, "constant", Decimal("0"))) - total) / coefficient


def independent_equations(first: Any, second: Any) -> bool:
    """Two linear equations are independent iff their coefficient rows have rank 2.

    A different rule name, a different target, or a scaled copy alone cannot
    certify independence. Constants do not turn duplicate coefficient rows into
    two independent measurements of a cell.
    """
    left, right = _coefficients(first), _coefficients(second)
    keys = set(left) | set(right)
    if not left or not right:
        return False
    pivot = next((key for key in keys if left.get(key, 0)), None)
    if pivot is None:
        return False
    scale = right.get(pivot, Fraction(0)) / left[pivot]
    return any(right.get(key, Fraction(0)) != scale * left.get(key, Fraction(0)) for key in keys)


def intersection_locks(first: Any, second: Any, cell_id: str) -> bool:
    """Independent rows must single out this cell, not a proportional neighbour.

    Sharing other cells is allowed only when their coefficient columns cannot
    explain both residuals by the same single-cell correction.
    """
    left, right = _coefficients(first), _coefficients(second)
    a, b = left.get(cell_id), right.get(cell_id)
    if not a or not b or not independent_equations(first, second):
        return False
    # Another shared cell with a proportional coefficient column would explain
    # both residuals equally well, so the pair would not single this cell out.
    return all(left[other] * b != right[other] * a
               for other in set(left) & set(right) if other != cell_id)


def _linear_rank(equations: list[Any], cell_ids: Optional[set[str]] = None) -> int:
    """Count independent proofs, so duplicate/derived rules cannot boost priority."""
    basis: dict[str, dict[str, Fraction]] = {}
    for equation in equations:
        row = {key: value for key, value in _coefficients(equation).items()
               if cell_ids is None or key in cell_ids}
        for pivot, base in basis.items():
            factor = row.get(pivot, Fraction(0))
            if factor:
                row = {key: row.get(key, Fraction(0)) - factor * base.get(key, Fraction(0))
                       for key in set(row) | set(base)}
                row = {key: value for key, value in row.items() if value}
        if row:
            pivot = sorted(row)[0]
            factor = row[pivot]
            basis[pivot] = {key: value / factor for key, value in row.items()}
    return len(basis)


def _touching(graph: Any) -> dict[str, list[Any]]:
    result: dict[str, list[Any]] = {}
    for equation in graph.equations:
        for cell_id in _coefficients(equation):
            result.setdefault(cell_id, []).append(equation)
    return result


def _protected(graph: Any, overrides: dict[str, Decimal]) -> set[str]:
    return {equation.id for equation in graph.equations if _status(graph, equation, overrides) == "balanced"}


def _review_allows(graph: Any, cell_id: str, value: Decimal, touching: dict[str, list[Any]]) -> bool:
    """Development-time source observations veto proposals; absent in production."""
    observation = graph.cells[cell_id].metadata.get("source_review")
    if observation is not None:
        return _fraction(value) == _fraction(observation["permitted_effective_value_yuan"])
    return not any(e.metadata.get("review_reference_discrepancy") for e in touching.get(cell_id, []))


def _safe_proof(graph: Any, cell_id: str, value: Decimal, overrides: dict[str, Decimal],
                touching: dict[str, list[Any]], protected: set[str], *,
                no_worsening: bool = False) -> Optional[list[Any]]:
    """Equations a proposal settles exactly, or None if it harms any other.

    Tolerance decides whether a rule needs repair, never whether a repair may
    disturb it: a balanced rule keeps a residual no larger than it had, so an
    exact one stays exact. With ``no_worsening`` (edits resting on character
    evidence alone) a failed or incomplete neighbour must not get worse either.
    """
    if not _review_allows(graph, cell_id, value, touching):
        return None
    proposed = dict(overrides)
    proposed[cell_id] = value
    resolved = []
    for equation in touching.get(cell_id, []):
        before = _status(graph, equation, overrides)
        after = _status(graph, equation, proposed)
        if equation.id in protected and after != "balanced":
            return None
        old_residual, new_residual = _residual(graph, equation, overrides), _residual(graph, equation, proposed)
        if before == "balanced" and abs(new_residual) > abs(old_residual):
            return None
        if no_worsening and before != "balanced" and (
                old_residual is None or new_residual is None or abs(new_residual) > abs(old_residual)):
            return None
        if before != "balanced" and _residual(graph, equation, proposed) == 0:
            resolved.append(equation)
    return resolved


def _units(cell: Any, value: Any) -> Optional[Decimal]:
    amount, multiplier = _fraction(value), _fraction(cell.unit_multiplier)
    return None if amount is None or not multiplier else _decimal(amount / multiplier)


def _change_class(source: Optional[Decimal], value: Decimal) -> str:
    """How the repaired amount differs from the parsed source amount.

    An arithmetic proof says what the cell must be, not what kind of misread
    produced it. This label lets a reviewer and the statistics tell a one-digit
    slip from a change no character-level reading error explains.
    """
    if source is None:
        return "source_missing"
    if source == value:
        return "unchanged"
    if source == value.copy_negate():
        return "sign_flip"
    if source and value and (source < 0) == (value < 0):
        ratio = _fraction(value) / _fraction(source)
        if any(ratio in (Fraction(10) ** n, Fraction(1, 10 ** n)) for n in range(1, 7)):
            return "scale_shift"
    if (source < 0) != (value < 0) or (_fraction(value) * 100).denominator != 1:
        return "other"
    before, after = (format(v.copy_abs(), ".2f") for v in (source, value))
    if len(before) != len(after):
        return "other"
    differing = [i for i, (a, b) in enumerate(zip(before, after)) if a != b]
    if len(differing) == 1:
        return "single_digit"
    if len(differing) == 2:
        i, j = differing
        return "transposition" if (before[i], before[j]) == (after[j], after[i]) else "two_digits"
    return "other"


def _log(graph: Any, cell_id: str, value: Decimal, overrides: dict[str, Decimal],
         equations: list[Any], repair_type: str, **extra: Any) -> dict[str, Any]:
    from .reconciler import VALIDATION_PERIOD, VALIDATION_POLICY_VERSION
    cell = graph.cells[cell_id]
    before = _decimal(_effective(graph, cell_id, overrides)) if _effective(graph, cell_id, overrides) is not None else None
    return {
        "cell_id": cell_id, "repair_type": repair_type,
        "validation_period": getattr(graph, "validation_period", VALIDATION_PERIOD),
        "validation_policy_version": getattr(graph, "validation_policy_version", VALIDATION_POLICY_VERSION),
        "original_value": _units(cell, before), "repaired_value": _units(cell, value),
        "source_value": _units(cell, cell.value),
        "original_value_yuan": before, "repaired_value_yuan": value,
        "source_value_yuan": cell.value, "unit_multiplier": cell.unit_multiplier,
        "original_raw_text": cell.raw_text, "source": deepcopy(cell.source),
        # A cell with no source amount is imputed, not corrected: nothing was
        # printed (or parsed) there, so a reviewer must confirm it on the page.
        "source_missing": cell.value is None,
        "source_missing_reason": (cell.metadata.get("missing_reason") or
                                  ("assumed_zero" if cell.metadata.get("assumed_zero") else "no_value"))
                                 if cell.value is None else None,
        "value_change_class": _change_class(cell.value, value),
        "rule_names": [equation.description for equation in equations],
        "rule_ids": [equation.rule_id for equation in equations],
        "equation_ids": [equation.id for equation in equations],
        **({"source_review": deepcopy(cell.metadata["source_review"])} if cell.metadata.get("source_review") else {}),
        **extra,
    }


def _failed_components(graph: Any, overrides: dict[str, Decimal]) -> dict[str, frozenset[str]]:
    """Connect *all* failed rules, including bridges no candidate can settle."""
    by_cell: dict[str, list[str]] = {}
    members: dict[str, set[str]] = {}
    for equation in graph.equations:
        if _status(graph, equation, overrides) == "balanced":
            continue
        members[equation.id] = set(_coefficients(equation))
        for cell_id in members[equation.id]:
            by_cell.setdefault(cell_id, []).append(equation.id)
    remaining = set(members)
    groups = {}
    while remaining:
        pending = [min(remaining)]
        component, visited_cells = set(), set()
        while pending:
            identifier = pending.pop()
            if identifier not in remaining:
                continue
            remaining.remove(identifier)
            component.add(identifier)
            for cell_id in members[identifier] - visited_cells:
                visited_cells.add(cell_id)
                pending.extend(by_cell[cell_id])
        frozen = frozenset(component)
        groups.update((identifier, frozen) for identifier in component)
    return groups


def _candidate_components(candidates: list[dict[str, Any]],
                          failed_groups: Optional[dict[str, frozenset[str]]] = None) -> list[list[dict[str, Any]]]:
    """Competing single-cell or atomic explanations, optionally connected globally."""
    def equations(candidate):
        return {identifier for eq in candidate["equation_ids"]
                for identifier in (failed_groups.get(eq, (eq,)) if failed_groups is not None else (eq,))}

    def cell_ids(candidate):
        return set(candidate["cells"]) if "cells" in candidate else {candidate["cell_id"]}

    remaining = list(candidates)
    components = []
    while remaining:
        component = [remaining.pop(0)]
        ids, cells = equations(component[0]), cell_ids(component[0])
        changed = True
        while changed:
            changed = False
            for candidate in remaining[:]:
                if ids & equations(candidate) or cells & cell_ids(candidate):
                    remaining.remove(candidate)
                    component.append(candidate)
                    ids.update(equations(candidate))
                    cells.update(cell_ids(candidate))
                    changed = True
        components.append(component)
    return components


def _lock_pair(equations: list[Any], cell_id: str, partners: Optional[list[Any]] = None) -> Optional[tuple[Any, Any]]:
    """First pair of rules whose only common single-cell explanation is this cell."""
    for index, first in enumerate(equations):
        for second in (equations[index + 1:] if partners is None else partners):
            if second is not first and intersection_locks(first, second, cell_id):
                return first, second
    return None


def _blank_or_dash(cell: Any) -> bool:
    """Presentation blanks stay source data, even with inconsistent metadata."""
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(cell.raw_text or "")))
    return (cell.metadata.get("missing_reason") in ("blank", "dash") or not text
            or bool(re.fullmatch(r"[-—–−﹣_]+|不适用|N/?A|null", text, re.I)))


def punctuation_amount_candidate(raw_text: str) -> Optional[tuple[Decimal, str]]:
    text = unicodedata.normalize("NFKC", raw_text).replace("−", "-").replace("﹣", "-")
    text = re.sub(r"\s+", "", text)
    text = re.sub(r"^([+-]?)(?:¥|￥|RMB)", r"\1", text, flags=re.I)
    text = re.sub(r"^(\()(?:(?:¥|￥|RMB))", r"\1", text, flags=re.I)
    match = re.fullmatch(
        r"(?P<sign>[+-]?)(?P<open>\()?(?P<integer>\d{1,3}(?:,\d{3})+),"
        r"(?P<cents>\d{2})(?P<close>\))?", text)
    if (match is None or bool(match.group("open")) != bool(match.group("close"))
            or (match.group("open") and match.group("sign") == "+")):
        return None
    integer = match.group("integer").replace(",", "")
    negative = match.group("open") == "(" or match.group("sign") == "-"
    value = Decimal(("-" if negative else "") + integer + "." + match.group("cents"))
    repaired = ("-" if negative else "") + integer + "." + match.group("cents")
    return value, repaired


def _expectations(graph: Any, equations: list[Any], cell_id: str, overrides: dict[str, Decimal],
                  failed: set[str]) -> dict[Fraction, list[Any]]:
    expectations: dict[Fraction, list[Any]] = {}
    for equation in equations:
        if equation.id not in failed:
            continue
        expected = _expected(graph, equation, cell_id, overrides)
        if expected is not None:
            expectations.setdefault(expected, []).append(equation)
    return expectations


@_with_exact_arithmetic
def blank_intersection_candidates(graph: Any, overrides: Optional[dict[str, Decimal]] = None) -> list[dict[str, Any]]:
    """Review-only exact intersections for blanks/dashes; never return an overlay."""
    overrides = overrides or {}
    touching = _touching(graph)
    failed = {e.id for e in graph.equations if _status(graph, e, overrides) != "balanced"}
    protected = _protected(graph, overrides)
    candidates = []
    for cell_id, equations in touching.items():
        cell = graph.cells.get(cell_id)
        if cell is None or not _blank_or_dash(cell):
            continue
        multiplier = _fraction(cell.unit_multiplier)
        if multiplier is None or multiplier <= 0:
            continue
        for expected, supports in _expectations(graph, equations, cell_id, overrides, failed).items():
            value, lock = _decimal(expected), _lock_pair(supports, cell_id)
            if (value is None or _decimal(expected / multiplier) is None or lock is None
                    or expected == _effective(graph, cell_id, overrides)):
                continue
            candidates.append({"cell_id": cell_id, "candidate_value_yuan": value,
                "candidate_value": _decimal(expected / multiplier), "original_raw_text": cell.raw_text,
                "source_missing_reason": cell.metadata.get("missing_reason"),
                "reason": "blank_or_dash_requires_review", "automatic_repair": False,
                "equation_ids": [e.id for e in supports],
                "independent_equation_ids": [e.id for e in supports],
                "intersection_lock_equation_ids": [e.id for e in lock],
                "preserves_balanced_rules": _safe_proof(graph, cell_id, value, overrides, touching, protected) is not None})
    for candidate in candidates:
        candidate["conflicting_values"] = any(other["cell_id"] == candidate["cell_id"]
            and other["candidate_value_yuan"] != candidate["candidate_value_yuan"] for other in candidates)
    return candidates


def _joint_units(graph: Any, proposals: dict[str, dict[Decimal, list[Any]]], overrides: dict[str, Decimal],
                 touching: dict[str, list[Any]], protected: set[str], limit: int = 8) -> list[dict[str, Any]]:
    """Grow each proposal into the smallest set that keeps balanced rules intact.

    Correlated errors can satisfy an old equality, e.g. opening and ending
    capital both lose three zeros. Correcting one of them alone would break
    that equality, so its partner in the broken rule has to move with it. A
    unit is kept only when that partner is unique at every step. Incomplete
    links can likewise connect nonblank unreadable amounts: each introduced
    partner must have its own proposal and make the linking rule exact.
    """
    units: dict[frozenset, dict[str, Decimal]] = {}
    for seed in sorted(proposals):
        for seed_value in proposals[seed]:
            unit = {seed: seed_value}
            trial = dict(overrides)
            trial[seed] = seed_value
            complete = False
            while len(unit) <= limit:
                broken = next((e for cell_id in unit for e in touching[cell_id]
                               if (e.id in protected and (_status(graph, e, trial) != "balanced"
                                   or abs(_residual(graph, e, trial)) > abs(_residual(graph, e, overrides))))
                               or (_status(graph, e, overrides) == "incomplete" and _residual(graph, e, trial) != 0)), None)
                if broken is None:
                    complete = True
                    break
                partners = []
                for other in sorted(_coefficients(broken)):
                    if other in unit:
                        continue
                    for value in proposals.get(other, {}):
                        probe = dict(trial)
                        probe[other] = value
                        residual = _residual(graph, broken, probe)
                        if (residual == 0 or (broken.id in protected
                                and _status(graph, broken, probe) == "balanced"
                                and abs(residual) <= abs(_residual(graph, broken, overrides)))):
                            partners.append((other, value))
                if len(partners) != 1:
                    break
                unit[partners[0][0]] = trial[partners[0][0]] = partners[0][1]
            if complete and len(unit) >= 2:
                units.setdefault(frozenset(unit.items()), unit)
    validated = []
    for unit in units.values():
        checked = _validate_unit(graph, unit, proposals, overrides, touching, protected)
        if checked is not None:
            validated.append(checked)
    return validated


def _validate_unit(graph: Any, unit: dict[str, Decimal], proposals: dict[str, dict[Decimal, list[Any]]],
                   overrides: dict[str, Decimal], touching: dict[str, list[Any]],
                   protected: set[str]) -> Optional[dict[str, Any]]:
    """Every member needs its own two locking rules inside the repaired system.

    The first rule must be one that failed and is now exactly balanced. The
    second may be another such rule, or a balanced rule that ties this cell to
    another member, which itself carries its own failed rule.
    """
    trial = dict(overrides)
    trial.update(unit)
    cells = set(unit)
    equations = {e.id: e for cell_id in unit for e in touching[cell_id]}
    if any(e.id in protected and (_status(graph, e, trial) != "balanced"
            or abs(_residual(graph, e, trial)) > abs(_residual(graph, e, overrides))) for e in equations.values()):
        return None
    resolved = {id_ for id_, e in equations.items()
                if _status(graph, e, overrides) != "balanced" and _residual(graph, e, trial) == 0}
    linked = {id_ for id_, e in equations.items()
              if id_ in protected and len(cells.intersection(_coefficients(e))) >= 2
              and _residual(graph, e, trial) == 0}
    locks, supports = {}, {}
    for cell_id, value in unit.items():
        cell = graph.cells[cell_id]
        multiplier = _fraction(cell.unit_multiplier)
        if (_blank_or_dash(cell) or multiplier is None or multiplier <= 0
                or _decimal(_fraction(value) / multiplier) is None
                or not _review_allows(graph, cell_id, value, touching)):
            return None
        supports[cell_id] = proposals[cell_id][value]
        if any(e.id not in resolved for e in supports[cell_id]):
            return None
        own = [e for e in touching[cell_id] if e.id in resolved]
        system = [e for e in touching[cell_id] if e.id in resolved or e.id in linked]
        locks[cell_id] = _lock_pair(own, cell_id, system)
        if locks[cell_id] is None:
            return None
    system = [equations[id_] for id_ in sorted(resolved | linked)]
    if _linear_rank(system, cells) < len(cells):
        return None
    return {"cells": dict(unit), "resolved": resolved, "locks": locks, "supports": supports}


@_with_exact_arithmetic
def repair_dual_rule_intersections(graph: Any, *, overrides: Optional[dict[str, Decimal]] = None,
                                   max_rounds: int = 100, rules_dir: str | Path = "rules") -> RepairResult:
    """Authorize exact, uniquely locked arithmetic intersections, not OCR patterns.

    Every amount (and its source-unit representation) must be a finite decimal.
    Single-cell and atomic proposals compete together before either can apply.
    Blank/dash source cells are diagnostic-only; glyph evidence only explains a
    mathematically authorized change. Source observations still veto changes.
    """
    result = RepairResult(dict(overrides or {}))
    glyph_config = load_glyph_rules(rules_dir)
    from .digit_transposition_repair import load_transposition_rules
    swap_config = load_transposition_rules(rules_dir)
    touching = _touching(graph)
    protected = _protected(graph, result.overrides)
    seen_ambiguities = set()
    for _ in range(max_rounds):
        protected.update(_protected(graph, result.overrides))
        failed = {e.id for e in graph.equations if _status(graph, e, result.overrides) != "balanced"}
        candidates, conflicting = [], set()
        proposals: dict[str, dict[Decimal, list[Any]]] = {}
        for cell_id, equations in touching.items():
            cell = graph.cells.get(cell_id)
            if cell is None or _blank_or_dash(cell) or not any(e.id in failed for e in equations):
                continue
            punctuation_candidate = (punctuation_amount_candidate(cell.raw_text)
                                     if cell.metadata.get("missing_reason") == "unparseable" else None)
            multiplier = _fraction(cell.unit_multiplier)
            if multiplier is None or multiplier <= 0:
                continue
            current = _effective(graph, cell_id, result.overrides)
            expectations = _expectations(graph, equations, cell_id, result.overrides, failed)
            eligible, locked_values = [], []
            for expected, supports in expectations.items():
                punctuation_repair = punctuation_candidate is not None
                value = (_decimal(_fraction(punctuation_candidate[0]) * multiplier)
                         if punctuation_repair else _decimal(expected))
                if value is None or _decimal(expected / multiplier) is None or expected == current:
                    continue
                if punctuation_repair and not any(
                        abs(expected - _fraction(value)) <= _fraction(
                            equation.metadata.get("tolerance_yuan", graph.tolerance))
                        for equation in supports):
                    continue
                if not _review_allows(graph, cell_id, value, touching):
                    continue
                proposals.setdefault(cell_id, {})[value] = supports
                lock = _lock_pair(supports, cell_id)
                if lock is None and not punctuation_repair:
                    continue
                if lock is not None:
                    locked_values.append(value)
                resolved = _safe_proof(graph, cell_id, value, result.overrides, touching, protected)
                proposed = dict(result.overrides)
                proposed[cell_id] = value
                punctuation_supports = [equation for equation in supports
                                        if _status(graph, equation, proposed) == "balanced"]
                proof_is_valid = (resolved is not None and (
                    bool(punctuation_supports) if punctuation_repair
                    else {eq.id for eq in supports} <= {eq.id for eq in resolved}))
                if proof_is_valid:
                    eligible.append({"cell_id": cell_id, "value": value, "cells": {cell_id: value},
                        "equations": resolved, "lock": lock,
                        "supports": punctuation_supports if punctuation_repair else supports,
                        "equation_ids": [eq.id for eq in (
                            punctuation_supports if punctuation_repair else resolved)],
                        "repair_type": "punctuation_repair" if punctuation_repair else "dual_rule_intersection",
                        "repaired_raw_text": punctuation_candidate[1] if punctuation_repair else None})
            # A lone disagreeing equation isn't a competing locked consensus.
            if len(locked_values) > 1:
                conflicting.add(cell_id)
                key = ("conflicting_expected_values", cell_id)
                if key not in seen_ambiguities:
                    seen_ambiguities.add(key)
                    result.ambiguities.append({"repair_type": "dual_rule_intersection", "cell_id": cell_id,
                        "reason": "conflicting_expected_values", "expected_values_yuan": locked_values,
                        "equation_ids": [eq.id for eq in equations]})
                for candidate in eligible:
                    candidate["conflicting"] = True
            # Conflicting hypotheses remain rivals for other cells as well;
            # dropping them here could manufacture a unique neighbouring winner.
            candidates.extend(eligible)
        # Atomic candidates participate before singles are applied; neither path
        # may erase a rival's proof and make itself appear unique next round.
        units = _joint_units(graph, proposals, result.overrides, touching, protected)
        candidates.extend({**unit, "equation_ids": sorted(unit["resolved"]), "atomic": True}
                          for unit in units if not conflicting.intersection(unit["cells"]))
        # An identical correction contained in a larger proved atomic repair
        # is compatible, not a competing explanation. Different values/cells
        # never gain priority merely by settling more equations.
        candidates = [candidate for candidate in candidates if not any(
            candidate["cells"].items() < other["cells"].items()
            and set(candidate["equation_ids"]) <= set(other["equation_ids"])
            for other in candidates)]
        chosen = []
        for component in _candidate_components(candidates):
            if len(component) == 1:
                if not component[0].get("conflicting"):
                    chosen.append(component[0])
                continue
            key = tuple(sorted(tuple(sorted(c["cells"].items())) for c in component))
            if key not in seen_ambiguities:
                seen_ambiguities.add(key)
                result.ambiguities.append({"repair_type": "dual_rule_intersection",
                    "reason": "multiple_joint_candidates" if any(c.get("atomic") for c in component)
                              else "multiple_intersection_candidates",
                    "equation_ids": sorted({i for c in component for i in c["equation_ids"]}),
                    "candidates": [{"cell_id": i, "expected_value_yuan": v}
                                   for c in component for i, v in sorted(c["cells"].items())]})
        applied = False
        for candidate in chosen:
            current_protected = protected | _protected(graph, result.overrides)
            if not candidate.get("atomic"):
                cell_id, value = candidate["cell_id"], candidate["value"]
                resolved = _safe_proof(graph, cell_id, value, result.overrides, touching, current_protected)
                punctuation_repair = candidate.get("repair_type") == "punctuation_repair"
                if (resolved is None or (not punctuation_repair
                        and not {eq.id for eq in candidate["supports"]} <= {eq.id for eq in resolved})):
                    continue
                proofs = candidate["supports"] if punctuation_repair else resolved
                result.logs.append(_log(graph, cell_id, value, result.overrides, proofs,
                    candidate.get("repair_type", "dual_rule_intersection"),
                    ocr_candidate_evidence=(
                        {"kind": "decimal_comma_misread", "repaired_raw_text": candidate["repaired_raw_text"]}
                        if punctuation_repair else _intersection_evidence(
                            graph.cells[cell_id], value, glyph_config, swap_config)),
                    repaired_raw_text=candidate.get("repaired_raw_text"),
                    expected_values_yuan=[value] * len(candidate["supports"]),
                    independent_equation_ids=[eq.id for eq in candidate["supports"]],
                    intersection_lock_equation_ids=([eq.id for eq in candidate["lock"]]
                                                    if candidate["lock"] else []),
                    protected_balanced_equation_ids=sorted(current_protected & {eq.id for eq in touching[cell_id]})))
                result.overrides[cell_id] = value
            else:
                unit = _validate_unit(graph, candidate["cells"], proposals, result.overrides, touching, current_protected)
                if unit is None:
                    continue
                batch = sha256(json.dumps(sorted((i, str(v)) for i, v in unit["cells"].items()))
                               .encode()).hexdigest()[:16]
                before = dict(result.overrides)
                for cell_id, value in sorted(unit["cells"].items()):
                    proofs = {e.id: e for e in unit["supports"][cell_id] + list(unit["locks"][cell_id])}
                    proofs = [proofs[i] for i in sorted(proofs)]
                    result.logs.append(_log(graph, cell_id, value, before, proofs, "dual_rule_intersection",
                        ocr_candidate_evidence=_intersection_evidence(graph.cells[cell_id], value, glyph_config, swap_config),
                        expected_values_yuan=[value] * len(proofs),
                        independent_equation_ids=[e.id for e in proofs],
                        intersection_lock_equation_ids=[e.id for e in unit["locks"][cell_id]],
                        atomic_batch_id=batch, atomic_batch_cells=sorted(unit["cells"]),
                        atomic_system_rank=len(unit["cells"]),
                        protected_balanced_equation_ids=sorted(current_protected & {e.id for e in touching[cell_id]})))
                result.overrides.update(unit["cells"])
            applied = True
        if not applied:
            break
    return result


@dataclass(frozen=True)
class _DigitChange:
    raw_index: int
    from_char: str
    to_char: str
    decimal_place: int
    delta: Fraction


@dataclass(frozen=True)
class _NumericText:
    text: str
    value: Fraction
    changes: tuple[_DigitChange, ...]


def _numeric_text(raw_text: str, config: GlyphConfig) -> Optional[_NumericText]:
    token = parse_numeric_token(raw_text)
    if token is None:
        return None
    text, value, sign = token.text, token.value, token.sign
    integer_digits, decimal_digits = token.integer_digits, token.decimal_digits
    positioned = [(i, c, len(integer_digits) - offset - 1) for offset, (i, c) in enumerate(integer_digits)]
    positioned += [(i, c, -(offset + 1)) for offset, (i, c) in enumerate(decimal_digits) if offset < config.max_decimal_places]
    changes = []
    for index, char, power in positioned:
        scale = Fraction(10 ** power) if power >= 0 else Fraction(1, 10 ** (-power))
        for replacement in config.replacements.get(char, ()):
            if replacement == "0" and len(integer_digits) > 1 and power == len(integer_digits) - 1:
                continue
            delta = sign * (int(replacement) - int(char)) * scale
            changes.append(_DigitChange(index, char, replacement, power, delta))
    return _NumericText(text, value, tuple(changes))


def _matching_changes(numeric: _NumericText, delta: Fraction, config: GlyphConfig) -> Iterable[tuple[_DigitChange, ...]]:
    """Reverse the residual by its positional digit deltas, including cents."""
    emitted = set()
    by_delta: dict[Fraction, list[_DigitChange]] = {}
    for change in numeric.changes:
        by_delta.setdefault(change.delta, []).append(change)
        if change.delta == delta:
            key = ((change.raw_index, change.to_char),)
            emitted.add(key)
            yield (change,)
    if config.max_digit_changes < 2:
        return
    for first in numeric.changes:
        for second in by_delta.get(delta - first.delta, []):
            if first.raw_index >= second.raw_index:
                continue
            key = ((first.raw_index, first.to_char), (second.raw_index, second.to_char))
            if key in emitted:
                continue
            emitted.add(key)
            yield (first, second)


def _changed_text(numeric: _NumericText, changes: tuple[_DigitChange, ...]) -> str:
    output = list(numeric.text)
    for change in changes:
        output[change.raw_index] = change.to_char
    return "".join(output)


def dual_rule_source_evidence(cell: Any, value: Decimal, glyph_config: GlyphConfig, swap_config) -> Optional[dict]:
    """Optional OCR-pattern explanation of an already proven intersection.

    None means no registered character/swap pattern explains the change, not
    that the arithmetic proposal is forbidden. Blank/dash eligibility and all
    mathematical authorization live in the solver, never in this annotation.
    """
    multiplier = _fraction(cell.unit_multiplier)
    if multiplier is None or multiplier <= 0 or cell.value is None or _blank_or_dash(cell):
        return None
    numeric = _numeric_text(cell.raw_text, glyph_config)
    if numeric is None or numeric.value * multiplier != _fraction(cell.value):
        return None
    source_delta = (_fraction(value) - _fraction(cell.value)) / multiplier
    if not source_delta:
        return None
    from .digit_transposition_repair import search_swaps
    swaps = search_swaps(cell.raw_text, source_delta, swap_config)
    if swaps.complete:
        for swap in swaps.candidates:
            if _numeric_text(swap.repaired_raw_text, glyph_config) is not None:
                return {'kind': 'digit_transposition', 'repaired_raw_text': swap.repaired_raw_text,
                        'changes': list(swap.changes), 'rules_sha256': swap_config.fingerprint}
    for changes in _matching_changes(numeric, source_delta, glyph_config):
        text = _changed_text(numeric, changes)
        changed = _numeric_text(text, glyph_config)
        if changed is not None and changed.value * multiplier == _fraction(value):
            return {'kind': 'glyph_confusion', 'repaired_raw_text': text,
                    'changes': [{'from_char': change.from_char, 'to_char': change.to_char,
                                 'raw_index': change.raw_index, 'decimal_place': change.decimal_place}
                                for change in changes], 'rules_sha256': glyph_config.fingerprint}
    return None


def _intersection_evidence(cell: Any, value: Decimal, glyph_config: GlyphConfig, swap_config) -> dict:
    return dual_rule_source_evidence(cell, value, glyph_config, swap_config) or {"kind": "arithmetic_consensus"}


@_with_exact_arithmetic
def _repair_numeric_candidates(graph: Any, rules_dir: str | Path = "rules", *,
                               overrides: Optional[dict[str, Decimal]] = None,
                               include_glyphs=True, include_transpositions=False) -> RepairResult:
    """Arbitrate glyph replacements and position swaps using exact rule proofs.

    Prefer candidates balancing more independent failed equations. Equal-priority
    explanations within a connected set of failed rules remain diagnostic data.
    Numeric edits are never applied to text whose parsed value differs from its current
    effective value, so a previous overlay cannot be accidentally reinterpreted
    as if it were still the raw OCR string.
    """
    config = load_glyph_rules(rules_dir)
    from .digit_transposition_repair import load_transposition_rules, search_swaps
    swap_config = load_transposition_rules(rules_dir) if include_transpositions else None
    fingerprint = (sha256((config.fingerprint + "/" + swap_config.fingerprint).encode()).hexdigest()
                   if swap_config else config.fingerprint)
    result = RepairResult(dict(overrides or {}), config_fingerprint=fingerprint)
    budgets = ([config.max_candidates_per_equation] if include_glyphs else [])
    if swap_config:
        budgets.append(swap_config.max_candidates_per_equation)
    candidate_budget = min(budgets)
    touching = _touching(graph)
    protected = _protected(graph, result.overrides)
    seen_ambiguities = set()
    text_cache: dict[str, Optional[_NumericText]] = {}
    for _ in range(config.max_rounds):
        protected.update(_protected(graph, result.overrides))
        failed_groups = _failed_components(graph, result.overrides)
        candidates: dict[tuple[str, Decimal], dict[str, Any]] = {}
        budget_failed = set()
        for equation in graph.equations:
            if _status(graph, equation, result.overrides) != "unbalanced":
                continue
            count = 0
            equation_candidates = []
            for cell_id in _coefficients(equation):
                cell = graph.cells.get(cell_id)
                if cell is None or _blank_or_dash(cell):
                    continue
                multiplier = _fraction(cell.unit_multiplier)
                before = _effective(graph, cell_id, result.overrides)
                expected = _expected(graph, equation, cell_id, result.overrides)
                if multiplier is None or multiplier <= 0 or before is None or expected is None:
                    continue
                if cell_id not in text_cache:
                    text_cache[cell_id] = _numeric_text(cell.raw_text, config)
                numeric = text_cache[cell_id]
                if numeric is None or numeric.value * multiplier != before:
                    continue
                source_delta = (expected - before) / multiplier
                proposals = [(changes, "glyph_confusion") for changes in _matching_changes(numeric, source_delta, config)] if include_glyphs else []
                if swap_config:
                    swaps = search_swaps(cell.raw_text, source_delta, swap_config)
                    if not swaps.complete:
                        budget_failed.add(equation.id)
                        break
                    sign = -1 if numeric.value < 0 else 1
                    for swap in swaps.candidates:
                        changes = []
                        for change in swap.changes:
                            power = change["decimal_place"]
                            scale = Fraction(10 ** power) if power >= 0 else Fraction(1, 10 ** -power)
                            delta = sign * (int(change["to_char"]) - int(change["from_char"])) * scale
                            changes.append(_DigitChange(change["raw_index"], change["from_char"], change["to_char"], power, delta))
                        proposals.append((tuple(changes), "digit_transposition"))
                for changes, repair_type in proposals:
                    count += 1
                    if count > candidate_budget:
                        budget_failed.add(equation.id)
                        break
                    value = _decimal(expected)
                    if value is None:
                        continue
                    if re.match(r"[^0-9]*0[0-9,]", _changed_text(numeric, changes)):
                        continue  # "0,234.51" is not a printable amount
                    resolved = _safe_proof(graph, cell_id, value, result.overrides, touching, protected,
                                           no_worsening=True)
                    if resolved is None or equation.id not in {eq.id for eq in resolved}:
                        continue
                    # One rule plus one character is the weakest proof allowed.
                    # Two simultaneous substitutions reach so many differences
                    # that they need two rules locking the cell.
                    needs_second_rule = (len(changes) > 1 and repair_type == "glyph_confusion"
                                         and _lock_pair(resolved, cell_id) is None)
                    key = (cell_id, value)
                    equation_candidates.append((key, {"cell_id": cell_id, "value": value, "equations": resolved,
                        "equation_ids": [eq.id for eq in resolved], "numeric": numeric, "changes": changes,
                        "repair_type": repair_type, "source_delta": source_delta,
                        "needs_second_rule": needs_second_rule}))
                if equation.id in budget_failed:
                    break
            # No prefix of a truncated search may be called a unique candidate.
            if equation.id not in budget_failed:
                for key, candidate in equation_candidates:
                    previous = candidates.get(key)
                    # An exact two-position permutation is a transposition even
                    # if two configured substitutions produce the same value.
                    # This preference classifies identical explanations only;
                    # different cell/value candidates keep the same proof score.
                    priority = (candidate["repair_type"] != "digit_transposition", len(candidate["changes"]))
                    old_priority = ((previous["repair_type"] != "digit_transposition", len(previous["changes"]))
                                    if previous else None)
                    if previous is None or priority < old_priority:
                        candidates[key] = candidate
        if budget_failed:
            # A truncated bridge invalidates uniqueness across its whole failed
            # component, not only candidates that happen to settle that bridge.
            blocked = {identifier for eq in budget_failed for identifier in failed_groups[eq]}
            candidates = {key: c for key, c in candidates.items() if not set(c["equation_ids"]) & blocked}
            for equation_id in sorted(budget_failed):
                key = ("candidate_budget_exceeded", equation_id)
                if key not in seen_ambiguities:
                    seen_ambiguities.add(key)
                    result.ambiguities.append({"repair_type": "numeric_repair", "reason": "candidate_budget_exceeded",
                                               "equation_ids": [equation_id]})
        chosen = []
        for component in _candidate_components(list(candidates.values()), failed_groups):
            # Rule count alone can inflate confidence through duplicate equations.
            # Rank is a secondary signal; all candidates still need exact proofs.
            for candidate in component:
                candidate["score"] = _linear_rank(candidate["equations"])
            best_score = max(c["score"] for c in component)
            best = [c for c in component if c["score"] == best_score]
            if len(best) == 1 and best[0]["needs_second_rule"]:
                # Still a rival explanation for its neighbours, never applied itself.
                key = ("two_digit_change_single_rule", best[0]["cell_id"], str(best[0]["value"]))
                if key not in seen_ambiguities:
                    seen_ambiguities.add(key)
                    result.ambiguities.append({"repair_type": "numeric_repair",
                        "reason": "two_digit_change_needs_two_rules", "equation_ids": best[0]["equation_ids"],
                        "candidates": [{"cell_id": best[0]["cell_id"], "expected_value_yuan": best[0]["value"],
                                        "repaired_raw_text": _changed_text(best[0]["numeric"], best[0]["changes"])}]})
            elif (len(best) == 1 and best[0]["repair_type"] == "glyph_confusion"
                  and config.single_rule_glyph_evidence == "leave_for_review"
                  and _lock_pair(best[0]["equations"], best[0]["cell_id"]) is None):
                key = ("single_rule_glyph", best[0]["cell_id"], str(best[0]["value"]))
                if key not in seen_ambiguities:
                    seen_ambiguities.add(key)
                    result.ambiguities.append({"repair_type": "numeric_repair",
                        "reason": "single_rule_glyph_evidence_needs_review", "equation_ids": best[0]["equation_ids"],
                        "candidates": [{"cell_id": best[0]["cell_id"], "expected_value_yuan": best[0]["value"],
                                        "repaired_raw_text": _changed_text(best[0]["numeric"], best[0]["changes"])}]})
            elif len(best) == 1:
                chosen.append(best[0])
            else:
                key = ("multiple_glyph_candidates", tuple(sorted((c["cell_id"], str(c["value"])) for c in best)))
                if key not in seen_ambiguities:
                    seen_ambiguities.add(key)
                    result.ambiguities.append({"repair_type": "numeric_repair", "reason": "multiple_numeric_candidates",
                        "equation_ids": sorted({id_ for c in best for id_ in c["equation_ids"]}),
                        "candidates": [{"cell_id": c["cell_id"], "expected_value_yuan": c["value"],
                                        "repaired_raw_text": _changed_text(c["numeric"], c["changes"])} for c in best]})
        if not chosen:
            break
        applied = False
        for candidate in chosen:
            cell_id, value = candidate["cell_id"], candidate["value"]
            current_protected = protected | _protected(graph, result.overrides)
            resolved = _safe_proof(graph, cell_id, value, result.overrides, touching, current_protected,
                                   no_worsening=True)
            if resolved is None or not resolved:
                continue
            changes = candidate["changes"]
            extra = {}
            if candidate["repair_type"] == "digit_transposition":
                extra = {"digit_transposition_rules_sha256": swap_config.fingerprint,
                         "swap_positions": [change.decimal_place for change in changes],
                         "swap_indices": [change.raw_index for change in changes],
                         "source_delta": _decimal(candidate["source_delta"]),
                         "normalized_difference": _decimal(candidate["source_delta"] * 10 ** swap_config.max_decimal_places),
                         "difference_divisor": swap_config.divisor}
            result.logs.append(_log(graph, cell_id, value, result.overrides, resolved, candidate["repair_type"],
                from_char=changes[0].from_char if len(changes) == 1 else [c.from_char for c in changes],
                to_char=changes[0].to_char if len(changes) == 1 else [c.to_char for c in changes],
                changes=[{"from_char": c.from_char, "to_char": c.to_char, "decimal_place": c.decimal_place,
                          "raw_index": c.raw_index} for c in changes],
                repaired_raw_text=_changed_text(candidate["numeric"], changes),
                glyph_rules_sha256=config.fingerprint,
                independent_rule_count=_linear_rank(resolved),
                # Character evidence backed by a single rule: correct per the
                # rules, but the page should be looked at before relying on it.
                single_rule_evidence=_lock_pair(resolved, cell_id) is None,
                protected_balanced_equation_ids=sorted(current_protected & {eq.id for eq in touching[cell_id]}),
                **extra))
            result.overrides[cell_id] = value
            applied = True
        if not applied:
            break
    return result


def repair_glyphs(graph: Any, rules_dir: str | Path = "rules", *,
                  overrides: Optional[dict[str, Decimal]] = None) -> RepairResult:
    """Run only configured character substitutions."""
    return _repair_numeric_candidates(graph, rules_dir, overrides=overrides, include_glyphs=True)


def repair_digit_transpositions(graph: Any, rules_dir: str | Path = "rules", *,
                               overrides: Optional[dict[str, Decimal]] = None) -> RepairResult:
    """Run only exact two-position permutations with protected equations."""
    return _repair_numeric_candidates(graph, rules_dir, overrides=overrides,
                                      include_glyphs=False, include_transpositions=True)


@_with_exact_arithmetic
def repair_graph(graph: Any, rules_dir: str | Path = "rules", *,
                 overrides: Optional[dict[str, Decimal]] = None) -> RepairResult:
    """Repeat intersections and numeric candidates until no authorized repair remains.

    One OCR error can initially make another cell's equation expectations
    disagree. Clearing the first error through glyph evidence can enable a
    later exact intersection proof. Every stage protects all equations already
    balanced under the accumulated overlay; no source fields are modified.
    """
    config = load_glyph_rules(rules_dir)
    result = RepairResult(dict(overrides or {}), config_fingerprint=config.fingerprint)
    seen = {tuple(sorted((cell_id, str(value)) for cell_id, value in result.overrides.items()))}
    for round_index in range(1, config.max_rounds + 1):
        before = dict(result.overrides)
        dual = repair_dual_rule_intersections(graph, overrides=result.overrides,
                                             max_rounds=config.max_rounds, rules_dir=rules_dir)
        glyph = _repair_numeric_candidates(graph, rules_dir, overrides=dual.overrides,
                                           include_glyphs=True, include_transpositions=True)
        for stage, stage_result in (("dual_rule_intersection", dual), ("numeric_repair", glyph)):
            result.logs.extend({**entry, "repair_round": round_index, "repair_stage": entry["repair_type"]}
                               for entry in stage_result.logs)
            result.ambiguities.extend({**entry, "repair_round": round_index, "repair_stage": stage}
                                      for entry in stage_result.ambiguities)
        result.overrides = glyph.overrides
        result.config_fingerprint = glyph.config_fingerprint
        if result.overrides == before:
            break
        snapshot = tuple(sorted((cell_id, str(value)) for cell_id, value in result.overrides.items()))
        if snapshot in seen:
            result.ambiguities.append({"reason": "repair_cycle_detected", "repair_round": round_index,
                                       "equation_ids": [eq.id for eq in graph.equations
                                                        if _status(graph, eq, result.overrides) != "balanced"]})
            break
        seen.add(snapshot)
    else:
        unresolved = [eq.id for eq in graph.equations if _status(graph, eq, result.overrides) != "balanced"]
        if unresolved:
            result.ambiguities.append({"reason": "repair_iteration_budget_exceeded",
                                       "repair_round": config.max_rounds, "equation_ids": unresolved})
    # Retain rejected hypotheses as an audit trail while making their final
    # relevance explicit for diagnostics and development-period reports.
    states = {eq.id: _status(graph, eq, result.overrides) for eq in graph.equations}
    for entry in result.ambiguities:
        ids = entry.get("equation_ids", [])
        entry["status"] = "resolved" if ids and all(states.get(id_) == "balanced" for id_ in ids) else "unresolved"
    return result
