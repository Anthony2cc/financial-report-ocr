"""Explain unreconciled equations without changing source or effective amounts."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
from typing import Any
from .schema import UNIT_MULTIPLIERS


def _plain(value):
    if isinstance(value, Decimal):
        return format(value, 'f')
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_plain(v) for v in value]
    return value

_PLACE_NAMES = {-2: '分位', -1: '角位', 0: '个位', 1: '十位', 2: '百位', 3: '千位', 4: '万位', 5: '十万位',
                6: '百万位', 7: '千万位', 8: '亿位', 9: '十亿位', 10: '百亿位', 11: '千亿位'}


def _place(power):
    return _PLACE_NAMES.get(power, f'10^{power} 位')


def _digits(value):
    """Fixed two-decimal digit string of an amount's magnitude."""
    return format(abs(value).quantize(Decimal('0.01')), 'f')


def _label(cell):
    column = cell.metadata.get('column_label')
    return cell.subject + ('〔' + str(column) + '〕' if column else '')


def _single_cell_edit(current, needed, glyph_pairs):
    """Name the one-cell edit that turns ``current`` into ``needed``, if it is a recognisable one.

    This reads the digits actually present in the amount, so a hint is only
    produced where that digit really stands at that place. It is a lead for the
    reviewer and never a repair.
    """
    if current is None or needed is None or current == needed:
        return None
    if current and needed == -current:
        return {'kind': 'sign_flip', 'text': '正负号或括号相反'}
    if not current:
        return None
    if needed and (current < 0) == (needed < 0):
        ratio = needed / current
        for power in (1, 2, 3, 4):
            if ratio == Decimal(10) ** power or ratio == Decimal(10) ** -power:
                return {'kind': 'scale_shift', 'factor': Decimal(10) ** power if ratio > 1 else Decimal(10) ** -power,
                        'text': f"数值相差 {'10^' + str(power) if ratio > 1 else '10^-' + str(power)} 倍，疑似小数点或千分位组错位"}
    if (current < 0) != (needed < 0) and needed:
        return None
    before, after = _digits(current), _digits(needed)
    if len(before) != len(after) or needed != needed.quantize(Decimal('0.01')):
        return None
    positions = [i for i, (a, b) in enumerate(zip(before, after)) if a != b]
    def power(index):
        point = before.index('.')
        return point - index - 1 if index < point else point - index
    if len(positions) == 1:
        index = positions[0]
        pair = tuple(sorted((before[index], after[index])))
        return {'kind': 'single_digit', 'position_power': power(index), 'from_digit': before[index],
                'to_digit': after[index], 'in_glyph_rules': pair in glyph_pairs,
                'text': f"{_place(power(index))} {before[index]}→{after[index]}"
                        + ('（已配置的易混字形）' if pair in glyph_pairs else '')}
    if (len(positions) == 2 and before[positions[0]] == after[positions[1]]
            and before[positions[1]] == after[positions[0]]
            and before[positions[0] + 1:positions[1]] in ('', '.')):
        return {'kind': 'transposition', 'position_power': power(positions[1]),
                'text': f"{_place(power(positions[0]))}与{_place(power(positions[1]))}数字互换"
                        f"（{before[positions[0]]}{before[positions[1]]}→{after[positions[0]]}{after[positions[1]]}）"}
    return None


def _balancing_value(graph, equation, cell_id, overrides):
    """The value this cell alone would need for the equation to balance exactly."""
    from .reconciler import effective_value
    coefficient = equation.coefficients.get(cell_id)
    if not coefficient:
        return None
    total = Decimal(0)
    for other, other_coefficient in equation.coefficients.items():
        if other == cell_id:
            continue
        value = effective_value(graph, other, overrides)
        if value is None:
            return None
        total += other_coefficient * value
    needed = (getattr(equation, 'constant', Decimal(0)) - total) / coefficient
    return needed if needed == needed.quantize(Decimal('0.01')) else None


