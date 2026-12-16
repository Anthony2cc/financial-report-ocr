"""CAS presentation mapping and scope-isolated, traceable BIFF8 exports."""
from __future__ import annotations

import argparse
import calendar
from collections import Counter
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
from itertools import combinations
import json
import os
from pathlib import Path
import re
import unicodedata

from .biff8_writer import SHEETS, build_workbook, coordinates
from .phase3_input import AdapterError, load_phase2_bundle, read_json
from .periods import parse_period, period_key, periods_match, select_period_blocks
from .reconciler import VALIDATION_PERIOD, VALIDATION_POLICY_VERSION
from .export_diagnostics import (KINDS, current_sources, period_candidate_sources,
                                 export_issue, deduplicate_issues)
from .table_structure import clean_subject_variants, equity_milestone_subject


def normalize(text):
    return _normalize_text(str(text))


@lru_cache(maxsize=8192)
def _normalize_text(text):
    """Bounded cache of text-only normalization; mapping aliases remain local."""
    text = clean_subject_variants(text)
    text = re.sub(r'\s+', '', text).replace('．', '.').replace('、', '.').replace('，', ',')
    # OCR may lose the first digit/Chinese numeral and leave only its comma,
    # ideographic comma or middle dot.  Drop that orphan punctuation before
    # applying the complete sequence-number rules below.
    text = re.sub(r'^[.,・·]+', '', text)
    text = re.sub(r'^[△▲☆★*#＃]+', '', text)
    text = re.sub(r'^(?:[一二三四五六七八九十百]+[.,]|\([一二三四五六七八九十百0-9]+\)|\d+[.,)]|\d+(?!\d|年))+', '', text)
    text = re.sub(r'^(?:加:|减:|其中:)', '', text)
    text = re.sub(r'\([^)]*(?:填列|减项|(?:损失|收益|摊回)[^)]*(?:列示|表示))[^)]*\)', '', text)
    text = re.sub(r'\(现金流量套[期取]损益的有效部分\)', '', text)
    return (text.replace('所收到', '收到').replace('所收回', '收回').replace('所支付', '支付')
            .replace('收到的其他与', '收到其他与').replace('支付的其他与', '支付其他与')
            .replace('其它', '其他').rstrip(':'))


def _cell_id(ref):
    return json.dumps([ref.fragment_id, ref.fragment_row_index, ref.cell.column_identifier], ensure_ascii=False, separators=(',', ':'))


def _select_period_blocks(groups, requested=None):
    """Compatibility export for the shared period selection algorithm."""
    return select_period_blocks(groups, requested)


def _period_display(period):
    """Return a precise source period label and a conventional report cycle."""
    span = parse_period(period)
    if span is None:
        return None, None
    if span.instantaneous:
        return span.end.isoformat(), '时点报表'
    start, end = span.start, span.end
    if start.year == end.year and start.day == 1 and end.day == calendar.monthrange(end.year, end.month)[1]:
        months = (start.month, end.month)
        label = f'{start.year}年' if months == (1, 12) else f'{start.year}年{start.month}-{end.month}月'
        cycle = ('年报' if months == (1, 12) else '半年报' if months == (1, 6)
                 else '季报' if months in ((1, 3), (1, 9), (4, 6), (7, 9), (10, 12))
                 else '月报' if start.month == end.month else '期间报表')
        return label, cycle
    return start.isoformat() + '至' + end.isoformat(), '期间报表'


def audit_number_line(value, evidence, registration):
    """Prefer the current explicit value; use OCR evidence only as fallback."""
    from .audit_metadata import audit_number_candidates
    explicit = list(dict.fromkeys(audit_number_candidates(value or '')))
    candidates = explicit if value and explicit else list(dict.fromkeys(
        audit_number_candidates(evidence.raw_text if evidence else '')))
    if len(candidates) == 1:
        token = re.sub(r'^.*?审计报告', '', candidates[0])
        return token, {'method': 'mineru_ocr_document_number', 'raw_text': token}
    return None, {'method': 'mineru_ocr_document_number', 'warning': '审计报告编号未唯一提取，请在网页填写'}


def _rows(block, kind, aliases=None):
    context, result = 'opening' if kind == 'equity_changes' else '', []
    bonds = ''
    lanes = {}
    anchors = {'营业总收入': 'revenue', '营业收入': 'revenue', '营业总成本': 'costs',
               '营业成本': 'costs', '保险服务费用': 'costs', '营业支出': 'costs',
               '财务费用': 'finance_detail', '财务收入': 'finance_detail',
               '财务净收入': 'finance_detail', '财务收益': 'finance_detail',
               '其他收益': 'operating_gains',
               '投资收益': 'investment_detail', '投资损失': 'investment_detail',
               '公允价值变动收益': 'operating_gains', '公允价值变动损失': 'operating_gains',
               '净敞口套期收益': 'operating_gains', '净敞口套期损失': 'operating_gains',
               '资产处置收益': 'operating_gains', '资产处置损失': 'operating_gains',
               '营业利润': 'profit_total', '利润总额': 'net_profit', '净利润': 'net_classification',
               '不能重分类进损益的其他综合收益': 'oci_nonreclass',
               '以后不能重分类进损益的其他综合收益': 'oci_nonreclass',
               '将重分类进损益的其他综合收益': 'oci_reclass',
               '以后将重分类进损益的其他综合收益': 'oci_reclass',
               '综合收益总额': 'comprehensive', '所有者投入和减少资本': 'capital',
               '利润分配': 'distribution', '所有者权益内部结转': 'internal',
               '专项储备': 'reserve', '专项储备提取和使用': 'reserve'}
    for row in block.rows:
        heading = getattr(row, 'subject_normalized', row.subject_raw) if getattr(row, 'row_type', None) == 'section' else row.subject_raw
        if kind == 'equity_changes':
            heading = equity_milestone_subject(heading, getattr(row, 'subject_normalized', row.subject_raw))
        subject = normalize(heading)
        subject = (aliases or {}).get(subject, subject)
        classification = None
        if kind == 'balance_sheet':
            refs = list(row.cells.values())
            lane = refs[0].cell.source.table_column_index if refs else None
            sections = {
                '流动资产': 'current_asset', '流动资产项目': 'current_asset',
                '非流动资产': 'noncurrent_asset', '非流动资产项目': 'noncurrent_asset',
                '流动负债': 'current_liability', '流动负债项目': 'current_liability',
                '非流动负债': 'noncurrent_liability', '非流动负债项目': 'noncurrent_liability',
                '所有者权益(或股东权益)': 'equity', '所有者权益': 'equity',
                '股东权益': 'equity', '股东权益(或所有者权益)': 'equity'}
            normalized_heading = re.sub(r'[（）]', lambda m: '(' if m.group() == '（' else ')', subject)
            if normalized_heading in sections:
                lanes[lane] = sections[normalized_heading]
            classification = lanes.get(lane)
            if classification is None and len(lanes) == 1 and lane not in lanes:
                classification = next(iter(lanes.values()))
            if subject == '应付债券': bonds = 'bonds'
            if subject == '其他权益工具': bonds = 'equity_tools'
            row_context = bonds if subject in ('优先股', '永续债') else ''
        else:
            if subject in anchors:
                context = anchors[subject]
            if kind == 'cash_flow':
                activity = re.fullmatch(r'(经营|投资|筹资)活动(?:产生|使用)的现金流量', subject)
                if activity:
                    context = {'经营': 'operating', '投资': 'investing', '筹资': 'financing'}[activity.group(1)]
            row_context = context
        result.append({'row': row, 'subject': subject, 'context': row_context, 'classification': classification})
    return result


