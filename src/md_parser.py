"""Parse MinerU Markdown and page-indexed layout into a traceable JSON report.

MinerU Markdown tables are commonly HTML. content_list.json is preferred for
page provenance: page_idx is zero based, while page_map and our schema are one
based. Buffer pages are never promoted to financial data merely because they
were uploaded. No account mapping, balancing or Excel writing occurs here.
"""
from __future__ import annotations

import html
import json
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from functools import cached_property
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from bs4 import BeautifulSoup
from .table_structure import clean_subject_variants

from .schema import (
    AmountUnit, BasicInfo, Column, ExcludedTable, FinancialCell, FinancialReport,
    FinancialStatement, Scope, SourceLocation, StatementKind, StatementRow,
    TextEvidence, UNIT_MULTIPLIERS,
    StructureRow, StructureDiagnostic,
)

KIND_PATTERNS = [
    (StatementKind.CASH_FLOW_SUPPLEMENT, r"现金流量表补充资料|将净利润调节为经营活动|净利润调节为经营活动|间接法"),
    (StatementKind.EQUITY_CHANGES, r"(?:所有者|股东)权益(?:[（(](?:股东|所有者)权益[）)])?(?:增减)?变动(?:情况)?表"),
    (StatementKind.BALANCE_SHEET, r"资产负债表"),
    (StatementKind.INCOME_STATEMENT, r"利润表|损益表"),
    (StatementKind.CASH_FLOW, r"现金流量表"),
]
MARKERS = set("△▲☆★*※◎◇◆")
LABEL_HEADERS = {"项目", "科目", "资产", "负债和所有者权益", "负债及所有者权益", "负债和股东权益", "补充资料"}
FINANCIAL_START = re.compile(
    r"流动资产|非流动资产|货币资金|短期借款|流动负债|实收资本|营业(?:总)?收入|一[、.]?营业|"
    r"销售商品|经营活动|上年年末余额|本年年初余额|本期增减|上期末余额|净利润|资产总计|负债合计|"
    r"现金(?:的|等价物的)?(?:期末|期初)|现金及现金等价物净|净亏损"
)
NOTE_REFERENCE = re.compile(
    r"(?:附注|注释)?[一二三四五六七八九十百\d]+[、,，.]?"
    r"(?:[（(][一二三四五六七八九十百\d]+[）)]|\d+)"
    r"(?:[、,，.]?\d+)?|[（(][一二三四五六七八九十百\d]+[）)]"
)


def _is_label_header(value):
    text = compact(value)
    diagonal = re.split(r"[\\/]", text)
    diagonal_label = len(diagonal) > 1 and diagonal[0] in ("项目", "科目") and all(
        part in ("项目", "科目", "年度", "期间") or re.match(r"编制单位[：:]", part)
        or _is_period_heading(part)
        for part in diagonal[1:])
    return (text in LABEL_HEADERS or text in {"项", "科"}
            or diagonal_label
            or bool(re.fullmatch(r"负债(?:和|及|与)(?:所有者|股东)权益(?:[（(]或(?:所有者|股东)权益[）)])?", text))
            or bool(re.fullmatch(r"(?:项目|科目)[\\/](?:项目|科目|[^\\/]+(?:公司|企业))", text)))


def clean_text(value: Any) -> str:
    return re.sub(r"\s+", " ", html.unescape(str(value or ""))).strip()


def compact(value: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value))


def _is_note_reference(value: str) -> bool:
    text = compact(value)
    parenthesized_ordinal = bool(re.fullmatch(r"[（(][一二三四五六七八九十百\d]+[）)]", text))
    return bool(text and NOTE_REFERENCE.fullmatch(text)
                and (parenthesized_ordinal or parse_amount(text)[0] is None))


def normalize_subject(value: str) -> Tuple[str, List[str]]:
    text = clean_subject_variants(clean_text(value))
    markers: List[str] = []
    prefix = ""
    while text:
        number = re.match(r"^(?:(?:[一二三四五六七八九十百]+|\d+)[、.．)]|\([一二三四五六七八九十百0-9]+\))\s*", text)
        if number:
            text = text[number.end():]
        elif re.match(r"^[、.．・·,，]+", text):
            # OCR may lose the Chinese numeral while retaining its separator
            # (for example ``、上年年末余额``).  Treat the orphan punctuation
            # as a damaged row number, never as part of the account name.
            text = re.sub(r"^[、.．・·,，]+\s*", "", text)
        elif text[0] in MARKERS:
            markers.append(text[0]); text = text[1:].lstrip()
        elif not prefix and re.match(r"^其中[：:]", text):
            prefix = "其中:"; text = text[3:].lstrip()
        else:
            break
    return prefix + compact(text), markers


def _column_has_subject_evidence(values: Sequence[str]) -> bool:
    subject_values = [compact(value) for value in values
                      if parse_amount(value)[1] == "unparseable"
                      and re.search(r"[\u4e00-\u9fff]", value)
                      and not _is_note_reference(value)]
    return (any(FINANCIAL_START.search(normalize_subject(value)[0]) for value in subject_values)
            or len(subject_values) >= 2)


def _equity_component_path(path):
    component = [compact(value) for value in path if not _period_token(value) and not _is_period_heading(value)]
    if component and component[-1] in {
            "归属于母公司所有者权益", "归属于母公司股东权益"}:
        component[-1] = "归属于母公司所有者权益小计"
    return component


def _restore_misread_grouping(text: str) -> Optional[Tuple[Decimal, str]]:
    candidate = compact(text).replace("，", ",").replace("−", "-")
    candidate = re.sub(r"^([+-]?)(?:¥|￥|RMB)", r"\1", candidate, flags=re.I)
    candidate = re.sub(r"^(\()(?:(?:¥|￥|RMB))", r"\1", candidate, flags=re.I)
    match = re.fullmatch(
        r"(?P<sign>[+-]?)(?P<open>\(?)"
        r"(?P<integer>\d{1,3}(?:[,.]\d{1,3})+)\.(?P<cents>\d{2})(?P<close>\)?)",
        candidate)
    if not match or bool(match.group("open")) != bool(match.group("close")):
        return None
    if match.group("open") and match.group("sign") == "+":
        return None
    groups = re.split(r"[,.]", match.group("integer"))
    restorations = []
    if ("." in match.group("integer") and 1 <= len(groups[0]) <= 3
            and all(len(group) == 3 for group in groups[1:])):
        restorations.append(groups)
    elif ("." not in match.group("integer") and len(groups) >= 3
          and all(1 <= len(group) <= 3 for group in groups)):
        for index in range(len(groups) - 1):
            if len(groups[index]) + len(groups[index + 1]) != 3:
                continue
            merged = groups[:index] + [groups[index] + groups[index + 1]] + groups[index + 2:]
            if 1 <= len(merged[0]) <= 3 and all(len(group) == 3 for group in merged[1:]):
                restorations.append(merged)
    if len(restorations) != 1:
        return None
    integer = "".join(restorations[0])
    negative = match.group("open") == "(" or match.group("sign") == "-"
    restored = ("-" if negative else "") + integer + "." + match.group("cents")
    try:
        value = Decimal(restored)
    except InvalidOperation:
        return None
    if not value.is_finite():
        return None
    return value, "OCR千分位逗号错位，已按相邻分组恢复为 " + format(value, "f")


def parse_amount(raw_text: str) -> Tuple[Optional[Decimal], Optional[str]]:
    """Conservative OCR normalization: ambiguous glyphs are kept for review."""
    text = compact(raw_text)
    if not text:
        return None, "blank"
    if re.fullmatch(r"[-—–−_]+|不适用|N/?A|null", text, re.I):
        return None, "dash"
    # Superscript footnotes, circled numerals and non-Western digits would be
    # folded into the amount by NFKC ("123.45①" -> 123.451).
    if any(c.isnumeric() and c not in "0123456789０１２３４５６７８９" for c in str(raw_text)):
        return None, "unparseable"
    text = text.replace("，", ",").replace("−", "-")
    text = re.sub(r"^([+-]?)(?:¥|￥|RMB)", r"\1", text, flags=re.I)
    text = re.sub(r"^(\()(?:(?:¥|￥|RMB))", r"\1", text, flags=re.I)
    text = text.strip()
    if not text:
        return None, "blank"
    misplaced_grouping = _restore_misread_grouping(text)
    if misplaced_grouping:
        return misplaced_grouping[0], None
    # Commas must be real thousands separators. "1,126,425,889,68" is a decimal
    # point read as a comma; dropping the commas would silently multiply by 100.
    body = text.strip("()+-")
    if "," in body and not re.fullmatch(r"[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]*)?", body):
        return None, "unparseable"
    text = text.replace(",", "")
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1]
    if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)", text):
        return None, "unparseable"
    try:
        value = Decimal(text)
        return (value, None) if value.is_finite() else (None, "unparseable")
    except InvalidOperation:
        return None, "unparseable"


_UNIT_PATTERN = re.compile(
    r"(?:金额单位|计量单位|金额|单位|币种)[：:;；,，.。|｜\"'“”‘’、（）()为是]*(?:人民币|RMB)?(百万元|亿元|万元|千元|元)",
    re.I,
)


def _unit_matches(text: str):
    return list(_UNIT_PATTERN.finditer(compact(text)))


def explicit_unit_evidence(text: str):
    matches = _unit_matches(text)
    units = {match.group(1) for match in matches}
    if len(units) != 1:
        return None
    match = matches[-1]
    return {"unit": match.group(1), "raw_text": match.group(0)}


def detect_unit(text: str) -> Tuple[AmountUnit, Optional[str]]:
    evidence = explicit_unit_evidence(text)
    if evidence:
        return AmountUnit(evidence["unit"]), evidence["raw_text"]
    return AmountUnit.UNKNOWN, None


@dataclass(frozen=True)
class _HTMLCell:
    raw_text: str
    label_text: str
    rowspan: Optional[int]
    colspan: Optional[int]


@dataclass(frozen=True)
class _HTMLTableView:
    """Immutable source facts shared by checks and amount parsing in one block."""
    text: str
    source_row_count: int
    first_source_row: Tuple[_HTMLCell, ...]
    rows: Tuple[Tuple[_HTMLCell, ...], ...]

    @cached_property
    def matrix(self):
        occupied = {}
        width = 0
        for row_index, row in enumerate(self.rows):
            column = 0
            for cell in row:
                while (row_index, column) in occupied:
                    column += 1
                down = min(len(self.rows) - row_index, max(1, cell.rowspan)) if cell.rowspan is not None else 1
                across = max(1, cell.colspan) if cell.colspan is not None else 1
                for dr in range(down):
                    for dc in range(across):
                        occupied[row_index + dr, column + dc] = cell.raw_text
                column += across
                width = max(width, column)
        return tuple(tuple(occupied.get((r, c), "") for c in range(width))
                     for r in range(len(self.rows)))


def _html_table_view(body):
    soup = BeautifulSoup(body, "html.parser")
    source_rows = soup.find_all("tr")
    table = soup.find("table")
    def cells(row):
        result = []
        for cell in row.find_all(["td", "th"], recursive=False):
            try:
                down, across = int(cell.get("rowspan", 1)), int(cell.get("colspan", 1))
            except (ValueError, TypeError):
                down = across = None
            result.append(_HTMLCell(cell.get_text(" ", strip=False),
                                    cell.get_text(" ", strip=True), down, across))
        return tuple(result)
    rows = tuple(cells(row) for row in table.find_all("tr")) if table else ()
    return _HTMLTableView(soup.get_text(" "), len(source_rows),
                          cells(source_rows[0]) if source_rows else (), rows)


@dataclass
class Block:
    text: str
    source: SourceLocation
    table_html: Optional[str] = None
    matrix_override: Optional[Tuple[Tuple[str, ...], ...]] = None
    kind_hint: Optional[StatementKind] = None
    _table_view_cache: Any = field(default=None, init=False, repr=False, compare=False)

    @property
    def table_view(self):
        body = self.table_html or ""
        if self._table_view_cache is None or self._table_view_cache[0] != body:
            self._table_view_cache = (body, _html_table_view(body))
        return self._table_view_cache[1]

    @property
    def matrix(self):
        """Expanded table cells, optionally projected without changing source coordinates."""
        return self.matrix_override if self.matrix_override is not None else self.table_view.matrix


def _source(page: Optional[int], page_map: Dict[str, int], index: int, bbox: Any = None,
            provenance: str = "mineru_content_list") -> SourceLocation:
    if page is not None and page < 1:
        page = None
    mapped = page is not None and str(page) in page_map
    return SourceLocation(
        sub_pdf_page_no=page,
        original_pdf_page_no=page_map.get(str(page)) if page is not None else None,
        content_block_index=index, bbox=bbox if isinstance(bbox, list) else None,
        bbox_coordinate_system="mineru_layout" if isinstance(bbox, list) else None,
        provenance=provenance if mapped else provenance + ":page_unresolved",
    )


def _page_number(value):
    try:
        number = int(value)
        return number + 1 if number >= 0 and float(value) == number else None
    except (TypeError, ValueError, OverflowError):
        return None


def _split_table_blocks(blocks):
    """Keep each HTML table in a provider block, including its source identity."""
    result = []
    for block in blocks:
        if not block.table_html or len(re.findall(r"<table\b", block.table_html, re.I)) <= 1:
            # The overwhelmingly common single table already has a cached
            # view. Only provider blocks with multiple table tags need a
            # separate DOM pass to find their top-level split boundaries.
            result.append(block)
            continue
        soup = BeautifulSoup(block.table_html, "html.parser")
        tables = [table for table in soup.find_all("table") if table.find_parent("table") is None]
        if len(tables) <= 1:
            result.append(block)
            continue
        context = block.text.replace(block.table_view.text, "", 1).strip()
        if context:
            result.append(Block(context, block.source.model_copy(deep=True)))
        for table in tables:
            body = str(table)
            result.append(Block(table.get_text(" "), block.source.model_copy(deep=True), body))
    return result


def _load_content_blocks(path: Path, page_map: Dict[str, int], *, content=None,
                         include_tables=True) -> List[Block]:
    if content is None:
        content = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(content, dict):
        content = content.get("content_list", content.get("data", content.get("pages", [])))
    if not isinstance(content, list):
        raise ValueError("MinerU content_list must contain a list of page-indexed blocks")
    # Some layout variants group blocks by page. Flatten only documented keys.
    flattened: List[Dict[str, Any]] = []
    def flatten(items, inherited_page=None):
        for item in items:
            if isinstance(item, list):
                flatten(item, inherited_page)
            elif isinstance(item, dict):
                page = item.get("page_idx", item.get("page_index", inherited_page))
                if isinstance(item.get("blocks"), list) and item.get("type") != "table":
                    flatten(item["blocks"], page)
                else:
                    flattened.append(dict(item, page_idx=page))
    flatten(content)
    blocks = []
    empty_table_pages = {_page_number(item.get("page_idx")) for item in flattened
                         if item.get("type") == "table" and not (item.get("table_body") or item.get("html"))
                         and item.get("page_idx", item.get("page_index")) is not None}
    for index, item in enumerate(flattened):
        # Page-local layout owns tables; do not parse merged placeholders only
        # to discard them afterwards. Flattened source indices remain stable.
        if not include_tables and (item.get("type") == "table" or item.get("table_body") or item.get("html")):
            continue
        page_idx = item.get("page_idx", item.get("page_index"))
        page = _page_number(page_idx)
        table_body = item.get("table_body") or item.get("html")
        text = item.get("text") or item.get("text_content") or ""
        if isinstance(text, list):
            text = "\n".join(str(x.get("text", "")) if isinstance(x, dict) else str(x) for x in text)
        captions = item.get("table_caption") or []
        footnotes = item.get("table_footnote") or []
        if isinstance(captions, str): captions = [captions]
        if isinstance(footnotes, str): footnotes = [footnotes]
        source = _source(page, page_map, index, item.get("bbox"))
        if table_body and page is not None and page + 1 in empty_table_pages:
            # Empty next-page placeholders are evidence of vendor table merging.
            # Without pre-merge layout we cannot locate each row independently.
            source.original_pdf_page_no = None
            source.provenance = "mineru_merged_table_page_unresolved"
        block = Block(str(text), source, str(table_body) if table_body else None)
        if table_body:
            block.text = "\n".join([str(text)] + [str(x) for x in captions] +
                                   [block.table_view.text] + [str(x) for x in footnotes])
        blocks.append(block)
    return _split_table_blocks(blocks)