def _magnitude_cause(absolute):
    """Describe the size of a difference from its digits, not from its exponent."""
    digits = _digits(absolute)
    nonzero = [(i, c) for i, c in enumerate(digits) if c not in '0.']
    point = digits.index('.')
    if absolute < 1:
        return f'差额为 {absolute:,.2f} 元，仅在角分位，疑似分位数字识别错误或源表尾差。'
    if len(nonzero) == 1:
        index, digit = nonzero[0]
        return (f'差额为 {absolute:,.2f} 元，恰为 {digit}×10^{point - index - 1}，'
                f'疑似某科目{_place(point - index - 1)}的一个数字识别错误（两数字相差 {digit}）。')
    if absolute == absolute.to_integral_value() and absolute % 9 == 0:
        return f'差额为 {absolute:,.2f} 元，可被 9 整除，疑似相邻两位数字互换，或存在遗漏/重复计入的科目。'
    return f'差额为 {absolute:,.2f} 元，涉及多个数位，更可能是遗漏/重复计入科目、整行漏识别或小数点错位，而非单个数字识别错误。'


def _restricted_cash_change(graph, equation, equations, overrides, effective_value):
    """Return the signed restricted-cash adjustment change for a cash roll-forward."""
    marker = ':cash.ending'
    if not equation.id.endswith(marker + ':'):
        return None
    block_id = equation.id[:-len(marker + ':')]
    effects = {}
    for stage in ('opening', 'ending'):
        reference = equations.get(f'{block_id}:supplement.restricted_cash.{stage}:{stage}')
        if reference is None:
            return None
        restricted_cells = [identifier for identifier in reference.coefficients
                            if identifier != reference.target_id
                            and identifier in graph.cells
                            and '现金' in graph.cells[identifier].subject
                            and ('受限' in graph.cells[identifier].subject
                                 or '受限制' in graph.cells[identifier].subject)]
        if len(restricted_cells) != 1:
            return None
        identifier = restricted_cells[0]
        value = effective_value(graph, identifier, overrides)
        coefficient = reference.coefficients[identifier]
        if value is None or not coefficient:
            return None
        effects[stage] = coefficient * value
    return effects['ending'] - effects['opening']