class Mapper:
    def __init__(self, bundle, mapping, scope, period_role='current', period=None, rules_dir='rules'):
        self.bundle, self.config, self.scope = bundle, mapping, scope
        self.rules_dir = rules_dir
        self.blocks, self.entries, self.diagnostics, self.used = {}, [], [], set()
        self.role, self.period = period_role, period
        self.log_indices = {}
        for index, log in enumerate(bundle.run['repair_logs']):
            self.log_indices.setdefault(log['cell_id'], []).append(index)
        self.aliases = {normalize(k): normalize(v) for k, v in mapping.get('aliases', {}).items()}
        groups = {}
        for logical in bundle.report.logical_statements:
            if logical.scope.value != scope:
                continue
            containers = [('main', logical.period_blocks)] + [(s.subtable_type, s.period_blocks) for s in logical.subtables]
            for subtype, blocks in containers:
                if subtype == 'cash_composition':
                    continue
                selected = [b for b in blocks if b.period_role == period_role]
                if selected:
                    if subtype != 'main' and any(
                            _cell_id(ref) not in bundle.effective
                            for block in selected for row in block.rows for ref in row.cells.values()):
                        self.diagnostics.append({'code': 'SUPPLEMENT_NOT_CALIBRATED', 'severity': 'warning',
                            'message': '补充资料期间或列结构未确认，已跳过该补充资料的配平与模板填报；四大主表继续处理。',
                            'scope': scope, 'subtable': subtype})
                        continue
                    key = (logical.kind.value, subtype)
                    if key in groups:
                        self.reject('PERIOD_AMBIGUOUS', '同一报表识别出多份相同报告期的数据，请检查页码范围是否混入重复表格', logical.kind.value)
                    groups[key] = selected
        required = {s.kind.value for s in bundle.report.logical_statements
                    if s.scope.value == scope and s.kind.value != 'cash_flow_supplement'}
        missing = required - {kind for kind, sub in groups if sub == 'main'}
        if missing:
            self.reject_period_missing(sorted(missing),
                '未能确认这张主表的报告期金额列，请核对原表标题和期间')
        if not groups:
            self.reject_period_missing(sorted(required),
                '没有识别到可导出的报告期金额列，请核对原表标题和期间')
        try:
            self.blocks = _select_period_blocks(groups, period)
        except AdapterError as exc:
            if exc.code == 'PERIOD_MISSING':
                missing = [key[0] for key, blocks in groups.items()
                           if not any(
                               block.period is None or period is None
                               or periods_match(block.period, period,
                                                allow_endpoint=key[0] in (
                                                    'balance_sheet', 'equity_changes',
                                                    'cash_flow_supplement'))
                               for block in blocks)]
                if missing:
                    self.reject_period_missing(missing,
                        '未能找到与所选报告期对应的这张报表金额列，请核对原表期间和页码')
            periods = '；'.join(dict.fromkeys(str(block.period) for blocks in groups.values() for block in blocks))
            self.reject(exc.code, str(exc) + '。识别到的期间：' + periods)
        concrete = {period_key(b.period): b.period for b in self.blocks.values() if b.period is not None}
        flow = [value for value in concrete.values() if parse_period(value) and not parse_period(value).instantaneous]
        # The reported output period comes from selected source columns, never
        # the filename, the template's fixed year, or a date supplied in isolation.
        self.period = flow[0] if len(flow) == 1 else next(iter(concrete.values())) if len(concrete) == 1 else None
        if any(b.period is None for b in self.blocks.values()):
            self.diagnostics.append({'code': 'PERIOD_DATE_UNCONFIRMED', 'severity': 'info',
                                     'message': '部分表格仅标注“本期/期末”而未印具体年份，已按当前报告期处理。'})
        self.rows = {key: _rows(block, key[0], self.aliases) for key, block in self.blocks.items()}

    def issue(self, code, message, kind=None, rows=(), **details):
        ids = [_cell_id(ref) for row in rows for ref in row['row'].cells.values()]
        if getattr(self, 'bundle', None):
            sources = current_sources(self.bundle.report, self.bundle.effective,
                                      scope=self.scope, kind=kind, ids=ids if rows else None)
        else:  # Small embedders/tests may supply rows without a phase-two bundle.
            sources = []
            for row in rows:
                for ref in row['row'].cells.values():
                    value = self.value(ref)
                    sources.append({'cell_id': _cell_id(ref), 'subject': row['row'].subject_raw,
                                    'scope': self.scope, 'kind': kind,
                                    'page': getattr(ref.cell.source, 'original_pdf_page_no', None),
                                    'value': str(value) if value is not None else None})
        return export_issue(code, message, scope=self.scope, kind=kind, sources=sources, **details)

    def reject(self, code, message, kind=None, rows=()):
        issue = self.issue(code, message, kind, rows)
        raise AdapterError(code, issue['message'], [issue])

    def reject_period_missing(self, kinds, message):
        """Locate a missing current period only in that statement's candidates."""
        issues = [export_issue('PERIOD_MISSING', message, scope=self.scope, kind=kind,
                    sources=period_candidate_sources(
                        self.bundle.report, self.bundle.effective,
                        scope=self.scope, kind=kind))
                  for kind in kinds]
        if not issues:
            issues = [export_issue('PERIOD_MISSING', message, scope=self.scope)]
        raise AdapterError('PERIOD_MISSING', '；'.join(issue['message'] for issue in issues), issues)

    def _unique_equation_sign(self, cell_id, kinds=None):
        """Infer the template input factor from uniquely balanced current equations."""
        if not getattr(self, 'bundle', None):
            return None
        graph = getattr(self, '_sign_inference_graph', None)
        if graph is None:
            try:
                from .reconciler import build_graph
                graph = build_graph(self.bundle.report, getattr(self, 'rules_dir', 'rules'))
            except (OSError, ValueError, KeyError, TypeError):
                graph = False
            self._sign_inference_graph = graph
        if not graph or cell_id not in graph.cells:
            return None
        from .reconciler import Equation, effective_value, evaluate_equation
        overrides = {identifier: Decimal(str(entry['effective_value_yuan']))
                     for identifier, entry in self.bundle.effective.items()
                     if entry.get('effective_value_yuan') is not None}
        amount = effective_value(graph, cell_id, overrides)
        if amount is None or amount == 0:
            return None
        equations = [equation for equation in graph.equations
                     if cell_id in equation.coefficients
                     and equation.metadata.get('scope') == self.scope
                     and (kinds is None or equation.metadata.get('kind') in kinds)
                     and equation.metadata.get('period_role') == 'current'
                     and all(effective_value(graph, identifier, overrides) is not None
                             for identifier in equation.coefficients)]
        equations = [equation for equation in equations if equation.target_id != cell_id
                     and equation.coefficients.get(equation.target_id)]
        if not equations:
            return None
        passing = []
        for candidate_sign in (Decimal('-1'), Decimal('1')):
            exact = True
            for equation in equations:
                orientation = Decimal(-1) / equation.coefficients[equation.target_id]
                coefficients = {identifier: coefficient * orientation
                                for identifier, coefficient in equation.coefficients.items()}
                coefficients[cell_id] = (-candidate_sign) * abs(coefficients[cell_id])
                trial = Equation(equation.id, equation.rule_id, equation.description,
                                 coefficients, equation.target_id, equation.independence,
                                 equation.metadata, equation.constant * orientation)
                result = evaluate_equation(graph, trial, overrides)
                tolerance = Decimal(str(equation.metadata.get('tolerance_yuan', graph.tolerance)))
                if result.get('diff_amount') is None or abs(result['diff_amount']) > tolerance:
                    exact = False
                    break
            if exact:
                passing.append(candidate_sign)
        return passing[0] if len(passing) == 1 else None

    def _unique_income_loss_sign(self, cell_id):
        return self._unique_equation_sign(cell_id, {'income_statement'})

    def _phase2_equation_reference(self, cell_id, kinds=None):
        graph = getattr(self, '_sign_inference_graph', None)
        if graph is None:
            try:
                from .reconciler import build_graph
                graph = build_graph(self.bundle.report, getattr(self, 'rules_dir', 'rules'))
            except (OSError, ValueError, KeyError, TypeError):
                graph = False
            self._sign_inference_graph = graph
        if not graph or cell_id not in graph.cells:
            return False
        return any(cell_id in equation.coefficients
                   and equation.metadata.get('scope') == self.scope
                   and equation.metadata.get('period_role') == 'current'
                   and (kinds is None or equation.metadata.get('kind') in kinds)
                   for equation in graph.equations)

    def _negative_cost_presentation(self):
        cached = getattr(self, '_negative_cost_presentation_cache', None)
        if cached is not None:
            return cached
        rows = self.rows.get(('income_statement', 'main'), [])
        subtotal = next((row for row in rows if self.canonical(row['subject']) == '营业总成本'), None)
        if subtotal is None:
            cost_rows = [row for row in rows
                         if row['context'] == 'costs' or self.canonical(row['subject']) == '财务费用']
            values = [self.value(ref) for row in cost_rows for ref in row['row'].cells.values()]
            nonzero = [value for value in values if value is not None and value != 0]
            confirmed = (len(nonzero) >= 2 and all(value < 0 for value in nonzero)
                         and all(self._unique_equation_sign(
                             _cell_id(ref), {'income_statement'}) == -1
                             for row in cost_rows for ref in row['row'].cells.values()
                             if (value := self.value(ref)) is not None and value != 0))
            self._negative_cost_presentation_cache = bool(confirmed)
            return self._negative_cost_presentation_cache
        subtotal_refs = list(subtotal['row'].cells.values())
        if len(subtotal_refs) != 1:
            self._negative_cost_presentation_cache = False
            return False
        subtotal_value = self.value(subtotal_refs[0])
        details = []
        for row in rows:
            if row is subtotal or not (row['context'] == 'costs' or self.canonical(row['subject']) == '财务费用'):
                continue
            for ref in row['row'].cells.values():
                value = self.value(ref)
                if value not in (None, 0):
                    details.append((ref, value))
        confirmed = subtotal_value is not None and subtotal_value < 0 and bool(details)
        confirmed = confirmed and all(value < 0 for _, value in details)
        confirmed = confirmed and self._unique_equation_sign(
            _cell_id(subtotal_refs[0]), {'income_statement'}) == -1
        confirmed = confirmed and sum((value for _, value in details), Decimal(0)) == subtotal_value
        self._negative_cost_presentation_cache = bool(confirmed)
        return self._negative_cost_presentation_cache

    def _finance_expense_is_net_interest_income(self, ref):
        rows = self.rows.get(('income_statement', 'main'), [])
        parent_index = next((index for index, row in enumerate(rows)
                             if ref in row['row'].cells.values()), None)
        if parent_index is None:
            return False
        interest_expenses, interest_income = [], []
        for row in rows[parent_index + 1:]:
            if row['context'] != 'finance_detail':
                break
            subject = self.canonical(row['subject'])
            if subject not in {'利息费用', '利息支出', '利息收入'}:
                continue
            for detail_ref in row['row'].cells.values():
                value = self.value(detail_ref)
                if value is None:
                    continue
                if subject in {'利息费用', '利息支出'}:
                    interest_expenses.append(value)
                else:
                    interest_income.append(value)
        expense_total = sum(interest_expenses, Decimal(0))
        income_total = sum(interest_income, Decimal(0))
        return bool(interest_expenses and interest_income
                    and all(value > 0 for value in interest_expenses + interest_income)
                    and income_total > expense_total)

    def _phase2_printed_deduction(self, cell_id, rule_ids=None):
        graph = getattr(self, '_sign_inference_graph', None)
        if graph is None:
            try:
                from .reconciler import build_graph
                graph = build_graph(self.bundle.report, getattr(self, 'rules_dir', 'rules'))
            except (OSError, ValueError, KeyError, TypeError):
                graph = False
            self._sign_inference_graph = graph
        if not graph:
            return False
        return any(cell_id in equation.metadata.get('printed_negative_deduction_cells', [])
                   and (rule_ids is None or equation.rule_id in rule_ids)
                   for equation in graph.equations)

    def _negative_cash_outflow_cells(self):
        cached = getattr(self, '_negative_cash_outflow_cells_cache', None)
        if cached is not None:
            return cached
        rows = self.rows.get(('cash_flow', 'main'), [])
        refs = {_cell_id(ref): ref for row in rows for ref in row['row'].cells.values()}
        result = set()
        for activity in ('operating', 'investing', 'financing'):
            activity_rows = [(index, row) for index, row in enumerate(rows) if row['context'] == activity]
            has_outflow_total = any(self.canonical(row['subject']) == '现金流出小计'
                or self.canonical(row['subject']).endswith('活动现金流出小计')
                for _, row in activity_rows)
            if not has_outflow_total:
                outflow_values = []
                for _, row in activity_rows:
                    subject = self.canonical(row['subject'])
                    if not re.match(r'^(?:支付|偿还|购建|购买|分配|缴回|投资支付)', subject):
                        continue
                    for ref in row['row'].cells.values():
                        value = self.value(ref)
                        if value not in (None, 0):
                            outflow_values.append((ref, value))
                if (outflow_values and all(value < 0 for _, value in outflow_values)
                        and all(self._unique_equation_sign(_cell_id(ref), {'cash_flow'}) == -1
                                for ref, _ in outflow_values)):
                    result.update(_cell_id(ref) for ref, _ in outflow_values)
            for _, row in activity_rows:
                subject = self.canonical(row['subject'])
                is_outflow_total = subject == '现金流出小计' or subject.endswith('活动现金流出小计')
                if not is_outflow_total:
                    continue
                total_refs = list(row['row'].cells.values())
                if len(total_refs) != 1 or row['row'].row_type != 'account':
                    continue
                total_id = _cell_id(total_refs[0])
                if self._unique_equation_sign(total_id, {'cash_flow'}) != -1:
                    continue
                graph = getattr(self, '_sign_inference_graph', None)
                if not graph:
                    continue
                detail_rule = f'cash.{activity}_outflow_details'
                equations = [equation for equation in graph.equations
                             if equation.rule_id == detail_rule
                             and total_id in equation.coefficients
                             and equation.metadata.get('scope') == self.scope
                             and equation.metadata.get('period_role') == 'current']
                if len(equations) != 1:
                    continue
                detail_ids = [identifier for identifier in equations[0].coefficients
                              if identifier != total_id and identifier in refs]
                participants = [(identifier, self.value(refs[identifier]))
                                for identifier in detail_ids]
                participants = [(identifier, value) for identifier, value in participants
                                if value is not None]
                if not participants or any(value >= 0 for _, value in participants):
                    continue
                result.add(total_id)
                result.update(identifier for identifier, _ in participants)
        self._negative_cash_outflow_cells_cache = result
        return result

    def _template_sign_adjustment(self, kind, subtype, row, ref):
        value = self.value(ref)
        if value is None:
            return Decimal(1)
        cell_id = _cell_id(ref)
        if kind == 'income_statement':
            subject = self.canonical(row['subject'])
            raw = re.sub(r'\s+', '', unicodedata.normalize('NFKC', row['row'].subject_raw))
            is_deduction = re.match(r'^[△▲☆★*#]*(?:\(?减[:：]?)', raw)
            if re.search(r'(?:转回/\(?计提\)?|\(?计提\)?/转回)', raw):
                return Decimal(-1)
            if (value > 0 and is_deduction and subject == '所得税费用'
                    and self._phase2_printed_deduction(cell_id, {'income.net_profit'})):
                return Decimal(-1)
            if value >= 0:
                return Decimal(1)
            if row['context'] == 'costs' or subject == '财务费用':
                if self._negative_cost_presentation() and not (
                            subject == '财务费用' and self._finance_expense_is_net_interest_income(ref)):
                    return Decimal(-1)
            if is_deduction and self._unique_equation_sign(
                    cell_id, {'income_statement'}) == -1:
                return Decimal(-1)
        elif kind == 'cash_flow' and subtype == 'main':
            if value >= 0:
                return Decimal(1)
            negative_outflows = self._negative_cash_outflow_cells()
            if cell_id in negative_outflows:
                return Decimal(-1)
            if negative_outflows:
                parent = self.detail_parents(kind, subtype).get(cell_id)
                if parent is not None and any(_cell_id(parent_ref) in negative_outflows
                                              for parent_ref in parent['row'].cells.values()):
                    return Decimal(-1)
        elif kind == 'cash_flow_supplement' and subtype == 'cash_change':
            if value >= 0:
                return Decimal(1)
            raw = re.sub(r'\s+', '', unicodedata.normalize('NFKC', row['row'].subject_raw))
            subject = self.canonical(row['subject'])
            if (re.match(r'^[△▲☆★*#]*(?:\(?减[:：]?)', raw)
                    and subject in {'现金的期初余额', '现金等价物的期初余额',
                                    '现金及现金等价物的期初余额', '现金及现金等价物的年初余额'}
                    and self._unique_equation_sign(cell_id, {'cash_flow_supplement'}) == -1):
                return Decimal(-1)
        elif value >= 0:
            return Decimal(1)
        return Decimal(1)

    def canonical(self, subject):
        normalized = normalize(subject)
        return self.aliases.get(normalized, normalized)

    def detail_parents(self, kind, subtype):
        """Use original adjacent lanes and explicit/detail-list evidence, never amounts alone."""
        cache = getattr(self, '_detail_parent_cache', None)
        if cache is None:
            cache = self._detail_parent_cache = {}
        key = (kind, subtype)
        if key in cache:
            return cache[key]
        definitions = self.config.get('presentation_children', {}).get(kind, {})
        children = {self.canonical(parent): {self.canonical(child) for child in names}
                    for parent, names in definitions.items()}
        explicit = {self.canonical(parent): {self.canonical(child) for child in names}
                    for parent, names in self.config.get('explicit_detail_children', {}).get(kind, {}).items()}
        active, parents = {}, {}
        for row in self.rows.get(key, []):
            refs = list(row['row'].cells.values())
            if not refs:
                continue
            lanes = {(ref.fragment_id, ref.cell.source.table_column_index) for ref in refs}
            if len(lanes) != 1 or next(iter(lanes))[1] is None:
                continue
            lane = next(iter(lanes))
            stack = active.get(lane, [])
            subject = self.canonical(row['subject'])
            raw = unicodedata.normalize('NFKC', row['row'].subject_raw)
            marked = bool(re.match(r'^[\s△▲☆★*#]*(?:其中|其巾|共中)\s*[:：]?', raw))
            if row['row'].row_type != 'account':
                active.pop(lane, None)
            else:
                # A known sibling can return to an outer combined total; a
                # marked nested detail belongs to the nearest supported parent.
                parent_index = next((i for i in reversed(range(len(stack)))
                    if subject in children.get(self.canonical(stack[i]['subject']), set())
                    or marked and subject in explicit.get(self.canonical(stack[i]['subject']), set())), None)
                if parent_index is None and marked and stack:
                    parent_index = len(stack) - 1
                parent = stack[parent_index] if parent_index is not None else None
                if (parent is not None and (kind != 'balance_sheet' or row['classification'])
                        and parent['classification'] == row['classification']):
                    for ref in refs:
                        parents[_cell_id(ref)] = parent
                    stack = stack[:parent_index + 1]
                    if subject in children or subject in explicit:
                        stack.append(row)
                    active[lane] = stack
                else:
                    active[lane] = [row]
        cache[key] = parents
        return parents

    def remove_included_details(self, kind, subtype, parts):
        """A mapped total and its detail must contribute only once to the same target."""
        parents = self.detail_parents(kind, subtype)
        by_id = {_cell_id(ref): (ref, value, coefficient) for ref, value, coefficient in parts}
        retained = []
        for ref, value, coefficient in parts:
            parent = parents.get(_cell_id(ref))
            parent_parts = [by_id[_cell_id(r)] for r in parent['row'].cells.values()
                            if _cell_id(r) in by_id] if parent else []
            if len(parent_parts) == 1 and parent_parts[0][2] == coefficient:
                self.used.add(_cell_id(ref))
                self.diagnostics.append({'code': 'INCLUDED_IN_AGGREGATE', 'severity': 'info',
                    'subject': ref.cell.row_subject if hasattr(ref.cell, 'row_subject') else '',
                    'parent_subject': parent['row'].subject_raw, 'source': self.provenance(ref, coefficient)})
            else:
                retained.append((ref, value, coefficient))
        return retained

    def value(self, ref, dimension='yuan'):
        entry = self.bundle.effective[_cell_id(ref)]
        # Zero assumptions used in reconciliation are not printed amounts.
        if entry['effective_value_yuan'] is None or entry.get('metadata', {}).get('user_cleared') or (ref.cell.value is None and not entry['repaired']):
            return None
        value = Decimal(entry['effective_value_yuan'])
        if dimension == 'yuan_per_share':
            # Phase two is monetary-unit based. EPS is a ratio, so undo that
            # source statement multiplier once (or use the original EPS value).
            value /= ref.cell.unit_multiplier_to_yuan
        return value

    def provenance(self, ref, coefficient):
        cell_id = _cell_id(ref)
        item = self.bundle.effective[cell_id]
        return {'cell_id': cell_id, 'report_sha256': self.bundle.registration.get('financial_report_sha256'),
                'subject_raw': ref.cell.row_subject, 'source_value': None if ref.cell.value is None else str(ref.cell.value),
                'raw_text': ref.cell.raw_text, 'source_unit': ref.cell.unit.value,
                'effective_value_yuan': item['effective_value_yuan'], 'coefficient': str(coefficient),
                'repair_log_indices': self.log_indices.get(cell_id, []), 'source': item['source'],
                'metadata': item['metadata']}

    def matches(self, kind, subtype, term):
        # Rows and aliases are fixed for one Mapper. Keep all duplicate rows in
        # source order: ambiguity checks belong to the caller, not this index.
        if getattr(self, '_indexed_rows', None) is not self.rows:
            self._subject_index = {}
            for key, rows in self.rows.items():
                index = self._subject_index[key] = {}
                for ordinal, row in enumerate(rows):
                    if row['row'].row_type == 'account':
                        index.setdefault(self.canonical(row['subject']), []).append((ordinal, row))
            self._indexed_rows = self.rows
        names = {self.canonical(n) for n in term['subjects']}
        index = self._subject_index.get((kind, subtype), {})
        candidates = sorted((item for name in names for item in index.get(name, [])), key=lambda item: item[0])
        rows = [r for _, r in candidates
                if ('context' not in term or term['context'] == r['context'])
                and r['context'] not in term.get('exclude_contexts', [])
                and r['classification'] not in term.get('exclude_classifications', [])
                and ('classification' not in term or term['classification'] == r['classification'])]
        if term.get('exclude_parents'):
            excluded = {self.canonical(name) for name in term['exclude_parents']}
            parents = self.detail_parents(kind, subtype)
            rows = [row for row in rows if not any(
                self.canonical(parents[_cell_id(ref)]['subject']) in excluded
                for ref in row['row'].cells.values() if _cell_id(ref) in parents)]
        return rows

    def terms(self, kind, subtype, terms, dimension='yuan'):
        parts, missing = [], []
        for term in terms:
            rows = self.matches(kind, subtype, term)
            if kind == 'balance_sheet' and len(rows) > 1:
                # Alias normalization can make a total and its explicit
                # "其中" detail identical (应交税费 / 其中:应交税金).
                # Only an immediately preceding, populated matched parent is
                # independent evidence of inclusion; never pick an arbitrary
                # duplicate or discard the only available detail amount.
                source_rows = self.rows.get((kind, subtype), [])
                positions = {id(item): index for index, item in enumerate(source_rows)}
                def source_lanes(item):
                    return {(ref.fragment_id, ref.cell.source.table_column_index)
                            for ref in item['row'].cells.values()
                            if ref.cell.source.table_column_index is not None}
                retained = []
                for row in rows:
                    index = positions[id(row)]
                    parent = source_rows[index - 1] if index else None
                    raw = re.sub(r'\s+', '', unicodedata.normalize('NFKC', row['row'].subject_raw))
                    if (re.match(r'^[△▲☆★*#]*其中[:：]', raw) and parent is not None
                            and any(parent is candidate for candidate in rows)
                            and row['classification'] and parent['classification'] == row['classification']
                            and len(source_lanes(row)) == 1 and source_lanes(row) == source_lanes(parent)
                            and any(self.value(ref, dimension) is not None for ref in parent['row'].cells.values())):
                        for ref in row['row'].cells.values():
                            self.used.add(_cell_id(ref))
                            self.diagnostics.append({'code': 'INCLUDED_IN_AGGREGATE', 'severity': 'info',
                                'subject': row['row'].subject_raw, 'parent_subject': parent['row'].subject_raw,
                                'source': self.provenance(ref, 1)})
                    else:
                        retained.append(row)
                rows = retained
            if len(rows) > 1:
                parents = self.detail_parents(kind, subtype)
                retained = []
                for row in rows:
                    parent = next((parents.get(_cell_id(ref)) for ref in row['row'].cells.values()
                                   if _cell_id(ref) in parents), None)
                    if (parent is not None and any(parent is candidate for candidate in rows)
                            and any(self.value(ref, dimension) is not None for ref in parent['row'].cells.values())):
                        for ref in row['row'].cells.values():
                            self.used.add(_cell_id(ref))
                            self.diagnostics.append({'code': 'INCLUDED_IN_AGGREGATE', 'severity': 'info',
                                'parent_subject': parent['row'].subject_raw, 'source': self.provenance(ref, 1)})
                    else:
                        retained.append(row)
                rows = retained
            populated = [row for row in rows if any(self.value(ref, dimension) is not None for ref in row['row'].cells.values())]
            if len(rows) > 1:
                # Aliases are alternatives, never a directive to add two totals.
                if len(populated) > 1:
                    self.reject('MAPPING_AMBIGUOUS', f'检测到 {len(populated)} 行非空的同名或同义科目，'
                                '疑似 OCR 将相邻科目误识为同名科目；请对照原 PDF 核实并修正科目名称或金额',
                                kind, populated)
                rows = populated or rows
            for row in rows:
                if len(row['row'].cells) != 1:
                    self.reject('MAPPING_AMBIGUOUS', '同一科目存在多列报告期金额，无法唯一确定本次报表金额；请核对原表列标题与期间', kind, [row])
                ref = next(iter(row['row'].cells.values()))
                value = self.value(ref, dimension)
                if value is None:
                    missing.append(self.provenance(ref, 1))
                    continue
                coefficient = Decimal(str(term.get('coefficient', 1)))
                raw = unicodedata.normalize('NFKC', row['row'].subject_raw)
                mode = term.get('sign')
                if mode == 'impairment':
                    if re.search(r'(?:转回/\(?计提\)?|\(?计提\)?/转回)', raw):
                        mode = None
                if mode == 'impairment':
                    loss_negative = bool(re.search(r'损失以[“"\s]*[-－—–]', raw))
                    if loss_negative and '减:' in raw and value:
                        self.reject('SIGN_AMBIGUOUS', '科目同时包含减项与负号列示说明，正负方向不唯一；请对照原 PDF 修正科目文字或金额', kind, [row])
                    if loss_negative or ('信用' in raw and '减:' not in raw):
                        coefficient *= -1
                    elif '减:' not in raw and '收益以' not in raw and value:
                        inferred_sign = self._unique_income_loss_sign(_cell_id(ref))
                        if inferred_sign is None and row['context'] not in ('costs', 'finance_detail'):
                            self.reject('SIGN_AMBIGUOUS', '减值损失缺少正负列示方向证据；请按原 PDF 补正科目名称中的“减”或“损失以负号填列”说明', kind, [row])
                        coefficient *= inferred_sign if inferred_sign is not None else 1
                elif mode == 'gain' and '损失' in row['subject'] and '收益' not in row['subject']:
                    coefficient *= (1 if re.search(r'损失以.*?[-−－—–‐‑_一负].*?(?:填列|表示|列示)', raw) else -1)
                elif mode == 'insurance_loss':
                    coefficient *= (-1 if re.search(r'损失以.*?[-−－—–‐‑_一负].*?(?:填列|表示|列示)', raw) else 1)
                elif mode == 'recovery':
                    # A recovery is a reduction of expense. With "以负号填列"
                    # the source has already applied that direction.
                    coefficient *= (1 if re.search(r'(?:收益|摊回(?:保险服务费用)?)(?:以|为)[^0-9A-Za-z\u4e00-\u9fff]{0,3}(?:[-−－—–‐‑_一]|负[数号])', raw) else -1)
                coefficient *= self._template_sign_adjustment(kind, subtype, row, ref)
                parts.append((ref, value, coefficient))
        ids = [_cell_id(ref) for ref, _, _ in parts]
        if len(ids) != len(set(ids)):
            affected = [row for row in self.rows.get((kind, subtype), [])
                        if any(_cell_id(ref) in ids for ref in row['row'].cells.values())]
            self.reject('MAPPING_DUPLICATE', '同一笔金额被重复计入同一模板行，请核对总项与明细关系', kind, affected)
        return parts, missing

    def emit(self, sheet, addr, parts, missing=(), **extra):
        dimension = extra.get('dimension', 'yuan')
        value = sum((v * c for _, v, c in parts), Decimal(0)) if parts else None
        rounded = value if value is None or dimension == 'yuan_per_share' else value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        entry = {'sheet': sheet, 'address': addr, 'status': 'check_formula' if extra.get('check_only') else 'write' if parts else 'template_default',
                 'value': None if rounded is None else str(rounded), 'unrounded_value': None if value is None else str(value),
                 'dimension': dimension, 'rounding': 'source_precision' if dimension == 'yuan_per_share' else 'ROUND_HALF_UP:0.01',
                 'sources': [self.provenance(ref, c) for ref, _, c in parts], 'missing_sources': list(missing), **extra}
        self.entries.append(entry)
        self.used.update(_cell_id(ref) for ref, _, _ in parts)
        self.used.update(x['cell_id'] for x in missing)
        return entry

    def safe_terms(self, kind, subtype, terms, dimension='yuan'):
        try:
            return self.terms(kind, subtype, terms, dimension)
        except AdapterError as exc:
            affected = [row for term in terms for row in self.matches(kind, subtype, term)]
            issues = exc.diagnostics or [self.issue(exc.code, str(exc), kind, affected)]
            self.diagnostics.extend(issues)
            self.used.update(identity for issue in issues for identity in issue['suspect_cells'])
            return [], []

    def map_rules(self):
        for rule in self.config['rules']:
            kind, subtype = rule['kind'], rule['subtable']
            # A missing parent supplement must not borrow any consolidated/main amount.
            if (kind, subtype) not in self.blocks:
                self.emit(rule['sheet'], rule['address'], [], rule_id=rule['id'], reason='subtable_not_disclosed', check_only=rule.get('check_only', False))
                continue
            dim = rule.get('dimension', 'yuan')
            parts, missing = self.safe_terms(kind, subtype, rule['terms'], dim)
            if rule.get('preferred_terms'):
                preferred, preferred_missing = self.safe_terms(kind, subtype, rule['preferred_terms'], dim)
                if preferred:
                    preferred_ids={_cell_id(ref) for ref,_,_ in preferred}
                    for ref,v,c in parts:
                        if _cell_id(ref) not in preferred_ids:
                            self.used.add(_cell_id(ref))
                            self.diagnostics.append({'code':'INCLUDED_IN_AGGREGATE','severity':'info',
                                                     'target':rule['sheet']+'!'+rule['address'],'source':self.provenance(ref,c)})
                    parts, missing = preferred, preferred_missing
            if not parts and rule.get('fallback_terms'):
                parts, missing = self.safe_terms(kind, subtype, rule['fallback_terms'], dim)
            parts = self.remove_included_details(kind, subtype, parts)
            op = rule.get('operation')
            if op in ('attributable_profit', 'minority_profit') and self.scope == 'consolidated':
                minority, _ = self.safe_terms('income_statement', 'main', [{'subjects': ['少数股东损益']}])
                direct, direct_missing = self.safe_terms('cash_flow_supplement', 'indirect_reconciliation',
                                                  [{'subjects':['归属于母公司的净利润','归属于母公司所有者的净利润']}])
                if op == 'attributable_profit' and parts:
                    parts += [(r, v, -c) for r, v, c in minority]
                elif op == 'attributable_profit' and direct:
                    parts, missing = direct, direct_missing
                if op == 'minority_profit':
                    net, _ = self.safe_terms('cash_flow_supplement', 'indirect_reconciliation', [{'subjects':['净利润']}])
                    parts = minority if net or direct else []
            self.emit(rule['sheet'], rule['address'], parts, missing, rule_id=rule['id'],
                      dimension=dim, check_only=rule.get('check_only', False), operation=op or 'sum')
        # New-format receivable/payable totals include their interest/dividend
        # detail. Split only when the source explicitly marks a detail relationship.
        for parent_addr, detail_addrs, subject in [('C13', ['C11','C12'], '其他应收款'),
                                                  ('F15', ['F13','F14'], '其他应付款'),
                                                  ('C26', ['C29'], '固定资产'),
                                                  ('C27', ['C28'], '在建工程'),
                                                  ('F25', ['F26'], '长期应付款')]:
            parent = next(e for e in self.entries if e['sheet'] == '资产负债表' and e['address'] == parent_addr)
            if parent['value'] is None:
                continue
            for addr in detail_addrs:
                detail = next(e for e in self.entries if e['sheet'] == '资产负债表' and e['address'] == addr)
                if detail['value'] is None:
                    continue
                parents = self.detail_parents('balance_sheet', 'main')
                parent_ids = {source['cell_id'] for source in parent['sources']}
                included = []
                for source in detail['sources']:
                    source_parent = parents.get(source['cell_id'])
                    if source_parent is not None and self.canonical(source_parent['subject']) == self.canonical(subject):
                        # The direct parent may itself have been replaced by a
                        # disclosed combined total in this destination.
                        ancestor, visited = source_parent, set()
                        while ancestor is not None and id(ancestor) not in visited:
                            visited.add(id(ancestor))
                            ancestor_ids = {_cell_id(ref) for ref in ancestor['row'].cells.values()}
                            if ancestor_ids & parent_ids:
                                included.append(source)
                                break
                            ancestor = next((parents[key] for key in ancestor_ids if key in parents), None)
                if included:
                    refs = {_cell_id(ref): ref for row in self.rows[('balance_sheet','main')]
                            for ref in row['row'].cells.values()}
                    amount = sum((self.value(refs[s['cell_id']]) * Decimal(s['coefficient']) for s in included), Decimal(0))
                    value = Decimal(parent['unrounded_value']) - amount
                    parent['value'] = str(value.quantize(Decimal('.01'), rounding=ROUND_HALF_UP))
                    parent['unrounded_value'] = str(value)
                    parent['sources'] += [{**s, 'coefficient': str(-Decimal(s['coefficient']))} for s in included]
                    parent['operation'] = 'inclusive_total_minus_disclosed_details'
        self.map_combined_items()

    def map_combined_items(self):
        """Split a disclosed aggregate only when all but one components are known.

        Use source component values rather than a target cell's whole value:
        that target may also contain unrelated items (such as receivable financing).
        """
        entries = {e['address']: e for e in self.entries if e['sheet'] == '资产负债表'}
        for group in self.config.get('combined_items', []):
            selector = {'subjects': group['subjects']}
            if group.get('classification'):
                selector['classification'] = group['classification']
            total, _ = self.safe_terms('balance_sheet', 'main', [selector])
            if not total:
                continue
            expected = sum((value * coefficient for _, value, coefficient in total), Decimal(0))
            known, absent = [], []
            for component in group['components']:
                part_selector = {'subjects': component['subjects']}
                if group.get('classification'):
                    part_selector['classification'] = group['classification']
                parts, _ = self.safe_terms('balance_sheet', 'main', [part_selector])
                if parts:
                    known.extend(parts)
                else:
                    absent.append(component)
            known_total = sum((value * coefficient for _, value, coefficient in known), Decimal(0))
            if not absent:
                if abs(known_total - expected) > Decimal('.01'):
                    affected = [row for row in self.rows.get(('balance_sheet', 'main'), [])
                                if any(_cell_id(ref) in {_cell_id(r) for r, _, _ in total + known}
                                       for ref in row['row'].cells.values())]
                    self.diagnostics.append(self.issue('MAPPING_AMBIGUOUS',
                        group['subjects'][0] + '的分项金额与合计不一致，请对照原 PDF 核实科目名称和金额',
                        'balance_sheet', affected))
                    continue
            elif len(absent) == 1:
                entry = entries[absent[0]['address']]
                residual = expected - known_total
                value = Decimal(entry['unrounded_value'] or '0') + residual
                entry.update(value=str(value.quantize(Decimal('.01'), rounding=ROUND_HALF_UP)),
                             unrounded_value=str(value), status='write',
                             operation='combined_total_minus_disclosed_components')
                entry['sources'] += ([self.provenance(ref, coefficient) for ref, _, coefficient in total]
                    + [self.provenance(ref, -coefficient) for ref, _, coefficient in known])
            else:
                self.diagnostics.append(self.issue('COMBINED_ITEMS_UNSPLIT',
                    group['subjects'][0] + '为合并列示项目，尚缺' + '、'.join(component['subjects'][0] for component in absent)
                    + '的拆分金额；请核对原 PDF 是否披露对应明细，不能凭空分配金额',
                    'balance_sheet', self.matches('balance_sheet', 'main', selector),
                    value=str(expected), missing_components=[component['subjects'] for component in absent]))
                continue
            self.used.update(_cell_id(ref) for ref, _, _ in total)

    def map_equity(self):
        kind = 'equity_changes'
        block = self.blocks.get((kind, 'main'))
        if block is None:
            return
        for rule in self.config['equity_rows']:
            rows = self.matches(kind, 'main', rule)
            # Multiple semantic rows may deliberately be grouped into "其他".
            by_subject = Counter(self.canonical(r['subject']) for r in rows)
            if any(n > 1 for n in by_subject.values()):
                affected = [row for row in rows if by_subject[self.canonical(row['subject'])] > 1]
                issue = self.issue('MAPPING_AMBIGUOUS', '所有者权益变动表同一栏位下存在重复科目行，请对照原 PDF 核对科目名称', kind, affected)
                self.diagnostics.append(issue)
                self.used.update(issue['suspect_cells'])
                continue
            for col, names in self.config['equity_columns'].items():
                parts, missing = [], []
                for row in rows:
                    matches = []
                    for key, ref in row['row'].cells.items():
                        component = key.split(':', 2)[2]
                        component = '/'.join(normalize(x) for x in component.split('/'))
                        if any(component == normalize(n) or component.endswith('/' + '/'.join(normalize(x) for x in n.split('/'))) for n in names):
                            matches.append(ref)
                    for ref in matches:
                        value = self.value(ref)
                        if value is None:
                            missing.append(self.provenance(ref, 1))
                        else:
                            parts.append((ref, value, Decimal(1)))
                self.emit('所有者权益变动表', col + str(rule['row']), parts, missing,
                          rule_id='equity.' + str(rule['row']) + '.' + col, operation='semantic_matrix_sum')

    def finish(self):
        self.map_rules()
        self.map_equity()
        self.unmapped()
        info = self.bundle.report.basic_info
        metadata = self.period_metadata()
        reviewed_metadata = {item['field']: item for item in
                             self.bundle.run.get('source_review', {}).get('metadata_overrides', [])}
        for addr, field, value, evidence in [('D6', 'audit_date', info.audit_date.isoformat() if info.audit_date else None, info.audit_date_evidence),
                                              ('D7', 'audit_report_number', info.audit_report_number, info.audit_report_number_evidence)]:
            derived_evidence = None
            reviewed = reviewed_metadata.get(field)
            if reviewed:
                from .schema import TextEvidence
                value = reviewed['value']
                evidence = TextEvidence(raw_text=value, normalized_text=value,
                    source={'original_pdf_page_no': reviewed['original_pdf_page_no'], 'provenance': 'user_web_review'})
                derived_evidence = reviewed
            # Preserve the complete document-number line, including its typography.
            if field == 'audit_report_number' and value and evidence and not reviewed:
                value, derived_evidence = audit_number_line(value,evidence,self.bundle.registration)
            if not value:
                self.diagnostics.append({'code':'METADATA_NOT_DISCLOSED','severity':'warning','field':field,
                                         'message':'未在审计报告页提取到审计日期或报告文号，可在“报表基本信息”中补充。'})
            metadata.append({'sheet': SHEETS[0], 'address': addr, 'field': field, 'value': value,
                             'status': 'write' if value else 'template_default',
                             'derived_evidence':derived_evidence,
                             'evidence': evidence.model_dump(mode='json') if evidence else None})
        return {'schema_version': 'phase3.mapping.v1', 'scope': self.scope,
                'period_role': self.role, 'period': self.period,
                'selected_blocks': {k + '/' + s: {'identifier': b.identifier, 'period': b.period} for (k, s), b in self.blocks.items()},
                'report_sha256': self.bundle.registration.get('financial_report_sha256'),
                'source_all_balanced': self.bundle.run['summary']['all_balanced'],
                'entries': self.entries, 'metadata': metadata, 'diagnostics': deduplicate_issues(self.diagnostics),
                'repair_dispositions': [{'cell_id': log['cell_id'], 'repair_log_index': i,
                                         'targets': [e['sheet'] + '!' + e['address'] for e in self.entries if any(s['cell_id'] == log['cell_id'] for s in e['sources'])],
                                         'status': 'consumed' if log['cell_id'] in self.used else 'not_selected_or_no_target'}
                                        for i, log in enumerate(self.bundle.run['repair_logs'])]}

    def period_metadata(self):
        evidence = {'method': 'selected_logical_periods',
                    'source_pdf': self.bundle.registration['source_pdf'],
                    'source_pdf_sha256': self.bundle.registration.get('source_pdf_sha256'),
                    'blocks': [{'kind': kind, 'subtype': subtype, 'identifier': block.identifier,
                                'period': block.period, 'fragment_ids': block.fragment_ids,
                                'columns': [{'label': column.label, 'period': column.period,
                                             'period_evidence': column.period_evidence}
                                            for column in block.columns]}
                               for (kind, subtype), block in self.blocks.items()]}
        entries = []
        def add(sheet, address, field, value):
            entries.append({'sheet': sheet, 'address': address, 'field': field, 'value': value,
                            'status': 'write', 'derived_evidence': evidence, 'evidence': None})
        label, cycle = _period_display(self.period)
        if label:
            add(SHEETS[0], 'A1', 'report_period_title', label)
            add(SHEETS[0], 'B4', 'report_cycle', cycle)
            add(SHEETS[0], 'B5', 'report_period', label)
            for sheet in SHEETS[1:]:
                add(sheet, 'A1', 'report_period_title', sheet + '第[' + label + ']期')
        else:
            self.diagnostics.append({'code': 'PERIOD_METADATA_UNCONFIRMED', 'severity': 'warning',
                                     'message': '部分表格仅标注“本期/期末”而未印具体年份，已按当前报告期处理。'})
        add(SHEETS[0], 'D4', 'report_scope', {'consolidated': '合并报表', 'parent': '母公司报表',
                                            'standalone': '单体报表'}[self.scope])
        return entries

    def unmapped(self):
        # Explicit presentation-only categories; amounts remain in the audit.
        detail_names = {'原材料','库存商品(产成品)','法定公积金','任意公积金','特准储备物资',
                        '累计折旧','固定资产减值准备','固定资产原价','固定资产净值','固定资产净额',
                        '国家资本','国有法人资本','集体资本','民营资本','外商资本',
                        '实收资本(或股本)净额','实收资本净额',
                        '外币报表折算差额','储备基金','企业发展基金','利润归还投资','利息费用',
                        '主营业务利润','其他业务利润','现金流入小计','现金流出小计'}
        cash_adjustment_references = {
            '期初货币资金余额', '年初货币资金余额', '期末货币资金余额', '年末货币资金余额',
            '期初使用受限制现金和现金等价物', '年初使用受限制现金和现金等价物',
            '期末使用受限制现金和现金等价物', '年末使用受限制现金和现金等价物',
            '期初现金及现金等价物余额', '期末现金及现金等价物余额',
        }
        cash_adjustment_pattern = re.compile(
            r'^(?:期初|年初|上年年末|期末|年末|本年年末).*(?:货币资金(?:余额)?|受限制现金(?:及|和)现金等价物|现金(?:及|和)现金等价物(?:余额)?)$')
        totals = {'营业总收入','营业总成本','归属于母公司所有者的净利润','少数股东损益',
                  '归属于母公司所有者的其他综合收益的税后净额','归属于少数股东的其他综合收益的税后净额',
                  '归属于母公司所有者的综合收益总额','归属于少数股东的综合收益总额'}
        for (kind, subtype), rows in self.rows.items():
            parents = self.detail_parents(kind, subtype)

            def mapped_ancestor(ref):
                """Return whether a detail rolls into any already mapped parent.

                A statement may disclose several nested income/cost headings
                (for example ``营业总收入`` → ``营业收入`` → ``其他业务收入``),
                while the template only has a cell for the outer aggregate.
                Looking only at the immediate parent would incorrectly report
                the leaf as an unmapped amount.  Follow the explicit
                ``detail_parents`` chain and stop on cycles defensively.
                """
                parent = parents.get(_cell_id(ref))
                visited = set()
                while parent is not None and id(parent) not in visited:
                    visited.add(id(parent))
                    if any(_cell_id(parent_ref) in self.used
                           for parent_ref in parent['row'].cells.values()):
                        return True
                    parent = next((parents.get(_cell_id(parent_ref))
                                   for parent_ref in parent['row'].cells.values()
                                   if _cell_id(parent_ref) in parents), None)
                return False

            for row in rows:
                if row['row'].row_type != 'account':
                    continue
                for key, ref in row['row'].cells.items():
                    cell_id = _cell_id(ref)
                    if cell_id in self.used:
                        continue
                    value = self.value(ref)
                    # Blank, dash and zero template lanes carry no amount to
                    # place. They are preprinted enterprise-form accounts, not
                    # unresolved mappings, so phase three skips them silently.
                    if value is None or value == 0:
                        continue
                    code, severity = 'UNMAPPED_AMOUNT', 'blocking'
                    reference = None
                    canonical = self.canonical(row['subject'])
                    parent = parents.get(cell_id)
                    if parent and (any(_cell_id(ref) in self.used for ref in parent['row'].cells.values())
                                   or mapped_ancestor(ref)):
                        code, severity = 'DETAIL_OR_ATTRIBUTION_REFERENCE', 'info'
                    elif kind == 'income_statement' and canonical in self.config.get('reference_totals', {}):
                        reference = self.reference_total_proof(row, ref)
                        if reference is not None:
                            code, severity = 'VERIFIED_TOTAL_REFERENCE', 'info'
                        elif row['subject'] in totals:
                            code, severity = 'DETAIL_OR_ATTRIBUTION_REFERENCE', 'info'
                    elif ((kind == 'cash_flow_supplement' and subtype == 'cash_change'
                           or kind == 'cash_flow' and subtype == 'main')
                          and (canonical in cash_adjustment_references
                               or cash_adjustment_pattern.fullmatch(canonical))):
                        code, severity = 'CASH_BALANCE_ADJUSTMENT_REFERENCE', 'info'
                    elif kind == 'equity_changes':
                        component = normalize(key.split(':', 2)[-1].split('/')[-1])
                        raw_label = re.sub(r'\s+', '', unicodedata.normalize(
                            'NFKC', str(row['row'].subject_raw or '')))
                        structural_equity_row = (
                            re.match(r'^(?:[一二三四五六七八九十]+[、.．]|\d+[、.．]|[（(][一二三四五六七八九十0-9]+[）)])', raw_label)
                            and re.search(r'期末余额|期初余额|年初余额|年末余额|增减变动金额|综合收益总额|所有者投入和减少资本|所有者投入资本', raw_label)
                        )
                        if (structural_equity_row
                                and self._phase2_equation_reference(cell_id, {'equity_changes'})):
                            code, severity = 'EQUITY_STRUCTURAL_REFERENCE', 'info'
                        elif component in {
                                '归属于母公司所有者权益', '归属于母公司所有者权益小计',
                                '归属于母公司所有者权益合计', '归属于母公司股东权益',
                                '归属于母公司股东权益小计', '归属于母公司股东权益合计'} \
                                and self._phase2_equation_reference(cell_id, {'equity_changes'}):
                            code, severity = 'EQUITY_SUBTOTAL_REFERENCE', 'info'
                        elif component in ('小计','少数股东权益'):
                            code, severity = ('EQUITY_SUBTOTAL_REFERENCE','info') if component == '小计' else ('EQUITY_TEMPLATE_CAPACITY','warning')
                        elif row['context'] == 'reserve' or row['subject'] in ('其他',):
                            code, severity = 'EQUITY_TEMPLATE_CAPACITY', 'warning'
                        elif row['subject'] in detail_names:
                            code, severity = 'DETAIL_OR_ATTRIBUTION_REFERENCE', 'info'
                    elif ('其中' in row['row'].subject_raw or row['subject'] in detail_names or row['subject'] in totals
                          or row['context'] == 'revenue' and row['subject'] in ('利息收入','已赚保费','手续费及佣金收入')
                          or row['context'] == 'finance_detail' and row['subject'] in ('利息收入','汇兑净损失','其他')):
                        code, severity = 'DETAIL_OR_ATTRIBUTION_REFERENCE', 'info'
                    if severity == 'blocking':
                        hint = self.config.get('unmapped_hints', {}).get(row['subject'], '')
                        target_hint = {
                            'balance_sheet': '对应标准科目（如“其他流动资产/其他非流动资产/其他应付款”等）',
                            'income_statement': '对应标准损益科目',
                            'cash_flow': '对应活动的“收到/支付其他与…活动有关的现金”',
                            'cash_flow_supplement': '对应活动的“收到/支付其他与…活动有关的现金”',
                        }.get(kind, '对应标准科目')
                        message = '科目未匹配标准科目（可能是 OCR 识字有误或原表自创非标行）；'
                        if kind == 'equity_changes':
                            message += '请对照原 PDF 修改为标准权益变动表行名称，再点击保存并重校验'
                        else:
                            message += '请对照原 PDF 修正科目名，或将本行金额并入' + target_hint + '后清空本行金额，再点击重校验'
                        self.diagnostics.append(self.issue(code,
                            message + ('；' + hint.rstrip('。') if hint else ''), kind, [row], subtable=subtype))
                        continue
                    self.diagnostics.append({'code': code, 'severity': severity, 'kind': kind, 'subtable': subtype,
                                             'subject': row['row'].subject_raw, 'semantic_column': key,
                                             'value': str(value),
                                             **({'message': self.config['unmapped_hints'][row['subject']]}
                                                if code == 'UNMAPPED_AMOUNT' and row['subject'] in self.config.get('unmapped_hints', {}) else {}),
                                             **({'reference_checks': reference} if reference is not None else {}),
                                             'source': self.provenance(ref, 1)})

    def reference_total_proof(self, row, ref):
        """Retain redundant presentation totals only after exact source checks.

        Classification captions sometimes repeat net profit. Attribution totals
        have no extra template cell. They are references only when their
        configured identities hold in this same scope and selected period, and
        at least one participating amount is already consumed by the template.
        """
        checks = self.config.get('reference_totals', {}).get(self.canonical(row['subject']), [])
        actual = self.value(ref)
        proofs, mapped = [], False
        for terms in checks:
            expected, sources = Decimal(0), []
            for term in terms:
                candidates = self.matches('income_statement', 'main', term)
                if len(candidates) != 1 or len(candidates[0]['row'].cells) != 1:
                    return None
                child = next(iter(candidates[0]['row'].cells.values()))
                if _cell_id(child) == _cell_id(ref):
                    return None
                value = self.value(child)
                if value is None and child.cell.missing_reason in ('blank', 'dash'):
                    value = Decimal(0)
                if value is None:
                    return None
                coefficient = Decimal(str(term.get('coefficient', 1)))
                expected += value * coefficient
                sources.append(self.provenance(child, coefficient))
                mapped |= _cell_id(child) in self.used
            if actual is None or abs(actual - expected) > Decimal('.01'):
                return None
            proofs.append({'expected_value_yuan': str(expected), 'actual_value_yuan': str(actual),
                           'sources': sources})
        return proofs if proofs and mapped else None