def _load_page_local_tables(layout_path: Path, content_path: Path, page_map: Dict[str, int],
                            *, content_blocks=None) -> List[Block]:
    """Use pre-merge layout tables: content_list may silently merge continuations.

    MinerU preproc_blocks retain each physical page's original table HTML, even
    where para_blocks and full.md combine several pages into one table_body.
    """
    layout = json.loads(layout_path.read_text(encoding="utf-8"))
    pages = layout.get("pdf_info", []) if isinstance(layout, dict) else []
    page_sizes = {_page_number(page.get("page_idx")): page.get("page_size", [1, 1])
                  for page in pages}

    def normalized_bounds(block):
        bbox = block.source.bbox or [0, 0, 0, 0]
        system = block.source.bbox_coordinate_system
        if system == "pdf_points":
            width, height = page_sizes.get(block.source.sub_pdf_page_no, [1, 1])
        elif system == "normalized":
            width, height = 1, 1
        else:
            width, height = 1000, 1000
        return (bbox[0] / (width or 1), bbox[1] / (height or 1),
                bbox[2] / (width or 1), bbox[3] / (height or 1))

    if content_blocks is None:
        content_blocks = _load_content_blocks(content_path, page_map)
    blocks = [block for block in content_blocks if not block.table_html]
    order: Dict[int, Tuple[float, float]] = {}
    bounds: Dict[int, Tuple[float, float, float, float]] = {}
    for block in blocks:
        x0, y0, x1, y1 = normalized_bounds(block)
        order[id(block)] = (y0, x0)
        bounds[id(block)] = (x0, y0, x1, y1)

    rotated_pages = {}

    def descendants(node):
        if isinstance(node, dict):
            yield node
            for value in node.values():
                yield from descendants(value)
        elif isinstance(node, list):
            for value in node:
                yield from descendants(value)

    layout_tables = []
    next_index = len(content_blocks)
    represented_text = {
        (block.source.sub_pdf_page_no, compact(block.text).lstrip("#"))
        for block in content_blocks if not block.table_html and compact(block.text)
    }

    def layout_line_text(item):
        lines = []
        for line in item.get("lines", []):
            text = "".join(str(span.get("content", "")) for span in line.get("spans", []))
            if compact(text):
                lines.append((text, line.get("bbox") or item.get("bbox")))
        return lines

    def relevant_layout_text(text):
        value = compact(text).lstrip("#")
        if not value:
            return False
        kind = _classify(value)
        if kind is not None:
            return len(value) <= 36 and not re.search(
                r"目录|审计意见|后附|附注|组成部分|公司名称|注册资本", value)
        return bool(re.fullmatch(
            r"(?:19|20)\d{2}(?:年度|年(?:12月(?:31日)?|[1369]月(?:30日)?))", value))

    for page in pages:
        page_no = _page_number(page.get("page_idx"))
        width, height = page.get("page_size", [1, 1])
        page_text = []
        table_boxes = []
        page_non_tables = list(page.get("preproc_blocks", [])) + list(page.get("discarded_blocks", []))
        for layout_index, item in enumerate(page_non_tables):
            if item.get("type") == "table" and isinstance(item.get("bbox"), list):
                table_boxes.append(item["bbox"])
            if item.get("type") == "table":
                continue
            for text, bbox in layout_line_text(item):
                if compact(text) and len(compact(text)) >= 4 and isinstance(bbox, list) and len(bbox) >= 4:
                    page_text.append((compact(text), bbox))
                if not relevant_layout_text(text) or not isinstance(bbox, list) or len(bbox) < 4:
                    continue
                normalized = compact(text).lstrip("#")
                if any(source_page == page_no and normalized in existing
                       for source_page, existing in represented_text):
                    continue
                source = _source(page_no, page_map, next_index, bbox, "mineru_layout_text")
                source.content_block_index = None
                source.layout_page_block_index = layout_index
                source.bbox_coordinate_system = "pdf_points"
                block = Block(text.strip(), source)
                order[id(block)] = (bbox[1] / (height or 1), bbox[0] / (width or 1))
                bounds[id(block)] = (bbox[0] / (width or 1), bbox[1] / (height or 1),
                                     bbox[2] / (width or 1), bbox[3] / (height or 1))
                blocks.append(block)
                represented_text.add((page_no, normalized))
                next_index += 1
        vertical_text = [entry for entry in page_text
                         if entry[1][3] - entry[1][1] > 1.5 * max(1, entry[1][2] - entry[1][0])]
        if table_boxes and page_text and len(vertical_text) > len(page_text) / 2:
            table_x0 = min(box[0] for box in table_boxes)
            table_x1 = max(box[2] for box in table_boxes)
            title_text = [entry for entry in vertical_text
                          if _classify(entry[0]) is not None
                          or re.search(r"(?:19|20)\d{2}(?:年度|年).{0,12}(?:合并|母公司|公司)", entry[0])]
            direction_evidence = title_text or vertical_text
            left_headers = sum(box[0] < table_x0 for text, box in direction_evidence)
            right_headers = sum(box[2] > table_x1 for text, box in direction_evidence)
            if left_headers != right_headers:
                rotated_pages[page_no] = "left" if left_headers > right_headers else "right"
        for layout_index, table in enumerate(page.get("preproc_blocks", [])):
            if table.get("type") != "table":
                continue
            table_html = [node["html"] for node in descendants(table) if isinstance(node.get("html"), str)]
            if not table_html:
                continue
            captions = [node.get("content", "") for child in table.get("blocks", [])
                        if child.get("type") in ("table_caption", "table_footnote") for node in descendants(child)
                        if node.get("type") == "text"]
            body = "\n".join(table_html)
            source = _source(page_no, page_map, next_index, table.get("bbox"), "mineru_layout_preproc")
            source.content_block_index = None
            source.layout_page_block_index = layout_index
            source.bbox_coordinate_system = "pdf_points"
            parts = _split_table_blocks([Block("", source, body)])
            bbox = table.get("bbox", [0, 0, 0, 0])
            for block in parts:
                block.text = "\n".join(captions + [block.table_view.text])
                order[id(block)] = (bbox[1] / (height or 1), bbox[0] / (width or 1))
                bounds[id(block)] = (bbox[0] / (width or 1), bbox[1] / (height or 1),
                                     bbox[2] / (width or 1), bbox[3] / (height or 1))
                layout_tables.append(block)
            next_index += 1
    blocks.extend(layout_tables)
    # Compare whole rows with multiplicity. The same individual values in a
    # different row/column arrangement do not establish equivalent content.
    def source_rows(block):
        return Counter(tuple(compact(cell) for cell in row) for row in block.matrix if any(row))
    layout_rows = [(block, source_rows(block)) for block in layout_tables]
    for block in content_blocks:
        if not block.table_html:
            continue
        page = block.source.sub_pdf_page_no
        merged = block.source.provenance == "mineru_merged_table_page_unresolved"
        candidates = [(other, rows) for other, rows in layout_rows
                      if other.source.sub_pdf_page_no == page or merged
                      and page is not None and other.source.sub_pdf_page_no is not None
                      and other.source.sub_pdf_page_no > page]
        represented = sum((rows for _, rows in candidates), Counter())
        rows = source_rows(block)
        if rows and not rows - represented:
            continue
        x0, y0, x1, y1 = normalized_bounds(block)
        order[id(block)] = (y0, x0)
        bounds[id(block)] = (x0, y0, x1, y1)
        blocks.append(block)

    def reading_order(block):
        page_no = block.source.sub_pdf_page_no or 0
        direction = rotated_pages.get(page_no)
        if direction:
            x0, y0, x1, y1 = bounds[id(block)]
            if direction == "left":
                return page_no, x0, -y1
            return page_no, -x1, y0
        return page_no, *order[id(block)]

    return sorted(blocks, key=reading_order)


def _pipe_to_html(lines: List[str]) -> str:
    rows = []
    for line in lines:
        cells = line.strip().strip("|").split("|")
        if all(re.fullmatch(r"\s*:?-+:?\s*", cell) for cell in cells):
            continue
        rows.append("<tr>" + "".join("<td>" + html.escape(cell.strip()) + "</td>" for cell in cells) + "</tr>")
    return "<table>" + "".join(rows) + "</table>"


def _load_markdown_blocks(text: str, page_map: Dict[str, int]) -> List[Block]:
    token = re.compile(r"<!--\s*(?:Page|page_no|page)[\s:=]+(\d+)\s*-->|(?s:<table\b[^>]*>.*?</table>)|(?:^[ \t]*\|[^\n]*\|[ \t]*$\n?){2,}", re.I | re.M)
    blocks: List[Block] = []
    page: Optional[int] = None
    position = 0
    for match in token.finditer(text):
        if match.start() > position:
            blocks.append(Block(text[position:match.start()], _source(page, page_map, len(blocks), provenance="markdown_page_marker")))
        if match.group(1):
            page = int(match.group(1))
        else:
            body = match.group(0)
            if not body.lstrip().lower().startswith("<table"):
                body = _pipe_to_html(body.strip().splitlines())
            block = Block("", _source(page, page_map, len(blocks), provenance="markdown_page_marker"), body)
            block.text = block.table_view.text
            blocks.append(block)
        position = match.end()
    if position < len(text):
        blocks.append(Block(text[position:], _source(page, page_map, len(blocks), provenance="markdown_page_marker")))
    return blocks


def expand_html_table(body: str) -> List[List[str]]:
    """Expand rowspan/colspan without dropping the original header hierarchy."""
    # The public helper still returns an independently mutable list. Pipeline
    # consumers use Block.table_view.matrix directly and never copy/reparse it.
    return [list(row) for row in _html_table_view(body).matrix]


def _classify(text: str) -> Optional[StatementKind]:
    for kind, pattern in KIND_PATTERNS:
        if re.search(pattern, compact(text)):
            return kind
    return None


def _scope(text: str) -> Scope:
    text = compact(text)
    name = r"(?:资产负债表|利润表|损益表|现金流量表|(?:所有者|股东)权益(?:[（(](?:股东|所有者)权益[）)])?(?:增减)?变动(?:情况)?表|财务报表)"
    combined = r"合并(?:及|和|与|以及)(?:母公司|本公司|公司)"
    # Combined statements describe both scopes. A damaged 合并 prefix must not
    # leave a 公司 title that conflicts with the consolidated columns.
    if re.search(combined + name, text) or re.search(r"(?:合并)?及(?:母公司|本公司|公司)" + name, text):
        return Scope.UNKNOWN
    if re.search(r"合并" + name, text) or re.fullmatch(r"合并(?:数|金额|报表)?", text):
        return Scope.CONSOLIDATED
    if re.search(r"(?:母公司|本公司)" + name, text) or re.fullmatch(r"母公司(?:数|金额|报表)?", text):
        return Scope.PARENT
    if re.match(r"公司" + name, text):
        return Scope.PARENT
    dated_company_title = (
        r"^(?:(?:截至|于)?(?:19|20)\d{2}(?:年(?:半年度|上半年|下半年|第?[一二三四1-4]季度|"
        r"\d{1,2}月\d{1,2}日)?|年度)|(?:半年度|上半年|下半年|季度|月|日))?"
        r"(?:本?公司)" + name)
    if re.match(dated_company_title, text):
        return Scope.PARENT
    if re.search(r"(?:单体|单独|个别)" + name, text) or text in ("单体", "单独"):
        return Scope.STANDALONE
    return Scope.UNKNOWN


def _without_column_period_tokens(value):
    text = compact(value)
    text = re.sub(r"(?:19|20)\d{2}(?:年度|年(?:\d{1,2}月\d{1,2}日)?|年)?", "", text)
    text = re.sub(
        r"(?:本期|上期|本年|上年|本年度|上年度|本季度|上季度|半年度|期末|期初|年末|年初|"
        r"(?:本|上)?(?:期|年|季度)(?:金额|余额|发生额|数)?|"
        r"(?:期末|期初|年末|年初)(?:金额|余额|发生额|数)?|"
        r"(?:金额|余额|发生额|数))",
        "", text)
    return text.strip()


def _column_scope(header_path, *, paired_consolidated=False):
    """Scope belongs to a header level, not to the whole concatenated path."""
    if paired_consolidated:
        return Scope.CONSOLIDATED
    for part in reversed(header_path):
        text = _without_column_period_tokens(part)
        # This is an equity component hierarchy, never a scope column.
        if re.search(r"归属于?母公司(?:所有者|股东)?权益", text):
            continue
        if re.fullmatch(r"(?:合并|集团)(?:数|金额|报表)?", text):
            return Scope.CONSOLIDATED
        if re.fullmatch(r"(?:母公司|本公司)(?:数|金额|报表)?", text):
            return Scope.PARENT
        if (re.fullmatch(r"公司(?:数|金额|报表)?", text)
                and _period_token(part)):
            return Scope.PARENT
    return Scope.UNKNOWN


def _column_scopes(columns):
    """Resolve a bare 公司 only beside a genuinely consolidated amount column."""
    scopes = [_column_scope(c.header_path) for c in columns]
    paired = any(scope == Scope.CONSOLIDATED for scope in scopes)
    return [Scope.PARENT if paired and scope == Scope.UNKNOWN
            and any(re.fullmatch(r"(?:公司|个别)(?:数|金额|报表)?", _without_column_period_tokens(part))
                    for part in column.header_path)
            else scope for column, scope in zip(columns, scopes)]


_BANNER_METADATA = re.compile(
    r"编制单位|金额单位|计量单位|单位[：:]|报表日期|报告期|会计期间|项目[\\/]|表名|"
    r"^(?:合并|母公司|公司)?(?:资产负债表|利润表|损益表|现金流量表|(?:所有者|股东)权益.*(?:增减)?变动.*表)$"
)


def _is_wide_banner(row, width):
    """A repeated metadata/title value is not one heading per amount column.

    The same expanded text can occur in ordinary body rows (for example a
    row of “合计”). Only metadata or a statement title qualifies, so body
    values are never removed from parsing or exported data.
    """
    if width < 3 or not row or not compact(row[0]):
        return False
    values = [compact(cell) for cell in row if compact(cell)]
    if len(set(values)) != 1 or len(values) < width - 1:
        return False
    return bool(_BANNER_METADATA.search(values[0])) and not parse_amount(values[0])[0]


def _manifest_candidates(manifest: Dict[str, Any], original_page: Optional[int]) -> List[Dict[str, Any]]:
    if original_page is None: return []
    return [s for s in manifest.get("statements", []) if original_page in s.get("core_pages", [])]


def _period_token(text):
    """Keep complete reporting intervals, including audit-style headings."""
    from calendar import monthrange
    from datetime import date
    from .periods import normalize_period_text, parse_period
    text = normalize_period_text(text)
    if re.search(r"截至.*止(?:\d+|[一二三四五六七八九十百零〇○ＯO]+)个月期间$", text):
        if parse_period(text) is None:
            return None

    # These headings include a closing date but describe a cumulative flow
    # period. Parse them before the single-date fallback below.
    parsed_period = parse_period(text)
    if parsed_period:
        if (not parsed_period.instantaneous
                and parsed_period.start == date(parsed_period.end.year, 1, 1)
                and parsed_period.end == date(parsed_period.end.year, 12, 31)):
            return str(parsed_period.end.year)
        return (parsed_period.start.isoformat() + "/" + parsed_period.end.isoformat()
                if not parsed_period.instantaneous else parsed_period.end.isoformat())

    date_pattern = r"((?:19|20)\d{2})年(\d{1,2})月(\d{1,2})日|((?:19|20)\d{2})[-/.](\d{1,2})[-/.](\d{1,2})"
    dated = list(re.finditer(date_pattern, text))
    if dated:
        parsed = []
        for match in dated:
            parts = match.groups()[:3] if match.group(1) else match.groups()[3:]
            try: parsed.append(date(*map(int, parts)))
            except ValueError: return None
        if len(parsed) == 2 and re.fullmatch(r"(?:至|到|~|～|—|–|-|/|－)+", text[dated[0].end():dated[1].start()]):
            return parsed[0].isoformat() + "/" + parsed[1].isoformat() if parsed[0] <= parsed[1] else None
        return parsed[0].isoformat() if len(parsed) == 1 else None
    months = re.search(r"((?:19|20)\d{2})年(\d{1,2})(?:月)?(?:至|到|~|～|—|–|-|－)(\d{1,2})月", text)
    if months:
        year, first, last = map(int, months.groups())
        if 1 <= first <= last <= 12:
            return f"{year:04d}-{first:02d}-01/{year:04d}-{last:02d}-{monthrange(year, last)[1]:02d}"
        return None
    half = re.search(r"((?:19|20)\d{2})年?(上半年|下半年|半年度)", text)
    if half:
        year, label = half.groups()
        return year + ("-07-01/" + year + "-12-31" if label == "下半年" else "-01-01/" + year + "-06-30")
    quarter = re.search(r"((?:19|20)\d{2})年?(第|前)?([一二三四1-4])季度", text)
    if quarter:
        year, qualifier, number = quarter.groups()
        year, number = int(year), int(number) if number.isdigit() else "一二三四".index(number) + 1
        last = number * 3
        first = 1 if qualifier == "前" or re.search(r"累计|年初至", text) else last - 2
        return f"{year:04d}-{first:02d}-01/{year:04d}-{last:02d}-{monthrange(year, last)[1]:02d}"
    month = re.search(r"((?:19|20)\d{2})年(\d{1,2})月", text)
    if month:
        return None
    match = re.search(r"(?:19|20)\d{2}", text)
    return match.group() if match else None


def _text_period_role(text):
    text = compact(text)
    if re.search(r"年初至|年初到|本年累计|本期累计|本季|本季度|本报告期|当期|当季", text):
        return "prior" if re.search(r"上年|去年|上期", text) else "current"
    if re.search(r"期初|年初|上期|上年|上年度|上季|去年", text): return "prior"
    if re.search(r"本期|本年|本年度|期末|年末|年终", text): return "current"
    return None


def _period_end(period):
    if not period: return None
    return period.rsplit("/", 1)[-1] if "/" in period else period + "-12-31" if len(period) == 4 else period


def _is_period_heading(text):
    text = compact(text)
    if re.fullmatch(r"(?:本|上)(?:期|年|年度|季度)(?:同期)?(?:金额|余额|发生额|数)?|(?:期末|期初|年末|年初)(?:余额|数)", text): return True
    if re.fullmatch(r"(?:19|20)\d{2}", text): return True
    heading = re.sub(r"(?:金额|发生额|余额)$", "", text)
    allowed = r"[0-9年月日度第前季一二三四五六七八九十上下半至到累计截至止个期间年度末~～—–/\.\-－]+"
    return bool(_period_token(text) and re.fullmatch(allowed, heading))


def _body_ordinal_indices(matrix, start):
    rows = [row for row in matrix[start:] if row and compact(row[0]) and not _structure_type(row)]
    if len(rows) < 4:
        return []
    width = max(map(len, rows))
    indices = []
    for index in range(1, width):
        values = [compact(row[index]) for row in rows if index < len(row) and compact(row[index])]
        numbers = [int(value) for value in values if re.fullmatch(r"[1-9]\d*", value)]
        # A body sequence is weak evidence: legitimate financial amounts can
        # themselves happen to be 2, 3, 4, 5. Only the conventional 1..N row
        # index is distinctive enough to remove a column when its header is lost.
        if (len(numbers) < 4 or len(numbers) / len(values) < .8
                or max(numbers) > max(len(rows) + 5, 80)
                or any(re.search(r"\d+[.,]\d{2}$", value) for value in values)):
            continue
        if (numbers and numbers[0] == 1 and len(numbers) >= 4 and len(set(numbers)) == len(numbers)
                and all(1 <= right - left <= 3 for left, right in zip(numbers, numbers[1:]))
                and numbers == sorted(numbers)):
            indices.append(index)
    return indices


