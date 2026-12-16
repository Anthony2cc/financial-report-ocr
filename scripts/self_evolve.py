#!/usr/bin/env python3
"""Evidence-driven phase-two evaluation; source reports remain immutable.

A human/Agent reviews the exported Markdown and PDF crops before submitting a
rule patch. The command never invents a new glyph pair from an arithmetic gap.
"""
from __future__ import annotations

import argparse
from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import unicodedata
from typing import Any

PROJECT = Path(__file__).resolve().parents[1]
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))

from src.acceptance import assess_report
from src.pymupdf_lock import open_document
from src.expectations import derive_expectations, read_audit_text
from src.schema import FinancialReport
from src.semantic_validation import validate_semantics
from src.reconciler import VALIDATION_PERIOD, VALIDATION_POLICY_VERSION
from src.validation_scope import diagnostic_is_supplement_only, retired_subtable_blockers


class InputRejected(ValueError):
    pass


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def plain(value):
    if isinstance(value, Decimal):
        return format(value, 'f')
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    return value


def write_json(path, value):
    write_bytes(path, (json.dumps(plain(value), ensure_ascii=False, indent=2) + '\n').encode('utf-8'))


def write_bytes(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_bytes(content)
    os.replace(temporary, path)


def resolve_reference(reference, base):
    from src.artifact_paths import resolve_artifact
    return resolve_artifact(reference, base)


def load_admitted_report(report_path):
    """Load parsed facts once. Reviewable structure issues stay in the graph."""
    path = Path(report_path).resolve()
    report = FinancialReport.model_validate_json(path.read_text(encoding='utf-8'))
    retired = retired_subtable_blockers(report)
    if retired:
        raise InputRejected(retired[0]['message'])
    base = path.parent
    manifest_path = base / 'selection.json'
    manifest = json.loads(manifest_path.read_text(encoding='utf-8')) if manifest_path.is_file() else {}
    if report.source_pdf:
        report.source_pdf = str(resolve_reference(report.source_pdf, base))
    if report.markdown_file:
        report.markdown_file = str(resolve_reference(report.markdown_file, base))
    registration = {
        'validation_period': VALIDATION_PERIOD, 'validation_policy_version': VALIDATION_POLICY_VERSION,
        'financial_report_path': str(path), 'financial_report_sha256': sha256(path),
        'source_pdf': report.source_pdf,
        'admission': assess_report(report, manifest),
    }
    return report, registration


def _slug(value):
    value = re.sub(r'[^\w.-]+', '_', str(value), flags=re.UNICODE).strip('_')
    return value[:90] or 'diagnostic'


def _markdown_locations(report, markdown):
    """Locate full fragments, never the first occurrence of a repeated amount.

    The parser's source table index is one-based. Page-local layout can contain
    more tables than full.md because the latter merges continuations, so table
    order is usable only when provenance or the full known sequence confirms it.
    """
    tables = list(re.finditer(r'<table\b[^>]*>.*?</table\s*>', markdown, re.I | re.S))
    locations, fragment_data = {}, {}
    for fragment in report.statements:
        sources = [cell.source for row in fragment.rows for cell in row.cells]
        indices = {source.table_index for source in sources if source.table_index is not None}
        raw = fragment.raw_table_html or ''
        hits = list(re.finditer(re.escape(raw), markdown)) if raw and markdown else []
        fragment_data[fragment.statement_id] = (sources, indices, raw, hits)
    anchors = [(next(iter(indices)), hits[0].start()) for _, indices, _, hits in fragment_data.values()
               if len(indices) == 1 and len(hits) == 1]
    all_indices = [i for _, indices, _, _ in fragment_data.values() for i in indices]
    sequence_confirmed = bool(anchors) and bool(all_indices) and max(all_indices) <= len(tables) and all(
        isinstance(index, int) and 1 <= index <= len(tables) and tables[index-1].start() == start
        for index, start in anchors)
    for fid, (sources, indices, raw, hits) in fragment_data.items():
        index = next(iter(indices)) if len(indices) == 1 else None
        location = {'fragment_id': fid, 'status': 'unavailable', 'method': None,
                    'source_table_index': index, 'warnings': []}
        selected = hits[0] if len(hits) == 1 else None
        if selected is not None:
            location['method'] = 'exact_fragment_html'
        else:
            markdown_provenance = bool(sources) and all(source.provenance == 'markdown_page_marker' for source in sources)
            index_valid = isinstance(index, int) and 1 <= index <= len(tables)
            if index_valid and (markdown_provenance or sequence_confirmed):
                candidate = tables[index-1]
                # An index can disambiguate identical tables; it cannot override
                # contradictory retained HTML. Equivalent HTML formatting is OK.
                equivalent = not raw or candidate.group() == raw
                if raw and not equivalent and not hits:
                    from src.md_parser import expand_html_table
                    original_grid = expand_html_table(raw)
                    equivalent = bool(original_grid) and expand_html_table(candidate.group()) == original_grid
                if equivalent:
                    selected = candidate
                    location['method'] = 'global_table_index'
            if selected is None:
                reason = 'full.md 未包含唯一的完整源片段，且源表序不能可靠映射到该 Markdown'
                if not markdown:
                    reason = 'full.md 缺失或为空，无法生成实际 Markdown 原文定位'
                elif len(hits) > 1:
                    reason = '完整源片段在 full.md 重复出现，缺少可证实的唯一表序定位'
                location['warnings'].append(reason)
        if selected is not None:
            start, end = selected.span()
            location.update(status='located', start_offset=start, end_offset=end,
                            start_line=markdown.count('\n', 0, start)+1,
                            end_line=markdown.count('\n', 0, end)+1,
                            markdown_table_position=next((i for i, table in enumerate(tables, 1)
                                                          if table.start() == start), None))
        locations[fid] = location
    return locations


def export_evidence(report, graph, diagnostics, output, source_pdf, evidence_directory='evidence'):
    """Render existing source table rectangles and explicitly label their scope."""
    import fitz
    root = Path(output) / evidence_directory
    root.mkdir(parents=True, exist_ok=True)
    fragments = {f.statement_id: f for f in report.statements}
    markdown_path = resolve_reference(report.markdown_file, Path(source_pdf).parent)
    markdown_exists = markdown_path.is_file()
    markdown = markdown_path.read_text(encoding='utf-8') if markdown_exists else ''
    markdown_locations = _markdown_locations(report, markdown)
    index, crop_cache = [], {}
    # These source files and generated images are immutable for this export.
    # Keep this cache local: another invocation must recheck changed inputs.
    hashes = {}
    def evidence_hash(path):
        path = Path(path)
        if path not in hashes:
            hashes[path] = sha256(path)
        return hashes[path]

    source_pdf_path = str(Path(source_pdf).resolve())
    with open_document(source_pdf) as pdf:
        for number, diagnostic in enumerate(diagnostics, 1):
            key = diagnostic.get('equation_id', diagnostic.get('rule_id', 'blocked'))
            folder = root / f'{number:04d}_{_slug(key)}'
            folder.mkdir(exist_ok=True)
            related_cells = [graph.cells[i] for i in diagnostic.get('suspect_cells', []) if i in graph.cells]
            fragment_ids = list(dict.fromkeys(c.metadata.get('fragment_id') for c in related_cells if c.metadata.get('fragment_id')))
            lines = ['# 待核查原始证据', '', diagnostic.get('description', str(key)), '',
                     '以下是 MinerU OCR 产物切片，可能包含识别错误；PDF 截图才是核对依据。截图范围为表或页面，不是单元格精确框。', '']
            locations = []
            for fid in fragment_ids:
                fragment = fragments.get(fid)
                if fragment:
                    lines.extend([f'## JSON 保留的源片段 {fid}', '', fragment.raw_table_html or '(没有保留表格HTML)', ''])
                location = deepcopy(markdown_locations.get(fid, {'fragment_id': fid, 'status': 'unavailable',
                    'warnings': ['金融 JSON 中未找到该源片段']}))
                locations.append(location)
                if location['status'] == 'located':
                    start, end = location['start_offset'], location['end_offset']
                    lines.extend([f"## full.md 原文切片：{fid}，第 {location['start_line']} 行", '',
                                  f"定位方式：{location['method']}；原文件：{markdown_path}", '',
                                  '```html', markdown[max(0, start-250):min(len(markdown), end+250)], '```', ''])
                else:
                    lines.extend([f'## full.md 原文定位不可用：{fid}', '', '；'.join(location['warnings']), ''])
            if not fragment_ids:
                lines.append('当前阻断项没有可唯一定位的源格，未猜测原文切片；请先处理结构/适用性诊断。')
            slice_path = folder / 'source_slice.md'
            slice_path.write_text('\n'.join(lines), encoding='utf-8')
            images = []
            for cell in related_cells:
                source = cell.source
                page_no = source.get('original_pdf_page_no')
                if not isinstance(page_no, int) or not 1 <= page_no <= len(pdf):
                    continue
                page = pdf[page_no-1]
                bbox = source.get('bbox')
                coordinate = source.get('bbox_coordinate_system')
                warnings = []
                if bbox and len(bbox) == 4 and coordinate == 'pdf_points':
                    rectangle = fitz.Rect(bbox) & page.rect
                    scope = 'table_bbox'
                elif bbox and len(bbox) == 4 and coordinate in ('normalized', 'normalized_0_1'):
                    rectangle = fitz.Rect(bbox[0]*page.rect.width, bbox[1]*page.rect.height,
                                          bbox[2]*page.rect.width, bbox[3]*page.rect.height) & page.rect
                    scope = 'table_bbox'
                else:
                    rectangle, scope = page.rect, 'full_page'
                    warnings.append('bbox缺失或坐标系统不支持，导出整页，没有猜测单元格坐标')
                if rectangle.is_empty or rectangle.is_infinite:
                    rectangle, scope = page.rect, 'full_page'
                    warnings.append('bbox无有效交集，导出整页')
                crop_key = (page_no, tuple(rectangle))
                if crop_key not in crop_cache:
                    image_path = root / f'page_{page_no:04d}_{len(crop_cache)+1:03d}.png'
                    page.get_pixmap(matrix=fitz.Matrix(2, 2), clip=rectangle, alpha=False).save(image_path)
                    crop_cache[crop_key] = image_path
                record = {'path': str(crop_cache[crop_key].resolve()), 'sha256': evidence_hash(crop_cache[crop_key]),
                          'original_pdf_page_no': page_no, 'bbox_pdf_points': list(rectangle), 'image_scope': scope,
                          'source_coordinate_system': coordinate, 'warnings': warnings}
                existing = next((item for item in images if item['path'] == record['path'] and
                                 item['image_scope'] == scope), None)
                if existing is None:
                    record.update(cell_ids=[cell.id], fragment_ids=[cell.metadata.get('fragment_id')])
                    images.append(record)
                else:
                    if cell.id not in existing['cell_ids']:
                        existing['cell_ids'].append(cell.id)
                    fid = cell.metadata.get('fragment_id')
                    if fid and fid not in existing['fragment_ids']:
                        existing['fragment_ids'].append(fid)
            entry = {'rule_id': diagnostic.get('rule_id'), 'equation_id': diagnostic.get('equation_id'),
                     'description': diagnostic.get('description'), 'suspect_cells': diagnostic.get('suspect_cells', []),
                     'source_slice': str(slice_path.resolve()), 'source_slice_sha256': sha256(slice_path),
                     'markdown_file': str(markdown_path), 'markdown_sha256': evidence_hash(markdown_path) if markdown_exists else None,
                     'markdown_locations': locations, 'evidence_stage': evidence_directory,
                     'source_pdf': source_pdf_path, 'source_pdf_sha256': evidence_hash(source_pdf), 'images': images}
            diagnostic['evidence'] = entry
            index.append(entry)
    write_json(root / 'index.json', index)
    return index


def _link_repair_evidence(logs, graph, evidence):
    """Attach original failed-equation slices and only this cell's table crops."""
    for log in logs:
        cell_id = log.get('cell_id')
        cell = graph.cells.get(cell_id)
        related = [entry for entry in evidence if cell_id in entry['suspect_cells']]
        slices, images, locations = [], [], []
        for entry in related:
            slices.append({key: entry.get(key) for key in
                           ('equation_id', 'rule_id', 'source_slice', 'source_slice_sha256', 'evidence_stage')})
            for image in entry['images']:
                if cell_id in image['cell_ids'] and not any(i['path'] == image['path'] for i in images):
                    images.append(image)
            for location in entry['markdown_locations']:
                if cell and location['fragment_id'] == cell.metadata.get('fragment_id') and location not in locations:
                    locations.append(location)
        log['evidence'] = {'source_slices': slices, 'images': images, 'markdown_locations': locations}
        if related:
            log['evidence'].update({key: related[0].get(key) for key in
                ('source_pdf', 'source_pdf_sha256', 'markdown_file', 'markdown_sha256')})
        if not related:
            log['evidence']['warnings'] = ['修复格没有可关联的原始未平公式证据，未猜测截图或原文定位']


def evaluate_report(report_path, rules_dir, output=None, source_review=None, export_visual_evidence=False):
    from src.reconciler import build_graph, evaluate, effective_value
    from src.glyph_repair import repair_graph
    from src.diagnostics import generate_diagnostics, resolve_repaired_inputs
    try:
        report, registration = load_admitted_report(report_path)
    except InputRejected as exc:
        registration = getattr(exc, 'registration', {'financial_report_path': str(Path(report_path).resolve())})
        blockers = registration.get('admission', {}).get('structural_blockers', [])
        if not blockers:
            blockers = [{'code': 'INPUT_DELIVERY_REJECTED', 'message': str(exc)}]
        diagnostics = [{'rule_id': b['code'], 'description': b['message'], 'status': 'blocked',
                        'expected_value': None, 'actual_value': None, 'diff_amount': None,
                        'suspect_cells': [], 'probable_causes': [b['message']]} for b in blockers]
        summary = {'report': str(Path(report_path).resolve()), 'all_balanced': False,
                   'validation_period': VALIDATION_PERIOD, 'validation_policy_version': VALIDATION_POLICY_VERSION,
                   'equation_count': 0, 'status_counts': {'input_blocked': 1},
                   'coverage_counts': {'blocked': len(blockers)}, 'covered_rule_ids': [],
                   'repair_count': 0, 'repair_log_count': 0, 'ambiguity_count': 0,
                   'resolved_ambiguity_count': 0, 'unresolved_ambiguity_count': 0,
                   'diagnostic_count': len(diagnostics), 'input_resolution_count': 0,
                   'rules_fingerprint': None, 'admission_rejected': True}
        payload = {'summary': summary, 'input_registration': registration, 'baseline': [], 'results': [],
                   'baseline_diagnostics': [], 'baseline_evidence': [], 'evidence': [],
                   'repair_logs': [], 'repair_ambiguities': [], 'resolved_repair_ambiguities': [],
                   'unresolved_repair_ambiguities': [], 'input_resolutions': [],
                   'coverage': diagnostics, 'diagnostics': diagnostics}
        if output:
            output = Path(output)
            output.mkdir(parents=True, exist_ok=True)
            for name, value in [('run.json', payload), ('input_registration.json', registration),
                                ('repair_logs.json', []), ('diagnostics.json', diagnostics), ('coverage.json', diagnostics),
                                ('baseline_diagnostics.json', []), ('repair_ambiguities.json', []),
                                ('input_resolutions.json', []),
                                ('effective_values.json', []), ('summary.json', summary)]:
                write_json(output / name, value)
            (output / 'report.md').write_text('# 阶段二输入阻断\n\n严格结构门禁未通过，未运行数值修复。\n\n' +
                '\n'.join('- ' + d['description'] for d in diagnostics) + '\n', encoding='utf-8')
        return payload
    from src.user_overlay import read_overlay, apply_report_overlay
    report = apply_report_overlay(report, read_overlay(source_review))
    graph = build_graph(report, rules_dir=rules_dir)
    from src.source_review import apply_source_review, apply_remaining_reviewed_corrections
    graph, review = apply_source_review(graph, report_path, registration, source_review)
    baseline = evaluate(graph)
    baseline_diagnostics = generate_diagnostics(graph, baseline)
    repairs = repair_graph(graph, rules_dir=rules_dir)
    repairs = apply_remaining_reviewed_corrections(graph, repairs, review)
    # A verified OCR correction can expose independent arithmetic repairs; the
    # same source constraints remain in force on this final automatic pass.
    if source_review is not None:
        after_review = repair_graph(graph, rules_dir=rules_dir, overrides=repairs.overrides)
        repairs.logs.extend(after_review.logs)
        repairs.ambiguities.extend(after_review.ambiguities)
        repairs.overrides = after_review.overrides
        repairs.config_fingerprint = after_review.config_fingerprint
    results = evaluate(graph, repairs.overrides)
    coverage_graph, input_resolutions = resolve_repaired_inputs(graph, repairs.overrides, repairs.logs)
    final_states = {result['equation_id']: result['status'] for result in results}
    ambiguities = []
    for entry in repairs.ambiguities:
        equation_ids = entry.get('equation_ids', [])
        status = 'resolved' if equation_ids and all(final_states.get(i) == 'balanced' for i in equation_ids) else 'unresolved'
        ambiguities.append({**entry, 'status': status})
    resolved_ambiguities = [entry for entry in ambiguities if entry['status'] == 'resolved']
    unresolved_ambiguities = [entry for entry in ambiguities if entry['status'] == 'unresolved']
    from src.glyph_repair import load_glyph_rules
    glyph_pairs = {tuple(sorted((a, b))) for a, others in load_glyph_rules(rules_dir).replacements.items() for b in others}
    diagnostics = generate_diagnostics(coverage_graph, results, overrides=repairs.overrides,
                                       ambiguities=unresolved_ambiguities, glyph_pairs=glyph_pairs)
    statuses = Counter(r['status'] for r in results)
    coverage_statuses = Counter(r.get('status', 'blocked') for r in coverage_graph.skipped)
    blocking_diagnostics = [item for item in diagnostics
                            if not (item.get('rule_id') == 'input.supplement_unconfirmed'
                                    and item.get('status') == 'warning')]
    all_balanced = (bool(results) and statuses.get('balanced', 0) == len(results)
                    and not coverage_statuses.get('blocked', 0) and not blocking_diagnostics)
    summary = {'report': str(Path(report_path).resolve()), 'all_balanced': all_balanced,
               'validation_period': graph.validation_period, 'validation_policy_version': graph.validation_policy_version,
               'equation_count': len(results), 'status_counts': dict(statuses),
               'coverage_counts': dict(coverage_statuses), 'covered_rule_ids': sorted({e.rule_id for e in graph.equations}),
               'repair_count': len({log['cell_id'] for log in repairs.logs}), 'repair_log_count': len(repairs.logs),
               'ambiguity_count': len(ambiguities), 'resolved_ambiguity_count': len(resolved_ambiguities),
               'unresolved_ambiguity_count': len(unresolved_ambiguities),
               'diagnostic_count': len(diagnostics), 'input_resolution_count': len(input_resolutions),
               'rules_fingerprint': graph.rule_fingerprint,
               'numeric_rules_fingerprint': repairs.config_fingerprint,
               'source_review_fact_count': len(review['facts']),
               'automatic_repair_count': len({log['cell_id'] for log in repairs.logs
                                              if log['repair_type'] != 'source_verified'}),
               'repair_type_counts': dict(Counter(log['repair_type'] for log in repairs.logs)),
               # Repairs a reviewer should look at first: figures that were never
               # printed/parsed, character edits resting on a single rule, and
               # changes no single-character misread explains.
               'imputed_missing_source_count': sum(bool(log.get('source_missing')) for log in repairs.logs),
               'single_rule_repair_count': sum(bool(log.get('single_rule_evidence')) for log in repairs.logs),
               'value_change_class_counts': dict(Counter(log.get('value_change_class', 'n/a') for log in repairs.logs)),
               'source_verified_repair_count': sum(log['repair_type'] == 'source_verified' for log in repairs.logs),
               'source_reference_discrepancy_count': len(review['reference_discrepancies'])}
    scope_summaries = {}
    for scope in {s.scope.value for s in report.logical_statements}:
        scoped_results = [r for r in results if r.get('metadata', {}).get('scope') == scope]
        def applies(item):
            named = item.get('scope') or item.get('metadata', {}).get('scope')
            if named:
                return named == scope
            ids = item.get('suspect_cells', [])
            return not ids or any(graph.cells[i].metadata.get('scope') == scope for i in ids if i in graph.cells)
        scoped_blockers = [d for d in blocking_diagnostics if applies(d)]
        scope_summaries[scope] = {'all_balanced': bool(scoped_results) and all(r['status'] == 'balanced' for r in scoped_results) and not scoped_blockers,
                                  'equation_count': len(scoped_results),
                                  'balanced_count': sum(r['status'] == 'balanced' for r in scoped_results),
                                  'diagnostic_count': len(scoped_blockers)}
    summary['scopes'] = scope_summaries
    payload = {'summary': summary, 'input_registration': registration, 'baseline': baseline, 'results': results,
               'baseline_diagnostics': baseline_diagnostics, 'baseline_evidence': [], 'evidence': [],
               'repair_logs': repairs.logs, 'repair_ambiguities': ambiguities,
               'resolved_repair_ambiguities': resolved_ambiguities, 'unresolved_repair_ambiguities': unresolved_ambiguities,
               'input_resolutions': input_resolutions, 'coverage': coverage_graph.skipped, 'diagnostics': diagnostics,
               'source_review': review}
    if output:
        output = Path(output)
        output.mkdir(parents=True, exist_ok=True)
        from src.artifact_paths import path_payload
        revision_report = output.resolve() / 'financial_report.json'
        write_json(revision_report, path_payload(report.model_dump(mode='json'), output))
        registration['financial_report_path'] = str(revision_report)
        registration['financial_report_sha256'] = sha256(revision_report)
        if export_visual_evidence:
            payload['baseline_evidence'] = export_evidence(report, graph, baseline_diagnostics, output,
                                                           registration['source_pdf'], 'baseline_evidence')
            payload['evidence'] = export_evidence(report, graph, diagnostics, output, registration['source_pdf'])
            _link_repair_evidence(repairs.logs, graph, payload['baseline_evidence'])
        for resolution in input_resolutions:
            resolution['evidence'] = deepcopy(repairs.logs[resolution['repair_log_index']].get('evidence', {}))
        effective = [{ 'cell_id': i, 'source_value_yuan': cell.original_value if cell.original_value is not None else cell.value,
                      'effective_value_yuan': effective_value(graph, i, repairs.overrides),
                      'raw_text': cell.raw_text, 'unit_multiplier': cell.unit_multiplier,
                      'source': cell.source, 'metadata': cell.metadata,
                      'repaired': i in repairs.overrides} for i, cell in graph.cells.items()]
        for name, value in [('run.json', payload), ('input_registration.json', registration), ('repair_logs.json', repairs.logs),
                            ('diagnostics.json', diagnostics), ('coverage.json', coverage_graph.skipped), ('effective_values.json', effective),
                            ('baseline_diagnostics.json', baseline_diagnostics), ('repair_ambiguities.json', ambiguities),
                            ('input_resolutions.json', input_resolutions),
                            ('source_review.json', review),
                            ('summary.json', summary)]:
            write_json(output / name, path_payload(plain(value), output))
        lines = ['# 阶段二评测', '', '校验范围：报告期及其必需的期初金额；比较期原文保留展示，不单独校验或自动修复。', '',
                 f"通过：{all_balanced}；公式 {len(results)} 条；修复 {summary['repair_count']} 个唯一源格（{len(repairs.logs)} 条日志）；未解决诊断 {len(diagnostics)} 项。", '',
                 f"自动修复 {summary['automatic_repair_count']} 格；用户确认修改 {summary['source_verified_repair_count']} 格，分别记录机制。", '',
                 f"历史修复歧义：已解决 {len(resolved_ambiguities)} 项；未解决 {len(unresolved_ambiguities)} 项。", '',
                 f"已由独立方程证明或用户确认解除的金额输入阻断：{len(input_resolutions)} 项。原始 OCR JSON 保留，各项依据见 input_resolutions.json。", '',
                 '源金融 JSON 未修改。金额输出统一为元，修复日志同时保存源单位金额。', '',
                 f"原始未平公式诊断：[{len(baseline_diagnostics)} 项](baseline_diagnostics.json)。", '', '## 修复记录', '']
        lines.extend('```json\n' + json.dumps(plain(log), ensure_ascii=False, indent=2) + '\n```\n' for log in repairs.logs)
        lines.extend(['## 未解决项', ''])
        for diagnostic in diagnostics:
            lines.extend([f"- {diagnostic.get('rule_id')}: {diagnostic.get('description', diagnostic.get('reason', ''))}",
                          f"  expected={diagnostic.get('expected_value')} actual={diagnostic.get('actual_value')} diff={diagnostic.get('diff_amount')} 元"])
            source_slice = diagnostic.get('evidence', {}).get('source_slice')
            if source_slice:
                lines.append(f"  证据：{source_slice}")
        (output / 'report.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return payload


def _pointer_parent(document, pointer):
    if not pointer.startswith('/') or pointer == '/':
        raise ValueError('patch必须指定非根JSON Pointer')
    parts = [p.replace('~1', '/').replace('~0', '~') for p in pointer[1:].split('/')]
    node = document
    for part in parts[:-1]:
        node = node[int(part)] if isinstance(node, list) else node[part]
    return node, parts[-1]


def _restore_rules(rules_dir, original):
    """Attempt every restoration even if one filesystem operation fails."""
    errors = []
    for filename, content in original.items():
        try:
            write_bytes(Path(rules_dir) / filename, content)
        except Exception as exc:
            errors.append({'file': filename, 'error': str(exc)})
    return errors


def _glyph_evidence_amount(text):
    """Keep positional signs/decimal marks while normalizing amount typography."""
    if not isinstance(text, str):
        raise ValueError('新增字形证据需要金额OCR原文与原图确认文本')
    value = unicodedata.normalize('NFKC', text).strip().replace('\u2212', '-')
    unsigned = r'(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]{1,2})?'
    if not re.fullmatch(r'(?:[+-]?' + unsigned + r'|\(' + unsigned + r'\))', value):
        raise ValueError('新增字形证据必须是格式有效的等长金额')
    return value.replace(',', '')


def _validate_glyph_substitution(evidence, chars):
    original = _glyph_evidence_amount(evidence.get('original_text'))
    observed = _glyph_evidence_amount(evidence.get('observed_text'))
    changes = [(a, b) for a, b in zip(original, observed) if a != b]
    pair = set(chars)
    if (len(original) != len(observed) or len(changes) not in (1, 2)
            or any(not a.isdigit() or not b.isdigit() or {a, b} != pair
                   for a, b in changes)):
        raise ValueError('新增字形证据须保持符号与小数点，仅显示声明数字对的一或两位替换')
    if Counter(c for c in original if c.isdigit()) == Counter(c for c in observed if c.isdigit()):
        raise ValueError('数字位置互换或重排不能作为新增字形替换证据')


def _validate_changed_glyph_pairs(before, after, finding):
    """Validate candidate changes regardless of the JSON Pointer used by a patch."""
    def entries(document):
        pairs = document.get('confusion_pairs')
        if not isinstance(pairs, list):
            raise ValueError('字形配置需要confusion_pairs列表')
        result = {}
        for entry in pairs:
            chars = entry.get('chars') if isinstance(entry, dict) else None
            if (not isinstance(chars, list) or len(chars) != 2 or chars[0] == chars[1]
                    or any(not isinstance(c, str) or not re.fullmatch(r'[0-9]', c) for c in chars)):
                raise ValueError('新字形规则必须是不同的两个十进制数字')
            key = tuple(sorted(chars))
            if key in result:
                raise ValueError('字形混淆对不能重复')
            result[key] = entry
        return result
    previous, current = entries(before), entries(after)
    for key, entry in current.items():
        old = previous.get(key)
        if old is not None and (old.get('enabled', True) or not entry.get('enabled', True)):
            continue
        _validate_glyph_substitution(finding['evidence'], entry['chars'])
        # The current finding is the validated proof. Embedded evidence supplied
        # with a whole-list or indexed replacement cannot bypass its validation.
        proof = {**finding['evidence'], 'reviewed_by': finding['reviewed_by'], 'reason': finding['reason']}
        evidence = deepcopy(old.get('evidence', [])) if old is not None else []
        if not isinstance(evidence, list):
            raise ValueError('字形候选evidence必须是列表')
        if proof not in evidence:
            evidence.append(deepcopy(proof))
        entry['evidence'] = evidence


def apply_evolution(evidence_path, rules_dir, history_dir):
    """Validate a complete reviewed draft before transactional publication."""
    from src.reconciler import load_rules
    from src.glyph_repair import load_glyph_rules
    from src.digit_transposition_repair import load_transposition_rules
    evidence_path = Path(evidence_path).resolve()
    rules_dir = Path(rules_dir)
    proposal = json.loads(evidence_path.read_text(encoding='utf-8'))
    if proposal.get('schema_version') != '1' or not proposal.get('findings'):
        raise ValueError('evolution证据需要schema_version="1"和非空findings')
    original = {name: (rules_dir / name).read_bytes() for name in
                ('accounting_rules.json', 'glyph_rules.json', 'digit_transposition_rules.json')}
    documents = {name: json.loads(content) for name, content in original.items()}
    changed = set()
    for finding in proposal['findings']:
        if finding.get('generalization_scope') != 'general' or not finding.get('reason') or not finding.get('reviewed_by'):
            raise ValueError('每条发现必须注明通用适用理由、generalization_scope=general及reviewed_by')
        evidence = finding.get('evidence', {})
        for key in ('source_pdf', 'image', 'markdown_slice'):
            path = resolve_reference(evidence.get(key, ''), evidence_path.parent)
            if not evidence.get(key) or not path.is_file():
                raise ValueError('证据缺少可读取的 ' + key)
            expected = evidence.get(key + '_sha256')
            if not expected or expected != sha256(path):
                raise ValueError('证据指纹缺失或不一致：' + key)
        if not isinstance(evidence.get('original_pdf_page_no'), int) or evidence['original_pdf_page_no'] < 1 or not evidence.get('observed_text'):
            raise ValueError('证据需要原始物理页及原图确认的observed_text')
        patch = finding.get('patch', {})
        filename = patch.get('file')
        if filename not in original or patch.get('operation') not in ('add', 'replace'):
            raise ValueError('仅支持accounting/glyph/digit_transposition配置的add/replace证据patch')
        changed.add(filename)
        previous_glyphs = deepcopy(documents[filename]) if filename == 'glyph_rules.json' else None
        parent, key = _pointer_parent(documents[filename], patch.get('path', ''))
        if 'value' not in patch:
            raise ValueError('patch缺少value')
        value = deepcopy(patch['value'])
        if isinstance(parent, list):
            if key == '-' and patch['operation'] == 'add':
                parent.append(value)
            elif patch['operation'] == 'add':
                parent.insert(int(key), value)
            else:
                parent[int(key)] = value
        elif isinstance(parent, dict):
            if patch['operation'] == 'replace' and key not in parent:
                raise ValueError('replace路径不存在')
            parent[key] = value
        else:
            raise ValueError('patch父路径不是列表或对象')
        if previous_glyphs is not None:
            _validate_changed_glyph_pairs(previous_glyphs, documents[filename], finding)
    history = Path(history_dir)
    history.mkdir(parents=True, exist_ok=True)
    drafts = history / 'drafts'
    published, publication_started = [], False
    try:
        for filename, content in original.items():
            write_bytes(history / ('before_' + filename), content)
        write_json(history / 'proposal.json', proposal)
        for filename, document in documents.items():
            if filename in changed:
                if isinstance(document.get('version'), int):
                    document['version'] += 1
                document.setdefault('evolution_history', []).append({
                    'proposal_sha256': sha256(evidence_path),
                    'reviewed_findings': [f for f in proposal['findings'] if f['patch']['file'] == filename],
                    'previous_sha256': hashlib.sha256(original[filename]).hexdigest()})
                write_json(drafts / filename, document)
            else:
                write_bytes(drafts / filename, original[filename])
            write_bytes(history / ('after_' + filename), (drafts / filename).read_bytes())
        # Both loaders see both files in the final draft, including untouched
        # configuration. Invalid policy/duplicate pairs never reach live rules.
        load_rules(drafts)
        load_glyph_rules(drafts)
        load_transposition_rules(drafts)
        for filename in sorted(changed):
            publication_started = True
            write_bytes(rules_dir / filename, (drafts / filename).read_bytes())
            published.append(filename)
        write_json(history / 'result.json', {'accepted': None, 'stage': 'awaiting_regression',
                                            'published_files': published, 'draft_validated': True})
    except Exception as exc:
        rollback_errors = _restore_rules(rules_dir, original) if publication_started else []
        write_json(history / 'result.json', {'accepted': False, 'stage': 'publication' if publication_started else 'draft_validation',
                                            'error': str(exc), 'published_files': published,
                                            'rolled_back': publication_started and not rollback_errors,
                                            'live_rules_unchanged': not rollback_errors,
                                            'rollback_errors': rollback_errors})
        if rollback_errors:
            raise RuntimeError('规则发布失败且部分回滚失败：' + json.dumps(rollback_errors, ensure_ascii=False)) from exc
        raise
    return original


def regression_signature(payload):
    return {r['equation_id']: r['status'] for r in payload['results']}, {
        (r.get('rule_id'), r.get('description'), r.get('reason')) for r in payload['coverage']
        if r.get('status') not in ('not_applicable', 'resolved_by_repair')}


def main(argv=None):
    parser = argparse.ArgumentParser(description='阶段二勾稽、双规则/字形/两位互换修复、原图诊断与证据规则迭代')
    parser.add_argument('--report', action='append', type=Path, default=[], help='同次阶段一financial_report.json，可重复传入')
    parser.add_argument('--pdf', action='append', type=Path, default=[], help='先调用阶段一MinerU链路，可重复传入')
    parser.add_argument('--output', type=Path, default=PROJECT / 'output/phase2')
    parser.add_argument('--rules', type=Path, default=PROJECT / 'rules')
    parser.add_argument('--apply-evolution', type=Path, help='原图审核完成的通用规则patch证据JSON；全输入重新评测并拒绝回归')
    parser.add_argument('--source-review', type=Path, help='版本化用户修改覆盖记录；也可读取历史观察记录格式')
    parser.add_argument('--pages', type=Path)
    parser.add_argument('--token-file', type=Path)
    parser.add_argument('--cache', type=Path, default=PROJECT / 'cache/mineru')
    parser.add_argument('--offline', action='store_true')
    from src.local_probe import add_probe_arguments
    add_probe_arguments(parser)
    parser.add_argument('--timeout', type=float, default=1800)
    args = parser.parse_args(argv)
    args.output.mkdir(parents=True, exist_ok=True)
    reports = list(args.report)
    try:
        if args.pdf:
            from src.pipeline import run_pipeline
            from src.mineru_client import load_token
            for number, pdf in enumerate(args.pdf, 1):
                phase1 = args.output / 'phase1_inputs' / f'{number:02d}_{_slug(pdf.stem)}'
                probe = None
                config = json.loads(args.pages.read_text()) if args.pages else None
                run_pipeline(pdf, phase1, page_config=config, token=load_token(args.token_file), cache_dir=args.cache,
                             offline=args.offline, probe=probe, timeout=args.timeout)
                reports.append(phase1 / 'financial_report.json')
        if not reports:
            parser.error('必须传入至少一个 --report 或 --pdf')
        reports = list(dict.fromkeys(p.resolve() for p in reports))
        before = [evaluate_report(p, args.rules, source_review=args.source_review) for p in reports] if args.apply_evolution else None
        if before is not None and any(p['summary'].get('admission_rejected') for p in before):
            raise InputRejected('规则迭代验收样本含结构阻断；必须先修复阶段一，不能用规则patch绕过')
        if before is not None and any(not p['results'] for p in before):
            raise InputRejected('规则迭代训练集存在零条实际方程的样本，不能据此接受规则更新')
        history, original = None, {}
        try:
            if args.apply_evolution:
                stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
                history = args.output / 'evolution_history' / stamp
                write_json(history / 'training_set.json', {'samples': [
                    {'report': str(path), 'financial_report_sha256': sha256(path),
                     'equation_count': len(sample['results']),
                     'equation_ids': sorted(result['equation_id'] for result in sample['results']),
                     'balanced_equation_ids': sorted(result['equation_id'] for result in sample['results']
                                                     if result['status'] == 'balanced')}
                    for path, sample in zip(reports, before)]})
                original = apply_evolution(args.apply_evolution, args.rules, history)
            after = [evaluate_report(path, args.rules, args.output / f'{n:02d}_{_slug(path.parent.name)}', args.source_review, export_visual_evidence=True) for n, path in enumerate(reports, 1)]
            regressions = []
            if before is not None:
                if any(sample['summary'].get('admission_rejected') or not sample['results'] for sample in after):
                    raise InputRejected('更新后的训练集含结构阻断或零条实际方程，规则必须回滚')
                for p, old, new in zip(reports, before, after):
                    old_rules, old_blocks = regression_signature(old)
                    new_rules, new_blocks = regression_signature(new)
                    removed = set(old_rules) - set(new_rules)
                    degraded = {key for key, status in old_rules.items() if status == 'balanced' and new_rules.get(key) != 'balanced'}
                    if removed or degraded or new_blocks - old_blocks:
                        regressions.append({'report': str(p), 'removed_equations': sorted(removed),
                                            'newly_unbalanced': sorted(degraded), 'new_blocks': sorted(new_blocks-old_blocks, key=str)})
                if regressions:
                    raise ValueError('规则迭代造成覆盖或已平公式回归：' + json.dumps(plain(regressions), ensure_ascii=False))
            if history:
                write_json(history / 'result.json', {'accepted': True, 'stage': 'regression_passed',
                                                    'before': [p['summary'] for p in before],
                                                    'after': [p['summary'] for p in after],
                                                    'rules_sha256': {p.name: sha256(p) for p in args.rules.glob('*.json')}})
        except Exception as exc:
            rollback_errors = _restore_rules(args.rules, original) if original else []
            if history:
                result_path = history / 'result.json'
                previous = json.loads(result_path.read_text(encoding='utf-8')) if result_path.is_file() else {}
                rejection = {**previous, 'accepted': False, 'error': str(exc)}
                if original:
                    rejection.update(stage='regression', rolled_back=not rollback_errors,
                                     live_rules_unchanged=not rollback_errors, rollback_errors=rollback_errors)
                write_json(result_path, rejection)
            if rollback_errors:
                raise RuntimeError('规则验收失败且部分回滚失败：' + json.dumps(rollback_errors, ensure_ascii=False)) from exc
            raise
        summary = {'all_balanced': bool(after) and all(p['summary']['all_balanced'] for p in after),
                   'sample_count': len(after), 'samples': [p['summary'] for p in after],
                   'source_code_sha256': {str(p.relative_to(PROJECT)): sha256(p) for p in sorted((PROJECT/'src').glob('*.py'))},
                   'evaluation_script_sha256': sha256(__file__)}
        write_json(args.output / 'evaluation_summary.json', summary)
        print(json.dumps(plain(summary), ensure_ascii=False, indent=2))
        return 0 if summary['all_balanced'] else 2
    except Exception as exc:
        rejection = {'all_balanced': False, 'error_type': type(exc).__name__, 'error': str(exc)}
        if hasattr(exc, 'registration'):
            rejection['input_registration'] = exc.registration
        write_json(args.output / 'evaluation_summary.json', rejection)
        print(json.dumps(plain(rejection), ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