def attach_tolerances(plan, bundle, template=None):
    """Scale only the source cells participating in each template comparison."""
    from .reconciler import Graph, Cell, Equation, _scale_tolerances
    from .biff8_writer import formula_inputs, formula_map, records, workbook_stream
    formulas = formula_map(records(workbook_stream(template)[1])) if template else {}
    entries = {(SHEETS.index(e['sheet']), *coordinates(e['address'])): e for e in plan['entries']}
    for key, entry in entries.items():
        participants = [entry]
        if entry.get('check_only'):
            participants += [entries[k] for k in formula_inputs(formulas, key) if k in entries]
        ids = {source['cell_id'] for item in participants for source in item['sources']}
        cells = {}
        for identifier in ids:
            item = bundle.effective.get(identifier)
            if item:
                cells[identifier] = Cell(identifier, None, item.get('raw_text', ''),
                    Decimal(item['unit_multiplier']) if item.get('unit_multiplier') else None, '', {}, item.get('metadata', {}))
        entry['tolerance_yuan'] = '0.01'
        if cells:
            equation = Equation('precision', 'precision', '', {i: Decimal(1) for i in cells}, next(iter(cells)))
            graph = Graph(cells=cells, equations=[equation])
            _scale_tolerances(graph)
            entry['tolerance_yuan'] = str(equation.metadata.get('tolerance_yuan', graph.tolerance))
    plan['tolerance_yuan'] = '0.01'
    return plan