def _column_number_grid(values):
    ignored_labels = {"栏次", "列次", "行次", "序号"}
    cleaned = [compact(value) for value in values
               if compact(value) not in ignored_labels
               and not re.fullmatch(r"[-—–−_]*", compact(value))]
    if len(cleaned) < 4 or not all(re.fullmatch(r"[1-9]\d*", value) for value in cleaned):
        return False
    numbers = [int(value) for value in cleaned]
    return max(numbers) <= 40 and all(1 <= right - left <= 3 for left, right in zip(numbers, numbers[1:]))


def _structure_type(row, matrix=None, row_index=None, kind=None):
    values = [compact(x) for x in row if compact(x)]
    if not values: return "blank"
    width = max((len(item) for item in matrix), default=len(row)) if matrix is not None else len(row)
    if _is_wide_banner(row, width):
        return "table_metadata"
    if re.match(r"(?:项目[\\/])?(?:编制单位|金额单位|单位)[：:]", values[0]):
        return "table_metadata"
    leading = compact(row[0]) if row else ""
    row_numbers = [compact(value) for value in row]
    if (_column_number_grid(row_numbers)
            and all(value in {"栏次", "列次", "行次", "序号"}
                    or re.fullmatch(r"[-—–−_]*|[1-9]\d*", value)
                    for value in row_numbers)):
        return "column_numbers"
    number_cells = [compact(value) for value in row[1:] if compact(value)]
    if (leading in ("栏次", "列次", "行次", "序号", "")
            or re.fullmatch(r"[-—–−_]+", leading)):
        if _column_number_grid(number_cells):
            return "column_numbers"
    if leading in ("栏次", "列次", "行次", "序号"):
        return "header"
    # A short damaged label plus an ordinal grid can still be structural. A
    # damaged first ordinal additionally needs independent body ordinal evidence.
    near_label = len(values[0]) == 2 and any(sum(a != b for a, b in zip(values[0], label)) == 1
                                           for label in ("栏次", "列次", "行次", "序号"))
    numbered = [value for value in values[1:] if value]
    if near_label and _column_number_grid(numbered):
        return "column_numbers"
    if near_label and len(numbered) >= 5 and all(re.fullmatch(r"\d+", value) for value in numbered):
        nums = list(map(int, numbered))
        damaged_first = (nums[1:] == list(range(nums[1], nums[1] + len(nums) - 1))
                         and nums[0] != nums[1] - 1)
        if (damaged_first and kind == StatementKind.EQUITY_CHANGES and matrix is not None
                and row_index is not None and _body_ordinal_indices(matrix, row_index + 1)):
            return "column_numbers"
    if _is_label_header(values[0]) and not any(
            parse_amount(value)[0] is not None and not _is_period_heading(value) for value in values[1:]):
        return "header"
    if all(_is_period_heading(v) for v in values):
        return "period_header"
    return None


def _header_boundary(matrix: List[List[str]], kind: StatementKind) -> int:
    from .table_structure import empty_section_heading
    for row_index, row in enumerate(matrix):
        if (row_index > 0 and row and empty_section_heading(kind, normalize_subject(row[0])[0])
                and all(not compact(cell) or re.fullmatch(r"[-—–−_]+", compact(cell))
                        or compact(cell) == compact(row[0]) for cell in row[1:])):
            return row_index
        if _structure_type(row, matrix, row_index, kind): continue
        label = compact(row[0]) if row else ""
        amount_count = sum(parse_amount(cell)[0] is not None for cell in row)
        amounts = [cell for cell in row if parse_amount(cell)[0] is not None]
        if row_index == 0 and amounts and all(_is_period_heading(cell) for cell in amounts):
            continue
        if kind == StatementKind.EQUITY_CHANGES:
            if re.search(r"(?:上年|本年|本期|上期).*(?:余额|增减)|综合收益总额|所有者投入", label):
                return row_index
        elif FINANCIAL_START.search(label) and (amount_count or not re.search(r"表$", label)):
            return row_index
        if label and not re.fullmatch(r"\d{4}(?:年)?", label) and (
                amount_count or any(parse_amount(cell)[1] == "dash" for cell in row[1:])):
            return row_index
    # Keep all rows when OCR omitted recognizable headers; warn upstream.
    return 1 if len(matrix) > 1 and any(_is_label_header(x) for x in matrix[0]) else 0


def _column_role(label: str, kind: StatementKind) -> str:
    text = compact(label)
    if kind == StatementKind.EQUITY_CHANGES: return "equity_component"
    if re.search(r"期末|年末|年终", text): return "ending"
    if re.search(r"期初|年初", text): return "opening"
    return _text_period_role(text) or "unknown"


def _extend_independent_equity_periods(columns: List[Column]) -> None:
    """Apply one explicit table period to independently headed equity totals.

    OCR may stop the period colspan at the parent-equity group while keeping
    the minority and grand-total headers outside it. Their own component names
    establish financial meaning; a single unambiguous period establishes only
    the period. Neither their positions nor their amounts are evidence.
    """
    explicit = [c for c in columns if c.period_role != "unknown" and not c.period_inferred]
    periods = {(c.period_role, c.period) for c in explicit}
    if not periods or any("PERIOD_CONFLICT" in e for c in explicit for e in c.period_evidence):
        return
    independent = {"少数股东权益", "所有者权益合计", "股东权益合计"}
    components = [compact(c.header_path[-1]) if c.header_path else "" for c in columns]
    period_headers_by_key = {}
    for c in explicit:
        key = (c.period_role, c.period)
        period_headers_by_key.setdefault(key, set()).update(
            part for part in c.header_path if _period_token(part) or _is_period_heading(part))

    # A common OCR defect leaves the final minority/equity-total column outside
    # the preceding colspan.  In that case inherit the immediately preceding
    # *contiguous* explicit period group, even when the table has both current
    # and prior groups.  Never infer across an explicit period conflict.
    ordered = sorted(columns, key=lambda c: c.matrix_column_index)
    for position, (column, component) in enumerate(zip(ordered, [
            components[columns.index(c)] for c in ordered])):
        if column.period_role != "unknown" or component not in independent:
            continue
        previous = ordered[position - 1] if position else None
        if previous is None or previous.period_role == "unknown" or previous.period_inferred:
            continue
        key = (previous.period_role, previous.period)
        run = []
        cursor = position - 1
        while cursor >= 0:
            candidate = ordered[cursor]
            if (candidate.period_role, candidate.period) != key or candidate.period_inferred:
                break
            run.append(candidate)
            cursor -= 1
        if not run:
            continue
        run_components = {compact(c.header_path[-1]) if c.header_path else "" for c in run}
        if component in run_components:
            continue
        period_headers = sorted(period_headers_by_key.get(key, set()))
        if not period_headers:
            continue
        column.period_role, column.period = key
        column.role = key[0]
        column.period_evidence.append("前一明确期间列组补充独立科目列：" + " / ".join(period_headers))


