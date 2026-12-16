"""Config-driven reconciliation of schema 1.1 logical financial statements.

Source cells remain immutable. Every amount exposed by this module is a derived
Decimal amount in yuan; repairs are evaluated through a separate override map.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, localcontext
import hashlib
import json
from pathlib import Path
import re
import unicodedata
from typing import Any, Mapping, Optional

from .periods import parse_period, periods_match
from .table_structure import clean_subject_variants, equity_milestone_subject

D = Decimal
VALIDATION_PERIOD = "current"
VALIDATION_POLICY_VERSION = 2
DETAIL_ROW_MARKER = r"^[\s△▲☆★*＊#]*(?:其中|其巾|共中)[:：]?"


@dataclass
class Cell:
    id: str
    value: Optional[Decimal]
    raw_text: str
    unit_multiplier: Optional[Decimal]
    subject: str
    source: dict
    metadata: dict = field(default_factory=dict)
    original_value: Optional[Decimal] = None


@dataclass
class Equation:
    id: str
    rule_id: str
    description: str
    coefficients: dict[str, Decimal]
    target_id: str
    independence: str = ""
    metadata: dict = field(default_factory=dict)
    constant: Decimal = D("0")


@dataclass
class Graph:
    cells: dict[str, Cell] = field(default_factory=dict)
    equations: list[Equation] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    tolerance: Decimal = D("0.01")
    rule_fingerprint: str = ""
    validation_period: str = VALIDATION_PERIOD
    validation_policy_version: int = VALIDATION_POLICY_VERSION


@dataclass
class _Block:
    scope: str
    kind: str
    subtype: str
    identifier: str
    period: Optional[str]
    period_role: str
    rows: list[dict]
    columns: dict[str, dict]
    logical_id: str


def load_rules(rules_dir: str | Path = "rules") -> dict:
    """Read on every graph build, so configuration edits need no restart."""
    path = Path(rules_dir) / "accounting_rules.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data.get("version"), int) or data["version"] < 1 or not isinstance(data.get("rules"), list):
        raise ValueError("会计勾稽规则配置无法读取，请联系管理员检查规则文件")
    if not D(str(data.get("tolerance_yuan", "0.01"))).is_finite():
        raise ValueError("勾稽误差容许范围配置无效，请联系管理员检查规则文件")
    if D(str(data.get("tolerance_yuan", "0.01"))) < 0:
        raise ValueError("勾稽误差容许范围不能为负数，请联系管理员检查规则文件")
    for rule in data["rules"]:
        if "tolerance_yuan" in rule:
            try:
                rule_tolerance = D(str(rule["tolerance_yuan"]))
            except InvalidOperation:
                rule_tolerance = D("NaN")
            if not rule_tolerance.is_finite() or rule_tolerance < 0:
                raise ValueError("勾稽规则的误差容许范围配置无效，请联系管理员检查规则文件")
    ids = [r["id"] for r in data["rules"]]
    if len(ids) != len(set(ids)):
        raise ValueError("会计勾稽规则存在重复编号，请联系管理员检查规则文件")
    data["_fingerprint"] = hashlib.sha256(path.read_bytes()).hexdigest()
    return data


def _normalize(text: str, config: dict) -> str:
    value = unicodedata.normalize("NFKC", str(text or ""))
    value = clean_subject_variants(value)
    for entry in config.get("normalization", []):
        value = re.sub(entry["pattern"], entry.get("replacement", ""), value)
    return value


def _display_subject_name(key: Any, config: Mapping[str, Any]) -> str:
    """Return a Chinese subject label for user-facing diagnostics.

    Rule selectors are deliberately kept as stable English keys internally;
    diagnostics should never expose those implementation details to users.
    """
    value = str(key)
    subjects = config.get("subjects", {}) if isinstance(config, Mapping) else {}
    aliases = subjects.get(value)
    if isinstance(aliases, list) and aliases:
        return str(aliases[0])
    if isinstance(aliases, str):
        return aliases
    known = {
        "year_opening": "本年年初余额", "year_ending": "本年年末余额",
        "year_change": "本年增减变动金额", "previous_year_end": "上年年末余额",
        "net_profit": "净利润", "net_profit_parent": "归属于母公司所有者的净利润",
        "minority_profit": "少数股东损益", "operating_profit": "营业利润",
        "profit_total": "利润总额", "equity_total": "所有者权益合计",
        "cash_equivalents_opening": "期初现金及现金等价物余额",
        "cash_equivalents_ending": "期末现金及现金等价物余额",
        "cash_change": "现金及现金等价物净增加额",
    }
    if value in known:
        return known[value]
    # A real OCR subject may not yet be present in the rules file; preserve
    # Chinese text, but never leak an implementation key such as ``foo_bar``.
    return value if re.search(r"[\u3400-\u9fff]", value) else "未识别科目"


def _display_statement_ref(value: Any, config: Mapping[str, Any]) -> str:
    """Format an internal scope/table identifier as a readable Chinese label."""
    labels = config.get("display_labels", {}) if isinstance(config, Mapping) else {}
    text = str(value or "")
    # Logical IDs use ``scope:kind`` while expected keys use ``scope/kind``.
    parts = re.split(r"[/ :]", text, maxsplit=1)
    if len(parts) != 2:
        return "未确认的报表范围" if text else "未确认的报表"
    scope, kind = parts
    scope_label = labels.get(scope, {"unknown": "未确认"}.get(scope, "未确认"))
    kind_label = labels.get(kind, {
        "cash_flow_supplement": "现金流量表补充资料",
        "equity_changes": "所有者权益变动表",
        "balance_sheet": "资产负债表",
        "income_statement": "利润表",
        "cash_flow": "现金流量表",
    }.get(kind, "辅助报表"))
    scope_suffix = "" if scope_label in ("未确认", "未知") else "口径"
    return f"{scope_label}{scope_suffix} · {kind_label}"


def _display_component_name(value: Any, config: Mapping[str, Any]) -> str:
    """Translate an equity-column component key for user-facing messages."""
    labels = {
        "capital": "实收资本（或股本）",
        "other_equity_tools": "其他权益工具",
        "capital_reserve": "资本公积",
        "treasury_stock": "库存股",
        "other_comprehensive_income": "其他综合收益",
        "special_reserve": "专项储备",
        "surplus_reserve": "盈余公积",
        "risk_reserve": "一般风险准备",
        "retained_earnings": "未分配利润",
        "other_equity": "其他权益",
        "minority_equity": "少数股东权益",
        "equity_total": "所有者权益合计",
        "parent_subtotal": "归属于母公司所有者权益小计",
    }
    return labels.get(str(value), _display_subject_name(value, config))


def effective_value(graph: Graph, cell_id: str, overrides: Optional[Mapping[str, Decimal]] = None) -> Optional[Decimal]:
    if overrides is not None and cell_id in overrides:
        value = D(str(overrides[cell_id]))
        return value if value.is_finite() else None
    cell = graph.cells[cell_id]
    if cell.value is not None:
        return cell.value
    if cell.metadata.get("assumed_zero"):
        return D("0")
    return None


def evaluate_equation(graph: Graph, equation: Equation, overrides: Optional[Mapping[str, Decimal]] = None) -> dict:
    """Calculate expected-target minus printed-target, without changing sources."""
    with localcontext() as ctx:
        ctx.prec = 60
        values = {i: effective_value(graph, i, overrides) for i in equation.coefficients}
        missing = [i for i, v in values.items() if v is None]
        result = {"equation_id": equation.id, "rule_id": equation.rule_id,
                  "description": equation.description, "status": "incomplete" if missing else "balanced",
                  "expected_value": None, "actual_value": values.get(equation.target_id),
                  "diff_amount": None, "suspect_cells": list(equation.coefficients),
                  "missing_cells": missing, "metadata": equation.metadata}
        target_coefficient = equation.coefficients.get(equation.target_id, D("0"))
        if not missing and target_coefficient:
            actual = values[equation.target_id]
            expected = (equation.constant - sum((c * values[i] for i, c in equation.coefficients.items()
                                                  if i != equation.target_id), D("0"))) / target_coefficient
            delta = expected - actual
            tolerance = D(str(equation.metadata.get("tolerance_yuan", graph.tolerance)))
            result.update(expected_value=expected, actual_value=actual, diff_amount=delta,
                          status="balanced" if abs(delta) <= tolerance else "unbalanced")
        elif not target_coefficient:
            result.update(status="incomplete", reason="Equation target has zero coefficient")
        return result


def evaluate(graph: Graph, overrides: Optional[Mapping[str, Decimal]] = None) -> list[dict]:
    return [evaluate_equation(graph, equation, overrides) for equation in graph.equations]


class _Builder:
    def __init__(self, graph: Graph, config: dict):
        self.g, self.c = graph, config
        self.aliases = {}
        for name, aliases in config.get("subjects", {}).items():
            for alias in [name, *aliases]:
                key = _normalize(alias, config)
                if key in self.aliases and self.aliases[key] != name:
                    raise ValueError("会计科目同义词配置重复，无法确定归属，请联系管理员检查规则文件")
                self.aliases[key] = name
        self.blocks: list[_Block] = []
        self._net_emitted: set[tuple] = set()
        self._restricted_cash_cache: dict[tuple[str, str, str, str, str], dict[str, dict]] = {}
        self._restricted_cash_components: dict[tuple[str, str, str, str, str], dict[str, dict]] = {}

    def subject(self, text: str) -> str:
        key = _normalize(text, self.c)
        return self.aliases.get(key, key)

    def skip(self, rule: dict, block: _Block, reason: str, cells=(), status="blocked"):
        self.g.skipped.append({"rule_id": rule["id"], "description": self.description(rule, block),
                               "reason": reason, "status": status, "suspect_cells": list(cells),
                               "scope": block.scope, "kind": block.kind, "period": block.period,
                               "period_role": block.period_role, "subtable_type": block.subtype,
                               "validation_period": self.g.validation_period})

    def description(self, rule: dict, block: _Block) -> str:
        labels = self.c.get("display_labels", {})
        return "-".join([labels.get(block.scope, block.scope), labels.get(block.kind, block.kind),
                         block.period or labels.get(block.period_role, block.period_role), rule["description"]])

    def row(self, block: _Block, selector: Any, optional=False) -> Optional[dict]:
        selectors = selector if isinstance(selector, list) else [selector]
        # Ordered alternatives represent accounting variants, never merge same-name rows.
        for key in selectors:
            matches = [r for r in block.rows if r["key"] == key]
            if len(matches) > 1:
                populated = [row for row in matches if any(
                    self._source_cell_has_data(identifier) for identifier in row["cells"].values())]
                if len(populated) == 1:
                    return populated[0]
                canonical_labels = {"revenue": "营业收入", "cost": "营业成本"}
                canonical = canonical_labels.get(key)
                if canonical:
                    canonical_matches = [row for row in populated
                                         if _normalize(row["raw"], self.c).strip()
                                         == _normalize(canonical, self.c)]
                    if len(canonical_matches) == 1:
                        return canonical_matches[0]
                raise ValueError("科目名称重复，无法确定使用哪一行：" + _display_subject_name(key, self.c))
            if matches:
                return matches[0]
        if optional:
            return None
        names = "、".join(_display_subject_name(item, self.c) for item in selectors)
        raise ValueError("缺少勾稽所需的科目：" + names)

    def _source_cell_has_data(self, cell_id: str) -> bool:
        cell = self.g.cells.get(cell_id)
        if cell is None:
            return False
        text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(cell.raw_text or "")))
        return bool(text and not re.fullmatch(r"[-—–−﹣_]+|不适用|N/?A|null", text, re.I))

    def cell_id(self, row: dict, column: Optional[str] = None) -> str:
        if column is not None:
            if column not in row["cells"]:
                raise ValueError("表格列头与金额列未能对齐，请对照原 PDF 核对表头")
            return row["cells"][column]
        values = list(row["cells"].values())
        if len(values) != 1:
            raise ValueError("金额列不能唯一确认")
        return values[0]

    def _printed_negative(self, cell_id: Optional[str]) -> bool:
        value = effective_value(self.g, cell_id) if cell_id is not None else None
        return value is not None and value < 0

    def _deduction_sign(self, cell_id: Optional[str], coefficient=D("-1")) -> Decimal:
        """Sign of a row that can only ever reduce its total.

        Such a row is normally printed as a positive magnitude under a
        deduction caption. A preparer who already printed it negative has
        applied the deduction, so negating it again would add it back.
        """
        return -coefficient if self._printed_negative(cell_id) else coefficient

    def _rule_sign_candidates(self, rule: dict, terms: list[tuple[str, Decimal]], rows: list[dict]) -> list[tuple[str, Decimal]]:
        """Find named deduction terms whose printed sign may already be applied."""
        rule_id = rule.get("id", "")
        if rule_id not in {
            "income.operating_profit", "income.profit_total", "income.net_profit",
            "cash.operating_net", "cash.investing_net", "cash.financing_net",
            "supplement.cash_change", "cash.opening_supplement_cross",
        }:
            return []
        rows_by_cell = {identifier: row for row in rows for identifier in row.get("cells", {}).values()}
        sensitive = {
            "income.operating_profit": {"cost_total", "cost", "taxes_surcharges", "selling_expenses",
                                        "admin_expenses", "rd_expenses", "finance_expenses", "interest_expenses",
                                        "commission_expenses", "insurance_expenses", "surrender_payments",
                                        "claims_expenses", "insurance_reserve", "policy_dividend",
                                        "reinsurance_expenses", "reinsurance_premium_allocation",
                                        "reinsurance_service_recovery", "insurance_finance_expenses",
                                        "reinsurance_finance_income", "credit_loss", "impairment_loss",
                                        "finance_income"},
            "income.profit_total": {"nonoperating_expenses"},
            "income.net_profit": {"income_tax"},
            "cash.operating_net": {"operating_outflow"},
            "cash.investing_net": {"investing_outflow"},
            "cash.financing_net": {"financing_outflow"},
            "supplement.cash_change": {"cash_only_opening", "cash_equivalents_opening"},
            "cash.opening_supplement_cross": {"cash_only_opening", "cash_equivalents_opening"},
        }.get(rule_id, set())
        result = []
        for identifier, coefficient in terms:
            row = rows_by_cell.get(identifier)
            key = row.get("key", row.get("subject")) if row else None
            if row is None:
                continue
            value = effective_value(self.g, identifier)
            raw = re.sub(r"\s+", "", unicodedata.normalize(
                "NFKC", str(row.get("raw", row.get("subject", "")) or "")))
            is_negative_deduction = coefficient < 0 and value is not None and value < 0
            is_tax_reversal = (rule_id == "income.net_profit" and key == "income_tax"
                               and coefficient < 0 and value is not None and value > 0
                               and re.match(r"^[△▲☆★*#]*(?:\(?减[:：]?)", raw))
            is_negative_opening_deduction = (
                rule_id == "cash.opening_supplement_cross" and coefficient > 0
                and value is not None and value < 0
                and re.match(r"^[△▲☆★*#]*(?:\(?减[:：]?)", raw))
            cash_detail_negative = (
                rule_id in {"cash.operating_net", "cash.investing_net", "cash.financing_net"}
                and coefficient < 0 and value is not None and value < 0
                and bool(re.search(r"(?:支付|偿还|购建|购买|分配|缴回|支付给|投资支付)", raw))
            )
            if key not in sensitive and not cash_detail_negative:
                continue
            if is_negative_deduction or is_tax_reversal or is_negative_opening_deduction or cash_detail_negative:
                result.append((identifier, coefficient))
        return result

    def _resolve_printed_deduction_signs(self, rule: dict, target: str,
                                         terms: list[tuple[str, Decimal]], rows: list[dict]) -> tuple[list[tuple[str, Decimal]], list[str]]:
        """Adopt a negative-line convention only when one flip proves the equation."""
        candidates = self._rule_sign_candidates(rule, terms, rows)
        target_value = effective_value(self.g, target)
        if not candidates or target_value is None:
            return terms, []
        values = {identifier: effective_value(self.g, identifier) for identifier, _ in terms}
        if any(value is None for value in values.values()):
            return terms, []
        expected = sum((coefficient * values[identifier] for identifier, coefficient in terms), D("0"))
        original_difference = expected - target_value
        tolerance = D(str(rule.get("tolerance_yuan", self.g.tolerance)))
        if abs(original_difference) <= tolerance:
            return terms, []
        valid = []
        for candidate, coefficient in candidates:
            value = values[candidate]
            if abs(abs(original_difference) - D("2") * abs(value)) > tolerance:
                continue
            candidate_expected = expected - D("2") * coefficient * value
            if abs(candidate_expected - target_value) <= tolerance:
                valid.append(candidate)
        if len(valid) != 1:
            if len(candidates) >= 2:
                group_delta = sum((coefficient * values[identifier]
                                   for identifier, coefficient in candidates), D("0"))
                group_expected = expected - D("2") * group_delta
                if abs(group_expected - target_value) <= tolerance:
                    chosen = [identifier for identifier, _ in candidates]
                    resolved = [(identifier, -coefficient if identifier in chosen else coefficient)
                                for identifier, coefficient in terms]
                    return resolved, chosen
            return terms, []
        chosen = valid[0]
        resolved = [(identifier, -coefficient if identifier == chosen else coefficient)
                    for identifier, coefficient in terms]
        return resolved, [chosen]

    def _cash_restricted_balance_checks(self, rule: dict, block: _Block) -> dict[str, dict]:
        """Reconcile cash-and-equivalent balances against restricted bank funds."""
        if rule.get("id") not in {"supplement.cash_change", "cash.restricted_cash_reference"}:
            return {}
        cache_key = (block.scope, block.kind, block.subtype, block.identifier, rule.get("id", ""))
        if cache_key in self._restricted_cash_cache:
            return self._restricted_cash_cache[cache_key]
        stages = {
            "opening": r"(?:期初|年初|上年年末)",
            "ending": r"(?:期末|年末|本年年末)",
        }
        adjusted_balances = {}
        for stage, stage_pattern in stages.items():
            base = restricted = adjusted = None
            for row in block.rows:
                raw = _normalize(row["raw"], self.c)
                if not re.search(stage_pattern, raw):
                    continue
                if "货币资金" in raw and not re.search(r"受限|受限制", raw):
                    base = row
                elif "现金" in raw and re.search(r"受限|受限制", raw):
                    restricted = row
                elif "现金和现金等价物" in raw or "现金及现金等价物" in raw:
                    adjusted = row
            if base is None or restricted is None or adjusted is None:
                continue
            reference_rule = {**rule, "id": "supplement.restricted_cash." + stage,
                              "description": ("期初货币资金扣除受限现金 = 期初现金及现金等价物"
                                              if stage == "opening" else
                                              "期末货币资金扣除受限现金 = 期末现金及现金等价物")}
            restricted_id = self.cell_id(restricted)
            restricted_value = effective_value(self.g, restricted_id)
            coefficient = self._deduction_sign(restricted_id) if restricted_value is not None else D("-1")
            base_id = self.cell_id(base)
            adjusted_id = self.cell_id(adjusted)
            self.emit(reference_rule, block, self.cell_id(adjusted),
                      [(base_id, D("1")), (restricted_id, coefficient)],
                      suffix=stage, metadata={"hierarchy": "restricted_cash_reference"})
            self._restricted_cash_components.setdefault(cache_key, {})[stage] = {
                "restricted_id": restricted_id,
                "coefficient": coefficient,
            }
            base_value = effective_value(self.g, base_id)
            adjusted_value = effective_value(self.g, adjusted_id)
            if (base_value is not None and restricted_value is not None and adjusted_value is not None
                    and abs(base_value + coefficient * restricted_value - adjusted_value) <= self.g.tolerance):
                adjusted_balances[stage] = adjusted
        self._restricted_cash_cache[cache_key] = adjusted_balances
        return adjusted_balances

    def sign(self, row: dict, base=1, mode=None, cell_id: Optional[str] = None) -> Decimal:
        if mode:
            definition = self.c["sign_conventions"][mode]
            if definition.get("opposite_of"):
                return -self.sign(row, base, definition["opposite_of"], cell_id)
            subject_mode = definition.get("subject_modes", {}).get(row["key"])
            if subject_mode:
                return self.sign(row, base, subject_mode, cell_id)
            for case in definition.get("cases", []):
                if re.search(case["pattern"], row["raw"]):
                    clash = case.get("conflicts_with")
                    if clash and re.search(clash, row["raw"]) and definition.get("on_conflict", "block") == "block":
                        # The caption says both "subtract this" and "losses are
                        # already negative". Either reading is a guess; only a
                        # zero amount makes the choice immaterial.
                        value = effective_value(self.g, cell_id) if cell_id is not None else None
                        if value != D("0"):
                            raise ValueError("“减”前缀与损失符号提示冲突，列示方向无法确认：" + row["raw"])
                    return D(str(case["coefficient"]))
            if mode == "gain_or_loss_to_profit" and re.match(
                    r"^[\s△▲☆★*＊#]*[(（]?\s*[减減][:：∶]?", row["raw"]):
                return self._deduction_sign(cell_id)
            return D(str(definition["default"]))
        for case in self.c.get("row_signs", []):
            if re.search(case["pattern"], row["raw"]):
                coefficient = D(str(case["coefficient"]))
                return self._deduction_sign(cell_id, coefficient) if case.get("magnitude") else coefficient
        return D(str(base))

    def emit(self, rule: dict, block: _Block, target: str, terms: list[tuple[str, Decimal]], suffix="", metadata=None):
        coeff = {target: D("-1")}
        for cell_id, coefficient in terms:
            coeff[cell_id] = coeff.get(cell_id, D("0")) + coefficient
        coeff = {i: c for i, c in coeff.items() if c}
        if not coeff or target not in coeff:
            self.skip(rule, block, "公式退化或目标重复纳入", list(coeff))
            return
        identity = ":".join([block.scope, block.kind, block.subtype, block.identifier, rule["id"], suffix])
        md = {"scope": block.scope, "kind": block.kind, "period": block.period,
              "period_role": block.period_role, "subtable_type": block.subtype,
              "validation_period": self.g.validation_period,
              **(metadata or {})}
        if "tolerance_yuan" in rule:
            md["tolerance_yuan"] = rule["tolerance_yuan"]
        self.g.equations.append(Equation(identity, rule["id"], self.description(rule, block), coeff,
                                         target, rule.get("family", rule["id"]), md))

    def _span_bounds(self, rule: dict, block: _Block) -> tuple[int, int]:
        start_row = self.row(block, rule["start"], optional=True)
        begin = block.rows.index(start_row) if start_row is not None else None
        context_section = rule.get("context_start_section")
        if context_section:
            section_row = self.row(block, context_section)
            section_index = block.rows.index(section_row)
            if begin is None or begin <= section_index:
                candidates = set(rule.get("context_start_candidates", []))
                contextual = [i for i, row in enumerate(block.rows)
                              if i > section_index and row["key"] in candidates]
                if not contextual:
                    raise ValueError("缺少活动区段内的明细起始边界："
                                     + "、".join(_display_subject_name(item, self.c)
                                                for item in sorted(candidates)))
                begin = contextual[0]
        if begin is None:
            raise ValueError("缺少明细区间起始边界：" + _display_subject_name(rule["start"], self.c))
        ends = rule["end"] if isinstance(rule["end"], list) else [rule["end"]]
        # Repeated generic subtotal labels are resolved by their first occurrence
        # after the explicitly identified activity section, never by a global alias.
        candidates = [i for i, row in enumerate(block.rows) if i > begin and row["key"] in ends]
        if rule.get("end_exclude_context_children"):
            children = self._context_children(rule, block.rows[begin + 1:])
            candidates = [i for i in candidates if block.rows[i]["row_id"] not in children]
        if not candidates:
            raise ValueError("缺少明细区间结束边界："
                             + "、".join(_display_subject_name(item, self.c) for item in ends))
        return begin, min(candidates)

    def _span(self, rule: dict, block: _Block, bounds: Optional[tuple[int, int]] = None) -> list[dict]:
        begin, end = bounds or self._span_bounds(rule, block)
        start_row = block.rows[begin]
        rows = block.rows[begin + (not rule.get("include_start", False)):end + bool(rule.get("include_end", False))]
        if rule.get("source_lane"):
            # Physical amount columns are local to a source fragment. Parallel
            # sections in a two-sided statement must never enter one another's
            # sum, and a continuation may change its physical column layout.
            def lane(row):
                cell = self.g.cells[self.cell_id(row)]
                fragment = cell.metadata.get("fragment_id")
                column = cell.metadata.get("source_column_identifier")
                if not fragment or not column:
                    raise ValueError("明细区间缺少可核对的金额列，请对照原 PDF 检查表头")
                return fragment, column

            anchors = [start_row, block.rows[end], self.row(block, rule["target"])]
            confirmed = {}
            for anchor in anchors:
                fragment, column = lane(anchor)
                if fragment in confirmed and confirmed[fragment] != column:
                    raise ValueError("同一张表的分段边界列不一致，请对照原 PDF 检查表头")
                confirmed[fragment] = column
            fragments = {lane(row)[0] for row in rows}
            for fragment in fragments - confirmed.keys():
                # A fragment without a boundary is safe only when its entire
                # period view proves one lane independently of adjacent pages.
                columns = {lane(row)[1] for row in block.rows if lane(row)[0] == fragment}
                if len(columns) != 1:
                    raise ValueError("跨页明细金额列无法唯一确认，请重新识别")
                confirmed[fragment] = next(iter(columns))
            rows = [row for row in rows if lane(row)[1] == confirmed[lane(row)[0]]]
        return rows

    def _context_children(self, rule: dict, rows: list[dict]) -> set[str]:
        """Identify contiguous configured subitems only after their parent."""
        children = self.c.get("context_children", {}).get(rule.get("tree", ""), {})
        active = None
        result = set()
        for row in rows:
            if active is not None and row["key"] in children[active] and row["row_type"] != "section":
                result.add(row["row_id"])
            else:
                active = row["key"] if row["key"] in children else None
        if rule.get("tree") == "income_statement":
            result.update(self._parallel_income_detail_children(rows))
        return result

    def _structure(self, rule: dict, rows: list[dict]) -> dict:
        """Classify the rows of one detail span by where they stand.

        A statement prints sub-items directly under their parent, so a name is
        a sub-item only inside the contiguous run that follows that parent;
        the same name standing elsewhere is an account of its own. The row
        that ends a run is the ambiguous one: without indentation it is either
        the next account or one more unmarked sub-item. It counts as an
        account only when the statement tree registers it as one.

        A net presentation prints an amount, the items deducted from it and
        the remainder as consecutive rows. Only one side of that identity may
        enter the section total.
        """
        tree = rule.get("tree", "")
        children = {**self.c.get("detail_children", {}).get(tree, {}),
                    **self.c.get("context_children", {}).get(tree, {})}
        if tree == "income_statement":
            children.setdefault("revenue", []).extend(["revenue", self.subject("其他业务收入")])
            children.setdefault("cost", []).extend(["cost", self.subject("其他业务成本")])
        registered = self.c.get("top_level_subjects", {}).get(tree)
        if registered is not None:
            registered = {self.subject(name) for name in registered}
        markers = list(rule.get("exclude_raw_patterns", []))
        # "其中" always introduces a detail of the preceding line. Even when a
        # rule did not enumerate it, counting it again would double the total;
        # a genuinely independent account is handled by its own formula rule.
        if not rule.get("include_detail_rows") and not any("其中" in pattern for pattern in markers):
            markers.append(DETAIL_ROW_MARKER)
        same_lane_parents = set(self.c.get("detail_children_same_source_lane", {}).get(tree, []))
        def same_source_lane(first, second):
            def lane(row):
                cell = self.g.cells[self.cell_id(row)]
                return cell.metadata.get("fragment_id"), cell.metadata.get("source_column_identifier")
            first_lane, second_lane = lane(first), lane(second)
            return all(first_lane) and first_lane == second_lane
        subitems, unconfirmed, subtotal_children = set(), [], set()
        leading_children = set(rule.get("leading_subtotal_children", []))
        parent, parent_row, in_run = None, None, False
        for row in rows:
            if row["row_type"] == "section":
                parent, parent_row, in_run = None, None, False
                continue
            marked = any(re.search(p, row["raw"]) for p in markers)
            # A printed total may introduce its first direct component with
            # "其中", e.g. 营业总成本 -> 其中:营业成本. Only that leading,
            # configured component belongs to this subtotal; later "其中"
            # rows describe the preceding component and must stay excluded.
            if marked and parent is None and row["key"] in leading_children:
                subtotal_children.add(row["row_id"])
                marked = False
            declared_child = (row["key"] in children.get(parent, ())
                              and (parent not in same_lane_parents or same_source_lane(parent_row, row)))
            if parent is not None and (marked or declared_child):
                subitems.add(row["row_id"])
                in_run = True
                continue
            if marked:
                continue
            if in_run and registered is not None and row["key"] not in registered:
                unconfirmed.append(row)
                continue
            parent, parent_row, in_run = row["key"], row, False
        unconfirmed_ids = {row["row_id"] for row in unconfirmed}

        nets = []
        definition = self.c.get("net_presentations", {}).get(tree)
        if definition:
            def stem(row):
                text = _normalize(row["raw"], self.c)
                return re.sub(definition["stem_suffix_pattern"], "", text)

            for index, row in enumerate(rows):
                if row["row_type"] == "section" or row["row_id"] in subitems or row["row_id"] in unconfirmed_ids:
                    continue
                if not re.search(definition["net_pattern"], _normalize(row["raw"], self.c)) or not stem(row):
                    continue
                base, deductions = None, []
                for prior in reversed(rows[:index]):
                    if prior["row_type"] == "section" or prior["row_id"] in unconfirmed_ids:
                        break
                    if prior["row_id"] in subitems:
                        continue
                    if stem(prior) == stem(row):
                        base = prior
                        break
                    if len(deductions) == int(definition.get("max_deductions", 3)):
                        break
                    deductions.append(prior)
                if base is not None and deductions:
                    nets.append({"base": base, "deductions": deductions[::-1], "net": row})
        return {"subitems": subitems, "unconfirmed": unconfirmed, "nets": nets,
                "subtotal_children": subtotal_children}

    def _details(self, rule: dict, rows: list[dict], structure: Optional[dict] = None) -> list[dict]:
        structure = structure or self._structure(rule, rows)
        dropped = set(structure["subitems"]) | {row["row_id"] for row in structure["unconfirmed"]}
        dropped |= {net["net"]["row_id"] for net in structure["nets"]}
        result = []
        for row in rows:
            exclude = row["row_type"] == "section" or row["key"] in rule.get("exclude_subjects", [])
            exclude |= row["row_id"] in dropped
            exclude |= (row["row_id"] not in structure.get("subtotal_children", set())
                        and any(re.search(p, row["raw"]) for p in rule.get("exclude_raw_patterns", [])))
            exclude |= any(re.search(p, row["key"]) for p in rule.get("exclude_key_patterns", []))
            if not exclude:
                result.append(row)
        return result

    def _row_in_context(self, block: _Block, context: dict) -> Optional[dict]:
        section = self.row(block, context["section"])
        begin = block.rows.index(section)
        candidates = set(context.get("candidates", []))
        match = next((row for row in block.rows[begin + 1:] if row["key"] in candidates), None)
        return match

    def _cash_activity_subtotal(self, block: _Block, activity: str, direction: str) -> Optional[dict]:
        subtotal = self.row(block, activity + "_" + direction, optional=True)
        if subtotal is not None:
            return subtotal
        section = self.row(block, activity + "_section", optional=True)
        if section is None:
            return None
        begin = block.rows.index(section) + 1
        for row in block.rows[begin:]:
            if row["key"] in {"operating_section", "investing_section", "financing_section",
                              activity + "_net"}:
                break
            if row["key"] == "cash_" + direction + "_subtotal":
                return row
        return None

    def _cash_activity_detail_rows(self, block: _Block, activity: str,
                                   direction: str) -> tuple[list[dict], list[dict]]:
        """Return one activity's printed inflow/outflow detail rows.

        Older cash-flow forms omit one of the two subtotals.  In that layout
        the physical section boundary is still unambiguous from the activity
        heading and the other subtotal; keep only the requested direction so
        an inflow line cannot silently become an outflow component (or vice
        versa).
        """
        section = self.row(block, activity + "_section", optional=True)
        if section is None:
            return [], []
        section_index = block.rows.index(section)
        begin = section_index + 1
        next_section = next((index for index in range(begin, len(block.rows))
                             if block.rows[index]["key"] in {
                                 "operating_section", "investing_section", "financing_section",
                                 activity + "_net"}),
                            len(block.rows))
        inflow = self._cash_activity_subtotal(block, activity, "inflow")
        outflow = self._cash_activity_subtotal(block, activity, "outflow")
        inflow_index = block.rows.index(inflow) if inflow is not None else None
        outflow_index = block.rows.index(outflow) if outflow is not None else None
        if direction == "outflow" and inflow_index is not None:
            begin = inflow_index + 1
        end = outflow_index if direction == "outflow" and outflow_index is not None else next_section
        if direction == "inflow" and inflow_index is not None:
            end = inflow_index
        elif direction == "inflow" and outflow_index is not None:
            end = outflow_index
        rows = block.rows[begin:end]
        rows = [row for row in rows if row["row_type"] != "section"]
        inflow_pattern = r"收到|收回|吸收投资|发行债券|处置.+收回|取得借款.+现金|取得融资|融资流入|借款收到"
        outflow_pattern = r"支付|偿还|购建|购买|分配|缴回|缴纳|退还|(?<!税费)返还(?:本金|.+现金)|投资支付|融资流出|支付融资"
        selected, unknown = [], []
        for row in rows:
            is_inflow = bool(re.search(inflow_pattern, row["raw"]))
            is_outflow = bool(re.search(outflow_pattern, row["raw"]))
            if is_inflow and not is_outflow and direction == "inflow":
                selected.append(row)
            elif is_outflow and not is_inflow and direction == "outflow":
                selected.append(row)
            elif is_inflow == is_outflow and (
                    effective_value(self.g, self.cell_id(row)) is not None
                    or getattr(self.g.cells.get(self.cell_id(row)), "metadata", {}).get("missing_reason") == "unparseable"):
                unknown.append(row)
        return selected, unknown

    def _cash_net_terms(self, rule: dict, block: _Block) -> Optional[list[tuple[str, Decimal]]]:
        """Build a cash activity net equation when a subtotal is omitted."""
        match = re.fullmatch(r"cash\.(operating|investing|financing)_net", rule.get("id", ""))
        if not match:
            return None
        activity = match.group(1)
        target_row = self.row(block, activity + "_net", optional=True)
        inflow_row = self._cash_activity_subtotal(block, activity, "inflow")
        outflow_row = self._cash_activity_subtotal(block, activity, "outflow")
        if target_row is None or (inflow_row is not None and outflow_row is not None):
            return None
        terms: list[tuple[str, Decimal]] = []
        if inflow_row is not None:
            terms.append((self.cell_id(inflow_row), D("1")))
        else:
            detail_rows, unknown_rows = self._cash_activity_detail_rows(block, activity, "inflow")
            if unknown_rows:
                raise ValueError("活动区段流入方向未确认的现金行：" + "、".join(row["raw"] for row in unknown_rows))
            terms.extend((self.cell_id(row), D("1")) for row in detail_rows)
        if outflow_row is not None:
            terms.append((self.cell_id(outflow_row), D("-1")))
        else:
            detail_rows, unknown_rows = self._cash_activity_detail_rows(block, activity, "outflow")
            if unknown_rows:
                raise ValueError("活动区段流出方向未确认的现金行：" + "、".join(row["raw"] for row in unknown_rows))
            terms.extend((self.cell_id(row), D("-1")) for row in detail_rows)
        if not terms:
            return []
        return terms

    def linear(self, rule: dict, block: _Block):
        if (rule.get("id") == "income.net_attribution"
                and self.row(block, "net_profit_parent", optional=True) is None
                and self.row(block, "minority_profit", optional=True) is None):
            return self.skip(rule, block, "利润表未单列归母净利润及少数股东损益，本项不适用",
                             status="not_applicable")
        if rule.get("id") == "income.comprehensive":
            total_row = self.row(block, "comprehensive_income", optional=True)
            oci_row = self.row(block, "oci_net", optional=True)

            def blank_or_missing(row):
                if row is None:
                    return True
                identifier = self.cell_id(row)
                if not self._source_cell_has_data(identifier):
                    return True
                # A printed zero is still a reported total, and a non-empty,
                # unparseable token must remain a blocking amount-input issue.
                return False

            if blank_or_missing(total_row) and blank_or_missing(oci_row):
                return self.skip(rule, block, "综合收益总额及其他综合收益均为空，报表未列综合收益扩展节",
                                 status="not_applicable")
        target_row = self.row(block, rule["target"], rule.get("optional_target", False))
        if target_row is None:
            return self.skip(rule, block, "此会计列示未提供目标行", status="not_applicable")
        restricted_cash_balances = {}
        if rule.get("id") == "supplement.cash_change":
            restricted_cash_balances = self._cash_restricted_balance_checks(rule, block)
        target = self.cell_id(target_row)
        terms = []
        cash_net_terms = self._cash_net_terms(rule, block)
        if cash_net_terms is not None:
            if not cash_net_terms:
                return self.skip(rule, block, "活动区段未列示可用于净额核对的流入或流出明细",
                                 status="not_applicable")
            terms = cash_net_terms
            terms, resolved_signs = self._resolve_printed_deduction_signs(
                rule, target, terms, block.rows)
            metadata = {"cash_subtotal_omitted": True}
            if resolved_signs:
                metadata.update({"printed_negative_deduction_cells": resolved_signs,
                                 "sign_convention": "negative_deduction_already_applied"})
            self.emit(rule, block, target, terms, metadata=metadata)
            return
        coverage = rule.get("coverage")
        context_children = set()
        if coverage:
            start = self.row(block, coverage["start"])
            begin, end = block.rows.index(start), block.rows.index(target_row)
            coverage_rows = block.rows[begin + 1:end]
            context_children = self._context_children(coverage, coverage_rows)
        use_restricted_cash_balances = {"opening", "ending"}.issubset(restricted_cash_balances)
        if use_restricted_cash_balances:
            terms.extend([
                (self.cell_id(restricted_cash_balances["ending"]), D("1")),
                (self.cell_id(restricted_cash_balances["opening"]), D("-1")),
            ])
        term_definitions = rule["terms"]
        if use_restricted_cash_balances:
            term_definitions = []
        for term in term_definitions:
            row = self.row(block, term["subject"], optional=True)
            if row is None and term.get("context"):
                row = self._row_in_context(block, term["context"])
            if (row is None and rule.get("id") == "bs.liabilities_equity"
                    and term.get("subject") == "equity_total"):
                parent_equity = self.row(block, "equity_parent_total", optional=True)
                if parent_equity is not None:
                    terms.append((self.cell_id(parent_equity), D("1")))
                    minority_equity = self.row(block, "minority_equity", optional=True)
                    if minority_equity is not None:
                        terms.append((self.cell_id(minority_equity), D("1")))
                    continue
            if row is None and not term.get("optional", False) and not term.get("fallback_sum"):
                selectors = term["subject"] if isinstance(term["subject"], list) else [term["subject"]]
                raise ValueError("缺少勾稽所需的科目：" + "、".join(_display_subject_name(item, self.c) for item in selectors))
            if row is not None and term.get("exclude_if_context_child") and row["row_id"] in context_children:
                continue
            if row is None:
                found_fallback = []
                for fallback in term.get("fallback_sum", []):
                    item = self.row(block, fallback, fallback not in term.get("required_fallback", []))
                    if item and item["row_id"] not in context_children:
                        found_fallback.append(fallback)
                        terms.append((self.cell_id(item), self.sign(item, term.get("coefficient", 1),
                                                                    term.get("fallback_sign_mode", term.get("sign_mode")),
                                                                    self.cell_id(item))))
                if term.get("fallback_sum") and not found_fallback:
                    raise ValueError("替代加总公式没有任何已列示科目")
                required_any = set(term.get("required_any_fallback", []))
                if required_any and not required_any.intersection(found_fallback):
                    raise ValueError("替代加总公式缺少已列示的核心收入或成本项目")
                if not term.get("optional") and not term.get("fallback_sum"):
                    raise ValueError("缺少必需金额项")
                continue
            terms.append((self.cell_id(row), self.sign(row, term.get("coefficient", 1), term.get("sign_mode"),
                                                       self.cell_id(row))))
        # Point-selected equations must not silently ignore newly added rows.
        if coverage:
            allowed = set(coverage.get("allowed_subjects", []))
            unknown = [r for r in coverage_rows
                       if r["row_type"] != "section" and r["key"] not in allowed
                       and r["row_id"] not in context_children
                       and not any(re.search(p, r["raw"]) for p in coverage.get("exclude_raw_patterns", []))]
            blank_unknown = [r for r in unknown if all(
                (cell := self.g.cells[i]).value is None
                and cell.metadata.get("missing_reason") in ("blank", "dash")
                for i in r["cells"].values())]
            unknown = [r for r in unknown if r not in blank_unknown]
            if unknown:
                self.skip(rule, block, "发现未归入标准分类的科目：" + "、".join(r["raw"] for r in unknown),
                          [i for r in unknown for i in r["cells"].values()])
                return
        else:
            blank_unknown = []
        metadata = {"ignored_blank_unknown_subjects": [r["raw"] for r in blank_unknown]} if blank_unknown else None
        if use_restricted_cash_balances and rule.get("id") == "supplement.cash_change":
            metadata = {**(metadata or {}), "restricted_cash_adjusted_balances": {
                "opening": self.cell_id(restricted_cash_balances["opening"]),
                "ending": self.cell_id(restricted_cash_balances["ending"]),
            }}
        terms, resolved_signs = self._resolve_printed_deduction_signs(rule, target, terms, block.rows)
        if resolved_signs:
            metadata = {**(metadata or {}), "printed_negative_deduction_cells": resolved_signs,
                        "sign_convention": "negative_deduction_already_applied"}
        self.emit(rule, block, target, terms, metadata=metadata)

    def section_sum(self, rule: dict, block: _Block):
        cash_activity = re.fullmatch(r"cash\.(operating|investing|financing)_(inflow|outflow)_details",
                                     rule.get("id", ""))
        if cash_activity:
            activity, direction = cash_activity.groups()
            own_total = self._cash_activity_subtotal(block, activity, direction)
            if own_total is None:
                return self.skip(rule, block, "本活动未单列该方向现金流小计，不适用明细加总校验",
                                 status="not_applicable")
            other_total = self._cash_activity_subtotal(
                block, activity, "outflow" if direction == "inflow" else "inflow")
            if other_total is None:
                detail_rows, unknown_rows = self._cash_activity_detail_rows(block, activity, direction)
                if unknown_rows:
                    return self.skip(rule, block, "活动区段存在方向未确认的现金流明细："
                                     + "、".join(row["raw"] for row in unknown_rows),
                                     [self.cell_id(row) for row in unknown_rows])
                if not detail_rows:
                    return self.skip(rule, block, "未列示该方向可核对的现金流明细",
                                     status="not_applicable")
                terms = [(self.cell_id(row), self.sign(row, 1, rule.get("sign_mode"), self.cell_id(row)))
                         for row in detail_rows]
                self.emit(rule, block, self.cell_id(own_total), terms,
                          metadata={"cash_subtotal_omitted": "other_direction",
                                    "cash_flow_direction": direction,
                                    "included_subjects": [row["raw"] for row in detail_rows]})
                return
        span_rule = rule
        fallback_target = False
        if rule.get("target_from_boundary"):
            bounds = self._span_bounds(rule, block)
            begin, end = bounds
            target_row = block.rows[end]
        else:
            if (rule.get("id") == "bs.equity_details"
                    and self.row(block, "equity_total", optional=True) is None
                    and self.row(block, "equity_parent_total", optional=True) is not None):
                return self.skip(rule, block, "本表未单列所有者权益合计，改由归母权益明细及负债权益总计核对",
                                 status="not_applicable")
            target_row = self.row(block, rule["target"], rule.get("optional_target", False))
            if target_row is None and rule.get("id") in {"income.revenue_details", "income.cost_details"}:
                fallback_subject = "revenue" if rule["id"] == "income.revenue_details" else "cost"
                target_row = self.row(block, fallback_subject, optional=True)
                if target_row is not None:
                    # A plain "营业收入/营业成本" row is not itself a
                    # section subtotal.  Only use the simplified-form
                    # fallback when the statement also prints the paired
                    # 主营业务/其他业务 detail rows; otherwise leaving the
                    # original rule not-applicable avoids summing unrelated
                    # rows (and falsely comparing them with the parent).
                    if self._emit_parallel_income_details(rule, block, block.rows, target_row):
                        return self.skip(rule, block,
                                         "未单列营业总收入/营业总成本，已直接核对营业收入/营业成本并列明细",
                                         status="not_applicable")
                    return self.skip(rule, block,
                                     "未单列营业总收入/营业总成本且未识别到主营/其他业务并列明细",
                                     status="not_applicable")
            if target_row is None:
                return self.skip(rule, block, "此会计列示未提供目标行", status="not_applicable")
            bounds = self._span_bounds(span_rule, block)
            begin, end = bounds
        span = self._span(span_rule, block, bounds)
        if fallback_target:
            if self._emit_parallel_income_details(rule, block, span, target_row):
                return self.skip(rule, block, "未单列营业总收入/营业总成本，已直接核对营业收入/营业成本并列明细",
                                 status="not_applicable")
        if not span and rule.get("optional_details"):
            # A standalone printed total has nothing to decompose. This only
            # applies after both boundaries were found; a truncated table or
            # nonempty span of unclassified/excluded rows must still block.
            return self.skip(rule, block, "总额后直接进入下一分段，未单列明细", status="not_applicable")
        structure = self._structure(rule, span)
        deductions = {row["row_id"] for net in structure["nets"] for row in net["deductions"]}
        rows = self._details(rule, span, structure)
        material = [row for row in structure["unconfirmed"]
                    if effective_value(self.g, self.cell_id(row)) != D("0")]
        hierarchy_resolution = None
        if material:
            target_value = effective_value(self.g, self.cell_id(target_row))

            def exact_total(candidates):
                total = D("0")
                try:
                    for candidate in candidates:
                        identifier = self.cell_id(candidate)
                        amount = effective_value(self.g, identifier)
                        if amount is None:
                            return None
                        coefficient = (self._deduction_sign(identifier) if candidate["row_id"] in deductions
                                       else self.sign(candidate, 1, rule.get("sign_mode"), identifier))
                        total += amount * coefficient
                except (KeyError, ValueError):
                    return None
                return total

            known_total = exact_total(rows)
            inclusive_total = exact_total(rows + material)
            # Arithmetic may prove that these rows are continuations of a
            # disclosed subtotal only when excluding them exactly reproduces
            # the printed total and including them would change it. A matching
            # inclusive total does not prove that an unknown account belongs in
            # the template, and two matching interpretations are still ambiguous.
            uniquely_excluded = (target_value is not None and known_total == target_value
                                 and inclusive_total != target_value)
            if not uniquely_excluded:
                self.skip(rule, block, "“其中”续行子项层级未确认，且合计不能唯一证明其为子项: "
                          + ",".join(row["raw"] for row in material),
                          [self.cell_id(row) for row in material])
                return
            hierarchy_resolution = {"decision": "exclude_as_subitems",
                                    "rows": [row["raw"] for row in material],
                                    "exact_total_yuan": str(target_value)}
            structure["unconfirmed"] = [row for row in structure["unconfirmed"] if row not in material]
        if not rows:
            raise ValueError("明细区间为空，不能证明加总")
        terms = []
        for row in rows:
            cell_id = self.cell_id(row)
            coefficient = (self._deduction_sign(cell_id) if row["row_id"] in deductions
                           else self.sign(row, 1, rule.get("sign_mode"), cell_id))
            terms.append((cell_id, coefficient))
        metadata = {"included_subjects": [r["raw"] for r in rows]}
        if hierarchy_resolution:
            metadata["arithmetic_hierarchy_resolution"] = hierarchy_resolution
        if structure["unconfirmed"]:
            metadata["unconfirmed_zero_subitems"] = [r["raw"] for r in structure["unconfirmed"]]
        if structure["nets"]:
            metadata["net_rows_not_summed"] = [net["net"]["raw"] for net in structure["nets"]]
        self.emit(rule, block, self.cell_id(target_row), terms, metadata=metadata)
        self._emit_parallel_income_details(rule, block, span)
        self._net_identities(rule, block, structure["nets"])

    def _parallel_income_detail_children(self, rows: list[dict]) -> set[str]:
        children = set()
        main_income = re.compile(r"主营业务收入$")
        other_income = re.compile(r"其他业务收入$")
        main_cost = re.compile(r"主营业务成本$")
        other_cost = re.compile(r"其他业务成本$")
        for index, row in enumerate(rows):
            current = _normalize(row["raw"], self.c)
            if not (other_income.search(current) or other_cost.search(current)):
                continue
            prior_rows = [candidate for candidate in rows[max(0, index - 2):index]
                          if candidate["row_type"] != "section"]
            if not prior_rows:
                continue
            prior = _normalize(prior_rows[-1]["raw"], self.c)
            if other_income.search(current) and (main_income.search(prior) or prior.endswith("营业收入")):
                children.add(row["row_id"])
            elif other_cost.search(current) and (main_cost.search(prior) or prior.endswith("营业成本")):
                children.add(row["row_id"])
        return children

    def _emit_parallel_income_details(self, rule: dict, block: _Block, rows: list[dict],
                                      target_row: Optional[dict] = None) -> bool:
        if rule.get("id") not in {"income.revenue_details", "income.cost_details"}:
            return False
        key = "revenue" if rule["id"] == "income.revenue_details" else "cost"
        detail_names = (("主营业务收入", "其他业务收入") if key == "revenue"
                        else ("主营业务成本", "其他业务成本"))
        parent = target_row if target_row is not None and target_row["key"] == key else next(
            (row for row in rows if row["key"] == key
             and not re.search(DETAIL_ROW_MARKER, row["raw"])), None)
        if parent is None:
            return False
        trailing = rows[rows.index(parent) + 1:] if parent in rows else rows
        main = next((row for row in trailing if _normalize(row["raw"], self.c).endswith(detail_names[0])), None)
        if main is None:
            return False
        main_index = trailing.index(main)
        other = next((row for row in trailing[main_index + 1:]
                      if _normalize(row["raw"], self.c).endswith(detail_names[1])), None)
        if other is None:
            return False
        identity = {"id": rule["id"] + ".parallel_details",
                    "description": "主营业务与其他业务明细加总 = " + ("营业收入" if key == "revenue" else "营业成本")}
        self.emit(identity, block, self.cell_id(parent),
                  [(self.cell_id(main), D("1")), (self.cell_id(other), D("1"))],
                  suffix=parent["row_id"], metadata={"hierarchy": "parallel_income_details",
                                                    "included_subjects": [main["raw"], other["raw"]]})
        return True

    def _net_identities(self, rule: dict, block: _Block, nets: list[dict]):
        """Prove each printed remainder: amount - deductions = net.

        The section total counts the amount and its deductions, so without
        this the net row, the figure a reader actually uses, is in no formula.
        An unprinted net row proves nothing and is left alone.
        """
        definition = self.c.get("net_presentations", {}).get(rule.get("tree", ""), {})
        identity = {"id": definition.get("id", rule["id"] + ".net"),
                    "description": definition.get("description", "原值 - 减项 = 净额")}
        for net in nets:
            target = self.cell_id(net["net"])
            if self.g.cells[target].value is None:
                continue
            key = (block.identifier, block.scope, block.kind, block.subtype, net["net"]["row_id"])
            if key in self._net_emitted:
                continue
            self._net_emitted.add(key)
            terms = [(self.cell_id(net["base"]), D("1"))]
            terms += [(self.cell_id(row), self._deduction_sign(self.cell_id(row))) for row in net["deductions"]]
            self.emit(identity, block, target, terms, suffix=net["net"]["row_id"],
                      metadata={"hierarchy": "net_presentation", "row_id": net["net"]["row_id"],
                                "included_subjects": [net["base"]["raw"]] + [r["raw"] for r in net["deductions"]]})

    def matrix_rollforward(self, rule: dict, block: _Block):
        target_row = self.row(block, rule["target"])
        if rule.get("id") == "equity.opening" and self.row(block, "previous_year_end", optional=True) is None:
            before = block.rows[:block.rows.index(target_row)]
            if not any(re.search(r"会计政策变更|前期差错更正", row["raw"]) for row in before):
                return self.skip(rule, block, "仅列示本年年初余额，未列示上年年末余额及调整项目",
                                 status="not_applicable")
        source_rows_by_column = None
        if "start" in rule:
            source_rows = self._span(rule, block)
        else:
            source_rows = [self.row(block, key, optional=(rule.get("id") == "equity.ending"
                                                        and key == "year_change"))
                           for key in rule["sources"]]
            if rule.get("id") == "equity.ending":
                change_row = self.row(block, "year_change", optional=True)
                if (change_row is None or change_row.get("row_type") == "section"
                        or self._matrix_blank_row(change_row, block.columns)):
                    opening_row = self.row(block, "year_opening")
                    start_index = block.rows.index(opening_row)
                    end_index = block.rows.index(target_row)
                    intervening = [row for row in block.rows[start_index + 1:end_index]
                                   if row["key"] != "year_change" and row.get("row_type") != "section"]
                    hierarchy_rule = next((item for item in self.c["rules"]
                                           if item.get("id") == "equity.change_details"), {})
                    parent_pattern = hierarchy_rule.get(
                        "parent_raw_pattern", r"^[\s△▲☆★*＊]*[（(][一二三四五六七八九十]+[）)]")
                    child_pattern = hierarchy_rule.get(
                        "child_raw_pattern", r"^[\s△▲☆★*＊]*\d+[.．、]")
                    parent_positions = [index for index, row in enumerate(intervening)
                                        if re.search(parent_pattern, row["raw"])]
                    source_rows_by_column = {}
                    for column in block.columns:
                        selected = []
                        for index, row in enumerate(intervening):
                            if self._matrix_blank_row(row, {column: block.columns[column]}):
                                continue
                            parent_position = max((position for position in parent_positions
                                                   if position < index), default=None)
                            if parent_position is not None and index not in parent_positions:
                                parent = intervening[parent_position]
                                if ((re.search(child_pattern, row["raw"])
                                     or self._known_matrix_child(hierarchy_rule, parent, row))
                                        and not self._matrix_blank_row(parent, {column: block.columns[column]})):
                                    continue
                            selected.append(row)
                        source_rows_by_column[column] = [opening_row, *selected]
        for column in block.columns:
            selected_rows = (source_rows_by_column[column]
                             if source_rows_by_column is not None else source_rows)
            terms = [(self.cell_id(r, column), self.sign(r)) for r in selected_rows]
            self.emit(rule, block, self.cell_id(target_row, column), terms, suffix=column,
                      metadata={"column": column})

    def _matrix_blank_row(self, row: dict, columns: Optional[dict] = None) -> bool:
        """Ignore preprinted rows with no amount in any reporting column."""
        if not row.get("cells"):
            return False
        current_columns = {
            semantic for semantic, column in (columns or {}).items()
            if column.get("period_role") == "current"
        }
        identifiers = [identifier for semantic, identifier in row["cells"].items()
                       if not current_columns or semantic in current_columns]
        if not identifiers:
            return False
        for identifier in identifiers:
            cell = self.g.cells.get(identifier)
            if cell is None or cell.value is not None:
                return False
            raw = re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(cell.raw_text or "")))
            missing_reason = cell.metadata.get("missing_reason")
            if missing_reason not in {"blank", "dash"} and raw and not re.fullmatch(
                    r"[-—–−﹣_]+|不适用|N/?A|null", raw, re.I):
                return False
        return True

    def _known_matrix_child(self, rule, parent, row):
        return any(self.subject(name) == parent['key'] and row['key'] in {self.subject(item) for item in children}
                   for name, children in rule.get('direct_children_by_parent', {}).items())

    def matrix_hierarchy(self, rule: dict, block: _Block):
        """Sum printed category rows, then their numbered direct children.

        Matrix changes are signed amounts. Configured reserve-use rows can
        instead print deduction magnitudes; a printed negative stays negative.
        Unnumbered subdetails require an explicit configured exclusion, so a
        newly introduced direct item cannot disappear from the coverage check.
        """
        target_row = self.row(block, rule["target"], optional=True)
        if (target_row is None or target_row.get("row_type") == "section"
                or self._matrix_blank_row(target_row, block.columns)):
            return self.skip(rule, block, "未单列本年增减变动金额汇总行，分类明细校验不适用",
                             status="not_applicable")
        rows = [row for row in self._span(rule, block)
                if not self._matrix_blank_row(row, block.columns)]
        parent_pattern = rule["parent_raw_pattern"]
        child_pattern = rule["child_raw_pattern"]
        parents = [i for i, row in enumerate(rows) if re.search(parent_pattern, row["raw"])]
        if not parents:
            return self.skip(rule, block, "此表未列示增减变动的分类明细", status="not_applicable")
        if any(row["row_type"] != "section" for row in rows[:parents[0]]):
            raise ValueError("权益增减变动分类前存在未分类项目")
        groups = []
        for position, begin in enumerate(parents):
            end = parents[position + 1] if position + 1 < len(parents) else len(rows)
            parent, descendants = rows[begin], rows[begin + 1:end]
            children = []
            has_child = False
            unknown = []
            for row in descendants:
                if row["row_type"] == "section":
                    continue
                if re.search(child_pattern, row["raw"]) or self._known_matrix_child(rule, parent, row):
                    children.append(row)
                    has_child = True
                else:
                    patterns = rule.get("subdetail_raw_patterns", [])
                    if has_child:
                        patterns = patterns + rule.get("subdetail_by_child", {}).get(children[-1]["key"], [])
                    if not has_child or not any(re.search(pattern, row["raw"]) for pattern in patterns):
                        unknown.append(row)
            if unknown:
                self.skip(rule, block, "所有者权益变动表有科目层级未能确认：" + "、".join(row["raw"] for row in unknown),
                          [i for row in unknown for i in row["cells"].values()])
                return
            groups.append((parent, children))
        for _, children in groups:
            for child in children:
                if any(re.search(pattern, child["raw"])
                       for pattern in rule.get("deduction_magnitude_raw_patterns", [])):
                    missing = [self.cell_id(child, column) for column in block.columns
                               if effective_value(self.g, self.cell_id(child, column)) is None]
                    if missing:
                        self.skip(rule, block, "抵减分项金额符号无法确认：" + child["raw"], missing)
                        return
        for column in block.columns:
            self.emit(rule, block, self.cell_id(target_row, column),
                      [(self.cell_id(parent, column), D("1")) for parent, _ in groups],
                      suffix="change:" + column, metadata={"column": column, "hierarchy": "categories",
                                                           "included_subjects": [parent["raw"] for parent, _ in groups]})
            for parent, children in groups:
                if children:
                    terms = []
                    for child in children:
                        cell_id = self.cell_id(child, column)
                        coefficient = D("1")
                        if any(re.search(pattern, child["raw"])
                               for pattern in rule.get("deduction_magnitude_raw_patterns", [])):
                            value = effective_value(self.g, cell_id)
                            if value is None:
                                raise ValueError("抵减分项金额符号无法确认：" + child["raw"])
                            # Some forms print reserve usage as a positive
                            # magnitude; others already print it negative.
                            coefficient = D("-1") if value > 0 else D("1")
                        terms.append((cell_id, coefficient))
                    self.emit(rule, block, self.cell_id(parent, column),
                              terms,
                              suffix=parent["row_id"] + ":" + column,
                              metadata={"column": column, "hierarchy": "direct_children", "row_id": parent["row_id"],
                                        "included_subjects": [child["raw"] for child in children]})

    def _component(self, block: _Block, column: str) -> Optional[str]:
        raw = block.columns[column].get("label", "")
        parts = [self.subject(p.strip()) for p in raw.split("/")]
        leaf = parts[-1]
        for component, definition in self.c.get("equity_components", {}).items():
            if leaf in definition.get("aliases", [component]):
                return component
            if leaf in definition.get("split_aliases", []):
                if any(p in definition.get("requires_path", []) for p in parts[:-1]):
                    return component
        return None

    def validate_component_columns(self, block: _Block, groups: dict):
        for component, columns in groups.items():
            if len(columns) < 2:
                continue
            definition = self.c["equity_components"][component]
            if not definition.get("allow_split"):
                raise ValueError("所有者权益表重复列示科目：" + _display_component_name(component, self.c))
            leaves = [self.subject(block.columns[column].get("label", "").split("/")[-1].strip())
                      for column in columns]
            if len(set(leaves)) != len(leaves):
                raise ValueError("其他权益工具的子列名称重复，请核对表头")
            if any(leaf in definition.get("aliases", [component]) for leaf in leaves):
                raise ValueError("其他权益工具同时列示汇总列和明细列，请核对表头层级")

    def matrix_horizontal(self, rule: dict, block: _Block):
        component_columns = {}
        unknown = []
        for column in block.columns:
            component = self._component(block, column)
            if component is None:
                unknown.append(column)
            else:
                component_columns.setdefault(component, []).append(column)
        if unknown:
                labels = [block.columns[column].get("label") or "未命名金额列" for column in unknown]
                raise ValueError("所有者权益变动表有科目未纳入标准分类：" + "、".join(labels))
        if any(not component_columns.get(component) for component in rule.get("required_components", [])):
            return self.skip(rule, block, "此表未列示规则所需的中间汇总列", status="not_applicable")
        targets = component_columns.get(rule["target_component"], [])
        if not targets:
            return self.skip(rule, block, "此表未列示该汇总列", status="not_applicable")
        if len(targets) != 1:
            raise ValueError("所有者权益汇总列不唯一，请核对表头")
        self.validate_component_columns(block, component_columns)
        for row in block.rows:
            if row["row_type"] == "section":
                continue
            terms = []
            for component in rule["components"]:
                for column in component_columns.get(component, []):
                    terms.append((self.cell_id(row, column), D(str(self.c["equity_components"][component].get("coefficient", 1)))))
            if terms:
                self.emit(rule, block, self.cell_id(row, targets[0]), terms, suffix=row["row_id"],
                          metadata={"row_id": row["row_id"]})

    def matching_block(self, source: _Block, kind: str, subtype="main", period_role=None,
                       optional=False) -> Optional[_Block]:
        role = period_role or source.period_role
        candidates = [b for b in self.blocks if b.scope == source.scope and b.kind == kind
                      and b.subtype == subtype and b.period_role == role]
        if not candidates and optional:
            return None
        # Flow-to-flow checks require both boundaries, including when a current
        # quarter and year-to-date column have the same closing date.  Balance
        # sheet, equity-matrix and supplement closing states are stocks, so a
        # 2025-09-30 close aligns with a 2025-01-01/2025-09-30 flow period.
        def stock(block):
            return block.kind in ("balance_sheet", "equity_changes", "cash_flow_supplement")
        if period_role is None:
            candidates = [b for b in candidates if periods_match(
                source.period, b.period, allow_endpoint=stock(source) or stock(b))]
        if len(candidates) != 1 and period_role is None:
            # A source may carry only 本期/上期 labels. One compatible block per
            # semantic role is safe to align; neither a concrete conflict nor a
            # choice between multiple same-role blocks is allowed through here.
            role_only = [b for b in self.blocks if b.scope == source.scope and b.kind == kind
                         and b.subtype == subtype and b.period_role == role]
            if len(role_only) == 1 and (source.period is None or role_only[0].period is None):
                return role_only[0]
        if len(candidates) != 1:
            raise ValueError("不同报表的年份或口径无法唯一对应，请核对原 PDF 表头")
        match = candidates[0]
        return match

    def cross(self, rule: dict, block: _Block):
        other = self.matching_block(block, rule["other_kind"], rule.get("other_subtype", "main"), rule.get("other_period_role"))
        target_row = self.row(block, rule["target"])
        source_row = self.row(other, rule["source"])
        self.emit(rule, block, self.cell_id(target_row), [(self.cell_id(source_row), D(str(rule.get("coefficient", 1))))],
                  metadata={"other_kind": other.kind})

    def cross_sum(self, rule: dict, block: _Block):
        other = self.matching_block(block, rule["other_kind"], rule.get("other_subtype", "main"),
                                    optional=rule.get("other_optional", False))
        if other is None:
            return self.skip(rule, block, "此报告未列示对照子表", status="not_applicable")
        target_row = self.row(block, rule["target"], rule.get("optional_target", False))
        if target_row is None:
            return self.skip(rule, block, "主表未单独列示该现金余额，按补充资料校验", status="not_applicable")
        target = self.cell_id(target_row)
        terms = []
        for term in rule["terms"]:
            row = self.row(other, term["subject"], term.get("optional", False))
            if row is not None:
                # A balance comparison uses its configured accounting sign;
                # "减:期初现金" belongs to the source rollforward presentation.
                terms.append((self.cell_id(row), D(str(term.get("coefficient", 1)))))
        terms, resolved_signs = self._resolve_printed_deduction_signs(
            rule, target, terms, other.rows)
        metadata = {"other_kind": other.kind, "other_subtype": other.subtype}
        if resolved_signs:
            metadata.update({"printed_negative_deduction_cells": resolved_signs,
                             "sign_convention": "negative_deduction_already_applied"})
        self.emit(rule, block, target, terms, metadata=metadata)

    def equity_cross(self, rule: dict, block: _Block):
        if (rule["other_kind"] == "balance_sheet" and block.period_role == "prior"
                and parse_period(block.period)):
            stocks = [b for b in self.blocks if b.scope == block.scope and b.kind == "balance_sheet"]
            if (stocks and all(parse_period(b.period) for b in stocks)
                    and not any(periods_match(block.period, b.period, allow_endpoint=True) for b in stocks)):
                # Interim comparative equity may end in June/September of the
                # prior year while BS comparatives show its December close.
                # Those balances are not an equation and must never be repaired
                # into equality. Unknown dates still block below.
                return self.skip(rule, block, "未列示该权益期间截止日的资产负债表，期末跨表核对不适用",
                                 status="not_applicable")
        other = self.matching_block(block, rule["other_kind"], rule.get("other_subtype", "main"), rule.get("other_period_role"))
        row = self.row(block, rule["target_row"])
        groups = {}
        unknown = []
        for column in block.columns:
            component = self._component(block, column)
            if component is None:
                unknown.append(column)
            else:
                groups.setdefault(component, []).append(column)
        if unknown:
            labels = [block.columns[column].get("label") or "未命名金额列" for column in unknown]
            raise ValueError("所有者权益表有科目未纳入跨表核对范围：" + "、".join(labels))
        self.validate_component_columns(block, groups)
        for mapping in rule["mappings"]:
            columns = groups.get(mapping["component"], [])
            if not columns:
                continue
            source = self.row(other, mapping["subject"],
                              mapping.get("optional", False) or mapping["component"] == "equity_total")
            if mapping["component"] == "equity_total" and source is None:
                continue
            if source is None:
                if mapping["component"] == "parent_subtotal":
                    continue
                # A configured optional component absent on BS is only valid if all matrix cells are zero.
                ids = [self.cell_id(row, c) for c in columns]
                if any(effective_value(self.g, i) != D("0") for i in ids):
                    self.skip(rule, block, "所有者权益表的“" + _display_component_name(mapping["component"], self.c)
                              + "”在资产负债表中没有对应科目，请核对原 PDF", ids)
                continue
            # The counterpart is target so split other-equity-tool columns can be summed naturally.
            self.emit(rule, block, self.cell_id(source), [(self.cell_id(row, c), D("1")) for c in columns],
                      suffix=mapping["component"], metadata={"component": mapping["component"], "other_kind": other.kind})

    def matrix_income_cross(self, rule: dict, block: _Block):
        other = self.matching_block(block, rule["other_kind"])
        row = self.row(block, rule["target_row"])
        parent_profit_source = None
        comprehensive_sources = None
        omitted_components = set()
        if rule.get("id") in {"equity.profit_cross_parent", "equity.profit_cross_consolidated"}:
            comprehensive = self.row(other, "comprehensive_income", optional=True)
            oci = self.row(other, "oci_net", optional=True)
            comprehensive_id = self.cell_id(comprehensive) if comprehensive is not None else None
            oci_id = self.cell_id(oci) if oci is not None else None
            comprehensive_blank = (comprehensive is None or
                                   not self._source_cell_has_data(comprehensive_id))
            oci_value = effective_value(self.g, oci_id) if oci_id else None
            oci_blank_or_zero = oci is None or oci_value == D("0")
            if oci is not None and oci_value is None:
                oci_blank_or_zero = not self._source_cell_has_data(oci_id)

            if comprehensive_blank and oci_blank_or_zero:
                if rule.get("id") == "equity.profit_cross_consolidated":
                    parent_comprehensive = self.row(other, "comprehensive_income_parent", optional=True)
                    minority_comprehensive = self.row(other, "comprehensive_income_minority", optional=True)

                    def amount_if_reported(source_row):
                        if source_row is None:
                            return None
                        source_id = self.cell_id(source_row)
                        if not self._source_cell_has_data(source_id):
                            return None
                        return effective_value(self.g, source_id)

                    parent_comprehensive_value = amount_if_reported(parent_comprehensive)
                    minority_comprehensive_value = amount_if_reported(minority_comprehensive)
                    parent_comprehensive_blank = (
                        parent_comprehensive is None
                        or not self._source_cell_has_data(self.cell_id(parent_comprehensive)))
                    minority_comprehensive_blank = (
                        minority_comprehensive is None
                        or not self._source_cell_has_data(self.cell_id(minority_comprehensive)))
                    if (parent_comprehensive_value is not None
                            and (minority_comprehensive_blank or minority_comprehensive_value == D("0"))):
                        comprehensive_sources = {
                            "retained_earnings": parent_comprehensive,
                            "equity_total": parent_comprehensive,
                        }
                        if minority_comprehensive_value is not None:
                            comprehensive_sources["minority_equity"] = minority_comprehensive
                        else:
                            omitted_components.add("minority_equity")
                    elif (parent_comprehensive_blank
                          and (minority_comprehensive_blank or minority_comprehensive_value == D("0"))):
                        net_profit = self.row(other, "net_profit", optional=True)
                        net_profit_value = amount_if_reported(net_profit)
                        if net_profit_value is not None:
                            comprehensive_sources = {"equity_total": net_profit}
                            parent_profit = self.row(other, "net_profit_parent", optional=True)
                            minority_profit = self.row(other, "minority_profit", optional=True)
                            parent_profit_value = amount_if_reported(parent_profit)
                            minority_profit_value = amount_if_reported(minority_profit)
                            if parent_profit_value is not None:
                                comprehensive_sources["retained_earnings"] = parent_profit
                            else:
                                omitted_components.add("retained_earnings")
                            if (parent_profit_value is not None and minority_profit_value is not None
                                    and abs(parent_profit_value + minority_profit_value - net_profit_value)
                                    <= D("0.01")):
                                comprehensive_sources["minority_equity"] = minority_profit
                            else:
                                omitted_components.add("minority_equity")
                        else:
                            omitted_components.update({"equity_total", "retained_earnings", "minority_equity"})
                    else:
                        omitted_components.add("equity_total")
                else:
                    fallback = self.row(other, "comprehensive_income_parent", optional=True)
                    if (fallback is None or not self._source_cell_has_data(self.cell_id(fallback))
                            or effective_value(self.g, self.cell_id(fallback)) is None):
                        fallback = self.row(other, "net_profit", optional=True)
                    if (fallback is not None and self._source_cell_has_data(self.cell_id(fallback))
                            and effective_value(self.g, self.cell_id(fallback)) is not None):
                        comprehensive_sources = {
                            "retained_earnings": fallback,
                            "equity_total": fallback,
                        }
                    else:
                        omitted_components.update({"equity_total", "retained_earnings"})

        if rule.get("id") == "equity.profit_cross_consolidated" and comprehensive_sources is None:
            parent_profit = self.row(other, "net_profit_parent", optional=True)
            oci = self.row(other, "oci_net", optional=True)
            oci_value = effective_value(self.g, self.cell_id(oci)) if oci is not None else None
            oci_blank_or_zero = oci is None or oci_value == D("0")
            if oci is not None and oci_value is None:
                oci_cell = self.g.cells[self.cell_id(oci)]
                oci_blank_or_zero = (
                    not self._source_cell_has_data(self.cell_id(oci))
                    or oci_cell.metadata.get("missing_reason") in {"blank", "dash"}
                )
            if parent_profit is None and oci_blank_or_zero:
                parent_comprehensive = self.row(other, "comprehensive_income_parent", optional=True)
                minority_comprehensive = self.row(other, "comprehensive_income_minority", optional=True)
                if (parent_comprehensive is not None and minority_comprehensive is not None
                        and effective_value(self.g, self.cell_id(parent_comprehensive)) is not None
                        and effective_value(self.g, self.cell_id(minority_comprehensive)) is not None):
                    parent_profit_source = parent_comprehensive
                    comprehensive_sources = {
                        "retained_earnings": parent_comprehensive,
                        "minority_equity": minority_comprehensive,
                    }
                else:
                    return self.skip(rule, block,
                                     "利润表未列可与权益表对应的归母及少数股东综合收益金额，本项不适用",
                                     status="not_applicable")
            elif parent_profit is not None and oci_blank_or_zero:
                minority_comprehensive = self.row(other, "comprehensive_income_minority", optional=True)
                minority_comprehensive_value = (effective_value(self.g, self.cell_id(minority_comprehensive))
                                                if minority_comprehensive is not None else None)
                if minority_comprehensive_value is None:
                    minority_profit = self.row(other, "minority_profit", optional=True)
                    net_profit = self.row(other, "net_profit", optional=True)
                    parent_profit_value = effective_value(self.g, self.cell_id(parent_profit))
                    minority_profit_value = (effective_value(self.g, self.cell_id(minority_profit))
                                             if minority_profit is not None else None)
                    net_profit_value = effective_value(self.g, self.cell_id(net_profit)) if net_profit else None
                    if (parent_profit_value is not None and minority_profit_value is not None
                            and net_profit_value is not None
                            and abs(parent_profit_value + minority_profit_value - net_profit_value) <= D("0.01")):
                        comprehensive_sources = {
                            "retained_earnings": parent_profit,
                            "minority_equity": minority_profit,
                        }
        for mapping in rule["mappings"]:
            columns = [c for c in block.columns if self._component(block, c) == mapping["component"]]
            if not columns:
                continue
            if mapping["component"] in omitted_components:
                continue
            if len(columns) != 1:
                raise ValueError("所有者权益表与利润表的对应列不唯一，请核对表头")
            if comprehensive_sources and mapping["component"] in comprehensive_sources:
                source = comprehensive_sources[mapping["component"]]
            elif mapping["component"] == "retained_earnings" and parent_profit_source is not None:
                source = parent_profit_source
            else:
                source = self.row(other, mapping["subject"], optional=True)
            if comprehensive_sources and mapping["component"] == "equity_total":
                source_is_blank = source is None or not self._source_cell_has_data(self.cell_id(source))
                if source_is_blank:
                    source_rows = list(comprehensive_sources.values())
                    self.emit(rule, block, self.cell_id(row, columns[0]),
                              [(self.cell_id(source_row), D("1")) for source_row in source_rows],
                              suffix=mapping["component"],
                              metadata={"component": mapping["component"],
                                        "source_components": ["parent_comprehensive", "minority_comprehensive"]})
                    continue
            if source is None:
                raise ValueError("利润表缺少与所有者权益表对应的科目：" + _display_subject_name(mapping["subject"], self.c))
            self.emit(rule, block, self.cell_id(row, columns[0]), [(self.cell_id(source), D("1"))],
                      suffix=mapping["component"], metadata={"component": mapping["component"]})

    def apply(self):
        for block in self.blocks:
            # Retain comparative blocks as source dependencies for current
            # opening balances, but do not validate their standalone activity.
            if block.period_role != "current":
                continue
            for rule in self.c["rules"]:
                if rule.get("kind") != block.kind or rule.get("subtype", "main") != block.subtype:
                    continue
                if rule.get("scopes") and block.scope not in rule["scopes"]:
                    continue
                if rule.get("period_roles") and block.period_role not in rule["period_roles"]:
                    continue
                try:
                    getattr(self, rule["type"])(rule, block)
                except (ValueError, KeyError) as exc:
                    self.skip(rule, block, str(exc))
            if block.kind == "cash_flow" and block.subtype == "main":
                self._cash_restricted_balance_checks(
                    {"id": "cash.restricted_cash_reference"}, block)


def build_graph(report: Any, rules_dir: str | Path = "rules") -> Graph:
    """Validate source/logical identity, then build equations from hot-loaded JSON."""
    from .schema import FinancialReport
    from .semantic_validation import validate_semantics
    from .expectations import MAIN_KINDS
    from .validation_scope import (active_structure_diagnostics, diagnostic_is_supplement_only,
                                   logical_structure_blockers, retired_subtable_blockers,
                                   supplement_issue_scopes)
    config = load_rules(rules_dir)
    graph = Graph(tolerance=D(str(config["tolerance_yuan"])), rule_fingerprint=config["_fingerprint"])
    model = FinancialReport.model_validate(report) if isinstance(report, dict) else report
    if model.schema_version not in ("1.1", "1.2"):
        graph.skipped.append({"rule_id": "input.schema", "description": "旧版识别结果需更新", "status": "blocked",
                              "reason": "不支持的识别数据版本，请重新解析", "suspect_cells": []})
        return graph
    retired = retired_subtable_blockers(model)
    if retired:
        graph.skipped.extend({"rule_id": "input." + d["code"], "description": "旧版识别结果需更新", "status": "blocked",
                              "reason": "当前任务使用的是旧版识别数据，请点击“重新识别”更新后再校验导出", "suspect_cells": []} for d in retired)
        return graph
    supplement_issues = validate_semantics(model)
    supplement_issues += active_structure_diagnostics(model)
    supplement_issues += logical_structure_blockers(model)
    supplement_issues += [{"code": "SCOPE_UNKNOWN", "message": _display_statement_ref(s.logical_statement_id, config),
                           "fragment_ids": list(s.fragment_ids)}
                          for s in model.logical_statements if s.scope.value == "unknown"]
    blockers = [item for item in supplement_issues if not diagnostic_is_supplement_only(model, item)]
    present = {f"{s.scope.value}/{s.kind.value}" for s in model.logical_statements}
    blockers += [{"code": "EXPECTED_TABLE_MISSING", "message": _display_statement_ref(k, config)}
                 for k in model.expected_statement_keys
                 if k.rsplit("/", 1)[-1] in MAIN_KINDS and k not in present]
    subtables = {f"{s.scope.value}/{sub.subtable_type}"
                 for s in model.logical_statements for sub in s.subtables}
    supplement_issues += [{"code": "EXPECTED_SUBTABLE_MISSING", "message": _display_statement_ref(k, config)}
                          for k in model.expected_subtable_keys if k not in subtables]
    for key in model.expected_statement_keys:
        if key.rsplit("/", 1)[-1] == "cash_flow_supplement" and key not in present:
            supplement_issues.append({"code": "SUPPLEMENT_MISSING", "message": _display_statement_ref(key, config)})
    supplement_issues = [item for item in supplement_issues if diagnostic_is_supplement_only(model, item)]
    omitted_supplement_scopes = supplement_issue_scopes(model, supplement_issues)
    for diagnostic in blockers:
        scopes = {f.scope.value for f in model.statements if f.statement_id in diagnostic.get('fragment_ids', [])}
        if not scopes:
            scopes = {s.scope.value for s in model.logical_statements
                      if diagnostic.get('message', '').startswith(s.scope.value + ':')
                      or diagnostic.get('message', '').startswith(s.scope.value + '/')}
        for scope in scopes or {None}:
            graph.skipped.append({'rule_id': 'input.' + diagnostic['code'], 'description': '结构待人工确认',
                                  'status': 'blocked', 'reason': diagnostic.get('message', '未确认的报表结构'),
                                  'scope': scope, 'suspect_cells': []})
    if supplement_issues:
        grouped = {}
        for issue in supplement_issues:
            for scope in supplement_issue_scopes(model, [issue]) or {"unknown"}:
                grouped.setdefault(scope, []).append(issue.get("message", "补充资料结构未确认"))
        for scope, reasons in sorted(grouped.items()):
            graph.skipped.append({"rule_id": "input.supplement_unconfirmed",
                                  "description": "现金流量表补充资料完整性",
                                  "status": "warning",
                                  "reason": "；".join(dict.fromkeys(reasons)),
                                  "scope": scope, "suspect_cells": []})
    data = model.model_dump(mode="json")
    builder = _Builder(graph, config)
    for logical in data["logical_statements"]:
        if logical["kind"] == "cash_flow_supplement" and logical["scope"] in omitted_supplement_scopes:
            continue
        containers = [("main", logical["period_blocks"])] + [(s["subtable_type"], s["period_blocks"]) for s in logical["subtables"]]
        for subtype, blocks in containers:
            for block in blocks:
                columns = {c["semantic_identifier"]: c for c in block["columns"] if c["semantic_identifier"]}
                rows = []
                for row in block["rows"]:
                    cells = {}
                    for semantic, ref in row["cells"].items():
                        original = ref["cell"]
                        # Stable source ID: a source cell has exactly one identity across views.
                        identity = json.dumps([ref["fragment_id"], ref["fragment_row_index"], original["column_identifier"]],
                                              ensure_ascii=False, separators=(",", ":"))
                        multiplier = D(str(original["unit_multiplier_to_yuan"])) if original["unit_multiplier_to_yuan"] else None
                        if multiplier is not None and (not multiplier.is_finite() or multiplier <= 0):
                            multiplier = None
                        if original["unit"] == "unknown":
                            multiplier = None
                        expected_multiplier = config.get("unit_multipliers", {}).get(original["unit"])
                        if expected_multiplier is None or multiplier != D(str(expected_multiplier)):
                            multiplier = None
                        with localcontext() as context:
                            context.prec = 60
                            value = D(str(original["value"])) * multiplier if original["value"] is not None and multiplier else None
                        if value is not None and not value.is_finite():
                            value = None
                        if multiplier is None or original["missing_reason"] == "unparseable":
                            raw_text = str(original.get("raw_text") or "")
                            if original.get("missing_reason") == "unparseable":
                                amount_reason = f"单元格内容“{raw_text}”无法识别为有效金额，请对照原 PDF 修改"
                            elif original.get("unit") == "unknown" or multiplier is None:
                                amount_reason = "未能确认该表金额单位，请核对原表单位"
                            else:
                                amount_reason = "该金额无法识别，请对照原 PDF 修改"
                            graph.skipped.append({"rule_id": "input.amount", "description": "金额识别待核实",
                                                  "status": "blocked", "reason": amount_reason,
                                                  "suspect_cells": [identity]})
                        zero = (original["missing_reason"] in config.get("missing_value_policy", {}).get("zero_reasons", [])
                                and row["row_type"] != "section" and multiplier is not None)
                        metadata = {"fragment_id": ref["fragment_id"], "fragment_row_index": ref["fragment_row_index"],
                                    "source_column_identifier": original["column_identifier"],
                                    "semantic_column_identifier": semantic, "scope": logical["scope"], "kind": logical["kind"],
                                    "period": block["period"], "period_role": block["period_role"], "row_id": row["row_id"],
                                    "subtable_type": subtype, "statement_id": logical["logical_statement_id"],
                                    "column_label": original["column_label"], "missing_reason": original["missing_reason"],
                                    "unit": original["unit"], "assumed_zero": zero}
                        graph.cells[identity] = Cell(identity, value, original["raw_text"], multiplier, row["subject_raw"],
                                                     original["source"], metadata, value)
                        cells[semantic] = identity
                    # Only structural headings may use parser-cleaned text;
                    # account names/sign evidence retain their original source.
                    subject = row["subject_normalized"] if row["row_type"] == "section" else row["subject_raw"]
                    if logical["kind"] == "equity_changes":
                        subject = equity_milestone_subject(subject, row["subject_normalized"])
                    rows.append({"key": builder.subject(subject), "raw": row["subject_raw"],
                                 "row_type": row["row_type"], "row_id": row["row_id"], "cells": cells})
                builder.blocks.append(_Block(logical["scope"], logical["kind"], subtype, block["identifier"],
                                              block["period"], block["period_role"], rows, columns, logical["logical_statement_id"]))
    builder.apply()
    _set_validation_scope(graph)
    _scale_tolerances(graph)
    return graph


def _set_validation_scope(graph: Graph) -> None:
    """Keep all source cells, gating only current amounts and dependencies.

    A prior-role stock can still be required by a current rollforward. Equation
    references and current rule failures preserve that requirement explicitly;
    dropping all prior source cells would silently remove opening balances.
    """
    required = {identifier for identifier, cell in graph.cells.items()
                if cell.metadata.get("period_role") != "prior"}
    required.update(identifier for equation in graph.equations for identifier in equation.coefficients)
    required.update(identifier for item in graph.skipped if item.get("rule_id") != "input.amount"
                    for identifier in item.get("suspect_cells", []))
    for identifier, cell in graph.cells.items():
        cell.metadata["validation_required"] = identifier in required
    graph.skipped = [item for item in graph.skipped
                     if item.get("rule_id") != "input.amount"
                     or any(identifier in required for identifier in item.get("suspect_cells", []))]


def _scale_tolerances(graph: Graph) -> None:
    """Express each rule's tolerance in the last place its amounts were printed to.

    The configured tolerance is one hundredth of a yuan because yuan statements
    are printed to the cent. A statement printed to 0.01 万元 can only foot to
    100 yuan, so judging it at 0.01 yuan reports legitimate rounding as an
    imbalance and invites a repair of correct figures. The scale follows the
    printed decimals, not the unit name: 万元 printed to six decimals is still
    exact to the cent. Where a rule joins amounts of different units, the finer
    cannot be reproduced from the coarser, so half of the coarser last place is
    allowed even for an otherwise exact rule.
    """
    cent = D("0.01")
    for equation in graph.equations:
        cells = [graph.cells[i] for i in equation.coefficients]
        multipliers = {c.unit_multiplier for c in cells if c.unit_multiplier}
        coarsest = max(multipliers, default=D("1"))
        if coarsest <= 1:
            continue
        decimals = 0
        for cell in cells:
            if cell.unit_multiplier == coarsest:
                text = unicodedata.normalize("NFKC", cell.raw_text or "")
                match = re.search(r"\.([0-9]+)\D*$", text)
                decimals = max(decimals, len(match.group(1)) if match else 0)
        last_place = coarsest * D(10) ** -decimals
        if last_place <= cent:
            continue
        base = D(str(equation.metadata.get("tolerance_yuan", graph.tolerance)))
        scaled = base * last_place / cent
        if len(multipliers) > 1:
            scaled = max(scaled, last_place / 2)
        equation.metadata["tolerance_yuan"] = format(scaled, "f")
        equation.metadata["tolerance_basis"] = "scaled_to_printed_precision"