def build_mapping_plan(bundle, mapping_path='rules/cas_mapping.json', *, scope, period_role='current', period=None,
                       template=None, rules_dir='rules'):
    if period_role != 'current':
        raise AdapterError('PERIOD_NOT_VALIDATED', '仅校验和导出报告期；比较期仅供查看原始数据')
    config = read_json(mapping_path)
    if config.get('version') != 1:
        raise AdapterError('MAPPING_VERSION', '科目适配规则或模板版本不受支持，请核对程序与模板版本')
    ids, targets = set(), set()
    for rule in config['rules']:
        target = (rule['sheet'],rule['address'])
        if rule['id'] in ids or target in targets:
            raise AdapterError('MAPPING_DUPLICATE', '科目适配规则存在重复编号或写入位置，已停止导出以防重复计数')
        ids.add(rule['id']);targets.add(target)
    for row in config['equity_rows']:
        for col in config['equity_columns']:
            target=('所有者权益变动表',col+str(row['row']))
            if target in targets:
                raise AdapterError('MAPPING_DUPLICATE', '权益变动表适配规则存在重复写入位置，已停止导出')
            targets.add(target)
    if template:
        from .biff8_writer import formula_map, records, workbook_stream
        formula_targets = set(formula_map(records(workbook_stream(template)[1])))
        missing = [f"{rule['sheet']}!{rule['address']}" for rule in config['rules']
                   if rule.get('check_only') and
                   (SHEETS.index(rule['sheet']), *coordinates(rule['address'])) not in formula_targets]
        if missing:
            raise AdapterError('TEMPLATE_FORMULA_MISSING', '模板缺少 check_only 公式目标：' + '、'.join(missing))
    return attach_tolerances(Mapper(bundle, config, scope, period_role, period, rules_dir).finish(), bundle, template)