def resolve_repaired_inputs(graph, overrides, repair_logs):
    """Derive coverage for an unparseable amount proven by independent rules.

    A caller-supplied value cannot remove an input gate. The original unit must
    already be known. A dual-intersection log must retain two independent,
    exactly balanced proofs; a source-verified log must match a separately
    validated PDF observation. Source cells and skipped records stay unchanged.
    """
    from .glyph_repair import (_blank_or_dash, _residual, _status, _units,
                               intersection_locks, punctuation_amount_candidate)
    equations = {equation.id: equation for equation in graph.equations}
    coverage, resolutions = [], []
    for original in graph.skipped:
        item = deepcopy(original)
        coverage.append(item)
        suspects = item.get('suspect_cells', [])
        if item.get('rule_id') != 'input.amount' or item.get('status', 'blocked') != 'blocked' or len(suspects) != 1:
            continue
        cell_id = suspects[0]
        cell = graph.cells.get(cell_id)
        if cell is None or cell_id not in overrides or cell.value is not None:
            continue
        if (_blank_or_dash(cell) or cell.metadata.get('missing_reason') != 'unparseable'
                or cell.metadata.get('unit') not in {unit.value for unit in UNIT_MULTIPLIERS}):
            continue
        multiplier = cell.unit_multiplier
        value = Decimal(str(overrides[cell_id]))
        if (multiplier is None or not multiplier.is_finite() or multiplier <= 0
                or not value.is_finite() or _units(cell, value) is None):
            continue
        for log_index, log in enumerate(repair_logs):
            if log.get('cell_id') != cell_id or log.get('repair_type') not in (
                    'dual_rule_intersection', 'punctuation_repair', 'source_verified'):
                continue
            if log.get('repaired_value_yuan') is None or Decimal(str(log['repaired_value_yuan'])) != value:
                continue
            if log.get('repair_type') == 'source_verified':
                fact = cell.metadata.get('source_review')
                if (not fact or log.get('source_review') != fact or fact.get('classification') != 'confirmed_ocr_error'
                        or fact.get('fact_type') != 'observed_number'
                        or Decimal(str(fact['permitted_effective_value_yuan'])) != value):
                    continue
                resolution = {'rule_id': 'input.amount', 'status': 'resolved_by_repair', 'cell_id': cell_id,
                              'original_input_block': deepcopy(original), 'original_raw_text': cell.raw_text,
                              'source_value_yuan': cell.value, 'effective_value_yuan': value,
                              'unit': cell.metadata['unit'], 'unit_multiplier': multiplier, 'source': deepcopy(cell.source),
                              'resolution_basis': 'independent_pdf_observation', 'source_review': deepcopy(fact),
                              'independent_equation_ids': [], 'repair_log_index': log_index}
                item.update(status='resolved_by_repair', resolution_cell_id=cell_id, repair_log_index=log_index)
                resolutions.append(resolution)
                break
            if log.get('repair_type') == 'punctuation_repair':
                candidate = punctuation_amount_candidate(cell.raw_text)
                if (candidate is None or candidate[0] * multiplier != value
                        or log.get('repaired_raw_text') != candidate[1]):
                    continue
                support_ids = list(dict.fromkeys(log.get('independent_equation_ids', [])))
                supports = [equations[i] for i in support_ids if i in equations and cell_id in equations[i].coefficients]
                if (not supports or len(supports) != len(support_ids)
                        or any(_status(graph, equation, overrides) != 'balanced' for equation in supports)):
                    continue
                resolution = {'rule_id': 'input.amount', 'status': 'resolved_by_repair', 'cell_id': cell_id,
                              'original_input_block': deepcopy(original), 'original_raw_text': cell.raw_text,
                              'source_value_yuan': cell.value, 'effective_value_yuan': value,
                              'unit': cell.metadata['unit'], 'unit_multiplier': multiplier, 'source': deepcopy(cell.source),
                              'resolution_basis': 'source_punctuation_normalization',
                              'proof_equation_ids': support_ids, 'repair_log_index': log_index}
                item.update(status='resolved_by_repair', resolution_cell_id=cell_id,
                            proof_equation_ids=support_ids, repair_log_index=log_index)
                resolutions.append(resolution)
                break
            support_ids = list(dict.fromkeys(log.get('independent_equation_ids', [])))
            supports = [equations[i] for i in support_ids if i in equations and cell_id in equations[i].coefficients]
            lock_ids = list(dict.fromkeys(log.get('intersection_lock_equation_ids', [])))
            if (len(supports) != len(support_ids) or len(lock_ids) != 2 or not set(lock_ids) <= set(support_ids)
                    or not intersection_locks(equations[lock_ids[0]], equations[lock_ids[1]], cell_id)):
                continue
            if any(_residual(graph, equation, overrides) != 0 for equation in supports):
                continue
            resolution = {'rule_id': 'input.amount', 'status': 'resolved_by_repair', 'cell_id': cell_id,
                          'original_input_block': deepcopy(original), 'original_raw_text': cell.raw_text,
                          'source_value_yuan': cell.value, 'effective_value_yuan': value,
                          'unit': cell.metadata['unit'], 'unit_multiplier': multiplier, 'source': deepcopy(cell.source),
                          'resolution_basis': 'independent_equation_intersection',
                          'independent_equation_ids': support_ids, 'repair_log_index': log_index}
            item.update(status='resolved_by_repair', resolution_cell_id=cell_id,
                        independent_equation_ids=support_ids, repair_log_index=log_index)
            resolutions.append(resolution)
            break
    return replace(graph, skipped=coverage), resolutions