def _make_columns(matrix: List[List[str]], boundary: int, kind: StatementKind) -> Tuple[List[Column], List[int], List[int]]:
    if not matrix: return [], [], []
    headers = [row for i, row in enumerate(matrix[:boundary])
               if _structure_type(row, matrix, i, kind) not in ("column_numbers", "table_metadata")]
    width = max(len(row) for row in matrix)
    paths = []
    for index in range(width):
        path = []
        for row in headers:
            text = clean_text(row[index]) if index < len(row) else ""
            if text and text not in path: path.append(text)
        paths.append(path)
    labels = []
    for index, path in enumerate(paths):
        label_header = any(_is_label_header(value) for value in path)
        damaged_label = any(compact(value) in {"项", "科"} for value in path)
        body_values = [row[index] for row in matrix[boundary:] if index < len(row) and compact(row[index])]
        if label_header and (not damaged_label or index == 0 and _column_has_subject_evidence(body_values)):
            labels.append(index)
    notes = [index for index, path in enumerate(paths) if any(re.search(r"附注|注释|行次|栏次|列次|序号", compact(x)) for x in path)]
    if not labels:
        # OCR can lose the 项目 heading while leaving 栏次/行次 in its place.
        # A header word alone is not enough to exclude a column: when its body
        # is overwhelmingly account text rather than ordinals or note numbers,
        # the body proves it is the subject column.
        for index in list(notes):
            values = [row[index] for row in matrix[boundary:] if index < len(row) and compact(row[index])]
            explicit_note = any(re.search(r"附注|注释", compact(value)) for value in paths[index])
            other_subject = any(
                other_index != index and other_index not in notes
                and _column_has_subject_evidence(
                    [row[other_index] for row in matrix[boundary:]
                     if other_index < len(row) and compact(row[other_index])])
                for other_index in range(width))
            if explicit_note and other_subject:
                continue
            subject_count = sum(parse_amount(value)[1] == "unparseable"
                                and bool(re.search(r"[一-鿿]", value))
                                and not _is_note_reference(value) for value in values)
            note_count = sum(_is_note_reference(value) for value in values)
            number_count = sum(parse_amount(value)[0] is not None for value in values)
            if subject_count >= 2 and subject_count > note_count and subject_count > number_count:
                notes.remove(index)
    if not labels:
        # A subject column is defined by the body data, regardless of its
        # header wording or a leading ordinal/reference column.
        for index in range(width):
            if index in notes:
                continue
            values = [row[index] for row in matrix[boundary:] if index < len(row) and compact(row[index])]
            text_count = sum(parse_amount(value)[1] == "unparseable"
                             and bool(re.search(r"[\u4e00-\u9fff]|[A-Za-z]{2,}", value))
                             for value in values)
            number_count = sum(parse_amount(value)[0] is not None for value in values)
            if text_count > number_count:
                if labels and not any(
                        parse_amount(row[column])[0] is not None
                        for row in matrix[boundary:]
                        for column in range(labels[-1] + 1, index)
                        if column < len(row) and column not in notes):
                    notes.append(index)
                else:
                    labels.append(index)
        if not labels:
            labels = [next((i for i in range(width) if i not in notes), 0)]
    alignment, alignment_evidence = {}, []
    if kind == StatementKind.EQUITY_CHANGES:
        ordinal = _body_ordinal_indices(matrix, boundary)
        # A consecutive 1..N body column is a row index even when OCR gives
        # its spanning header unrelated text such as "会计".
        notes.extend(index for index in ordinal if paths[index] and index not in notes)
        missing = [i for i in ordinal if i not in notes]
        numbered = any(_structure_type(row, matrix, i, kind) == "column_numbers" for i, row in enumerate(matrix[:boundary]))
        def component_path(path):
            return [x for x in path if not _period_token(x)
                    and not _is_period_heading(x)
                    and not re.fullmatch(r"归属于?母公司(?:所有者|股东)?权益", compact(x))
                    and not _is_label_header(x)]
        blank_heading = [i for i, path in enumerate(paths) if i not in labels + notes and not component_path(path)]
        headed = [i for i, path in enumerate(paths) if i not in labels + notes and component_path(path)]
        body_indices = [i for i in range(width) if i not in labels + notes + ordinal]
        if numbered and len(missing) == len(blank_heading) == 1 and len(headed) == len(body_indices):
            alignment = dict(zip(body_indices, headed))
            notes += missing
            alignment_evidence = ["正文独立连续行次列=" + str(missing[0]),
                                  "表头唯一无科目槽=" + str(blank_heading[0]),
                                  "栏次结构行及明确科目序列共同确认表头/数据对齐"]
    ordinal = _body_ordinal_indices(matrix, boundary)
    financial_header = re.compile(
        r"资产|负债|权益|股东|资本|公积|盈余|利润|收入|费用|现金|存货|应收|应付|股本|"
        r"成本|税金|折旧|投资|借款|薪酬|补助|减值|准备|经营|投资|筹资|实收|未分配|少数"
    )
    for index in ordinal:
        header_path = paths[alignment.get(index, index)]
        has_period = any(_is_period_heading(part) for part in header_path)
        has_account = any(financial_header.search(compact(part)) for part in header_path)
        if not has_period and not has_account and index not in notes:
            notes.append(index)
    # Conventional notes column can be identified from its row values even if
    # OCR dropped the header. It is never parsed as money.
    for index in range(1, width):
        populated = [row[index] for row in matrix[boundary:] if index < len(row) and row[index]]
        if index not in labels and index not in notes and populated:
            note_count = sum(_is_note_reference(x) for x in populated)
            if note_count > len(populated) / 2: notes.append(index)
    columns = []
    for index in range(width):
        if index in labels or index in notes: continue
        header_index = alignment.get(index, index)
        path = paths[header_index]
        # An entirely text-empty, headerless column (including an img-only
        # spacer) has no financial identity. Keep the HTML/full structure grid
        # and original matrix indices, but do not manufacture monetary cells.
        if (not path or kind == StatementKind.EQUITY_CHANGES and all(_is_period_heading(x) for x in path)) and all(
                not compact(row[index]) for row in matrix[boundary:] if index < len(row)):
            continue
        label = " / ".join(path) if path else "未识别列%d" % (index + 1)
        role = _column_role(label, kind)
        years = re.findall(r"(?:19|20)\d{2}", label)
        period = _period_token(label)
        if period and re.fullmatch(r"\d{4}-\d{2}-\d{2}", period) and kind in (StatementKind.INCOME_STATEMENT, StatementKind.CASH_FLOW):
            from datetime import date
            closing = date.fromisoformat(period)
            cumulative = bool(re.search(r"本年累计|年初累计|年初至|年初到", compact(label)))
            quarterly = bool(re.search(r"本季(?:度)?|当季(?:度)?|上年同季(?:度)?", compact(label)))
            if cumulative or quarterly:
                start_month = 1 if cumulative else ((closing.month - 1) // 3) * 3 + 1
                period = date(closing.year, start_month, 1).isoformat() + "/" + closing.isoformat()
        column_scope = _column_scope(path) if kind != StatementKind.EQUITY_CHANGES else Scope.UNKNOWN
        columns.append(Column(identifier="column_%d" % (index + 1), label=label, header_path=path,
                              role=role, period=period, matrix_column_index=index,
                              header_matrix_column_index=header_index if alignment else None,
                              header_alignment_evidence=list(alignment_evidence),
                              scope=column_scope if column_scope != Scope.UNKNOWN else None))
    if kind == StatementKind.EQUITY_CHANGES:
        metadata_periods = set()
        for i, row in enumerate(matrix[:boundary]):
            if _structure_type(row, matrix, i, kind) == "table_metadata":
                metadata_periods.update(_period_token(clean_text(cell)) for cell in row if compact(cell))
        metadata_periods.discard(None)
        if len(metadata_periods) == 1:
            period = next(iter(metadata_periods))
            for column in columns:
                if not column.period:
                    column.period = period
                    column.period_evidence.append("表级编制期间元信息（未进入列头语义）：" + period)
    dates = sorted({_period_end(c.period) for c in columns if c.period})
    for c in columns:
        label = compact(c.label)
        textual = _text_period_role(label)
        chronological = ("current" if _period_end(c.period) == dates[-1] else "prior") if c.period and len(dates) > 1 else None
        c.period_role = chronological or textual or ("current" if c.period else "unknown")
        if textual and chronological and textual != chronological:
            c.period_evidence.append("PERIOD_CONFLICT:日期与本/上期文字矛盾")
        c.period_evidence += ([c.period] if c.period else []) + ([textual] if textual else [])
        if kind != StatementKind.EQUITY_CHANGES and c.period_role != "unknown":
            c.role = ("ending" if c.period_role == "current" else "opening") if kind == StatementKind.BALANCE_SHEET else c.period_role
    if kind == StatementKind.EQUITY_CHANGES:
        _extend_independent_equity_periods(columns)
    if (len(columns) == 2 and kind in (StatementKind.BALANCE_SHEET, StatementKind.INCOME_STATEMENT, StatementKind.CASH_FLOW)
            and all(c.period_role == "unknown" for c in columns) and not dates
            and len({c.scope for c in columns if c.scope}) <= 1
            and not any(_column_scope(c.header_path) != Scope.UNKNOWN for c in columns)
            and not any('PERIOD_CONFLICT' in e for c in columns for e in c.period_evidence)):
        for c, role in zip(columns, ('current', 'prior')):
            c.period_role = role
            c.role = ('ending' if role == 'current' else 'opening') if kind == StatementKind.BALANCE_SHEET else role
            c.period_evidence.append('DEFAULT_TWO_COLUMNS:表头缺失，默认第一金额列为报告期；请核对')
    if columns and all(c.period_role == "unknown" for c in columns) and not dates:
        for c in columns:
            if kind == StatementKind.EQUITY_CHANGES:
                # Equity columns are components, not successive periods.
                c.period_inferred = True
                c.period_evidence.append("权益表头未给出期间，须由已确认上下文补充")
    if kind == StatementKind.EQUITY_CHANGES:
        known_roles = {c.period_role for c in columns if c.period_role != "unknown" and not c.period_inferred}
        if len(known_roles) == 1:
            role = next(iter(known_roles))
            period_headers = sorted({part for column in columns if column.period_role == role
                                     for part in column.header_path if _is_period_heading(part)})
            if period_headers:
                evidence = "同一权益表唯一明确期间组别补充未标期间列：" + " / ".join(period_headers)
                known_periods = {column.period for column in columns
                                 if column.period_role == role and column.period and not column.period_inferred}
                inherited_period = next(iter(known_periods)) if role == "prior" and len(known_periods) == 1 else None
                for column in columns:
                    if column.period_role == "unknown" and not column.period_inferred:
                        column.period_role = role
                        column.role = role
                        if inherited_period:
                            column.period = inherited_period
                            column.period_evidence.append("同一单期权益表唯一明确比较期补充未标期间列：" + inherited_period)
                        column.period_evidence.append(evidence)
    for c in columns:
        component = (_equity_component_path(c.header_path) if kind == StatementKind.EQUITY_CHANGES
                     else [compact(x) for x in c.header_path if not _period_token(x) and not _is_period_heading(x)])
        c.semantic_identifier = c.period_role + ":" + (c.period or c.period_role) + ":" + ("/".join(component) if kind == StatementKind.EQUITY_CHANGES else "amount")
    if kind != StatementKind.EQUITY_CHANGES:
        for column, column_scope in zip(columns, _column_scopes(columns)):
            column.scope = column_scope if column_scope != Scope.UNKNOWN else None
    # Additional measures in the same period retain their own header paths.
    # Repeated period columns in separate side-by-side panels still share
    # the same amount identity because they belong to different subject rows.
    groups = {}
    for column in columns:
        owner = max((index for index in labels if index < column.matrix_column_index), default=-1)
        groups.setdefault((owner, column.semantic_identifier), []).append(column)
    for duplicates in groups.values():
        if len(duplicates) < 2:
            continue
        paths = ["/".join(compact(part) for part in column.header_path) for column in duplicates]
        for column, path in zip(duplicates, paths):
            component = path if path and paths.count(path) == 1 else "matrix_" + str(column.matrix_column_index)
            column.semantic_identifier += "/" + component
    return columns, labels, notes


def _align_missing_equity_label_header(matrix, boundary):
    width = max((len(row) for row in matrix), default=0)
    if width < 3 or boundary < 1:
        return matrix
    header_rows = [index for index in range(boundary)
                   if _structure_type(matrix[index], matrix, index, StatementKind.EQUITY_CHANGES)
                   not in ("column_numbers", "table_metadata", "blank")]
    if not header_rows:
        return matrix
    secondary = {"行次", "附注", "注释", "序号", "编号"}
    if any(compact(matrix[index][0] if matrix[index] else "") not in secondary
           or compact(matrix[index][width - 1] if len(matrix[index]) >= width else "")
           for index in header_rows):
        return matrix
    body_rows = [row for index, row in enumerate(matrix[boundary:], boundary)
                 if row and compact(row[0]) and _structure_type(row, matrix, index, StatementKind.EQUITY_CHANGES)
                 not in ("column_numbers", "table_metadata", "blank")]
    if not body_rows:
        return matrix
    labels = [compact(row[0]) for row in body_rows]
    if not any(FINANCIAL_START.search(normalize_subject(label)[0])
               or re.search(r"[\u4e00-\u9fff]{2,}", normalize_subject(label)[0]) for label in labels):
        return matrix
    ordinals = [compact(row[1]) if len(row) > 1 else "" for row in body_rows]
    numeric_ordinals = [int(value) for value in ordinals if re.fullmatch(r"[1-9]\d*", value)]
    if (len(numeric_ordinals) < 4 or numeric_ordinals[:4] != [1, 2, 3, 4]
            or numeric_ordinals != list(range(1, len(numeric_ordinals) + 1))):
        return matrix
    if not any(len(row) >= width and parse_amount(row[width - 1])[0] is not None for row in body_rows):
        return matrix
    aligned = [list(row) for row in matrix]
    for index in header_rows:
        row = (aligned[index] + [""] * width)[:width]
        aligned[index] = ["项目"] + row[:width - 1]
    return aligned


def _scope_latest_period_end(fragments, scope):
    from .periods import parse_period
    ends = [parsed.end for fragment in fragments if fragment.scope == scope
            for column in fragment.columns if column.period and not column.period_inferred
            and not any("PERIOD_CONFLICT" in evidence for evidence in column.period_evidence)
            if (parsed := parse_period(column.period)) is not None]
    return max(ends) if ends else None


def _scope_year_roles(fragments, scope):
    """Map every explicit year in a scope against its latest known end date."""
    from .periods import parse_period
    latest = _scope_latest_period_end(fragments, scope)
    if latest is None:
        return {}
    roles = {}
    for fragment in fragments:
        if fragment.scope != scope or fragment.kind == StatementKind.EQUITY_CHANGES:
            continue
        for column in fragment.columns:
            if (not column.period or column.period_inferred
                    or any("PERIOD_CONFLICT" in evidence for evidence in column.period_evidence)):
                continue
            parsed = parse_period(column.period)
            if parsed is not None:
                roles[column.period[:4]] = "current" if parsed.end == latest else "prior"
    return roles


def _resolve_equity_year_roles(fragment, confirmed):
    if fragment.kind != StatementKind.EQUITY_CHANGES:
        return
    roles = _scope_year_roles(confirmed, fragment.scope)
    for column in fragment.columns:
        # Explicit periods on other statements establish the latest year even
        # when there are three or more comparative columns/tables.
        if not column.period or column.period_inferred or re.search(r"本期|本年|本年度|上期|上年|上年度", compact(column.label)):
            continue
        role = roles.get(column.period[:4])
        if role:
            column.period_role = role
            column.role = role
            column.semantic_identifier = role + ":" + column.period + ":" + _component(column)
            column.period_evidence.append("同口径最晚明确截止日确定权益表期间角色：" + ";".join(year + "=" + roles[year] for year in sorted(roles)))


def _apply_latest_scope_period_roles(report):
    """Make the latest explicit close date the sole reporting-period role."""
    from .periods import parse_period
    for scope in {fragment.scope for fragment in report.statements}:
        latest = _scope_latest_period_end(report.statements, scope)
        if latest is None:
            continue
        for fragment in report.statements:
            if fragment.scope != scope:
                continue
            for column in fragment.columns:
                if (not column.period or column.period_inferred
                        or any("PERIOD_CONFLICT" in evidence for evidence in column.period_evidence)):
                    continue
                parsed = parse_period(column.period)
                if parsed is None:
                    continue
                role = "current" if parsed.end == latest else "prior"
                if column.period_role != role:
                    column.period_role = role
                    column.period_evidence.append("同口径截止日收敛：最新截止日=" + latest.isoformat())
                column.role = (("ending" if role == "current" else "opening")
                               if fragment.kind == StatementKind.BALANCE_SHEET else role)
                component = (column.semantic_identifier or "").split(":", 2)[-1]
                column.semantic_identifier = role + ":" + (column.period or role) + ":" + component
            explicit = [column for column in fragment.columns
                        if column.period and not column.period_inferred
                        and not any("PERIOD_CONFLICT" in evidence for evidence in column.period_evidence)]
            explicit_periods = {column.period for column in explicit}
            if (fragment.kind == StatementKind.EQUITY_CHANGES
                    and explicit and len(explicit_periods) == 1
                    and all(column.period_role == "prior" for column in explicit)):
                period = next(iter(explicit_periods))
                for column in fragment.columns:
                    if (column in explicit or
                            (column.period and not column.period_inferred)):
                        continue
                    column.period = period
                    column.period_role = "prior"
                    column.role = "prior"
                    column.period_inferred = True
                    component = (column.semantic_identifier or "").split(":", 2)[-1]
                    column.semantic_identifier = "prior:" + period + ":" + component
                    column.period_evidence.append("单期表所有明确期间列均为往期，继承往期期间：" + period)

    _prove_equity_period_roles(report)


def _equity_proof_key(value):
    text = compact(value)
    text = re.sub(r"^[一二三四五六七八九十\d]+[、.．)）]*", "", text)
    text = re.sub(r"[()（）]", "", text)
    aliases = (
        ("实收资本", r"实收资本(?:或股本)?|股本"),
        ("未分配利润", r"未分配利润"),
        ("所有者权益合计", r"所有者权益(?:或股东权益)?合计|股东权益合计"),
        ("资本公积", r"资本公积"),
        ("盈余公积", r"盈余公积"),
        ("其他综合收益", r"其他综合收益"),
        ("专项储备", r"专项储备"),
        ("一般风险准备", r"一般风险准备|风险准备"),
        ("少数股东权益", r"少数股东权益"),
    )
    for canonical, pattern in aliases:
        if re.fullmatch(pattern, text):
            return canonical
    return None


def _equity_proof_row(fragment, expression):
    rows = [row for row in fragment.rows
            if re.search(expression, compact(row.subject_normalized))]
    return rows[0] if len(rows) == 1 else None


def _equity_proof_values(fragment, row):
    if row is None:
        return {}
    from .header_recovery import _known_component
    values = {}
    for column in fragment.columns:
        component = _known_component(column.header_path)
        if component is None:
            continue
        cell = next((item for item in row.cells if item.column_identifier == column.identifier), None)
        if cell is None or cell.value is None:
            continue
        amount = cell.value * (cell.unit_multiplier_to_yuan or Decimal(1))
        values.setdefault(component, set()).add(amount)
    return {key: next(iter(amounts)) for key, amounts in values.items() if len(amounts) == 1}


def _equity_end_values(fragment):
    return _equity_proof_values(fragment,
        _equity_proof_row(fragment, r"^(?:本年|本期|当年|当期)?(?:年末|期末)(?:余额|数)$"))


def _equity_open_values(fragment):
    row = _equity_proof_row(fragment, r"^上年年末(?:余额|数)$")
    if row is None:
        row = _equity_proof_row(fragment, r"^(?:本年年初|年初|期初)(?:余额|数)$")
    return _equity_proof_values(fragment, row)


def _equity_comprehensive_total(fragment):
    row = _equity_proof_row(fragment, r"综合收益总额")
    return _equity_proof_values(fragment, row).get("所有者权益合计")


def _balance_equity_values(report, scope, role):
    values = {}
    selected_columns = []
    for fragment in report.statements:
        if fragment.kind != StatementKind.BALANCE_SHEET or fragment.scope != scope:
            continue
        selected_columns.extend((fragment, column) for column in fragment.columns
                                if column.period_role == role and column.period
                                and not column.period_inferred
                                and not any("PERIOD_CONFLICT" in item for item in column.period_evidence))
    for fragment, column in selected_columns:
        for row in fragment.rows:
            key = _equity_proof_key(row.subject_normalized)
            if key is None:
                continue
            cell = next((item for item in row.cells if item.column_identifier == column.identifier), None)
            if cell is None or cell.value is None:
                continue
            amount = cell.value * (cell.unit_multiplier_to_yuan or Decimal(1))
            values.setdefault(key, set()).add(amount)
    return {key: next(iter(amounts)) for key, amounts in values.items() if len(amounts) == 1}


def _income_comprehensive_total(report, scope, role):
    preferred, fallback = set(), set()
    for fragment in report.statements:
        if fragment.kind != StatementKind.INCOME_STATEMENT or fragment.scope != scope:
            continue
        columns = [column for column in fragment.columns if column.period_role == role
                   and column.period and not column.period_inferred
                   and not any("PERIOD_CONFLICT" in item for item in column.period_evidence)]
        for row in fragment.rows:
            subject = compact(row.subject_normalized)
            if not re.search(r"(?:综合收益总额|净利润)$", subject):
                continue
            for column in columns:
                cell = next((item for item in row.cells if item.column_identifier == column.identifier), None)
                if cell is None or cell.value is None:
                    continue
                amount = cell.value * (cell.unit_multiplier_to_yuan or Decimal(1))
                (preferred if "综合收益总额" in subject else fallback).add(amount)
    candidates = preferred or fallback
    return next(iter(candidates)) if len(candidates) == 1 else None


def _annual_equity_period(report, scope, role, balance_period):
    from .periods import parse_period
    balance = parse_period(balance_period)
    if balance is None or balance.end.month != 12 or balance.end.day != 31:
        return None
    periods = set()
    for fragment in report.statements:
        if fragment.kind != StatementKind.INCOME_STATEMENT or fragment.scope != scope:
            continue
        for column in fragment.columns:
            if (column.period_role == role and column.period and not column.period_inferred
                    and not any("PERIOD_CONFLICT" in item for item in column.period_evidence)):
                parsed = parse_period(column.period)
                if (parsed and not parsed.instantaneous and parsed.end == balance.end
                        and parsed.start.month == 1 and parsed.start.day == 1):
                    periods.add(column.period)
    if len(periods) == 1:
        return next(iter(periods))
    return None


def _prove_equity_period_pair(report, first, second):
    from .periods import parse_period
    from .header_recovery import _known_component

    if (first.scope != second.scope or len(first.original_pdf_pages) != 1
            or len(second.original_pdf_pages) != 1
            or abs(first.original_pdf_pages[0] - second.original_pdf_pages[0]) != 1):
        return False
    first_columns = sorted(first.columns, key=lambda column: column.matrix_column_index)
    second_columns = sorted(second.columns, key=lambda column: column.matrix_column_index)
    if (not first_columns or len(first_columns) != len(second_columns)
            or [column.matrix_column_index for column in first_columns]
                != [column.matrix_column_index for column in second_columns]
            or any(_known_component(left.header_path) is None
                   or _known_component(left.header_path) != _known_component(right.header_path)
                   for left, right in zip(first_columns, second_columns))):
        return False
    if any(len({column.period for column in fragment.columns if column.period}) > 1
           for fragment in (first, second)):
        return False

    def role_set(fragment):
        return {column.period_role for column in fragment.columns}

    first_roles, second_roles = role_set(first), role_set(second)
    eligible = ((first_roles == second_roles == {"current"})
                or ({frozenset(first_roles), frozenset(second_roles)}
                    == {frozenset({"prior"}), frozenset({"unknown"})}))
    if not eligible:
        return False
    if any(any(evidence.startswith(("USER_PERIOD_SELECTION", "DEFAULT_TWO_COLUMNS:"))
               for evidence in column.period_evidence)
           for fragment in (first, second) for column in fragment.columns):
        return False
    opening_rows = {first.statement_id: _equity_open_values(first),
                    second.statement_id: _equity_open_values(second)}
    ending_rows = {first.statement_id: _equity_end_values(first),
                   second.statement_id: _equity_end_values(second)}
    if not all(opening_rows.values()) or not all(ending_rows.values()):
        return False

    assignments = []
    for fragment in (first, second):
        ending = ending_rows[fragment.statement_id]
        matched_roles = []
        for role in ("current", "prior"):
            if role_set(fragment) == {"prior"} and role != "prior":
                continue
            balance_values = _balance_equity_values(report, fragment.scope, role)
            common = set(ending) & set(balance_values)
            matched = sorted(key for key in common if ending[key] == balance_values[key])
            mismatched = sorted(key for key in common if ending[key] != balance_values[key])
            if len(matched) < 2 or mismatched:
                continue
            income_total = _income_comprehensive_total(report, fragment.scope, role)
            equity_total = _equity_comprehensive_total(fragment)
            if income_total is None or equity_total is None or income_total != equity_total:
                continue
            balance_columns = [column for statement in report.statements
                               if statement.scope == fragment.scope
                               and statement.kind == StatementKind.BALANCE_SHEET
                               for column in statement.columns
                               if column.period_role == role and column.period
                               and not column.period_inferred]
            periods = {column.period for column in balance_columns}
            if len(periods) != 1:
                continue
            balance_period = next(iter(periods))
            parsed = parse_period(balance_period)
            period = _annual_equity_period(report, fragment.scope, role, balance_period)
            if parsed is None or period is None:
                continue
            matched_roles.append((role, period, balance_period, matched, income_total))
        if len(matched_roles) != 1:
            return False
        assignments.append((fragment, matched_roles[0]))

    by_role = {assignment[1][0]: assignment for assignment in assignments}
    if set(by_role) != {"current", "prior"}:
        return False
    current_fragment = by_role["current"][0]
    prior_fragment = by_role["prior"][0]
    current_open = opening_rows[current_fragment.statement_id]
    prior_end = ending_rows[prior_fragment.statement_id]
    common = set(current_open) & set(prior_end)
    rolled = sorted(key for key in common if current_open[key] == prior_end[key])
    mismatched = [key for key in common if current_open[key] != prior_end[key]]
    if len(rolled) < 2 or mismatched:
        return False

    evidence = {
        "scope": first.scope.value,
        "pages": {first.statement_id: first.original_pdf_pages,
                  second.statement_id: second.original_pdf_pages},
        "assignments": {
            fragment.statement_id: {
                "role": role, "period": period, "balance_period": balance_period,
                "balance_equity_components": matched,
                "income_comprehensive_total_yuan": str(income_total),
            }
            for fragment, (role, period, balance_period, matched, income_total) in assignments
        },
        "rollforward_components": rolled,
        "rollforward_values_yuan": {key: str(current_open[key]) for key in rolled},
        "reference_statements": [
            {"fragment_id": statement.statement_id, "kind": statement.kind.value,
             "original_pdf_pages": statement.original_pdf_pages,
             "columns": [{"identifier": column.identifier, "role": column.period_role,
                          "period": column.period} for column in statement.columns
                         if column.period and not column.period_inferred]}
            for statement in report.statements if statement.scope == first.scope
            and statement.kind in (StatementKind.BALANCE_SHEET, StatementKind.INCOME_STATEMENT)
        ],
    }
    proof_text = "EQUITY_PERIOD_PROOF:" + json.dumps(evidence, ensure_ascii=False, sort_keys=True)
    for fragment, (role, period, _, _, _) in assignments:
        for column in fragment.columns:
            column.period_role = column.role = role
            column.period = period
            column.period_inferred = False
            column.period_evidence = [item for item in column.period_evidence
                                      if "PERIOD_CONFLICT" not in item]
            column.period_evidence.append(proof_text)
            column.semantic_identifier = role + ":" + period + ":" + _component(column)
        fragment.extraction_warnings.append(
            "相邻独立权益表期间由资产负债表、利润表及两页余额滚存共同确认；原表金额未改写")
    return True


def _prove_equity_period_roles(report):
    equity = [fragment for fragment in report.statements
              if fragment.kind == StatementKind.EQUITY_CHANGES
              and len(fragment.original_pdf_pages) == 1]
    for fragment in equity:
        peers = [other for other in equity if other is not fragment
                 and other.scope == fragment.scope
                 and abs(other.original_pdf_pages[0] - fragment.original_pdf_pages[0]) == 1]
        if len(peers) != 1:
            continue
        _prove_equity_period_pair(report, fragment, peers[0])


def _resolve_relative_flow_periods(report):
    """Resolve explicitly quarterly/cumulative labels from a unique closing date.

    Ordinary 本期/上期 remains undated: a balance-sheet closing date alone
    cannot establish the starting date of a flow statement.
    """
    from calendar import monthrange
    from datetime import date
    closing = {}
    for fragment in report.statements:
        if fragment.kind != StatementKind.BALANCE_SHEET:
            continue
        for column in fragment.columns:
            if column.period_role == "current" and column.period and re.fullmatch(r"\d{4}-\d{2}-\d{2}", column.period):
                closing.setdefault(fragment.scope, set()).add(column.period)
    for fragment in report.statements:
        if fragment.kind not in (StatementKind.INCOME_STATEMENT, StatementKind.CASH_FLOW):
            continue
        candidates = closing.get(fragment.scope, set())
        if len(candidates) != 1: continue
        anchor = date.fromisoformat(next(iter(candidates)))
        for column in fragment.columns:
            label = compact(column.label)
            if column.period or column.period_role == "unknown": continue
            quarter = bool(re.search(r"本季(?:度)?|当季(?:度)?|上年同季(?:度)?", label))
            cumulative = bool(re.search(r"本年累计|年初累计|年初至|年初到|上年累计|上期累计|上年同期累计", label))
            if not quarter and not cumulative: continue
            if column.period_role == "prior" and not re.search(r"上年|去年|上期|同期", label): continue
            year = anchor.year - (column.period_role == "prior")
            last_day = min(anchor.day, monthrange(year, anchor.month)[1])
            start = date(year, ((anchor.month - 1) // 3) * 3 + 1 if quarter and not cumulative else 1, 1)
            column.period = start.isoformat() + "/" + date(year, anchor.month, last_day).isoformat()
            column.semantic_identifier = column.period_role + ":" + column.period + ":amount"
            column.period_inferred = False
            column.period_evidence.append("明确季度/累计表头与同口径唯一资产负债表期末日期：" + anchor.isoformat())


def _set_context_period(column, period, evidence):
    column.period = period
    component = (column.semantic_identifier or "").split(":", 2)[-1]
    column.semantic_identifier = column.period_role + ":" + period + ":" + component
    column.period_evidence.extend(evidence)


def _share_capital_component(value):
    text = compact(value)
    text = re.sub(r"[()（）]", "", text)
    return text in {"实收资本", "股本", "实收资本或股本"}


def _equity_ending_value(fragment, column):
    for row in reversed(fragment.rows):
        subject = compact(row.subject_normalized)
        if not re.search(r"(?:本年|本期|当期)?年末余额$|(?:本年|本期|当期)?期末余额$", subject):
            continue
        cell = next((cell for cell in row.cells if cell.column_identifier == column.identifier), None)
        if cell and cell.value is not None:
            multiplier = cell.unit_multiplier_to_yuan or Decimal(1)
            return cell.value * multiplier
    return None


def _balance_sheet_share_capital_values(report, scope, period_role):
    from .periods import parse_period
    latest = _scope_latest_period_end(report.statements, scope)
    values = []
    for fragment in report.statements:
        if fragment.kind != StatementKind.BALANCE_SHEET or fragment.scope != scope:
            continue
        columns = []
        for column in fragment.columns:
            parsed = parse_period(column.period) if column.period and not column.period_inferred else None
            role = ("current" if parsed.end == latest else "prior") if parsed and latest else column.period_role
            if role == period_role:
                columns.append(column)
        for row in fragment.rows:
            if not _share_capital_component(row.subject_normalized):
                continue
            for column in columns:
                cell = next((cell for cell in row.cells if cell.column_identifier == column.identifier), None)
                if cell and cell.value is not None:
                    multiplier = cell.unit_multiplier_to_yuan or Decimal(1)
                    values.append(cell.value * multiplier)
    return set(values)


def _recover_missing_first_equity_component(report, fragment):
    from .periods import parse_period
    latest = _scope_latest_period_end(report.statements, fragment.scope)

    def period_role(column):
        parsed = parse_period(column.period) if column.period and not column.period_inferred else None
        if parsed and latest:
            return "current" if parsed.end == latest else "prior"
        return column.period_role

    candidates = [column for column in fragment.columns if column.matrix_column_index > 0]
    if not candidates:
        return False
    first = min(candidates, key=lambda column: column.matrix_column_index)
    if not first.label.startswith("未识别列"):
        return False
    fragment_roles = {period_role(column) for column in fragment.columns
                      if period_role(column) in {"current", "prior"}}
    references = [reference for reference in report.statements
                  if (reference is not fragment and reference.kind == StatementKind.EQUITY_CHANGES
                      and reference.scope == fragment.scope and fragment_roles
                      and fragment_roles.isdisjoint(
                          {period_role(column) for column in reference.columns
                           if period_role(column) in {"current", "prior"}})
                      and {period_role(column) for column in reference.columns
                           if period_role(column) in {"current", "prior"}})]
    if len(references) != 1:
        return False
    reference = references[0]
    reference_columns = sorted((column for column in reference.columns if column.matrix_column_index > 0),
                               key=lambda column: column.matrix_column_index)
    if not reference_columns:
        return False
    reference_first = reference_columns[0]
    reference_component = [part for part in reference_first.header_path
                           if not _period_token(part) and not _is_period_heading(part)]
    explicit_share_capital = any(_share_capital_component(part) for part in reference_component)
    following = ["/".join(part for part in column.header_path
                          if not _period_token(part) and not _is_period_heading(part))
                 for column in reference_columns[1:4]]
    standard_following = (
        bool(following) and re.search(r"其他权益工具(?:/|$).*优先股", following[0])
        and any("资本公积" in component for component in following[1:]))
    if not explicit_share_capital and not standard_following:
        return False
    ending = _equity_ending_value(fragment, first)
    if ending is None:
        return False
    if ending not in _balance_sheet_share_capital_values(report, fragment.scope, period_role(first)):
        return False
    inherited = "实收资本(或股本)"
    path = [part for part in first.header_path if _period_token(part) or _is_period_heading(part)]
    path.append(inherited)
    first.header_path = path
    first.label = " / ".join(path)
    component = _equity_component_path(path)
    first.semantic_identifier = first.period_role + ":" + (first.period or first.period_role) + ":" + "/".join(component)
    evidence = "EQUITY_FIRST_HEADER_PROOF:同口径互补期间权益表的实收资本列与资产负债表对应期末实收资本金额相符"
    first.header_alignment_evidence.append(evidence)
    for row in fragment.rows:
        for cell in row.cells:
            if cell.column_identifier == first.identifier:
                cell.column_label = first.label
    fragment.extraction_warnings.append(evidence + "；表头恢复为实收资本(或股本)，金额未改写")
    return True


def _recover_equity_headers(report):
    from .header_recovery import (prove_equity_component_header_recovery,
                                 prove_equity_header_recovery)

    def independent_page(fragment):
        if len(fragment.original_pdf_pages) != 1 or not fragment.raw_table_html:
            return False
        has_opening = any(re.search(r"(?:上年年末|年初|期初|本年年初)(?:余额|数)$",
                                    compact(row.subject_normalized)) for row in fragment.rows)
        has_ending = any(re.search(r"(?:本年|本期|当年|当期)?(?:年末|期末)(?:余额|数)$",
                                   compact(row.subject_normalized)) for row in fragment.rows)
        return has_opening and has_ending

    for fragment in report.statements:
        if fragment.kind != StatementKind.EQUITY_CHANGES or not independent_page(fragment):
            continue
        proofs = []
        for reference in report.statements:
            if (reference is fragment or reference.kind != fragment.kind
                    or reference.scope != fragment.scope or not independent_page(reference)
                    or abs(reference.original_pdf_pages[0] - fragment.original_pdf_pages[0]) != 1):
                continue
            proof = prove_equity_component_header_recovery(fragment, reference)
            if proof:
                proofs.append((reference, proof))
        if len(proofs) != 1:
            continue
        reference, proof = proofs[0]
        evidence = "HEADER_COMPONENT_PROOF:" + json.dumps({
            "reference_fragment": reference.statement_id,
            "reference_original_pdf_pages": reference.original_pdf_pages,
            **proof,
        }, ensure_ascii=False, sort_keys=True)
        for column in fragment.columns:
            path = proof["header_paths"].get(column.matrix_column_index)
            if path is None:
                continue
            column.header_path = list(path)
            column.label = " / ".join(column.header_path)
            component = _equity_component_path(column.header_path)
            if fragment.scope == Scope.PARENT:
                component = [part for part in component
                             if not re.fullmatch(r"归属于?母公司(?:所有者|股东)?权益", part)]
            column.semantic_identifier = (column.period_role + ":"
                + (column.period or column.period_role) + ":" + "/".join(component))
            column.header_alignment_evidence.append(evidence)
            for row in fragment.rows:
                for cell in row.cells:
                    if cell.column_identifier == column.identifier:
                        cell.column_label = column.label
        fragment.extraction_warnings.append(
            "权益表组件列头经相邻同口径独立页同列位置及多数已知科目共同确认；原HTML和金额未改写")

    for fragment in report.statements:
        if fragment.kind != StatementKind.EQUITY_CHANGES or len(fragment.original_pdf_pages) != 1: continue
        proofs = []
        for reference in report.statements:
            if (reference is fragment or reference.kind != fragment.kind or reference.scope != fragment.scope
                    or len(reference.original_pdf_pages) != 1
                    or abs(reference.original_pdf_pages[0] - fragment.original_pdf_pages[0]) != 1): continue
            if not {c.period_role for c in fragment.columns}.isdisjoint({c.period_role for c in reference.columns}): continue
            proof = prove_equity_header_recovery(fragment.raw_table_html, reference.raw_table_html)
            if proof:
                proofs.append((reference, proof))
        if len(proofs) != 1: continue
        reference, proof = proofs[0]
        if {c.matrix_column_index for c in fragment.columns} != set(proof["body_columns"]): continue
        evidence = "HEADER_SPAN_PROOF:" + json.dumps({"reference_fragment": reference.statement_id,
            "reference_original_pdf_pages": reference.original_pdf_pages, **proof}, ensure_ascii=False, sort_keys=True)
        for column in fragment.columns:
            column.header_path = list(proof["header_paths"][column.matrix_column_index])
            column.label = " / ".join(column.header_path)
            component = [compact(x) for x in column.header_path if not _period_token(x) and not _is_period_heading(x)]
            if fragment.scope == Scope.PARENT:
                component = [x for x in component if not re.fullmatch(r"归属于?母公司(?:所有者|股东)?权益", x)]
            column.semantic_identifier = column.period_role + ":" + (column.period or column.period_role) + ":" + "/".join(component)
            column.header_alignment_evidence.append(evidence)
            for row in fragment.rows:
                for cell in row.cells:
                    if cell.column_identifier == column.identifier: cell.column_label = column.label
        fragment.extraction_warnings.append("权益表头span经相邻同口径独立比较页逐科目顺序及正文列位置共同确认；原HTML和金额未改写")
    for fragment in report.statements:
        if fragment.kind == StatementKind.EQUITY_CHANGES and len(fragment.original_pdf_pages) == 1:
            _recover_missing_first_equity_component(report, fragment)
        if fragment.kind == StatementKind.EQUITY_CHANGES:
            for column in fragment.columns:
                component = _equity_component_path(column.header_path)
                if not component:
                    continue
                if fragment.scope == Scope.PARENT:
                    component_path = "/".join(component)
                    component_path = re.sub(r"^归属于?母公司(?:所有者|股东)?权益/", "", component_path)
                else:
                    component_path = "/".join(component)
                column.semantic_identifier = (column.period_role + ":" + (column.period or column.period_role)
                                              + ":" + component_path)


def _prior_context_period(period, label, *, stock=False):
    """A prior annual period is known; a prior interim period needs 同期."""
    from calendar import monthrange
    from datetime import date
    from .periods import parse_period
    parsed = parse_period(period)
    if parsed is None: return None
    if stock:
        # Standard balance-sheet opening / previous year-end is the preceding
        # December 31, even when this report closes in June or September.
        if re.search(r"年初|期初|上年(?:年末|期末)|上年末", compact(label)):
            return date(parsed.end.year - 1, 12, 31).isoformat()
        return None
    annual = parsed.start == date(parsed.start.year, 1, 1) and parsed.end == date(parsed.start.year, 12, 31)
    if parsed.instantaneous or not (annual or re.search(r"上年同期|去年同期|上年同季", compact(label))):
        return None
    if len(period) == 4: return str(parsed.start.year - 1)
    def prior(day):
        year = day.year - 1
        return date(year, day.month, min(day.day, monthrange(year, day.month)[1])).isoformat()
    return prior(parsed.start) + "/" + prior(parsed.end)


def _equity_heading_period(text, *, title_supported=False):
    """Preserve explicit intervals and normalize only bare December headings."""
    from .periods import parse_period
    if not title_supported:
        return None
    value = compact(text).lstrip("#")
    title_pattern = next(pattern for kind, pattern in KIND_PATTERNS
                         if kind == StatementKind.EQUITY_CHANGES)
    value = re.sub(r"^(?:合并|母公司|本公司|单体|公司|个别)?" + title_pattern, "", value)
    token = _period_token(value)
    parsed = parse_period(token) if token else None
    if parsed and not parsed.instantaneous:
        return token
    december = re.fullmatch(r"((?:19|20)\d{2})年12月(?:31日)?", value)
    if december:
        return december.group(1)
    return token


def _resolve_statement_context_periods(report, blocks):
    """Use nearby printed report headings, then corroborate within one scope.

    Signing dates and filenames never enter this process. A heading on the
    same physical page may follow a rotated equity table. Cross-table completion
    needs an explicit flow period (or an explicit audit-opinion annual interval)
    and a matching same-scope balance-sheet endpoint.
    """
    from datetime import date
    from .periods import parse_period, period_key

    for fragment in report.statements:
        positions = [i for i, b in enumerate(blocks) if b.table_html == fragment.raw_table_html
                     and b.source.original_pdf_page_no in fragment.original_pdf_pages]
        projected = [i for i in positions if blocks[i].kind_hint == fragment.kind]
        if projected:
            positions = projected
        if not positions: continue
        # A side-by-side OCR table may yield multiple projected logical blocks
        # with the same raw HTML and source page. Their shared preceding page
        # heading still supplies valid period context to both panels.
        table_index = min(positions)
        page = blocks[table_index].source.original_pdf_page_no
        shared_mixed_supplement = (
            fragment.kind == StatementKind.CASH_FLOW_SUPPLEMENT
            and any(other is not fragment and other.kind == StatementKind.CASH_FLOW
                    and other.raw_table_html == fragment.raw_table_html
                    and page in other.original_pdf_pages for other in report.statements)
        )
        # A standalone supplement's running header can span the prior-year
        # start date and current reporting end date; its flow period must come
        # from confirmed primary statements. A supplement split from the same
        # mixed cash-flow table may inherit that table's page heading.
        if fragment.kind == StatementKind.CASH_FLOW_SUPPLEMENT and not shared_mixed_supplement:
            continue
        candidates = {}
        preceding = []
        for b in reversed(blocks[:table_index]):
            if b.source.original_pdf_page_no != page or b.table_html: break
            preceding.append(b)
        page_titles = {_classify(compact(b.text).lstrip("#")) for b in preceding}
        for b in preceding:
            text = compact(b.text).lstrip("#")
            if re.search(r"审计|注册会计师|营业期限|成立于|批准|签署", text): continue
            standalone = _is_period_heading(text)
            heading = _classify(text)
            token = _period_token(text)
            unit_period = bool(token and re.search(r"编制单位|报告期间|报表期间", text))
            title_supported = (fragment.kind in page_titles
                               or shared_mixed_supplement and StatementKind.CASH_FLOW in page_titles)
            if not standalone and heading != fragment.kind and not (unit_period and title_supported): continue
            if _scope(text) not in (Scope.UNKNOWN, fragment.scope): continue
            if fragment.kind == StatementKind.EQUITY_CHANGES:
                token = _equity_heading_period(text, title_supported=title_supported)
            parsed = parse_period(token)
            if parsed is None: continue
            if fragment.kind == StatementKind.BALANCE_SHEET and not parsed.instantaneous: continue
            if fragment.kind != StatementKind.BALANCE_SHEET and parsed.instantaneous: continue
            evidence = "相邻表头期间原文：" + json.dumps({"raw_text": b.text, "source": b.source.model_dump()}, ensure_ascii=False)
            candidates.setdefault(period_key(token), (token, []))[1].append(evidence)
        if fragment.kind == StatementKind.EQUITY_CHANGES and len(candidates) != 1:
            after_title = StatementKind.EQUITY_CHANGES in page_titles
            for b in blocks[table_index + 1:]:
                if b.source.original_pdf_page_no != page or b.table_html:
                    break
                text = compact(b.text).lstrip("#")
                if re.search(r"审计|注册会计师|营业期限|成立于|批准|签署|公章|盖章|营业执照|统一社会信用代码|有限公司", text):
                    after_title = False
                    continue
                title_kind = _classify(text)
                if title_kind == StatementKind.EQUITY_CHANGES:
                    after_title = True
                    token = _equity_heading_period(text, title_supported=True)
                    if token:
                        parsed = parse_period(token)
                        if parsed and not parsed.instantaneous:
                            candidates.setdefault(period_key(token), (token, []))[1].append(
                                "同页表后权益表题及期间原文：" + json.dumps(
                                    {"raw_text": b.text, "source": b.source.model_dump()}, ensure_ascii=False))
                    continue
                if after_title and (_is_period_heading(text)
                                    or re.fullmatch(r"(?:19|20)\d{2}年12月(?:31日)?", text)):
                    token = _equity_heading_period(text, title_supported=True)
                    parsed = parse_period(token) if token else None
                    if parsed and not parsed.instantaneous:
                        candidates.setdefault(period_key(token), (token, []))[1].append(
                            "同页表后权益表题及期间原文：" + json.dumps(
                                {"raw_text": b.text, "source": b.source.model_dump()}, ensure_ascii=False))
                elif text and not re.fullmatch(r"单位[:：]?(?:元|千元|万元|百万元|亿元)", text):
                    after_title = False
        if len(candidates) != 1: continue
        token, evidence = next(iter(candidates.values()))
        parsed = parse_period(token)
        single_period_equity = (fragment.kind == StatementKind.EQUITY_CHANGES
                                and {column.period_role for column in fragment.columns} == {"unknown"}
                                and not any(column.period for column in fragment.columns))
        for column in fragment.columns:
            if column.period_role == "unknown" and (len(fragment.columns) == 1 or single_period_equity):
                column.period_role = "current"
                column.role = "ending" if fragment.kind == StatementKind.BALANCE_SHEET else "current"
                column.period_inferred = False
                column.semantic_identifier = "current:current:" + _component(column)
                column.period_evidence.append("单期权益表使用同页明确表题期间" if single_period_equity
                                              else "单一金额列使用表内明确报告期间")
            if column.period or column.period_role == "unknown": continue
            inferred_single_current = (
                column.period_inferred and len(fragment.columns) == 1
                and column.period_role == "current"
                and fragment.kind in (StatementKind.INCOME_STATEMENT, StatementKind.CASH_FLOW,
                                      StatementKind.CASH_FLOW_SUPPLEMENT)
            )
            if column.period_inferred and not inferred_single_current: continue
            current = token
            label = compact(column.label)
            if fragment.kind != StatementKind.BALANCE_SHEET:
                if re.search(r"本年累计|年初累计|年初至|年初到", label):
                    current = date(parsed.end.year, 1, 1).isoformat() + "/" + parsed.end.isoformat()
                elif re.search(r"本季(?:度)?|当季(?:度)?|上年同季(?:度)?", label):
                    if parsed.start == date(parsed.start.year, 1, 1) and parsed.end == date(parsed.start.year, 12, 31): continue
                    first_month = ((parsed.end.month - 1) // 3) * 3 + 1
                    current = date(parsed.end.year, first_month, 1).isoformat() + "/" + parsed.end.isoformat()
            assigned = current if column.period_role == "current" else _prior_context_period(
                current, column.label, stock=fragment.kind == StatementKind.BALANCE_SHEET)
            if assigned:
                if inferred_single_current:
                    column.period_inferred = False
                    column.period_evidence = [item for item in column.period_evidence
                                              if item != "无期间证据，按列顺序推断"]
                _set_context_period(column, assigned, evidence + (["根据明确年度或上年同期表头换算比较期"] if column.period_role == "prior" else []))

    for fragment in report.statements:
        _resolve_equity_year_roles(fragment, report.statements)

    # Explicitly printed column dates count alongside nearby source headings.
    audit_anchors = {}
    audit_pattern = re.compile(
        r"我们审计了[^。；;]{0,1000}((?:19|20)\d{2})年12月31日的"
        r"((?:合并及母公司|合并|母公司)?)资产负债表[，,]"
        r"((?:19|20)\d{2})年度的((?:合并及母公司|合并|母公司)?)利润表[、,，]"
        r"(?:合并及母公司|合并|母公司)?现金流量表")
    for block in blocks:
        if block.table_html: continue
        for match in audit_pattern.finditer(compact(block.text)):
            balance_year, balance_scope, flow_year, flow_scope = match.groups()
            if balance_year != flow_year or balance_scope != flow_scope: continue
            if balance_scope:
                scopes = ([Scope.CONSOLIDATED.value, Scope.PARENT.value]
                          if "及" in balance_scope else
                          [Scope.CONSOLIDATED.value if "合并" in balance_scope else Scope.PARENT.value])
            else:
                scopes = [None]
            evidence = "审计意见报告期原文：" + json.dumps(
                {"raw_text": block.text, "source": block.source.model_dump()}, ensure_ascii=False)
            for scope_key in scopes:
                audit_anchors.setdefault(scope_key, {}).setdefault(int(flow_year), []).append(evidence)
    # Some OCR selections keep the audit-opinion inventory only as expectation
    # evidence (the prose block itself may be outside the selected pages).  It
    # is still explicit statement-period evidence, unlike the signing date:
    # use it only when the text names the balance-sheet date and matching annual
    # flow statements, and retain the evidence trail on every inherited column.
    expectation_pattern = re.compile(
        r"(?P<balance_year>(?:19|20)\d{2})年12月31日的"
        r"(?P<balance_scope>合并及母公司|合并|母公司)?资产负债表[，,]"
        r"(?P<flow_year>(?:19|20)\d{2})\s*年度的"
        r"(?P<flow_scope>合并及母公司|合并|母公司)?(?:利润表|合并利润表)[、,，]"
        r"(?:合并及母公司|合并|母公司)?现金流量表")
    for item in getattr(report, "expectation_evidence", ()):
        text = compact(getattr(item, "raw_text", ""))
        for match in expectation_pattern.finditer(text):
            balance_year, balance_scope, flow_year, flow_scope = match.groups()
            if balance_year != flow_year or balance_scope != flow_scope:
                continue
            if balance_scope:
                scopes = ([Scope.CONSOLIDATED.value, Scope.PARENT.value]
                          if "及" in balance_scope else
                          [Scope.CONSOLIDATED.value if "合并" in balance_scope else Scope.PARENT.value])
            else:
                scopes = [None]
            evidence = "审计报告期清单原文：" + json.dumps(
                {"raw_text": getattr(item, "raw_text", ""),
                 "source": item.source.model_dump() if getattr(item, "source", None) else {}},
                ensure_ascii=False)
            for scope_key in scopes:
                audit_anchors.setdefault(scope_key, {}).setdefault(int(flow_year), []).append(evidence)
    anchors = {}
    for scope in {f.scope for f in report.statements}:
        for role in ("current", "prior"):
            flows = {}
            balances = []
            for fragment in report.statements:
                if fragment.scope != scope: continue
                for column in fragment.columns:
                    if column.period_role != role or not column.period or column.period_inferred: continue
                    if any("PERIOD_CONFLICT" in e for e in column.period_evidence): continue
                    parsed = parse_period(column.period)
                    if parsed is None: continue
                    source_evidence = list(column.period_evidence) + ["对应列证据：" + fragment.statement_id + "/" + column.identifier]
                    if fragment.kind == StatementKind.BALANCE_SHEET and parsed.instantaneous:
                        balances.append((parsed.end, source_evidence))
                    elif fragment.kind in (StatementKind.INCOME_STATEMENT, StatementKind.CASH_FLOW, StatementKind.EQUITY_CHANGES) and not parsed.instantaneous:
                        entry = flows.setdefault(period_key(column.period), [column.period, set(), []])
                        entry[1].add(fragment.kind)
                        entry[2].extend(source_evidence)
            confirmed = []
            for token, kinds, evidence in flows.values():
                parsed = parse_period(token)
                matched = [e for end, e in balances if end == parsed.end]
                if len(kinds) >= 1 and matched and len(flows) == 1:
                    confirmed.append((token, list(dict.fromkeys(evidence + [e for group in matched for e in group]))))
            if not flows and len({end for end, _ in balances}) == 1 and balances[0][0].month == 12 and balances[0][0].day == 31:
                balance_end = balances[0][0]
                years = audit_anchors.get(scope.value, audit_anchors.get(None, {}))
                if len(years) == 1:
                    year, evidence = next(iter(years.items()))
                    expected_balance_year = year if role == "current" else year - 1
                    if balance_end.year == expected_balance_year and len(evidence) == 1:
                        period_year = year if role == "current" else year - 1
                        confirmed.append((str(period_year), [item for _, group in balances for item in group]
                                          + [evidence[0] + "/matched:" + balance_end.isoformat()]))
            if len(confirmed) == 1:
                anchors[scope, role] = confirmed[0]
        # When every selected table uses only relative labels (本期/上期、期末/年初),
        # the explicit audited-statement inventory is sufficient to anchor the
        # annual period.  This deliberately ignores audit signing dates and
        # requires one unambiguous year for the same reporting scope.
        if (scope, "current") not in anchors:
            years = audit_anchors.get(scope.value, audit_anchors.get(None, {}))
            if len(years) == 1 and years[next(iter(years))]:
                year = next(iter(years))
                expected_balance_year = year if role == "current" else year - 1
                balance_years = {end.year for end, _ in balances}
                if not balance_years or balance_years == {expected_balance_year}:
                    evidence = list(dict.fromkeys(years[year]))
                    anchors[scope, "current"] = (str(year), evidence)
                    anchors[scope, "prior"] = (str(year - 1), evidence + ["由审计报告期清单换算上期比较年度"])
        current = anchors.get((scope, "current"))
        if current and (scope, "prior") not in anchors:
            token, evidence = current
            parsed = parse_period(token)
            if (parsed.start == date(parsed.start.year, 1, 1)
                    and parsed.end == date(parsed.end.year, 12, 31)):
                prior = str(parsed.start.year - 1)
                anchors[scope, "prior"] = (prior, evidence + ["由已确认本期年度期间换算上期比较年度"])
    for fragment in report.statements:
        for column in fragment.columns:
            if column.period or column.period_role == "unknown" or column.period_inferred: continue
            anchor = anchors.get((fragment.scope, column.period_role))
            if not anchor: continue
            token, evidence = anchor
            parsed = parse_period(token)
            if re.search(r"本季(?:度)?|当季(?:度)?|上年同季(?:度)?|年初至|年初到|累计", compact(column.label)):
                continue  # The explicit quarter/YTD resolver owns these labels.
            period = parsed.end.isoformat() if fragment.kind == StatementKind.BALANCE_SHEET else token
            if (any("审计意见报告期原文" in item for item in evidence)
                    and fragment.kind != StatementKind.BALANCE_SHEET):
                # Audit prose confirms the full annual interval, unlike a bare
                # running-note heading which only labels the comparative year.
                period = token if "/" in token else parsed.key
            _set_context_period(column, period, ["同口径流量表与资产负债表截止日共同确认期间"] + evidence)
    fragments = {f.statement_id: f for f in report.statements}
    for fragment in report.statements:
        previous = fragments.get(fragment.continuation_of)
        if previous is not None:
            _inherit_continuation_columns(previous, fragment)


def _supplement_valid(body_text: str, matrix=None) -> bool:
    text = compact(body_text)
    if ("净利润" in text and bool(re.search(r"经营活动|折旧|资产减值|信用减值", text))) or "将净利润调节" in text:
        return True
    if "不涉及现金收支的重大投资和筹资活动" in text or "现金及现金等价物净变动" in text:
        return True
    # Continuations can begin midway through reconciliation and omit its title.
    adjustment_rows = ("资产减值准备", "信用减值准备", "信用减值损失", "资产减值损失",
                       "固定资产折旧", "无形资产摊销", "长期待摊费用摊销", "存货的减少",
                       "递延所得税资产", "递延所得税负债", "经营性应收", "经营性应付",
                       "固定资产报废损失", "公允价值变动损失", "投资损失", "财务费用",
                       "处置固定资产", "经营活动产生的现金流量净额")
    if sum(label in text for label in adjustment_rows) >= 3:
        return True
    cash_rows = ("现金的期末余额", "现金的期初余额", "现金等价物的期末余额",
                 "现金等价物的期初余额", "现金的年末余额", "现金的年初余额",
                 "现金等价物的年末余额", "现金等价物的年初余额", "现金及现金等价物净增加额")
    if sum(label in text for label in cash_rows) >= 2:
        return True
    if matrix and compact(matrix[0][0]).endswith("补充资料"):
        # Require the explicit subject column caption and conventional amount
        # headings. A note mentioning 补充资料 or an aging/related-party amount
        # column never passes merely because it has two numeric columns.
        header = [compact(part) for part in matrix[0][1:]]
        amount_columns = [part for part in header if re.search(r"金额$|本期|上期|本年|上年", part)]
        if len(amount_columns) >= 2 and not any(re.search(
                r"计入当期非经常性损益|账龄|关联方|客户名称|供应商名称", part) for part in header):
            return True
    return bool(re.search(r"现金及现金等价物的?构成", text)) and "现金" in text and "现金等价物" in text


def _cash_flow_supplement_table(body_text: str) -> bool:
    """Recognize a supplement table inside a manually grouped main-page range.

    These content markers survive cases where MinerU loses the table heading.
    Any one is sufficient because the phrases are specific to the supplement.
    """
    text = compact(body_text)
    return any(marker in text for marker in (
        "现金流量表补充资料", "净利润调节", "不涉及现金收支", "等价物净变动",
    ))


def _main_table_valid(body_text: str, kind: StatementKind) -> bool:
    text = compact(body_text)
    tokens = {
        StatementKind.BALANCE_SHEET: ["流动资产", "货币资金", "资产总计", "资产合计", "资产总额", "流动负债", "负债合计"],
        StatementKind.INCOME_STATEMENT: ["营业收入", "营业总收入", "营业成本", "营业总成本", "营业利润", "利润总额", "净利润", "净亏损"],
        StatementKind.CASH_FLOW: ["经营活动", "投资活动", "筹资活动", "现金及现金等价物"],
        StatementKind.EQUITY_CHANGES: ["年末余额", "年初余额", "期末余额", "期初余额", "增减变动", "综合收益", "权益合计"],
    }
    return sum(token in text for token in tokens.get(kind, [])) >= 2


def _equity_consolidated_header_evidence(block: Block) -> List[str]:
    """Recognize consolidated equity components anywhere in the column header."""
    matrix = block.matrix
    if not matrix:
        return []
    boundary = _header_boundary(matrix, StatementKind.EQUITY_CHANGES)
    text = compact(" ".join(cell for row in matrix[:boundary] for cell in row))
    # A minority-interest heading is printed on some single-company templates;
    # by itself it cannot establish scope. Parent-equity components are much
    # stronger structural evidence because they explicitly name that owner.
    patterns = (r"归属于母公司(?:所有者|股东)(?:权益)?",)
    return ["权益表完整表头含合并口径组成列：" + pattern
            for pattern in patterns if re.search(pattern, text)]


def _equity_minority_evidence(block: Block) -> List[str]:
    """Prove minority amounts in semantic body columns, never in blank templates.

    The parser's header alignment is shared with extraction. Column ordinals
    (often 13 / 27), zeros, dashes and unreadable amounts prove no scope.
    Duplicate component headings without distinct periods remain ambiguous.
    """
    from .table_signatures import label_text
    matrix = block.matrix
    boundary = _header_boundary(matrix, StatementKind.EQUITY_CHANGES)
    columns, labels, _ = _make_columns(matrix, boundary, StatementKind.EQUITY_CHANGES)
    minority = [c for c in columns if c.header_path
                and any(label_text(part) == "少数股东权益" for part in c.header_path)]
    keys = [(c.period_role, c.period) for c in minority]
    evidence = []
    for column in minority:
        if keys.count((column.period_role, column.period)) != 1:
            continue
        for row_index in range(boundary, len(matrix)):
            row = matrix[row_index]
            if _structure_type(row, matrix, row_index, StatementKind.EQUITY_CHANGES):
                continue
            subject = next((label_text(row[i]) for i in labels if i < len(row) and row[i]), "")
            if not re.search(r"余额$|增减变动|综合收益总额|投入和减少资本|权益内部结转|^利润分配$", subject):
                continue
            index = column.matrix_column_index
            value, _ = parse_amount(row[index] if index < len(row) else "")
            if value is not None and value != 0:
                evidence.append(f"原表第{row_index + 1}行第{index + 1}列，{subject}，少数股东权益={row[index]}")
                break
    return evidence


def _parse_table(block: Block, kind: StatementKind, scope: Scope, title: str,
                 unit: AmountUnit, unit_raw: Optional[str], table_index: int,
                 *, retained_matrix_rows=None) -> Optional[FinancialStatement]:
    from .table_structure import empty_section_heading
    view = block.table_view
    if kind == StatementKind.CASH_FLOW_SUPPLEMENT and retained_matrix_rows is None:
        from .supplement_filter import filter_cash_composition_rows
        filtered = filter_cash_composition_rows(view.matrix)
        if filtered.pure_composition:
            return None
        retained_matrix_rows = filtered.keep_indices
    physical_rows = tuple(range(len(view.matrix))) if retained_matrix_rows is None else tuple(retained_matrix_rows)
    matrix = [list(block.matrix[i]) for i in physical_rows]
    if not matrix: return None
    boundary = _header_boundary(matrix, kind)
    vertical_equity_year = None
    vertical_equity_subjects = {}
    if kind == StatementKind.EQUITY_CHANGES:
        milestone_pattern = re.compile(
            r"^(?P<year>(?:19|20)\d{2})年(?:(?P<start>0?1月0?1日)(?:余额)?|"
            r"(?P<change>度?增减变动(?:额|金额)?)|(?P<end>12月31日)(?:余额)?)$")
        milestones = []
        for index, row in enumerate(matrix):
            match = milestone_pattern.fullmatch(compact(row[0] if row else ""))
            if match:
                milestones.append((index, int(match.group("year")), match))
        year_values = {year for _, year, _ in milestones}
        header_years = {year for row in matrix[:boundary] for cell in row
                        for year in re.findall(r"(?:19|20)\d{2}", compact(cell))}
        if year_values and len(header_years) < 2:
            latest = max(year_values)
            latest_start = next((index for index, year, match in milestones
                                 if year == latest and match.group("start")), None)
            latest_end = next((index for index, year, match in reversed(milestones)
                               if year == latest and match.group("end")), None)
            previous_end = next((index for index, year, match in milestones
                                 if year == latest - 1 and match.group("end")), None)
            latest_change = next((index for index, year, match in milestones
                                  if year == latest and match.group("change")), None)
            segment_start = previous_end if previous_end is not None else latest_start
            if segment_start is not None and latest_end is not None and segment_start < latest_end:
                keep = list(range(min(boundary, milestones[0][0])))
                keep.extend(range(segment_start, latest_end + 1))
                if latest_change is not None and latest_change < segment_start:
                    keep.append(latest_change)
                keep = sorted(set(keep))
                retained = set(keep)
                selected_indices = [index for index in range(len(matrix)) if index in retained]
                physical_rows = tuple(physical_rows[index] for index in selected_indices)
                matrix = [matrix[index] for index in selected_indices]
                vertical_equity_year = latest
                previous_and_current_opening = latest_start is not None and previous_end is not None
                for index, row in enumerate(matrix):
                    milestone = milestone_pattern.fullmatch(compact(row[0] if row else ""))
                    if not milestone:
                        continue
                    year = int(milestone.group("year"))
                    if milestone.group("start") and year == latest:
                        label = "二、本年年初余额"
                    elif milestone.group("end") and year == latest:
                        label = "四、本年年末余额"
                    elif milestone.group("change") and year == latest:
                        label = "三、本年增减变动金额"
                        cells = row[1:]
                        if all(not compact(value) or re.fullmatch(r"[-—–−_]+", compact(value))
                               or compact(value) == compact(row[0])
                               for value in cells):
                            row[1:] = [""] * len(cells)
                    elif milestone.group("end") and year == latest - 1:
                        label = "一、上年年末余额" if previous_and_current_opening else "二、本年年初余额"
                    else:
                        continue
                    vertical_equity_subjects[physical_rows[index]] = label
                boundary = _header_boundary(matrix, kind)
    if kind == StatementKind.EQUITY_CHANGES:
        aligned = _align_missing_equity_label_header(matrix, boundary)
        if aligned is not matrix:
            matrix = aligned
            boundary = _header_boundary(matrix, kind)
    columns, labels, notes = _make_columns(matrix, boundary, kind)
    if vertical_equity_year is not None:
        for column in columns:
            column.period = str(vertical_equity_year)
            column.period_role = "current"
            column.role = "current"
            column.period_inferred = False
            component = "/".join(_equity_component_path(column.header_path))
            column.semantic_identifier = "current:" + str(vertical_equity_year) + ":" + component
            column.period_evidence.append("纵向多年权益表仅保留最晚完整年度区块")
    if kind == StatementKind.EQUITY_CHANGES and scope == Scope.PARENT:
        for column in columns:
            column.semantic_identifier = re.sub(r"归属于?母公司(?:所有者|股东)?权益/", "", column.semantic_identifier or "")
    page = block.source.original_pdf_page_no
    statement = FinancialStatement(statement_id="%s:%s:%d" % (scope.value, kind.value, table_index),
                                   kind=kind, scope=scope, title=title, unit=unit, unit_raw_text=unit_raw,
                                   columns=columns, original_pdf_pages=[page] if page is not None else [],
                                   raw_table_html=block.table_html)
    for row_index, row in enumerate(matrix):
        structure = _structure_type(row, matrix, row_index, kind)
        if row_index < boundary or structure:
            statement.structure_rows.append(StructureRow(raw_cells=row, structure_type=structure or "header",
                source=block.source.model_copy(deep=True, update={"table_index": table_index,"table_row_index":physical_rows[row_index]})))
    if any(c.period_inferred for c in columns):
        statement.extraction_warnings.append("权益期间待上下文确认")
    if any(c.period_role == "unknown" for c in columns):
        statement.extraction_warnings.append("表内期间证据不足，期间待确认")
    if any(any("PERIOD_CONFLICT" in e for e in c.period_evidence) for c in columns):
        statement.extraction_warnings.append("PERIOD_CONFLICT:日期与期间标签冲突")
    if any(column.label.startswith("未识别列") for column in columns):
        statement.extraction_warnings.append("部分列头缺失（可能被印章遮挡），已按原表列顺序保留数据")
    if scope == Scope.UNKNOWN:
        statement.extraction_warnings.append("表格口径未能确定")
    if page is None:
        statement.extraction_warnings.append("Markdown无页标记且缺少有效布局页码，原始物理页不可用")
    # A physical table may print two independent vertical panels side by side
    # (assets/liabilities, or the two halves of a long statement). Extract one
    # complete panel before the next so rows never interleave, while retaining
    # each source cell's original physical row/column coordinates.
    for position, label_index in enumerate(labels):
        next_label = labels[position + 1] if position + 1 < len(labels) else None
        previous_panel_row = None
        panel_columns = [column for column in columns
                         if label_index < column.matrix_column_index
                         and (next_label is None or column.matrix_column_index < next_label)]
        for row_index in range(boundary, len(matrix)):
            row = matrix[row_index]
            if _structure_type(row, matrix, row_index, kind): continue
            raw_subject = row[label_index] if label_index < len(row) else ""
            normalized, markers = normalize_subject(raw_subject)
            vertical_subject = vertical_equity_subjects.get(physical_rows[row_index])
            if vertical_subject:
                normalized, _ = normalize_subject(vertical_subject)
            if not normalized: continue
            applicable = panel_columns if len(labels) > 1 else columns
            if not applicable: continue
            financial_row = StatementRow(subject_raw=raw_subject, subject_normalized=normalized,
                                         special_markers=markers)
            note_columns = [x for x in notes if label_index < x
                            and (next_label is None or x < next_label)]
            financial_row.note_reference = " / ".join(row[x] for x in note_columns if x < len(row) and row[x]) or None
            for column in applicable:
                raw = row[column.matrix_column_index] if column.matrix_column_index < len(row) else ""
                value, missing_reason = parse_amount(raw)
                source = block.source.model_copy(deep=True, update={"table_index": table_index,
                           "table_row_index": physical_rows[row_index], "table_column_index": column.matrix_column_index})
                amount_repair = _restore_misread_grouping(raw)
                financial_row.cells.append(FinancialCell(raw_text=raw, value=value, missing_reason=missing_reason,
                                           extraction_note=amount_repair[1] if amount_repair else None,
                                           unit=unit, unit_multiplier_to_yuan=UNIT_MULTIPLIERS.get(unit),
                                           table_kind=kind, table_name=title, scope=column.scope or scope,
                                           row_subject=normalized, column_identifier=column.identifier,
                                           column_label=column.label, source=source))
            empty_amounts = all(cell.missing_reason in ("blank", "dash") for cell in financial_row.cells)
            physical = physical_rows[row_index]
            source_column = 0
            spanning_heading = False
            for source_cell in view.rows[physical]:
                width = max(1, source_cell.colspan or 1)
                if (source_column <= label_index < source_column + width and width > 1
                        and any(source_column <= column.matrix_column_index < source_column + width
                                for column in applicable)):
                    spanning_heading = True
                source_column += width
            expanded_heading = (spanning_heading and parse_amount(raw_subject)[0] is None
                                and all(cell.missing_reason in ("blank", "dash")
                                        or compact(cell.raw_text) == compact(raw_subject)
                                        for cell in financial_row.cells))
            if expanded_heading:
                for cell in financial_row.cells:
                    cell.value = None
                    cell.missing_reason = "blank"
                empty_amounts = True
            heading = empty_section_heading(kind, normalized)
            expanded_section = bool(heading) and all(
                cell.missing_reason in ("blank", "dash")
                or compact(cell.raw_text) == compact(raw_subject)
                for cell in financial_row.cells)
            if expanded_section and not empty_amounts:
                for cell in financial_row.cells:
                    if compact(cell.raw_text) == compact(raw_subject):
                        cell.value = None
                        cell.missing_reason = "blank"
                empty_amounts = True
            if not empty_amounts:
                heading = None
            if (kind == StatementKind.EQUITY_CHANGES and empty_amounts
                    and normalized in {"本年增减变动金额", "三、本年增减变动金额"}):
                heading = "三、本年增减变动金额"
            if heading:
                # Keep subject_raw/raw_table_html untouched for source review.
                if normalized.rstrip(":：") != heading:
                    statement.extraction_warnings.append("分段标题末尾数字噪声已隔离，原文保留：" + raw_subject)
                normalized = financial_row.subject_normalized = heading
                for cell in financial_row.cells:
                    cell.row_subject = heading
            explicit_section = expanded_heading or bool(heading) or (bool(re.search(r"[:：]$", normalized)) and bool(re.search(r"活动|资产|负债|补充|调节|净变动", normalized)))
            financial_row.is_section = explicit_section and empty_amounts
            financial_row.row_type = "section" if financial_row.is_section else "account"
            shadow = previous_panel_row
            previous_physical_row = physical_rows[row_index - 1] if row_index else None
            source_rows = block.table_view.rows
            rowspan_source = bool(
                previous_physical_row is not None
                and physical_rows[row_index] == previous_physical_row + 1
                and previous_physical_row < len(source_rows)
                and any(cell.rowspan and cell.rowspan > 1
                        and normalize_subject(cell.label_text)[0] == financial_row.subject_normalized
                        for cell in source_rows[previous_physical_row]))
            shadow_has_values = bool(shadow and any(cell.value is not None for cell in shadow.cells))
            if (shadow is not None and shadow_has_values and rowspan_source
                    and not financial_row.is_section
                    and shadow.subject_normalized == financial_row.subject_normalized
                    and empty_amounts):
                if financial_row.note_reference:
                    shadow.note_reference = " / ".join(
                        part for part in (shadow.note_reference, financial_row.note_reference) if part)
                continue
            statement.rows.append(financial_row)
            previous_panel_row = financial_row
    return statement


def _apply_default_unit(fragment):
    """Keep explicit units; use ordinary Chinese-report yuan only as a fallback."""
    if fragment.unit != AmountUnit.UNKNOWN:
        return
    fragment.unit = AmountUnit.YUAN
    for row in fragment.rows:
        for cell in row.cells:
            cell.unit = AmountUnit.YUAN
            cell.unit_multiplier_to_yuan = UNIT_MULTIPLIERS[AmountUnit.YUAN]
    fragment.extraction_warnings.append(
        "未显式识别金额单位，已默认按元处理")


def apply_unit_defaults(report):
    """Apply yuan only after all explicit and directed unit evidence attempts."""
    for fragment in report.statements:
        _apply_default_unit(fragment)
    report.basic_info.statement_units = {f.statement_id: f.unit for f in report.statements}
    return report


def _split_scope_columns(fragment):
    """Project a genuinely dual-scope physical table without altering its grid."""
    column_scopes = {column.identifier: column.scope for column in fragment.columns}
    if fragment.kind == StatementKind.EQUITY_CHANGES:
        # Equity attribution (归属于母公司所有者权益) is not a parent scope.
        # Only independently labelled 合并/母公司 column groups permit a split.
        detected = _column_scopes(fragment.columns)
        if any(scope == Scope.UNKNOWN for scope in detected):
            return [fragment]
        column_scopes = {column.identifier: scope for column, scope in zip(fragment.columns, detected)}
    if not {Scope.CONSOLIDATED, Scope.PARENT} <= set(column_scopes.values()):
        return [fragment]
    result = []
    for scope in (Scope.CONSOLIDATED, Scope.PARENT):
        selected = {identifier for identifier, detected in column_scopes.items() if detected == scope}
        if not selected:
            return [fragment]
        projected = fragment.model_copy(deep=True)
        projected.statement_id += ":" + scope.value
        projected.scope = scope
        # OCR may duplicate a conjunction (“合并并及公司…”) or truncate the
        # first character (“并及公司…”). Strip any leading scope/conjunction
        # tokens as a group, then apply the physical column's own scope.
        stem = re.sub(r"^(?:(?:母公司|本公司|并及|合并|公司|以及|及|和|与))+", "", fragment.title).strip()
        projected.title = ("合并" if scope == Scope.CONSOLIDATED else "母公司") + (stem or fragment.title)
        projected.columns = [column for column in projected.columns if column.identifier in selected]
        for row in projected.rows:
            row.cells = [cell for cell in row.cells if cell.column_identifier in selected]
            for cell in row.cells:
                cell.scope = scope
        projected.extraction_warnings = [warning for warning in projected.extraction_warnings if warning != "表格口径未能确定"]
        projected.extraction_warnings.append("同表并列金额列按表头口径独立投影；原HTML、页码、行列坐标及金额保持不变")
        result.append(projected)
    return result


def _component(column):
    return (column.semantic_identifier or "").split(":", 2)[-1]


def _supplement_image_column_coverage(body):
    """Count grid rows obscured by an OCR image in each source column."""
    table = BeautifulSoup(body or "", "html.parser").find("table")
    rows = table.find_all("tr") if table else []
    if not rows:
        return 0, {}
    occupied, image_rows = set(), {}
    for row_index, row in enumerate(rows):
        column = 0
        for cell in row.find_all(["td", "th"], recursive=False):
            while (row_index, column) in occupied:
                column += 1
            try:
                down = max(1, int(cell.get("rowspan", 1)))
                across = max(1, int(cell.get("colspan", 1)))
            except (TypeError, ValueError):
                down = across = 1
            has_image = cell.find(["img", "image", "svg"]) is not None
            for r in range(row_index, min(len(rows), row_index + down)):
                for c in range(column, column + across):
                    occupied.add((r, c))
                    if has_image:
                        image_rows.setdefault(c, set()).add(r)
            column += across
    return len(rows), {column: len(covered) for column, covered in image_rows.items()}


def _supplement_continuation_column_mapping(previous, current):
    """Map visible columns by source grid position when OCR hides other columns.

    A one-column fragment is not zipped to a two-period header: the surviving
    cell must retain the same matrix column index, and every missing prior
    period column must be visibly occupied by an OCR image across most of the
    continuation table. This covers MinerU's full-height image placeholders
    without guessing which period a compressed column represents.
    """
    if (previous.kind != StatementKind.CASH_FLOW_SUPPLEMENT
            or current.kind != StatementKind.CASH_FLOW_SUPPLEMENT
            or previous.scope != current.scope or not previous.columns or not current.columns
            or len(current.columns) > len(previous.columns)
            or not previous.original_pdf_pages or not current.original_pdf_pages
            or current.original_pdf_pages[0] not in
               (previous.original_pdf_pages[-1], previous.original_pdf_pages[-1] + 1)):
        return None
    previous_by_index = {}
    for column in previous.columns:
        if column.matrix_column_index in previous_by_index:
            return None
        previous_by_index[column.matrix_column_index] = column
    current_indices = [column.matrix_column_index for column in current.columns]
    if len(current_indices) != len(set(current_indices)) or any(index not in previous_by_index for index in current_indices):
        return None
    missing_indices = set(previous_by_index) - set(current_indices)
    if missing_indices:
        row_count, image_coverage = _supplement_image_column_coverage(current.raw_table_html)
        minimum_coverage = max(2, (row_count + 1) // 2)
        if not row_count or any(image_coverage.get(index, 0) < minimum_coverage for index in missing_indices):
            return None
    result = {}
    for new in current.columns:
        old = previous_by_index[new.matrix_column_index]
        if old.period_role == "unknown" or old.period_inferred and not old.period_evidence:
            return None
        if not new.period_inferred and new.period_role != "unknown":
            if new.period_role != old.period_role or new.period and old.period and new.period != old.period:
                return None
        result[new.identifier] = old
    return result


def _continuation_column_mapping(previous, current):
    """Match components independently of absent period headings.

    A repeated component in multiple periods cannot be disambiguated by its
    position. Fully absent headers may inherit positions only within one known
    equity period; explicit component labels are never overwritten that way.
    """
    if current.kind == StatementKind.CASH_FLOW_SUPPLEMENT:
        return _supplement_continuation_column_mapping(previous, current)
    if len(previous.columns) != len(current.columns) or not current.columns:
        return None
    if current.kind != StatementKind.EQUITY_CHANGES:
        if (all(column.period_role == "unknown" and not column.period for column in current.columns)
                and len({(column.period_role, column.period) for column in previous.columns}) == len(previous.columns)):
            ordered_previous = sorted(previous.columns, key=lambda column: column.matrix_column_index)
            ordered_current = sorted(current.columns, key=lambda column: column.matrix_column_index)
            return {new.identifier: old for old, new in zip(ordered_previous, ordered_current)}
        mapping = {}
        used = set()
        for new in current.columns:
            candidates = [old for old in previous.columns if old.identifier not in used]
            if new.period_role != "unknown":
                candidates = [old for old in candidates if old.period_role == new.period_role]
            if new.period and any(old.period for old in candidates):
                candidates = [old for old in candidates if not old.period or old.period == new.period]
            if len(candidates) != 1:
                return None
            old = candidates[0]
            mapping[new.identifier] = old
            used.add(old.identifier)
        return mapping
    old_periods = {(c.period_role, c.period) for c in previous.columns}
    wholly_headerless = all(not c.header_path for c in current.columns)
    if wholly_headerless:
        if len(old_periods) != 1 or any(c.period_role == "unknown" for c in previous.columns):
            return None
        return {new.identifier: old for old, new in zip(previous.columns, current.columns)}
    result, used = {}, set()
    for new in current.columns:
        component = _component(new)
        if not component or not new.header_path:
            return None
        matches = [old for old in previous.columns
                   if _component(old) == component or _component(old).endswith("/" + component)
                   or component.endswith("/" + _component(old))]
        if not new.period_inferred and new.period_role != "unknown":
            matches = [old for old in matches if old.period_role == new.period_role]
        matches = [old for old in matches if old.identifier not in used and old.period_role != "unknown"]
        if len(matches) != 1:
            return None
        result[new.identifier] = matches[0]
        used.add(matches[0].identifier)
    return result


def _compatible_columns(previous, current):
    if not current.columns:
        return False
    if (previous.kind == StatementKind.CASH_FLOW_SUPPLEMENT
            and (len(previous.columns) != len(current.columns)
                 or any(c.period_inferred or not c.period for c in current.columns))):
        return _supplement_continuation_column_mapping(previous, current) is not None
    if len(previous.columns) != len(current.columns):
        return False
    if any(c.period_inferred or c.period_role == "unknown" for c in current.columns):
        return _continuation_column_mapping(previous, current) is not None
    old = {c.semantic_identifier for c in previous.columns}
    new = {c.semantic_identifier for c in current.columns}
    if old == new: return True
    if previous.kind == StatementKind.EQUITY_CHANGES:
        # Explicit headings can encode the same year as a duration (2024年度)
        # or a point date (2024-12-31); column identity is the equity component,
        # while period compatibility is evaluated separately by the assembler.
        return {_component(c) for c in previous.columns} == {_component(c) for c in current.columns}
    return {c.period_role for c in previous.columns} == {c.period_role for c in current.columns}


def _unrelated_table(block):
    matrix = block.matrix
    first = compact(" ".join(matrix[0])) if matrix else ""
    return bool(re.search(r"非经常性损益|账龄|客户名称|被投资单位|债券名称|供应商|持股比例|关联方", first))


def _inherit_continuation_columns(previous, current):
    if not any(c.period_inferred or c.period_role == "unknown" or not c.period for c in current.columns): return
    mapping = _continuation_column_mapping(previous, current)
    if mapping is None:
        return
    for new in current.columns:
        if new.period and not new.period_inferred and new.period_role != "unknown":
            continue
        old = mapping[new.identifier]
        # Keep every explicit source label. Only a genuinely missing header
        # may inherit a label along with its independently confirmed period.
        header_missing = not new.header_path
        if header_missing:
            new.label, new.header_path = old.label, list(old.header_path)
        new.role, new.period_role, new.period = old.role, old.period_role, old.period
        new.period_inferred = old.period_inferred
        new.semantic_identifier = old.semantic_identifier
        local_evidence = [item for item in new.period_evidence
                          if old.period_inferred or "无期间证据，按列顺序推断" not in item]
        new.period_evidence = local_evidence + list(old.period_evidence) + [
            "相邻确认续表仅补充缺失期间：" + previous.statement_id + "/" + old.identifier]
        if header_missing:
            for row in current.rows:
                for cell in row.cells:
                    if cell.column_identifier == new.identifier:
                        cell.column_label = new.label


def _structure_problem(report, code, message, fragments=(), pages=(), severity="blocking"):
    diagnostic = StructureDiagnostic(code=code, message=message, severity=severity,
        fragment_ids=list(fragments), original_pdf_pages=list(pages))
    report.structural_diagnostics.append(diagnostic)
    report.diagnostics.append("[STRUCTURE_" + ("BLOCK" if severity == "blocking" else "NOTE") + "] " + code + ": " + message)


def _chinese_number(value: str, *, date_component=False) -> Optional[int]:
    value = unicodedata.normalize("NFKC", str(value or ""))
    value = value.replace("〇", "零").replace("○", "零")
    if date_component:
        # OCR confuses the Latin letter O with zero. Keep Arabic digits Arabic;
        # mixed Chinese/Arabic date components are normalized below.
        value = value.replace("O", "0").replace("o", "0")
        if value.isdigit(): return int(value)
        if re.search(r"[零一二三四五六七八九十]", value):
            value = value.replace("0", "零")
            # In Chinese date components OCR often reads 十 as 1: 二1九, 三1一,
            # and 1二. Apply this only to a textual Chinese-number component.
            value = re.sub(r"(?<=[一二三四五六七八九])1(?=[一二三四五六七八九])", "十", value)
            value = re.sub(r"^1(?=[一二三四五六七八九])", "十", value)
            value = re.sub(r"(?<=[一二三四五六七八九])1$", "十", value)
    digits = {"零": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    if value.isdigit(): return int(value)
    if all(x in digits for x in value): return int("".join(str(digits[x]) for x in value))
    if "十" in value:
        parts = value.split("十")
        return (digits.get(parts[0], 1) if parts[0] else 1) * 10 + (digits.get(parts[1], 0) if len(parts) > 1 else 0)
    return None


def _extract_basic_info(blocks: Sequence[Block], manifest: Dict[str, Any], *, statements=None) -> BasicInfo:
    from datetime import date
    from .periods import parse_period
    info = BasicInfo()
    audit_pages = manifest.get("audit_pages")
    # When no explicit audit-page selection exists, only inspect the pages
    # before the first recognised main statement.  Dates printed in notes,
    # powers of attorney and business licences are not audit-signature dates.
    first_main_page = None
    main_table_blocks = []
    main_kinds = {StatementKind.BALANCE_SHEET, StatementKind.INCOME_STATEMENT,
                  StatementKind.CASH_FLOW, StatementKind.EQUITY_CHANGES}
    from .table_signatures import main_table_signatures
    candidates = []
    for block in blocks:
        page = block.source.original_pdf_page_no
        if page is None or not block.table_html:
            continue
        confirmed = set(main_table_signatures(block.matrix)) & main_kinds
        if confirmed:
            candidates.append(page)
            main_table_blocks.append((block, confirmed))
    main_statements = [statement for statement in statements or () if statement.kind in main_kinds]
    if main_statements:
        candidates = [page for statement in main_statements for page in statement.original_pdf_pages]
    if not audit_pages:
        if candidates:
            first_main_page = min(candidates)
    audit_blocks = [block for block in blocks
                    if (audit_pages and block.source.original_pdf_page_no in audit_pages)
                    or (not audit_pages and (first_main_page is None
                        or block.source.original_pdf_page_no is None
                        or block.source.original_pdf_page_no < first_main_page))]
    if not audit_pages and first_main_page is not None and not audit_blocks:
        # A malformed page map should not make metadata disappear entirely;
        # retain the old all-document fallback only when no page can be used.
        audit_blocks = [block for block in blocks if block.source.original_pdf_page_no is None]
    latest_period_end = None
    period_ends = [period.end for statement in main_statements for column in statement.columns
                   if column.period and not column.period_inferred
                   and not any("PERIOD_CONFLICT" in evidence for evidence in column.period_evidence)
                   if (period := parse_period(column.period)) is not None]
    if not period_ends:
        for block, confirmed_kinds in main_table_blocks:
            if len(confirmed_kinds) != 1:
                continue
            kind = next(iter(confirmed_kinds))
            columns, _, _ = _make_columns(block.matrix, _header_boundary(block.matrix, kind), kind)
            period_ends.extend(period.end for column in columns
                               if column.period and not column.period_inferred
                               and (period := parse_period(column.period)) is not None)
    if period_ends:
        latest_period_end = max(period_ends)
    numbered = []
    dates = []
    for block_index, block in enumerate(audit_blocks):
        text = block.text
        flat = compact(text)
        from .audit_metadata import extract_audit_number
        number = extract_audit_number(flat)
        if number:
            numbered.append((number, text, block.source))
        if info.company_name is None:
            match = re.search(r"(?:编制单位|被审计单位)[：:]\s*([^\n]{3,70}?(?:有限公司|股份公司|集团公司|有限责任公司))", text)
            if match:
                info.company_name = clean_text(match.group(1))
            else:
                fallback = re.search(
                    r"(?:致|我们审计了(?:后附的)?)\s*([^\n，,（(:：]{3,60}?"
                    r"(?:有限责任公司|股份有限公司|集团有限公司|有限公司|股份公司|集团公司)"
                    r")(?:全体股东|股东会|股东|董事会|财务报表|[（(])", text)
                if fallback:
                    info.company_name = clean_text(fallback.group(1))
        date_pattern = r"([0-9OoＯ〇○零一二三四五六七八九]{4})年([0-9OoＯ〇○零一二三四五六七八九十]{1,3})月([0-9OoＯ〇○零一二三四五六七八九十]{1,3})日|((?:19|20)[0-9OoＯ]{2})[-./]([0-9OoＯ]{1,2})[-./]([0-9OoＯ]{1,2})"
        for match in re.finditer(date_pattern, flat):
            groups = match.groups()
            parts = groups[:3] if groups[0] else groups[3:]
            try:
                parsed = date(*[_chinese_number(x, date_component=True) for x in parts])
            except (ValueError, TypeError): continue
            context = flat[max(0, match.start() - 200): min(len(flat), match.end() + 60)]
            score = block_index / max(1, len(audit_blocks))
            if re.search(r"授权委托书|营业执照|企业信用信息公示系统|之前颁布|颁布|施行|生效|成立日期|营业期限|有效", context):
                score -= 20
            if re.search(r"注册会计师|会计师事务所|中国.{0,10}$", context[:context.find(match.group(0))]): score += 4
            if parsed.month == 12 and parsed.day == 31: score -= 4
            if re.search(r"资产负债|财务报表|截至|年度", context[-60:]): score -= 2
            if latest_period_end is not None and parsed < latest_period_end:
                score -= 20
            dates.append((score, parsed, match.group(0), block.source))
    if numbered:
        number, raw, source = numbered[0]
        number = re.sub(r"^.*?审计报告(?:书)?", "", number)
        info.audit_report_number = number
        info.audit_report_number_evidence = TextEvidence(raw_text=raw, normalized_text=number, source=source)
    if dates:
        score, parsed, raw, source = max(dates, key=lambda x: x[0])
        if score > 0 and (latest_period_end is None or parsed >= latest_period_end):
            info.audit_date = parsed
            info.audit_date_evidence = TextEvidence(raw_text=raw, normalized_text=parsed.isoformat(), source=source)
    return info


def _infer_expectations_from_recognized_tables(report: FinancialReport):
    """Use a complete, explicitly scoped four-statement set as its own inventory."""
    if report.expected_scopes:
        return
    from .expectations import MAIN_KINDS
    by_scope = {}
    for statement in report.statements:
        scope = getattr(statement.scope, "value", statement.scope)
        kind = getattr(statement.kind, "value", statement.kind)
        if scope != Scope.UNKNOWN.value and kind in MAIN_KINDS:
            by_scope.setdefault(scope, set()).add(kind)
    observed = sorted(by_scope)
    if not observed:
        return
    report.expected_scopes = [Scope(scope) for scope in observed]
    complete = [scope for scope in observed if set(MAIN_KINDS) <= by_scope[scope]]
    if complete:
        keys = set(report.expected_statement_keys)
        keys.update(f"{scope}/{kind}" for scope in complete for kind in MAIN_KINDS)
        report.expected_statement_keys = sorted(keys)
    report.expectation_status = "confirmed"
    report.expectation_evidence.extend(TextEvidence(
        raw_text=statement.title, normalized_text="recognized_table_scope",
        source=next((cell.source for row in statement.rows for cell in row.cells), SourceLocation()))
        for statement in report.statements if getattr(statement.scope, "value", statement.scope) in observed)


def parse_document(markdown_path: Any, page_map_path: Any, content_list_path: Optional[Any] = None,
                   selection_path: Optional[Any] = None, source_pdf: Optional[str] = None,
                   layout_path: Optional[Any] = None, *, default_unknown_units: bool = True) -> FinancialReport:
    markdown_path, page_map_path = Path(markdown_path), Path(page_map_path)
    markdown = markdown_path.read_text(encoding="utf-8")
    page_map = {str(key): int(value) for key, value in json.loads(page_map_path.read_text(encoding="utf-8")).items()}
    from .artifact_paths import path_payload
    manifest = path_payload(json.loads(Path(selection_path).read_text(encoding='utf-8')),
                            Path(selection_path).parent, relative=False) if selection_path else {}
    loading_notes = []
    blocks = []
    if content_list_path and Path(content_list_path).is_file():
        try:
            blocks = _load_content_blocks(Path(content_list_path), page_map)
        except (OSError, ValueError, TypeError) as exc:
            loading_notes.append("OCR 页面明细无法读取，已使用其他识别结果继续解析")
    if layout_path and Path(layout_path).is_file():
        try:
            blocks = _load_page_local_tables(Path(layout_path), content_list_path, page_map,
                                            content_blocks=blocks)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            loading_notes.append("页面布局信息无法读取，已使用其他识别结果继续解析")
    markdown_blocks = _load_markdown_blocks(markdown, page_map)
    unlocated_markdown = []
    if not any(block.table_html for block in blocks):
        if blocks:
            blocks.extend(markdown_blocks)
        else:
            blocks = markdown_blocks
    else:
        represented = [(b.source.original_pdf_page_no,
                        Counter(tuple(compact(cell) for cell in row) for row in b.matrix if any(row)))
                       for b in blocks if b.table_html]
        preceding = []
        for block in markdown_blocks:
            if not block.table_html:
                preceding.append(block)
                continue
            page = block.source.original_pdf_page_no
            rows = Counter(tuple(compact(cell) for cell in row) for row in block.matrix if any(row))
            match_index = next((index for index, (source_page, cells) in enumerate(represented)
                                if (page is None or source_page == page) and not (rows - cells)), None)
            if match_index is None:
                if page is not None:
                    blocks.extend(b for b in preceding if b.source.original_pdf_page_no == page)
                    blocks.append(block)
                    represented.append((page, rows))
                else:
                    unlocated_markdown.append(block)
            else:
                represented.pop(match_index)
            preceding = []
    from .ocr_retry import restore_source_coordinates
    restore_source_coordinates(blocks, manifest)
    report = FinancialReport(source_pdf=source_pdf or manifest.get("source_pdf"), markdown_file=str(markdown_path),
                             page_map=page_map)
    report.diagnostics.extend(loading_notes)
    from .expectations import derive_expectations
    audit_pages = set(manifest.get("audit_pages", []))
    if audit_pages:
        audit_blocks = [b for b in blocks if not b.table_html
                        and b.source.original_pdf_page_no in audit_pages]
    else:
        audit_blocks = [b for b in blocks if not b.table_html]
    audit_text = "\n".join(b.text for b in audit_blocks)
    expectation = derive_expectations(manifest.get("user_page_config", {}), audit_text)
    if (expectation.get("expectation_status") != "confirmed"
            and manifest.get("expectation_status") == "confirmed"):
        expectation = manifest
    report.expected_scopes = [Scope(s) for s in expectation.get("expected_scopes", [])]
    report.expected_statement_keys = expectation.get("expected_statement_keys", [])
    report.expectation_status = expectation.get("expectation_status", "unresolved")
    report.expectation_evidence = [TextEvidence.model_validate(e) for e in expectation.get("expectation_evidence", [])]
    if not content_list_path:
        report.diagnostics.append("未提供MinerU content_list；仅显式Markdown页标记可用于页码溯源")
    elif not layout_path:
        report.diagnostics.append("未提供逐页layout；content_list跨页合并表格的单元格页码可能只标起始页")
    from .md_assembly import assemble_fragments
    assemble_fragments(report, blocks, manifest, markdown)
    report.excluded_tables.extend(ExcludedTable(source=block.source,
        reason="Markdown 中的补充表格已保留，物理页码待确认", raw_table_html=block.table_html,
        raw_cells=[list(row) for row in block.matrix]) for block in unlocated_markdown)
    _infer_expectations_from_recognized_tables(report)
    _recover_equity_headers(report)
    _resolve_statement_context_periods(report, blocks)
    _resolve_relative_flow_periods(report)
    _apply_latest_scope_period_roles(report)
    report.basic_info = _extract_basic_info(blocks, manifest, statements=report.statements)
    if default_unknown_units:
        apply_unit_defaults(report)
    units = [statement.unit for statement in report.statements if statement.unit != AmountUnit.UNKNOWN]
    if units and len(set(units)) == 1: report.basic_info.original_amount_unit = units[0]
    report.basic_info.statement_units = {statement.statement_id: statement.unit for statement in report.statements}
    scopes = sorted({statement.scope for statement in report.statements}, key=lambda x: x.value)
    report.basic_info.included_scopes = scopes
    if Scope.CONSOLIDATED in scopes and Scope.PARENT in scopes:
        report.basic_info.scope_mode = "consolidated_and_parent"
    elif Scope.STANDALONE in scopes and Scope.CONSOLIDATED not in scopes:
        report.basic_info.scope_mode = "standalone"
    elif Scope.CONSOLIDATED in scopes:
        report.basic_info.scope_mode = "consolidated_only"
    elif Scope.PARENT in scopes:
        report.basic_info.scope_mode = "parent_only"
    supplement_present = any(statement.scope == Scope.PARENT and statement.kind == StatementKind.CASH_FLOW_SUPPLEMENT for statement in report.statements)
    # Absence in a slice is not proof that the original PDF lacks a parent note.
    report.basic_info.has_parent_cash_flow_supplement = True if supplement_present else None
    expected = {tuple(key.split("/", 1)) for key in report.expected_statement_keys if "/" in key}
    present = {(statement.scope.value, statement.kind.value) for statement in report.statements}
    for scope, kind in sorted(expected - present):
        report.diagnostics.append("已选核心页未成功解析目标表：" + scope + "/" + kind)
    if not report.basic_info.audit_report_number: report.diagnostics.append("未提取审计报告编号")
    if not report.basic_info.audit_date: report.diagnostics.append("未提取可确认的审计签署日期")
    from .logical_tables import assemble_logical_tables
    assemble_logical_tables(report, manifest)
    from .semantic_validation import validate_semantics
    semantic_errors = validate_semantics(report)
    for diagnostic in semantic_errors:
        report.structural_diagnostics.append(StructureDiagnostic.model_validate(diagnostic))
        report.diagnostics.append("[STRUCTURE_BLOCK] " + diagnostic["code"] + ": " + diagnostic["message"])
        for logical in report.logical_statements:
            if not diagnostic["fragment_ids"] or set(diagnostic["fragment_ids"]) & set(logical.fragment_ids):
                logical.status = "blocked"
    return report
