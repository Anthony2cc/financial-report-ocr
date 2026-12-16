"""Bounded orientation retries for structurally collapsed OCR tables.

Only the OCR input is rotated. Original PDFs and all raw OCR attempts remain
available, and table rectangles are mapped back to the original display page.
"""
from __future__ import annotations

import json
import hashlib
import math
import os
from pathlib import Path
import shutil
import tempfile

import fitz
from bs4 import BeautifulSoup
from .cancellation import check_cancelled
from .pymupdf_lock import open_document, pymupdf_locked


_RETRY_INPUT_VERSION = 1


def collapsed_table_pages(layout_path):
    from .supplement_filter import filter_cash_composition_rows
    if not layout_path:
        return []
    try:
        layout = json.loads(Path(layout_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(layout, dict):
        return []
    damaged = set()

    def htmls(node):
        if isinstance(node, dict):
            if isinstance(node.get("html"), str):
                yield node["html"]
            for value in node.values():
                yield from htmls(value)
        elif isinstance(node, list):
            for value in node:
                yield from htmls(value)

    for page in layout.get("pdf_info", []):
        for html in htmls(page.get("preproc_blocks", [])):
            table = BeautifulSoup(html, "html.parser")
            rows, cells = table.find_all("tr"), table.find_all(["td", "th"])
            if len(rows) < 15 or not cells:
                continue
            raw_rows = [[cell.get_text(' ', strip=True) for cell in row.find_all(['td', 'th'], recursive=False)]
                        for row in rows]
            if filter_cash_composition_rows(raw_rows).pure_composition:
                continue
            empty_ratio = sum(not c.get_text(strip=True) for c in cells) / len(cells)
            for cell in cells:
                try:
                    down, across = int(cell.get("rowspan", 1)), int(cell.get("colspan", 1))
                except (ValueError, TypeError):
                    continue
                if down >= max(12, len(rows) // 2) and across >= 4 and empty_ratio > .65:
                    damaged.add(int(page["page_idx"]) + 1)
    return sorted(damaged)


@pymupdf_locked
def restore_source_coordinates(blocks, manifest):
    """Restore rectangles after read-order sorting, before cell references exist."""
    transforms = manifest.get("ocr_page_rotations", {})
    for block in blocks:
        source = block.source
        transform = transforms.get(str(source.sub_pdf_page_no))
        if not transform or not source.bbox:
            continue
        angle = transform["clockwise_degrees"]
        width, height = transform["original_width"], transform["original_height"]
        box = list(source.bbox)
        if source.bbox_coordinate_system in ("normalized", "normalized_0_1"):
            rw, rh = (height, width) if angle in (90, 270) else (width, height)
            crop = transform.get('rotated_crop')
            if crop:
                rw, rh = crop[2] - crop[0], crop[3] - crop[1]
            rw, rh = transform.get('retry_width', rw), transform.get('retry_height', rh)
            box = [box[0] * rw, box[1] * rh, box[2] * rw, box[3] * rh]
        elif source.bbox_coordinate_system != "pdf_points":
            # Unknown coordinate systems must never be used for a false crop.
            source.bbox = None
            source.bbox_coordinate_system = None
            continue
        crop = transform.get("rotated_crop")
        if transform.get('deskew_degrees'):
            origin = transform['render_origin']
            rect = fitz.Rect(box[0] + origin[0], box[1] + origin[1],
                             box[2] + origin[0], box[3] + origin[1])
            box = list(rect * ~fitz.Matrix(1, 1).prerotate(transform['deskew_degrees']))
        elif crop:
            box = [box[0] + crop[0], box[1] + crop[1], box[2] + crop[0], box[3] + crop[1]]
        x0, y0, x1, y1 = box
        if angle == 90:
            box = [y0, height - x1, y1, height - x0]
        elif angle == 270:
            box = [width - y1, x0, width - y0, x1]
        elif angle == 180:
            box = [width - x1, height - y1, width - x0, height - y0]
        source.bbox = box
        source.bbox_coordinate_system = "pdf_points"
        source.provenance += ":rotation_restored"


def _tables(page):
    def descend(value):
        if isinstance(value, dict):
            if isinstance(value.get('html'), str):
                yield value['html']
            for child in value.values():
                yield from descend(child)
        elif isinstance(value, list):
            for child in value:
                yield from descend(child)
    return list(descend(page.get('preproc_blocks', [])))


def _usable_table(html, kinds):
    """A retry must recover distinguishable source columns, not just digits."""
    from .md_parser import Block, _parse_table
    from .schema import AmountUnit, Scope, SourceLocation, StatementKind
    text = BeautifulSoup(html, 'html.parser').get_text(' ')
    for kind in kinds:
        fragment = _parse_table(Block(text, SourceLocation(), html), StatementKind(kind),
                                Scope.STANDALONE, '', AmountUnit.YUAN, '元', 1)
        if not fragment or not fragment.rows or not fragment.columns:
            continue
        active = [c for c in fragment.columns if any(
            cell.column_identifier == c.identifier and cell.raw_text.strip()
            for row in fragment.rows for cell in row.cells)]
        if active and any(cell.value is not None for row in fragment.rows for cell in row.cells):
            return True
    return False


def _table_signatures(htmls, kinds):
    """Inventory independently usable fragments before replacing a page."""
    from .md_parser import Block, _parse_table
    from .schema import AmountUnit, Scope, SourceLocation, StatementKind
    from .periods import period_key
    signatures = set()
    for html in htmls:
        if not _usable_table(html, kinds):
            continue
        text = BeautifulSoup(html, 'html.parser').get_text(' ')
        for kind in kinds:
            fragment = _parse_table(Block(text, SourceLocation(), html), StatementKind(kind),
                                    Scope.STANDALONE, '', AmountUnit.YUAN, '元', 1)
            if fragment and fragment.rows:
                periods = frozenset((c.period_role, period_key(c.period)) for c in fragment.columns)
                # Financial row labels identify the original table's retained
                # content. A partial candidate cannot replace a complete table.
                subjects = frozenset(r.subject_normalized for r in fragment.rows)
                signatures.add((kind, periods, subjects))
    return signatures


def _scan_skew(page, clip):
    """Estimate small ruled-table skew from dark-pixel horizontal alignment."""
    import math
    from collections import Counter
    scale = min(1.5, 1100 / max(clip.width, clip.height))
    pixels = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=clip,
                            colorspace=fitz.csGRAY, alpha=False)
    data, width, height = pixels.samples, pixels.width, pixels.height
    points = [(x, y) for y in range(0, height, 2) for x in range(0, width, 2)
              if data[y * width + x] < 190]
    if len(points) < 1000:
        return 0
    scores = {}
    for step in range(-25, 26):
        slope = math.tan(math.radians(step / 10))
        counts = Counter(round(y - slope * x) for x, y in points)
        scores[step] = sum(n * n for n in counts.values())
    best = max(scores, key=scores.get)
    return -best / 10 if abs(best) >= 2 and scores[best] > scores[0] * 1.12 else 0


def _retry_subset(source, destination, page_numbers, angle, layout, crop, deskew=False):
    transforms = {}
    with open_document(source) as document, open_document() as target:
        for number in page_numbers:
            check_cancelled()
            page = document[number - 1]
            width, height = page.rect.width, page.rect.height
            old_rotation = page.rotation
            page.set_rotation((old_rotation + angle) % 360)
            clip = page.rect
            if crop:
                info = next((p for p in layout['pdf_info'] if p['page_idx'] == number - 1), {})
                bounds = [b['bbox'] for b in info.get('preproc_blocks', [])
                          if b.get('type') == 'table' and b.get('bbox')]
                if bounds:
                    old = fitz.Rect(bounds[0])
                    for bbox in bounds[1:]:
                        old |= fitz.Rect(bbox)
                    lw, lh = info.get('page_size', [width, height])
                    old = fitz.Rect(old.x0 * width / lw, old.y0 * height / lh,
                                    old.x1 * width / lw, old.y1 * height / lh)
                    if angle == 90:
                        rect = fitz.Rect(height - old.y1, old.x0, height - old.y0, old.x1)
                    else:
                        rect = fitz.Rect(old.y0, width - old.x1, old.y1, width - old.x0)
                    clip = fitz.Rect(rect.x0 - 14, rect.y0 - 14, rect.x1 + 14, rect.y1 + 14) & page.rect
            correction = _scan_skew(page, clip) if deskew else 0
            pixels = page.get_pixmap(matrix=fitz.Matrix(4, 4).prerotate(correction), clip=clip, alpha=False)
            out = target.new_page(width=pixels.width / 4 if correction else clip.width,
                                  height=pixels.height / 4 if correction else clip.height)
            out.insert_image(out.rect, stream=pixels.tobytes('png'))
            transforms[str(number)] = {'clockwise_degrees': angle, 'original_width': width,
                                       'original_height': height, 'rotated_crop': list(clip),
                                       'deskew_degrees': correction, 'render_origin': [pixels.x / 4, pixels.y / 4],
                                       'retry_width': out.rect.width, 'retry_height': out.rect.height}
        target.save(destination, garbage=4, deflate=True, no_new_id=True)
    return transforms


def _retry_transforms_valid(source, retry_pdf, mappings, pages, angle, deskew):
    """Check cached geometry against both physical PDFs before reusing it."""
    if not isinstance(mappings, dict) or set(mappings) != {str(p) for p in pages}:
        return False
    with open_document(source) as original, open_document(retry_pdf) as retry:
        if retry.page_count != len(pages):
            return False
        for index, number in enumerate(pages):
            mapping = mappings[str(number)]
            rect, output = original[number - 1].rect, retry[index]
            if (mapping['clockwise_degrees'] != angle or output.rotation != 0
                    or mapping['original_width'] != rect.width or mapping['original_height'] != rect.height):
                return False
            crop, origin = mapping['rotated_crop'], mapping['render_origin']
            correction = mapping['deskew_degrees']
            width, height = mapping['retry_width'], mapping['retry_height']
            if (len(crop) != 4 or len(origin) != 2
                    or not all(isinstance(v, (int, float)) and math.isfinite(v)
                               for v in [*crop, *origin, correction, width, height])
                    or width <= 0 or height <= 0 or abs(correction) > 2.5
                    or not deskew and correction != 0):
                return False
            rw, rh = (rect.height, rect.width) if angle in (90, 270) else (rect.width, rect.height)
            if not (0 <= crop[0] < crop[2] <= rw and 0 <= crop[1] < crop[3] <= rh):
                return False
            if abs(output.rect.width - width) > .01 or abs(output.rect.height - height) > .01:
                return False
            rendered = (fitz.Rect(crop) * fitz.Matrix(4, 4).prerotate(correction)).irect
            if (abs(origin[0] - rendered.x0 / 4) > .25
                    or abs(origin[1] - rendered.y0 / 4) > .25):
                return False
            if correction and (abs(width - rendered.width / 4) > .25
                               or abs(height - rendered.height / 4) > .25):
                return False
            if not correction and (abs(width - (crop[2] - crop[0])) > .01
                                   or abs(height - (crop[3] - crop[1])) > .01):
                return False
    return True


def _retry_input(client, source, destination, pages, angle, layout, crop, deskew,
                 *, identity, model):
    """Cache only rendered inputs; OCR integrity/structure gates still run.

    The cache is inside the client's configured cache root, so the web worker's
    isolated cache for a forced OCR rerun also isolates these generated inputs.
    """
    from .mineru_client import file_sha256, _write_json
    if not hasattr(client, 'cache_dir') or not hasattr(client, '_lock'):
        return _retry_subset(source, destination, pages, angle, layout, crop, deskew), False
    options = dict(client.options)
    if model:
        options['model_version'] = model
    key = dict(identity, pages=list(pages), angle=angle, crop=crop, deskew=deskew,
               model_options=options, algorithm_version=_RETRY_INPUT_VERSION,
               renderer_version=fitz.VersionBind)
    encoded = json.dumps(key, sort_keys=True, ensure_ascii=False).encode('utf-8')
    directory = Path(client.cache_dir) / 'retry_inputs' / hashlib.sha256(encoded).hexdigest()
    cached_pdf, metadata = directory / 'input.pdf', directory / 'input.json'
    with client._lock(directory):
        try:
            saved = json.loads(metadata.read_text(encoding='utf-8'))
            mappings = saved['transforms']
            mapping_digest = hashlib.sha256(json.dumps(mappings, sort_keys=True).encode()).hexdigest()
            if (saved['key'] == key and file_sha256(cached_pdf) == saved['pdf_sha256']
                    and saved['transforms_sha256'] == mapping_digest
                    and _retry_transforms_valid(source, cached_pdf, mappings, pages, angle, deskew)):
                shutil.copyfile(cached_pdf, destination)
                return mappings, True
        except (OSError, ValueError, KeyError, TypeError, IndexError, RuntimeError):
            pass  # A damaged or stale input is regenerated, never trusted.
        with tempfile.TemporaryDirectory(prefix='render-', dir=directory) as temporary:
            generated = Path(temporary) / 'input.pdf'
            mappings = _retry_subset(source, generated, pages, angle, layout, crop, deskew)
            digest = file_sha256(generated)
            os.replace(generated, cached_pdf)
        _write_json(metadata, {'key': key, 'pdf_sha256': digest, 'transforms': mappings,
            'transforms_sha256': hashlib.sha256(json.dumps(mappings, sort_keys=True).encode()).hexdigest()})
        shutil.copyfile(cached_pdf, destination)
        return mappings, False


def recover_tables(client, extraction, selection, output):
    """Replace only structurally recovered pages, never re-OCR good pages.

    Page indices in the derived bundle stay aligned with the original selected
    PDF. Each replacement records the exact retry PDF, raw result and transform.
    """
    from copy import deepcopy
    from dataclasses import replace
    import logging
    import re
    from .mineru_client import MinerUError
    from .mineru_client import file_sha256

    damaged = collapsed_table_pages(extraction.layout_path)
    attempts = [{'pdf_sha256': extraction.pdf_sha256, 'markdown_path': str(extraction.markdown_path),
                 'layout_path': str(extraction.layout_path), 'collapsed_pages': damaged}]
    if not damaged:
        return extraction, attempts, {}
    notify = getattr(client, 'progress', logging.info)
    notify("发现表格结构识别损坏，将只重试对应页面")
    original_layout = json.loads(Path(extraction.layout_path).read_text(encoding='utf-8'))
    layout = deepcopy(original_layout)
    try:
        content = json.loads(Path(extraction.content_list_path).read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError) as exc:
        attempts[0]['recovery_note'] = '缺少可合并的页面明细，保留初始识别结果。'
        return extraction, attempts, {}
    if not isinstance(content, list):
        attempts[0]['recovery_note'] = '当前 content_list 使用嵌套布局，保留初始 OCR。'
        return extraction, attempts, {}
    retry_dir = Path(output) / 'ocr_attempts'
    retry_dir.mkdir(parents=True, exist_ok=True)
    pending, transforms, hits = damaged[:], {}, []
    identity = {'source_pdf_sha256': file_sha256(selection.merged_pdf_path),
                'layout_sha256': file_sha256(extraction.layout_path),
                'selection': {k: v for k, v in getattr(selection, 'manifest', {}).items()
                              if k not in ('ocr_attempts', 'ocr_page_rotations')},
                'page_map': getattr(selection, 'page_map', {}),
                'renderer_code_sha256': file_sha256(__file__)}
    # The alternate official OCR model avoids repeating the same VLM table
    # generation failure. Both models retain separate raw cache entries.
    retries = ((90, False, None, False), (90, True, None, True), (270, False, None, False),
               (90, True, 'pipeline', False), (270, True, 'pipeline', False))
    for ordinal, (angle, crop, model, deskew) in enumerate(retries, 1):
        check_cancelled()
        if not pending:
            break
        retry_pdf = retry_dir / ('retry_%02d.pdf' % ordinal)
        physical_pages = ', '.join(str(selection.page_map[str(page)]) for page in pending)
        notify(f"表格恢复第 {ordinal} / {len(retries)} 次：准备原 PDF 物理页 {physical_pages} 的识别副本")
        logging.info('Retrying collapsed tables on selected pages %s (%s degrees, crop=%s).', pending, angle, crop)
        record = {'input_pdf': str(retry_pdf.resolve()), 'selected_pages': pending[:],
                  'clockwise_degrees': angle, 'table_crop': crop,
                  'deskew': deskew,
                  'model_version': model or getattr(client, 'options', {}).get('model_version', 'vlm')}
        try:
            mappings, input_cache_hit = _retry_input(client, selection.merged_pdf_path, retry_pdf,
                pending, angle, original_layout, crop, deskew, identity=identity, model=model)
            record['input_cache_hit'] = input_cache_hit
            retry_client = client.with_model(model) if model else client
            candidate = retry_client.parse(retry_pdf)
            candidate_layout = json.loads(Path(candidate.layout_path).read_text(encoding='utf-8'))
            candidate_content = json.loads(Path(candidate.content_list_path).read_text(encoding='utf-8'))
        except (MinerUError, OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            check_cancelled()
            record['error'] = str(exc)
            attempts.append(record)
            continue
        hits.append(candidate.cache_hit)
        if (not isinstance(candidate_layout, dict) or not isinstance(candidate_layout.get('pdf_info'), list)
                or not isinstance(candidate_content, list)):
            record['error'] = 'Retry response lacks page-local layout/content.'
            attempts.append(record)
            continue
        bad = collapsed_table_pages(candidate.layout_path)
        record.update(pdf_sha256=candidate.pdf_sha256, markdown_path=str(candidate.markdown_path),
                      layout_path=str(candidate.layout_path), collapsed_pages=bad, accepted_pages=[])
        remaining = []
        for local, original in enumerate(pending, 1):
            info = next((p for p in candidate_layout['pdf_info'] if p['page_idx'] == local - 1), None)
            tables = _tables(info) if info else []
            kinds = {s['kind'] for s in getattr(selection, 'manifest', {}).get('statements', [])
                     if int(selection.page_map[str(original)]) in s.get('core_pages', [])}
            kinds = kinds or {'equity_changes', 'balance_sheet', 'income_statement', 'cash_flow', 'cash_flow_supplement'}
            has_financial_grid = any(_usable_table(t, kinds) for t in tables)
            original_page = next((p for p in original_layout['pdf_info'] if p['page_idx'] == original - 1), {})
            prior_signatures = _table_signatures(_tables(original_page), kinds)
            candidate_signatures = _table_signatures(tables, kinds)
            preserves_existing = all(any(k == ck and periods == cp and subjects <= cs
                                         for ck, cp, cs in candidate_signatures)
                                     for k, periods, subjects in prior_signatures)
            if local in bad or not has_financial_grid or not preserves_existing:
                remaining.append(original)
                continue
            info = deepcopy(info)
            info['page_idx'] = original - 1
            layout['pdf_info'] = [info if p['page_idx'] == original - 1 else p for p in layout['pdf_info']]
            content = [c for c in content if c.get('page_idx') != original - 1]
            content.extend(dict(c, page_idx=original - 1) for c in candidate_content if c.get('page_idx') == local - 1)
            transforms[str(original)] = mappings[str(original)]
            record['accepted_pages'].append(original)
        attempts.append(record)
        pending = remaining
    if not transforms:
        notify("表格恢复结束，未取得可确认的替换结果，保留初始识别结果进行结构检查")
        return extraction, attempts, {}
    notify(f"表格恢复结束，已恢复 {len(transforms)} 页；继续解析报表")
    derived = retry_dir / 'recovered'
    derived.mkdir(parents=True, exist_ok=True)
    content.sort(key=lambda c: c.get('page_idx', -1))
    layout_path, content_path, markdown_path = [derived / name for name in ('layout.json', 'content_list.json', 'full.md')]
    layout_path.write_text(json.dumps(layout, ensure_ascii=False), encoding='utf-8')
    content_path.write_text(json.dumps(content, ensure_ascii=False), encoding='utf-8')
    # Use physical-page tables, not the service's potentially merged tables.
    lines = []
    for page in layout['pdf_info']:
        index = page['page_idx']
        lines.extend(str(c['text']) for c in content if c.get('page_idx') == index and c.get('type') != 'table' and c.get('text'))
        lines.extend(_tables(page))
    markdown_path.write_text('\n\n'.join(lines), encoding='utf-8')
    from .mineru_client import file_sha256
    manifest_path = derived / 'recovery_manifest.json'
    manifest_path.write_text(json.dumps({
        'original_selected_pdf_sha256': extraction.pdf_sha256,
        'original_layout_path': str(extraction.layout_path),
        'original_layout_sha256': file_sha256(extraction.layout_path),
        'replaced_pages': sorted(map(int, transforms)),
        'transforms': transforms, 'attempts': attempts,
        'derived_artifact_sha256': {p.name: file_sha256(p) for p in (layout_path, content_path, markdown_path)},
    }, ensure_ascii=False, indent=2), encoding='utf-8')
    return replace(extraction, layout_path=layout_path.resolve(), content_list_path=content_path.resolve(),
                   markdown_path=markdown_path.resolve(), cache_hit=extraction.cache_hit and all(hits)), attempts, transforms