def generate_diagnostics(graph, results=None, overrides=None, ambiguities=None, glyph_pairs=None):
    """Return WebUI-ready records; conjectures are never treated as repairs.

    All amount fields are yuan strings. ``source`` contains the original table
    rectangle, not a claimed cell rectangle. Blocked coverage is explicit.
    ``glyph_pairs`` (sorted digit pairs from glyph_rules.json) only annotates
    digit hints; nothing here changes an amount.
    """
    from .reconciler import evaluate, effective_value
    from .glyph_repair import blank_intersection_candidates
    intersection_candidates = blank_intersection_candidates(graph, overrides)
    results = evaluate(graph, overrides) if results is None else results
    equations = {e.id: e for e in graph.equations}
    diagnostics = []
    ambiguity_list = ambiguities or []
    glyph_pairs = {tuple(sorted(pair)) for pair in (glyph_pairs or ())}
    overrides = overrides or {}
    unbalanced = [r for r in results if r['status'] == 'unbalanced' and r.get('diff_amount') is not None]
    touch_count, same_diff = {}, {}
    for r in unbalanced:
        for identifier in dict.fromkeys(r.get('suspect_cells', [])):
            touch_count[identifier] = touch_count.get(identifier, 0) + 1
        same_diff.setdefault(abs(Decimal(str(r['diff_amount']))), []).append(r)
    by_amount = {}
    for identifier, cell in graph.cells.items():
        if cell.metadata.get('validation_required') is False:
            continue
        value = effective_value(graph, identifier, overrides)
        if value:
            by_amount.setdefault(abs(value), []).append(identifier)
    for result in results:
        if result['status'] == 'balanced':
            continue
        equation = equations.get(result.get('equation_id'))
        suspects = list(dict.fromkeys(result.get('suspect_cells', [])))
        reference_discrepancy = bool(equation and equation.metadata.get('review_reference_discrepancy'))
        causes = []
        restricted_cash_cause = None
        digit_hints = []
        if result['status'] in ('incomplete', 'blocked'):
            causes.append('公式存在缺失、无法解析、单位未确认或未唯一定位的项，必须核对来源后再校验。')
        delta = result.get('diff_amount')
        if delta is not None and equation and equation.rule_id == 'cash.ending':
            absolute = abs(Decimal(str(delta)))
            restricted_change = _restricted_cash_change(
                graph, equation, equations, overrides, effective_value)
            if (restricted_change is not None
                    and abs(absolute - abs(restricted_change)) <= Decimal('0.01')):
                restricted_cash_cause = (
                    f'原表主表期初余额 + 净增加额与期末现金及现金等价物相差 {absolute:,.2f} 元，'
                    '恰等于期末受限现金变动额（原表将受限现金放在表尾倒扣，与旧版 .xls 模板锁死公式不兼容）。'
                    '请在表格中将受限现金变动调入对应活动其他现金流出并同步更新小计与净增加额，'
                    '或按货币资金口径核对期末余额后点击重校验。')
        if delta is not None and not reference_discrepancy:
            delta = Decimal(str(delta))
            absolute = abs(delta)
            if absolute:
                causes.append(_magnitude_cause(absolute))
                if equation:
                    for identifier in suspects:
                        cell = graph.cells.get(identifier)
                        if cell is None:
                            continue
                        hint = _single_cell_edit(effective_value(graph, identifier, overrides),
                                                 _balancing_value(graph, equation, identifier, overrides), glyph_pairs)
                        if hint and hint['kind'] != 'sign_flip':
                            digit_hints.append({'cell_id': identifier, 'label': _label(cell), **hint,
                                'candidate_value_yuan': _balancing_value(graph, equation, identifier, overrides)})
                    if digit_hints:
                        causes.append('逐格核对数字后，以下单元格只改一处即可配平（仅为线索，未作修改）：'
                                      + '；'.join(f"{h['label']} {h['text']}" for h in digit_hints[:8]))
                    sign_cells = []
                    for identifier, coefficient in equation.coefficients.items():
                        value = effective_value(graph, identifier, overrides)
                        if value is not None and value and abs(Decimal('2') * coefficient * value) == absolute:
                            sign_cells.append(identifier)
                    if sign_cells:
                        causes.append(
                            '差额恰为某项贡献的 2 倍，疑似负号、括号或抵减方向漏识别；候选：'
                            + '、'.join(_label(graph.cells[i]) for i in sign_cells if i in graph.cells))
        equal_cells, shared_cells, related_equations = [], [], []
        if delta is not None and delta:
            absolute = abs(Decimal(str(delta)))
            # Facts about the figures, reported even where the source was reviewed.
            equal_cells = [i for i in by_amount.get(absolute, [])][:12]
            if equal_cells:
                inside = [i for i in equal_cells if i in suspects]
                outside = [i for i in equal_cells if i not in suspects]
                if outside:
                    causes.append('差额恰等于公式外某单元格的金额，疑似该科目漏计入或列示口径不同：'
                                  + '、'.join(_label(graph.cells[i]) for i in outside[:5]))
                if inside:
                    causes.append('差额恰等于公式内某项的金额，疑似该项重复计入或不应计入：'
                                  + '、'.join(_label(graph.cells[i]) for i in inside[:5]))
            group = [r for r in same_diff.get(absolute, []) if r.get('equation_id') != result.get('equation_id')]
            if group:
                related_equations = [r.get('equation_id') for r in group]
                common = set(suspects)
                for r in group:
                    common &= set(r.get('suspect_cells', []))
                shared_cells = [i for i in suspects if i in common]
                if shared_cells:
                    causes.append(f'另有 {len(group)} 条未平公式差额相同，且都含以下单元格，优先核对：'
                                  + '、'.join(_label(graph.cells[i]) for i in shared_cells[:5] if i in graph.cells))
        repaired_suspects = [i for i in suspects if i in overrides and i in graph.cells
                             and overrides[i] != graph.cells[i].value]
        if repaired_suspects:
            causes.append(f'本公式含 {len(repaired_suspects)} 个已被自动修复的单元格，请一并复核：'
                          + '、'.join(_label(graph.cells[i]) for i in repaired_suspects[:5]))
        if equation and equation.metadata.get('unknown_subjects'):
            causes.append('存在未映射的科目，疑似新增特殊科目未纳入公式：' + '、'.join(equation.metadata['unknown_subjects']))
        if reference_discrepancy:
            complete_review = equation.metadata.get('review_reference_coverage', {}).get('fully_reviewed', False)
            causes.insert(0, '所有相关金额都已按原图核实，但原表列示与当前公式仍有差额；保留原数值，请核对列示口径和公式。'
                          if complete_review else
                          '代入已核实的原图金额或空白后仍有差额，已确认相关金额保持原值；请继续核对其余金额和公式。')
        related = [a for a in ambiguity_list if result.get('equation_id') in a.get('equation_ids', [])]
        if related:
            causes.append('存在多个相同优先级的修复候选或独立方程推导冲突，自动修复已保留原值。')
        blank_candidates = [candidate for candidate in intersection_candidates
                            if result.get('equation_id') in candidate['equation_ids']]
        if blank_candidates:
            causes.append('空白或横线单元格存在两条勾稽关系都支持的推算结果；仅供核对，未自动填入金额。')
        if not causes:
            causes.append('疑似科目遗漏、重叠加总或列示符号方向不同；请对照原文和原图核查。')
        if restricted_cash_cause:
            causes.insert(0, restricted_cash_cause)
        item = dict(result)
        item.update(amount_unit='元', suspect_cells=suspects, probable_causes=causes,
                    cell_sources={identifier: graph.cells[identifier].source for identifier in suspects if identifier in graph.cells},
                    repair_ambiguities=related, intersection_candidates=blank_candidates)
        details = []
        for identifier in suspects:
            cell = graph.cells.get(identifier)
            if cell is None:
                continue
            reasons = []
            if identifier in shared_cells:
                reasons.append('same_diff_intersection')
            if any(h['cell_id'] == identifier for h in digit_hints):
                reasons.append('single_edit_balances')
            if touch_count.get(identifier, 0) > 1:
                reasons.append('in_multiple_unbalanced_equations')
            details.append({'cell_id': identifier,
                'role': 'target' if equation and identifier == equation.target_id else 'term',
                'coefficient': equation.coefficients.get(identifier) if equation else None,
                'subject': cell.subject, 'column_label': cell.metadata.get('column_label'), 'label': _label(cell),
                'original_pdf_page_no': (cell.source or {}).get('original_pdf_page_no'),
                'raw_text': cell.raw_text, 'source_value_yuan': cell.value,
                'effective_value_yuan': effective_value(graph, identifier, overrides),
                'repaired': identifier in repaired_suspects, 'assumed_zero': bool(cell.value is None and cell.metadata.get('assumed_zero')),
                'unbalanced_equation_count': touch_count.get(identifier, 0), 'rank_reasons': reasons})
        # Likeliest first: pinned by equal differences, then a recognisable
        # one-place edit, then how many failed equations the cell sits in.
        details.sort(key=lambda d: ('same_diff_intersection' not in d['rank_reasons'],
                                    'single_edit_balances' not in d['rank_reasons'],
                                    -d['unbalanced_equation_count'], d['assumed_zero']))
        for rank, detail in enumerate(details, 1):
            detail['rank'] = rank
        metadata = equation.metadata if equation else {}
        target = graph.cells.get(equation.target_id) if equation else None
        item.update(suspect_details=details, digit_hints=digit_hints, diff_equals_cells=equal_cells,
                    same_diff_equation_ids=related_equations, same_diff_shared_cells=shared_cells,
                    repaired_suspect_cells=repaired_suspects,
                    scope=metadata.get('scope'), statement_kind=metadata.get('kind'),
                    period=metadata.get('period'), period_role=metadata.get('period_role'),
                    location={'row_id': metadata.get('row_id'), 'column_id': metadata.get('column'),
                              'target_subject': target.subject if target else None,
                              'target_column_label': target.metadata.get('column_label') if target else None},
                    title=(item.get('description') or '') + ('｜' + _label(target) if target else ''))
        item['source_reviewed_cells'] = {identifier: graph.cells[identifier].metadata['source_review']
                                        for identifier in suspects if identifier in graph.cells
                                        and graph.cells[identifier].metadata.get('source_review')}
        review_coverage = dict(equation.metadata.get('review_reference_coverage', {})) if equation else {}
        reviewed_count = len(item['source_reviewed_cells'])
        item['source_reference_discrepancy'] = reference_discrepancy
        item['source_review_coverage'] = review_coverage or {
            'reviewed_cell_count': reviewed_count, 'equation_cell_count': len(suspects),
            'fully_reviewed': bool(suspects) and reviewed_count == len(suspects)}
        item['source_review_status'] = ('complete' if item['source_review_coverage']['fully_reviewed']
                                      else 'partial' if reviewed_count else 'none')
        diagnostics.append(_plain(item))
    for skipped in graph.skipped:
        if skipped.get('status') == 'not_applicable' or (
                skipped.get('rule_id') == 'input.amount' and skipped.get('status') == 'resolved_by_repair'):
            continue
        item = dict(skipped)
        item.setdefault('status', 'blocked')
        item.setdefault('expected_value', None)
        item.setdefault('actual_value', None)
        item.setdefault('diff_amount', None)
        item.setdefault('suspect_cells', [])
        item['amount_unit'] = '元'
        item['probable_causes'] = [item.get('reason') or '规则适用性或结构覆盖尚未确认。']
        item['cell_sources'] = {identifier: graph.cells[identifier].source for identifier in item['suspect_cells'] if identifier in graph.cells}
        item['intersection_candidates'] = [candidate for candidate in intersection_candidates
                                           if candidate['cell_id'] in item['suspect_cells']]
        diagnostics.append(_plain(item))
    return diagnostics