def _write_json(path, data):
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def export_reports(phase2_dir, output_dir, *, template='报表模板.xls', mapping_path='rules/cas_mapping.json',
                   rules_dir='rules', task_name=None, period_role='current', period=None):
    """Publish each balanced, mapped and read-back-verified scope independently."""
    from .xls_validation import validate_workbook
    from .artifact_paths import path_payload
    if period_role != 'current':
        raise AdapterError('PERIOD_NOT_VALIDATED', '仅校验和导出报告期')
    output = Path(output_dir).resolve()
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise AdapterError('OUTPUT_EXISTS', '请选择新目录或已存在的空目录：' + str(output))
    bundle = load_phase2_bundle(phase2_dir, rules_dir)
    scopes = sorted({s.scope.value for s in bundle.report.logical_statements})
    output.mkdir(parents=True, exist_ok=True)
    summary = {'schema_version': 'phase3.export.v2', 'phase2_directory': str(bundle.directory),
               'validation_period': VALIDATION_PERIOD, 'validation_policy_version': VALIDATION_POLICY_VERSION,
               'source_all_balanced': bundle.run['summary'].get('all_balanced', False),
               'phase2_diagnostic_count': len(bundle.run.get('diagnostics', [])),
               'workbooks': [], 'blockers': [], 'scopes': {}, 'status': 'blocked', 'exit_code': 1}
    for scope in scopes:
        folder = output / scope
        folder.mkdir(exist_ok=True)
        workbook = None
        try:
            if scope == 'unknown':
                raise AdapterError('SCOPE_UNKNOWN', '报表口径未能自动确认，请核对原 PDF 的报表标题及所选主表页码')
            plan = build_mapping_plan(bundle, mapping_path, scope=scope, period_role=period_role,
                                      period=period, template=template, rules_dir=rules_dir)
            blockers = [d for d in plan['diagnostics'] if d['severity'] == 'blocking']
            scope_summary = bundle.run['summary'].get('scopes', {}).get(scope)
            balanced = scope_summary.get('all_balanced') if scope_summary else summary['source_all_balanced']
            plan['source_all_balanced'] = balanced is True
            _write_json(folder / 'mapping_plan.json', path_payload(plan, folder))
            if balanced is not True:
                ids = [identity for diagnostic in bundle.run.get('diagnostics', [])
                       if diagnostic.get('scope') in (None, scope)
                       for identity in diagnostic.get('suspect_cells', [])]
                blockers.append(export_issue('RECONCILIATION_UNBALANCED',
                    '此口径报告期勾稽尚未全部配平，请核对并重校验', scope=scope,
                    sources=current_sources(bundle.report, bundle.effective, scope=scope, ids=ids or None)))
            if blockers:
                summary['blockers'].extend(dict(d, scope=scope) for d in blockers)
                summary['scopes'][scope] = 'review'
                continue
            updates = {(SHEETS.index(e['sheet']), *coordinates(e['address'])): Decimal(e['value'])
                       for e in plan['entries'] if e['status'] == 'write'}
            texts = {(SHEETS.index(e['sheet']), *coordinates(e['address'])): e['value']
                     for e in plan['metadata'] if e['status'] == 'write'}
            data, audit = build_workbook(template, updates, texts)
            label = {'consolidated': '合并报表', 'parent': '母公司报表', 'standalone': '单体报表'}[scope]
            name = re.sub(r'[/\\\x00-\x1f]', '_', task_name or bundle.directory.name)
            workbook = folder / (name + '_' + label + '.xls')
            # A temporary file is never returned by the download API.
            pending = folder / '.pending.xls'
            pending.write_bytes(data)
            verification = validate_workbook(template, pending, plan)
            _write_json(folder / 'validation.json', verification)
            _write_json(folder / 'write_audit.json', {'binary': audit, 'entries': plan['entries'], 'metadata': plan['metadata']})
            verification_issues = []
            if not verification['integrity_pass']:
                verification_issues.append(export_issue('XLS_VERIFICATION_FAILED',
                    '生成的 Excel 模板公式复核未通过，已暂停导出，请核对相关科目金额',
                    scope=scope, sources=current_sources(bundle.report, bundle.effective, scope=scope),
                    verification_errors=verification['errors']))
            for comparison in verification['formula_mismatches']:
                ids = comparison.get('source_cell_ids', []) + comparison.get('contributing_source_cell_ids', [])
                kind = next((key for key, label in KINDS.items()
                             if label == comparison['sheet']), None)
                verification_issues.append(export_issue('FORMULA_MISMATCH',
                    f'填入 Excel 模板后自动计算的合计（{comparison["computed_yuan"]} 元）与原表合计（{comparison["source_yuan"]} 元）相差 '
                    f'{comparison["difference_yuan"]} 元，请核对明细科目归属或正负号',
                    scope=scope, kind=kind,
                    sources=current_sources(bundle.report, bundle.effective, scope=scope, ids=ids),
                    comparison=comparison))
            for comparison in verification['supplement_checks']:
                if comparison['status'] == 'match':
                    continue
                verification_issues.append(export_issue('SUPPLEMENT_TOTAL_MISMATCH',
                    f'现金流量表与补充资料回读核验不一致：计算值 {comparison["computed_yuan"]} 元，'
                    f'原表目标 {comparison["target_yuan"]} 元，差额 {comparison["difference_yuan"]} 元；请核对相关金额',
                    scope=scope, kind='cash_flow_supplement',
                    sources=current_sources(bundle.report, bundle.effective, scope=scope,
                                            ids=comparison.get('source_cell_ids')), comparison=comparison))
            if verification_issues:
                raise AdapterError(verification_issues[0]['code'], verification_issues[0]['message'], verification_issues)
            os.replace(pending, workbook)
            summary['workbooks'].append({'scope': scope, 'path': str(workbook), 'verified': True,
                'sha256': verification['output_sha256'], 'formula_count': verification['formula_count'],
                'formula_mismatch_count': 0,
                'mapping_warning_count': sum(d['severity'] == 'warning' for d in plan['diagnostics'])})
            summary['scopes'][scope] = 'exported'
        except (ValueError, KeyError) as exc:
            issues = getattr(exc, 'diagnostics', [])
            if not issues:
                message = str(exc) if isinstance(exc, AdapterError) else '生成的 Excel 模板公式复核未通过，已暂停导出，请核对相关科目金额'
                issues = [export_issue(getattr(exc, 'code', 'EXPORT_BLOCKED'), message, scope=scope,
                          sources=current_sources(bundle.report, bundle.effective, scope=scope))]
            summary['blockers'].extend(issues)
            summary['scopes'][scope] = 'review'
        finally:
            pending = folder / '.pending.xls'
            if pending.is_file():
                pending.unlink()
    summary['blockers'] = deduplicate_issues(summary['blockers'])
    if summary['workbooks']:
        partial = bool(summary['blockers'])
        summary.update(status='partial' if partial else 'exported', exit_code=2 if partial else 0)
    _write_json(output / 'export_summary.json', path_payload(summary, output))
    return summary


def regenerate_reports(phase2_dir, new_output_dir, **kwargs):
    """Revalidate all inputs and regenerate into a new revision; no source edits."""
    return export_reports(phase2_dir, new_output_dir, **kwargs)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--phase2', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--template', default='报表模板.xls')
    parser.add_argument('--mapping', default='rules/cas_mapping.json')
    parser.add_argument('--rules', default='rules')
    parser.add_argument('--task-name')
    parser.add_argument('--period-role', default='current', choices=['current'], help='仅导出已校验的报告期')
    parser.add_argument('--period')
    args = parser.parse_args(argv)
    try:
        result = export_reports(args.phase2, args.output, template=args.template, mapping_path=args.mapping,
                                rules_dir=args.rules, task_name=args.task_name, period_role=args.period_role, period=args.period)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return result['exit_code']
    except (AdapterError, ValueError, OSError) as exc:
        print(json.dumps({'status': 'error', 'code': getattr(exc, 'code', 'EXPORT_ERROR'), 'message': str(exc)}, ensure_ascii=False))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
