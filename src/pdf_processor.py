"""Select financial statement pages while preserving original physical page numbers.

All public page numbers are one based. Buffer pages protect extraction continuity,
core pages seed logical tables; buffered pages may become confirmed continuations
after OCR validates adjacency, scope, column semantics and table boundaries.
The probe callback is deliberately independent of any paid OCR service.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from collections import Counter
import json
from pathlib import Path
import re
from typing import Any, Callable, Mapping
from .expectations import derive_expectations, single_scope_mode
from .mineru_client import file_sha256
from .table_structure import generic_text_continuation
from .cancellation import check_cancelled

import fitz
from .pymupdf_lock import open_document

KINDS = ("balance_sheet", "income_statement", "cash_flow", "equity_changes", "cash_flow_supplement")
SCOPES = ("consolidated", "parent", "standalone")
EQUITY_TITLE = (r"(?:所有者权益(?:[(〈《](?:或)?股东权益[)〉》])?|"
                r"股东权益(?:[(〈《](?:或)?所有者权益[)〉》])?)(?:变动|增减变动)表")
TITLE_PATTERNS = {
    "balance_sheet": re.compile(r"资产负债表"),
    "income_statement": re.compile(r"(?:利润表|损益表)"),
    "cash_flow": re.compile(r"现金流量表(?!补充|附加)"),
    "equity_changes": re.compile(EQUITY_TITLE),
    "cash_flow_supplement": re.compile(r"现金流量表补充资料|将净利润调节为经营活动现金流量|净利润调节为经营活动现金流量|间接法"),
}
ROW_MARKERS = {
    "balance_sheet": ("货币资金", "流动资产", "流动负债", "资产总计", "负债和所有者权益"),
    "income_statement": ("营业收入", "营业利润", "利润总额", "净利润", "每股收益"),
    "cash_flow": ("经营活动", "投资活动", "筹资活动", "现金及现金等价物"),
    "equity_changes": ("实收资本", "股本", "资本公积", "未分配利润", "本年期末余额", "本期增减变动"),
    "cash_flow_supplement": (
        "净利润", "资产减值准备", "固定资产折旧", "经营性应收", "经营活动产生的现金流量净额",
        "现金的期末余额", "现金的期初余额", "现金等价物的期末余额", "现金等价物的期初余额",
        "现金及现金等价物净增加额", "不涉及现金收支",
    ),
}
Probe = Callable[[fitz.Page, int], str]


class PDFSelectionError(ValueError):
    """Invalid physical pages or insufficient detection evidence."""


@dataclass
class StatementSelection:
    kind: str
    scope: str
    core_pages: list[int]
    buffered_pages: list[int] = field(default_factory=list)
    source: str = "text"
    confidence: str = "high"


@dataclass
class PDFInspection:
    source_pdf: str
    total_pages: int
    statements: list[StatementSelection]
    text_page_count: int
    probed_pages: list[int]
    needs_probe_pages: list[int]
    warnings: list[str]
    page_texts: list[str] = field(repr=False)


@dataclass
class PDFSelection:
    merged_pdf_path: Path
    page_map_path: Path
    selection_path: Path
    page_map: dict[str, int]
    manifest: dict[str, Any]


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text or "").replace("（", "(").replace("）", ")")


def _scope(text: str, default: str = "standalone") -> str:
    value = _compact(text)
    statement_name = r"(?:资产负债表|利润表|损益表|现金流量表|" + EQUITY_TITLE + r")"
    # A nearby matrix header "归属于母公司" must not override the scope of
    # an explicit "合并所有者权益变动表" title in OCR line pairs.
    if re.search(r"合并" + statement_name, value):
        return "consolidated"
    if re.search(r"母公司" + statement_name, value):
        return "parent"
    if "母公司" in value or "公司单体" in value or "单体" in value:
        return "parent" if default != "standalone" or "母公司" in value else "standalone"
    if "合并" in value or "集团" in value and "报表" in value:
        return "consolidated"
    return default


def _is_notes_start(text: str) -> bool:
    # A table's own "附注" column is not a section boundary.
    lines = [_compact(line) for line in text.splitlines()[:12]]
    return any(re.search(r"财务报表附注|财务报告附注|重要会计政策|公司基本情况|母公司财务报表主要项目", line) for line in lines)


def _title_hits(text: str) -> list[tuple[str, str]]:
    hits: list[tuple[str, str]] = []
    # Titles may be split by OCR across lines, so also examine short line pairs.
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    # Rotated wide equity matrices can put their visual title near the end of
    # OCR reading order. Search every short line, then exclude notes separately.
    short_lines = lines
    candidates = short_lines + ["".join(short_lines[index:index + count]) for count in (2, 3, 4) for index in range(len(short_lines) - count + 1) if len("".join(short_lines[index:index + count])) < 55]
    for line in candidates:
        compact = _compact(line)
        # Audit opinions, indexes and narrative paragraphs mention every table.
        if len(compact) > 70 or re.search(r"包括|以及|审计了|审计报告|财务报表附注|见附注|目录|\.{3,}|…", compact):
            continue
        for kind, pattern in TITLE_PATTERNS.items():
            match = pattern.search(compact)
            if not match:
                continue
            if kind == "cash_flow" and "补充资料" in compact:
                continue
            # A title with a trailing printed-page number is likely a TOC row.
            if re.search(r"表[.·\-]{2,}\d+$", compact):
                continue
            item = (kind, compact)
            if item not in hits:
                hits.append(item)
    # Supplement keywords may be in the middle of a notes page.
    compact_all = _compact(text)
    if TITLE_PATTERNS["cash_flow_supplement"].search(compact_all):
        if not any(kind == "cash_flow_supplement" for kind, _ in hits):
            match = TITLE_PATTERNS["cash_flow_supplement"].search(compact_all)
            assert match is not None
            hits.append(("cash_flow_supplement", compact_all[max(0, match.start() - 25):match.end() + 15]))
    return hits


def _table_evidence(text: str, kind: str, *, allow_dense: bool = True) -> bool:
    compact = _compact(text)
    markers = sum(marker in compact for marker in ROW_MARKERS[kind])
    values = len(re.findall(r"(?:\d{1,3}(?:[,，]\d{3})+|\d+)\.\d{2}", text))
    # Scan probing can recognize titles and row labels without recognizing digits.
    return markers >= 2 or markers >= 1 and values >= 3 or allow_dense and kind != "cash_flow_supplement" and values >= 8


def inspect_pdf(input_pdf: str | Path, probe: Probe | None = None) -> PDFInspection:
    """Find likely core statement ranges without writing or uploading the PDF.

    ``probe(page, physical_page_no)`` may implement low resolution local OCR. It
    is only invoked where fewer than 60 non-whitespace text characters exist.
    The caller owns OCR caching, timeouts and licensing.
    """
    source = Path(input_pdf).resolve()
    texts: list[str] = []
    probed: list[int] = []
    missing_text: list[int] = []
    warnings: list[str] = []
    native_text_count = 0
    with open_document(source) as doc:
        if doc.needs_pass:
            raise PDFSelectionError("PDF 已加密，请先提供可读取的解密副本。")
        for index, page in enumerate(doc):
            check_cancelled()
            text = page.get_text("text", sort=True)
            # Page numbers and recognized digits alone do not constitute a
            # usable Chinese text layer for title detection.
            meaningful = len(_compact(text)) >= 60 and len(re.findall(r"[\u3400-\u9fffA-Za-z]", text)) >= 20
            if meaningful:
                native_text_count += 1
            elif probe is not None:
                try:
                    extra = probe(page, index + 1)
                except Exception as exc:
                    warnings.append(f"原 PDF 第 {index + 1} 页的快速检查未完成，已跳过该页检查")
                    extra = ""
                if extra and extra.strip():
                    text = text + "\n" + extra
                    probed.append(index + 1)
                else:
                    missing_text.append(index + 1)
            else:
                missing_text.append(index + 1)
            texts.append(text)
        toc = doc.get_toc()

    page_hits = [_title_hits(text) for text in texts]
    main_titles = [title for text, candidates in zip(texts, page_hits) if not _is_notes_start(text) for kind, title in candidates if kind != "cash_flow_supplement"]
    has_consolidated = any("合并" in title for title in main_titles)
    has_parent = any("母公司" in title for title in main_titles)
    audit_context = _compact("\n".join(texts[:5]))
    if not has_consolidated and not has_parent:
        has_parent = bool(re.search(r"母公司(?:个别)?财务报表", audit_context))
        has_consolidated = not has_parent and "合并财务报表" in audit_context
    default_scope = "consolidated" if has_consolidated else "parent" if has_parent else "standalone"
    hits: dict[tuple[str, str], list[int]] = {}
    sources: dict[tuple[str, str, int], str] = {}
    note_scope = default_scope
    for pno, (text, candidates) in enumerate(zip(texts, page_hits), 1):
        compact = _compact(text)
        scope_headers = [_compact(line) for line in text.splitlines() if len(_compact(line)) < 65]
        if any(re.search(r"^(?:[一二三四五六七八九十百零\d]+[、.．]|[（(][一二三四五六七八九十百零\d]+[）)])?母公司(?:主要)?(?:财务|会计)报表(?:的)?(?:主要)?(?:项目|附注)", line) for line in scope_headers):
            note_scope = "parent"
        # Only the notes scope is persistent; mother-company primary statements
        # precede consolidated notes and must not change notes' default scope.
        for kind, title in candidates:
            if kind != "cash_flow_supplement" and _is_notes_start(text):
                continue
            if not _table_evidence(text, kind):
                continue
            scope = _scope(title, note_scope if kind == "cash_flow_supplement" else default_scope)
            key = (scope, kind)
            hits.setdefault(key, []).append(pno)
            sources[(scope, kind, pno)] = "probe" if pno in probed else "text"

    # Outlines are destination hints, not proof. Retain lower confidence only if
    # no textual/probe evidence exists for the corresponding scope and statement.
    for _level, title, pno in toc:
        if not 1 <= pno <= len(texts):
            continue
        for kind, _ in _title_hits(title):
            if kind != "cash_flow_supplement" and _is_notes_start(texts[pno - 1]):
                continue
            if kind != "cash_flow_supplement" and len(_compact(title)) > 45:
                continue
            destination = texts[pno - 1]
            # Some PDF generators point every outline entry at the cover.
            # A readable destination must contain table evidence; an outline
            # may still serve as a low-confidence hint for an unreadable scan.
            if len(_compact(destination)) >= 60 and not _table_evidence(destination, kind):
                continue
            scope = _scope(title, default_scope)
            key = (scope, kind)
            if key not in hits:
                hits[key] = [pno]
                sources[(scope, kind, pno)] = "outline"

    # Printed TOCs often survive as text while every primary table is an image.
    # Translate their printed page labels only after two detected statements
    # independently establish the same physical-minus-printed offset.
    contents: list[tuple[str, str, int, int]] = []
    for text in texts[:10]:
        if "目录" not in _compact(text[:200]):
            continue
        for line in text.splitlines():
            value = _compact(line)
            for kind, pattern in TITLE_PATTERNS.items():
                if kind == "cash_flow_supplement":
                    continue
                match = pattern.search(value)
                page_label = re.fullmatch(r"(\d+)(?:[-—–~～](\d+))?", value[match.end():]) if match else None
                if page_label:
                    first = int(page_label[1])
                    last = int(page_label[2] or first)
                    contents.append((_scope(value[:match.end()], default_scope), kind, first, last))
    offsets: list[int] = []
    for scope, kind, first, _last in contents:
        existing = hits.get((scope, kind))
        if existing:
            offsets.append(min(existing) - first)
    if offsets:
        common = Counter(offsets).most_common()
        if common[0][1] >= 2 and (len(common) == 1 or common[0][1] > common[1][1]):
            offset = common[0][0]
            for scope, kind, first, last in contents:
                physical = list(range(first + offset, last + offset + 1))
                if not physical or min(physical) < 1 or max(physical) > len(texts) or any(_is_notes_start(texts[n - 1]) for n in physical):
                    continue
                key = (scope, kind)
                if key not in hits:
                    hits[key] = physical
                    for n in physical:
                        sources[(scope, kind, n)] = "contents"

    selections: list[StatementSelection] = []
    for (scope, kind), candidates in hits.items():
        candidates = sorted(set(candidates))
        if kind == "cash_flow_supplement":
            # Allow multiple supplement sections for the same scope; only pages
            # containing reconciliation rows extend the core, not other notes.
            core: set[int] = set()
            for start in candidates:
                core.add(start)
                for nxt in range(start + 1, min(len(texts), start + 2) + 1):
                    next_hits = page_hits[nxt - 1]
                    if any(k != kind for k, _ in next_hits):
                        break
                    if _table_evidence(texts[nxt - 1], kind) or generic_text_continuation(texts[nxt - 2], texts[nxt - 1], kind):
                        core.add(nxt)
                    else:
                        break
            selections.append(StatementSelection(kind, scope, sorted(core), source=sources[(scope, kind, candidates[0])]))
            continue
        # The first dense table is the primary statement. Later note disclosures
        # with matching names must not be used as another statement.
        start = candidates[0]
        core = [start]
        for nxt in range(start + 1, min(len(texts), start + 7) + 1):
            text = texts[nxt - 1]
            next_hits = page_hits[nxt - 1]
            if _is_notes_start(text):
                break
            if any(nxt in other_pages for other_key, other_pages in hits.items() if other_key != (scope, kind)):
                break
            different = [(k, t) for k, t in next_hits if k != kind or _scope(t, default_scope) != scope]
            if different:
                break
            if nxt in candidates or _table_evidence(text, kind, allow_dense=False) or generic_text_continuation(texts[nxt - 2], text, kind):
                core.append(nxt)
            else:
                break
        source_method = sources[(scope, kind, start)]
        selections.append(StatementSelection(kind, scope, core, source=source_method, confidence="medium" if source_method in ("outline", "contents") else "high"))

    if missing_text:
        warnings.append(f"{len(missing_text)} 页缺少足够文本；需要手工页码或轻量 probe 才能保证扫描页被定位。")
    selections.sort(key=lambda item: (min(item.core_pages), item.scope, item.kind))
    return PDFInspection(str(source), len(texts), selections, native_text_count, probed, missing_text, warnings, texts)


def _parse_pages(spec: Any, total_pages: int) -> list[int]:
    if spec is None or spec == "" or spec == []:
        return []
    pages: set[int] = set()

    def add(value: Any) -> None:
        if isinstance(value, bool):
            raise PDFSelectionError("物理页码不能是布尔值。")
        if isinstance(value, int):
            if value < 1 or value > total_pages:
                raise PDFSelectionError(f"物理页码必须位于 1-{total_pages}，实际收到 {value}。")
            pages.add(value)
        elif isinstance(value, str):
            for part in re.split(r"[,，;；]", value):
                part = part.strip()
                if not part:
                    continue
                if re.fullmatch(r"\d+", part):
                    pages.add(int(part))
                else:
                    match = re.fullmatch(r"(\d+)\s*[-~～:]\s*(\d+)", part)
                    if not match:
                        raise PDFSelectionError(f"无法识别物理页码范围：{part!r}")
                    first, last = map(int, match.groups())
                    if first > last:
                        raise PDFSelectionError(f"起始页不能大于结束页：{part!r}")
                    if first < 1 or last > total_pages:
                        raise PDFSelectionError(f"物理页码必须位于 1-{total_pages}，实际收到 {part!r}。")
                    pages.update(range(first, last + 1))
        elif isinstance(value, Mapping):
            if "pages" in value:
                add(value["pages"])
            elif "start" in value and "end" in value:
                add(f"{value['start']}-{value['end']}")
            else:
                raise PDFSelectionError("范围对象需要 pages 或 start/end。")
        elif isinstance(value, (list, tuple)):
            if len(value) == 2 and all(isinstance(n, int) and not isinstance(n, bool) for n in value):
                add(f"{value[0]}-{value[1]}")
            else:
                for sub in value:
                    add(sub)
        else:
            raise PDFSelectionError(f"不支持的页码配置类型：{type(value).__name__}")

    add(spec)
    if not pages or min(pages) < 1 or max(pages) > total_pages:
        raise PDFSelectionError(f"物理页码必须位于 1-{total_pages}，实际收到 {sorted(pages)}。")
    return sorted(pages)


def _config_statements(config: Mapping[str, Any] | None, total: int) -> dict[tuple[str, str], list[int]]:
    result: dict[tuple[str, str], list[int]] = {}
    if not config:
        return result
    for scope, values in config.items():
        if scope in ("audit_pages", "statements", "expected_scopes", "expected_statements",
                     "require_cash_flow_supplement", "no_cash_flow_supplement_scopes",
                     "main_pages", "individual_scope", "single_scope", "auto_main_pages", "auto_statements"):
            continue
        if "." in scope:
            scope, kind = scope.split(".", 1)
            values = {kind: values}
        if scope not in SCOPES or not isinstance(values, Mapping):
            raise PDFSelectionError(f"未知报表口径或配置结构：{scope!r}")
        for kind, spec in values.items():
            if kind not in KINDS:
                raise PDFSelectionError(f"未知报表类型：{kind!r}")
            result[(scope, kind)] = _parse_pages(spec, total)
    for item in config.get("statements", []):
        scope, kind = item["scope"], item["kind"]
        if scope not in SCOPES or kind not in KINDS:
            raise PDFSelectionError(f"未知报表选择器：{scope}/{kind}")
        result[(scope, kind)] = _parse_pages(item.get("pages", item.get("ranges")), total)
    return result


def has_main_page_selection(config: Mapping[str, Any] | None) -> bool:
    """Whether the user supplied page ranges for any primary statement."""
    if not isinstance(config, Mapping):
        return False

    def filled(value):
        if isinstance(value, str):
            return bool(value.strip())
        return bool(value)

    if filled(config.get("auto_main_pages")):
        return True
    groups = config.get("main_pages", {})
    if isinstance(groups, Mapping) and any(filled(value) for value in groups.values()):
        return True
    for scope in SCOPES:
        values = config.get(scope, {})
        if isinstance(values, Mapping) and any(filled(values.get(kind)) for kind in KINDS[:4]):
            return True
        if any(filled(config.get(f"{scope}.{kind}")) for kind in KINDS[:4]):
            return True
    statements = config.get("statements", [])
    if isinstance(statements, list) and any(
        isinstance(item, Mapping) and item.get("kind") in KINDS[:4]
        and filled(item.get("pages", item.get("ranges")))
        for item in statements):
        return True
    auto_statements = config.get("auto_statements", [])
    return isinstance(auto_statements, list) and any(
        isinstance(item, Mapping) and item.get("kind") in KINDS[:4]
        and filled(item.get("pages", item.get("ranges")))
        for item in auto_statements)


def _selector_is_filled(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, dict)):
        return bool(value)
    return True


def has_complete_manual_page_config(config: Mapping[str, Any] | None) -> bool:
    """Whether every required page range is explicitly supplied by the user.

    The Web UI marks a scope with no cash-flow supplement explicitly. A blank
    supplement field remains eligible for automatic detection, so it does not
    qualify for the no-probe path.
    """
    if not isinstance(config, Mapping):
        return False
    if _selector_is_filled(config.get('auto_main_pages')):
        return (set(SCOPES) <= set(config.get('no_cash_flow_supplement_scopes', []))
                or any(item.get('kind') == 'cash_flow_supplement'
                       and _selector_is_filled(item.get('pages', item.get('ranges')))
                       for item in config.get('auto_statements', []) if isinstance(item, Mapping)))
    try:
        expected = derive_expectations(config)["expected_scopes"]
    except (TypeError, ValueError):
        return False
    if not expected:
        return False

    groups = config.get("main_pages", {})
    if not isinstance(groups, Mapping):
        return False
    no_supplement = set(config.get("no_cash_flow_supplement_scopes", []))
    statements = config.get("statements", [])
    if not isinstance(statements, list):
        return False

    def has_selector(scope: str, kind: str) -> bool:
        scoped = config.get(scope, {})
        if isinstance(scoped, Mapping) and _selector_is_filled(scoped.get(kind)):
            return True
        if _selector_is_filled(config.get(f"{scope}.{kind}")):
            return True
        return any(item.get("scope") == scope and item.get("kind") == kind
                   and _selector_is_filled(item.get("pages", item.get("ranges")))
                   for item in statements if isinstance(item, Mapping))

    for scope in expected:
        has_group = _selector_is_filled(groups.get(scope))
        if not has_group and not all(has_selector(scope, kind) for kind in KINDS[:4]):
            return False
        if not has_selector(scope, "cash_flow_supplement") and scope not in no_supplement:
            return False
    return True


def _inspect_pdf_page_count(input_pdf: str | Path) -> PDFInspection:
    """Read PDF metadata without extracting page text."""
    source = Path(input_pdf).resolve()
    with open_document(source) as doc:
        check_cancelled()
        if doc.needs_pass:
            raise PDFSelectionError("PDF 已加密，请先提供可读取的解密副本。")
        return PDFInspection(str(source), len(doc), [], 0, [], [], [], [])


def _native_supplements(input_pdf, after_page, allowed_scopes, single=False, default_scope=None):
    """Quick native-text lookup only: no probe, rendering, OCR or paid calls."""
    kind = 'cash_flow_supplement'
    default = (next(iter(allowed_scopes)) if len(allowed_scopes) == 1
               else 'consolidated' if 'consolidated' in allowed_scopes else 'standalone')
    found, native_count = {}, 0
    previous_text, continuing = '', None
    note_scope = default_scope or default
    with open_document(input_pdf) as document:
        for index in range(after_page, len(document)):
            check_cancelled()
            text = document[index].get_text('text', sort=True)
            if not text.strip():
                continuing = None
                previous_text = ''
                continue
            native_count += 1
            compact = _compact(text)
            if re.search(r'母公司(?:财务|会计)报表(?:主要项目|附注)', compact):
                note_scope = 'parent'
            hits = [title for candidate, title in _title_hits(text) if candidate == kind]
            if hits and _table_evidence(text, kind):
                scope = default if single else _scope(hits[0], note_scope)
                continuing = scope if scope in allowed_scopes else None
                if continuing:
                    found.setdefault(scope, []).append(index + 1)
            elif continuing and (_table_evidence(text, kind)
                                 or generic_text_continuation(previous_text, text, kind)):
                found[continuing].append(index + 1)
            else:
                continuing = None
            previous_text = text
    return [StatementSelection(kind, scope, sorted(set(pages)), source='native_text')
            for scope, pages in found.items()], native_count


def process_pdf(
    input_pdf: str | Path,
    output_dir: str | Path,
    page_config: Mapping[str, Any] | None = None,
    probe: Probe | None = None,
    *,
    main_buffer_before: int = 1,
    main_buffer_after: int = 2,
    supplement_buffer: int = 2,
    max_selected_pages: int | None = None,
) -> PDFSelection:
    """Return the source PDF or a page-selected copy with provenance metadata.

    Without primary-statement page ranges, the complete source PDF is passed
    through. Specified ranges produce a compact PDF with its one-based page map.
    """
    page_selection_fast_path = has_main_page_selection(page_config)
    if page_selection_fast_path and min(main_buffer_before, main_buffer_after, supplement_buffer) < 0:
        raise PDFSelectionError("冗余页数不能为负数。")
    if page_selection_fast_path and max_selected_pages is not None and max_selected_pages < 1:
        raise PDFSelectionError("最大上传页数必须为正数。")
    declared = derive_expectations(page_config)
    manual_fast_path = has_complete_manual_page_config(page_config)
    full_document = not page_selection_fast_path
    inspection = _inspect_pdf_page_count(input_pdf)
    manual = _config_statements(page_config, inspection.total_pages)
    if full_document:
        statements = [StatementSelection(kind, scope, pages, source="manual")
                      for (scope, kind), pages in manual.items() if pages]
        for item in (page_config or {}).get("auto_statements", []):
            if not isinstance(item, Mapping) or item.get("kind") not in KINDS:
                raise PDFSelectionError("未知自动口径报表选择器。")
            pages = _parse_pages(item.get("pages", item.get("ranges")), inspection.total_pages)
            statements.extend(StatementSelection(item["kind"], scope, pages, source="auto_manual")
                              for scope in SCOPES if pages)
        selected_pages = list(range(1, inspection.total_pages + 1))
        audit_pages = []
        page_map = {str(index): page for index, page in enumerate(selected_pages, 1)}
        pages_meta = [{"sub_pdf_page_no": page, "original_pdf_page_no": page,
                       "roles": ["audit"] if page in audit_pages else []}
                      for page in selected_pages]
        output = Path(output_dir).resolve()
        output.mkdir(parents=True, exist_ok=True)
        source_path = Path(input_pdf).resolve()
        expectations = derive_expectations(page_config)
        manifest = {
            "version": "1.0",
            "source_pdf": str(source_path),
            "source_sha256": file_sha256(source_path),
            "total_original_pages": inspection.total_pages,
            "selected_page_count": len(selected_pages),
            "selected_original_pages": selected_pages,
            "text_page_count": 0,
            "probed_pages": [],
            "needs_probe_pages": [],
            "manual_selection_fast_path": manual_fast_path,
            "page_selection_fast_path": page_selection_fast_path,
            "full_document": True,
            "audit_pages": audit_pages,
            "statements": [asdict(item) for item in statements],
            "pages": pages_meta,
            "warnings": [],
            "buffer_policy": {"main_before": main_buffer_before, "main_after": main_buffer_after,
                              "supplement_before_after": supplement_buffer},
            "parser_policy": "The complete source PDF is sent to OCR; statement scope and pages are resolved from OCR content.",
            "user_page_config": dict(page_config or {}),
            **expectations,
        }
        map_path, selection_path = output / "page_map.json", output / "selection.json"
        map_path.write_text(json.dumps(page_map, ensure_ascii=False, indent=2), encoding="utf-8")
        selection_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return PDFSelection(source_path, map_path, selection_path, page_map, manifest)

    by_key = {}
    for item in inspection.statements:
        if (page_config or {}).get("individual_scope") and item.scope == "parent":
            item.scope = "standalone"
        if declared["expected_scopes"] and item.scope not in declared["expected_scopes"]:
            continue
        by_key[(item.scope, item.kind)] = item
    for key, pages in manual.items():
        if pages:
            by_key[key] = StatementSelection(key[1], key[0], pages, source="manual")
    for scope, spec in (page_config or {}).get("main_pages", {}).items():
        pages = _parse_pages(spec, inspection.total_pages)
        if not pages:
            continue
        for kind in KINDS[:4]:
            if manual.get((scope, kind)):
                continue
            # These are candidates, not assertions that every selected page
            # contains every kind. OCR must establish kind and scope itself.
            by_key[(scope, kind)] = StatementSelection(kind, scope, pages, source="manual_group")
    auto_group_pages = _parse_pages((page_config or {}).get("auto_main_pages"), inspection.total_pages)
    if auto_group_pages:
        for scope in SCOPES:
            for kind in KINDS[:4]:
                by_key[(scope, kind)] = StatementSelection(kind, scope, auto_group_pages,
                                                            source="auto_main_group")
    for item in (page_config or {}).get("auto_statements", []):
        if not isinstance(item, Mapping) or item.get("kind") not in KINDS:
            raise PDFSelectionError("未知自动口径报表选择器。")
        pages = _parse_pages(item.get("pages", item.get("ranges")), inspection.total_pages)
        for scope in SCOPES:
            if pages:
                by_key[(scope, item["kind"])] = StatementSelection(item["kind"], scope, pages,
                                                                    source="auto_manual")
    statements = sorted(by_key.values(), key=lambda item: (min(item.core_pages), item.scope, item.kind))
    main = [item for item in statements if item.kind != "cash_flow_supplement"]
    if not main:
        raise PDFSelectionError("所选页码中没有主表范围。")

    first = min(min(item.core_pages) for item in main)
    audit_pages = list(range(1, first))
    disabled = set((page_config or {}).get('no_cash_flow_supplement_scopes', []))
    allowed = set(declared['expected_scopes'] or SCOPES) - disabled
    allowed -= {item.scope for item in statements if item.kind == 'cash_flow_supplement'}
    if allowed:
        main_scopes = {item.scope for item in main}
        default_scope = 'consolidated' if 'consolidated' in main_scopes else next(iter(main_scopes))
        detected, native_count = _native_supplements(input_pdf, max(max(item.core_pages) for item in main),
                                                     allowed, single_scope_mode(page_config), default_scope)
        inspection.text_page_count = native_count
        statements.extend(detected)
        statements.sort(key=lambda item: (min(item.core_pages), item.scope, item.kind))
    audit_text = ("" if page_selection_fast_path else
                  "\n".join(inspection.page_texts[p-1] for p in audit_pages))
    expectations = derive_expectations(page_config, audit_text)
    selected = set(audit_pages)
    for item in statements:
        exact = item.source in ('manual', 'manual_group', 'auto_manual', 'auto_main_group')
        before = 0 if exact else supplement_buffer if item.kind == "cash_flow_supplement" else main_buffer_before
        after = 0 if exact else supplement_buffer if item.kind == "cash_flow_supplement" else main_buffer_after
        buffered: set[int] = set()
        # Preserve deliberately discontinuous manual ranges without collecting
        # the intervening unrelated pages.
        for page in item.core_pages:
            buffered.update(range(max(1, page - before), min(inspection.total_pages, page + after) + 1))
        item.buffered_pages = sorted(buffered)
        selected.update(buffered)
    selected_pages = sorted(selected)
    if max_selected_pages is not None and len(selected_pages) > max_selected_pages:
        raise PDFSelectionError(f"选择了 {len(selected_pages)} 页，超过调用方设置的页数上限 {max_selected_pages}。")

    output = Path(output_dir).resolve()
    output.mkdir(parents=True, exist_ok=True)
    merged_path = output / "sliced_merged.pdf"
    source_path = Path(input_pdf).resolve()
    if merged_path == source_path:
        raise PDFSelectionError("输出路径与原始 PDF 相同，拒绝覆盖。")
    page_map = {str(index): page for index, page in enumerate(selected_pages, 1)}
    with open_document(source_path) as source, open_document() as target:
        for page in selected_pages:
            check_cancelled()
            target.insert_pdf(source, from_page=page - 1, to_page=page - 1)
        # Fixed metadata makes repeated slicing byte-stable for SHA256 caching.
        target.set_metadata({"producer": "financial-report-phase1", "title": source_path.name})
        target.save(merged_path, garbage=4, deflate=True, no_new_id=True)
    pages_meta = []
    for sub_page, original in page_map.items():
        roles: list[str] = ["audit"] if original in audit_pages else []
        for item in statements:
            if original in item.core_pages:
                roles.append(f"core:{item.scope}:{item.kind}")
            elif original in item.buffered_pages:
                roles.append(f"buffer:{item.scope}:{item.kind}")
        pages_meta.append({"sub_pdf_page_no": int(sub_page), "original_pdf_page_no": original, "roles": roles})
    missing = []
    for scope in expectations["expected_scopes"]:
        present = {item.kind for item in statements if item.scope == scope}
        missing.extend(f"{scope}/{kind}" for kind in KINDS[:4] if kind not in present)
    warnings = list(inspection.warnings)
    if missing:
        warnings.append("未定位的报表：" + ", ".join(missing))
    manifest: dict[str, Any] = {
        "version": "1.0",
        "source_pdf": str(source_path),
        "source_sha256": file_sha256(source_path),
        "total_original_pages": inspection.total_pages,
        "selected_page_count": len(selected_pages),
        "selected_original_pages": selected_pages,
        "text_page_count": inspection.text_page_count,
        "probed_pages": inspection.probed_pages,
        "needs_probe_pages": inspection.needs_probe_pages,
        "manual_selection_fast_path": manual_fast_path,
        "page_selection_fast_path": page_selection_fast_path,
        "full_document": False,
        "audit_pages": audit_pages,
        "statements": [asdict(item) for item in statements],
        "pages": pages_meta,
        "warnings": warnings,
        "buffer_policy": {"main_before": main_buffer_before, "main_after": main_buffer_after,
                          "supplement_before_after": supplement_buffer, "manual_ranges_exact": True},
        "parser_policy": "Core pages seed tables. Buffered tables require independently confirmed continuation; unrelated notes remain excluded.",
        "continuation_candidates": [{"scope":item.scope,"kind":item.kind,"core_pages":item.core_pages,
            "buffered_pages":item.buffered_pages,"requires":"adjacency+scope+semantic_columns+periods+table_boundary"} for item in statements],
        "user_page_config": dict(page_config or {}),
        **expectations,
    }
    map_path, selection_path = output / "page_map.json", output / "selection.json"
    map_path.write_text(json.dumps(page_map, ensure_ascii=False, indent=2), encoding="utf-8")
    selection_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return PDFSelection(merged_path, map_path, selection_path, page_map, manifest)
