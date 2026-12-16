"""Prove small HTML header-span repairs against an independent equity table.

Only existing header cells may gain/lose one span. Source amounts, row order,
column positions and raw HTML are never rewritten. Both parser and semantic
validator recompute this proof from the two original HTML tables.
"""
from __future__ import annotations

from functools import lru_cache
import hashlib
from itertools import combinations
import re
import unicodedata

from bs4 import BeautifulSoup


def _text(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value))


def _period(value):
    return bool(re.search(r"(?:19|20)\d{2}", value) or re.fullmatch(
        r"(?:本|上)(?:期|年|年度)(?:同期)?(?:金额|余额|发生额|数)?", value))


def component_path(path):
    return [value for value in map(_text, path) if value and not _period(value)
            and not re.fullmatch(r"归属于?母公司(?:所有者|股东)?权益", value)]


_EQUITY_COMPONENT_PATTERNS = (
    ("实收资本", re.compile(r"实收资本(?:或股本)?|股本")),
    ("其他权益工具/优先股", re.compile(r"其他权益工具.*优先股|优先股")),
    ("其他权益工具/永续债", re.compile(r"其他权益工具.*永续债|永续债")),
    ("其他权益工具/其他", re.compile(r"其他权益工具.*其他$|其他权益工具")),
    ("资本公积", re.compile(r"资本公积")),
    ("减：库存股", re.compile(r"(?:减)?库存股")),
    ("其他综合收益", re.compile(r"其他综合收益")),
    ("专项储备", re.compile(r"专项储备")),
    ("盈余公积", re.compile(r"盈余公积")),
    ("未分配利润", re.compile(r"未分配利润")),
    ("一般风险准备", re.compile(r"一般风险准备|风险准备")),
    ("少数股东权益", re.compile(r"少数股东权益")),
    ("归属于母公司所有者权益小计", re.compile(r"小计|归属于母公司(?:所有者|股东)权益(?:小计|合计)?")),
    ("所有者权益合计", re.compile(r"所有者权益(?:或股东权益)?合计|股东权益合计")),
)


def _known_component(path):
    """Return a canonical component for an intact equity header path."""
    for value in reversed(component_path(path)):
        value = re.sub(r"[()（）:：△▲*＊]", "", _text(value))
        for canonical, pattern in _EQUITY_COMPONENT_PATTERNS:
            if pattern.fullmatch(value):
                return canonical
    return None


def _period_parts(path):
    return [value for value in path if _period(value)]


def _component_path_with_period(target, reference):
    """Use the target's period words and reference's proven component path."""
    periods = _period_parts(target)
    components = component_path(reference)
    return periods + components if periods else components


def prove_equity_component_header_recovery(damaged, reference):
    """Prove positional component recovery from two parsed equity tables.

    The two tables must already have the same populated matrix positions.  The
    reference page must name every data column with a known component.  At
    least six columns and 75% positional agreement are required; otherwise
    no repair is returned.  This function only returns paths/evidence and does
    not mutate either parsed statement or source HTML.
    """
    damaged_columns = sorted((c for c in damaged.columns if c.matrix_column_index > 0),
                             key=lambda c: c.matrix_column_index)
    reference_columns = sorted((c for c in reference.columns if c.matrix_column_index > 0),
                               key=lambda c: c.matrix_column_index)
    if len(damaged_columns) < 6 or len(damaged_columns) != len(reference_columns):
        return None
    if [c.matrix_column_index for c in damaged_columns] != [c.matrix_column_index for c in reference_columns]:
        return None
    if any(evidence.startswith("HEADER_COMPONENT_PROOF:")
           for column in reference_columns for evidence in column.header_alignment_evidence):
        return None
    damaged_source, reference_source = _source(damaged.raw_table_html), _source(reference.raw_table_html)
    if damaged_source is None or reference_source is None:
        return None
    damaged_positions = set(column.matrix_column_index for column in damaged_columns)
    reference_positions = set(column.matrix_column_index for column in reference_columns)
    if (set(damaged_source[2]) & damaged_positions != damaged_positions
            or set(reference_source[2]) & reference_positions != reference_positions):
        return None
    reference_components = [_known_component(c.header_path) for c in reference_columns]
    if any(component is None for component in reference_components):
        return None
    damaged_components = [_known_component(c.header_path) for c in damaged_columns]
    matching = sum(left == right for left, right in zip(damaged_components, reference_components)
                   if left is not None)
    if matching < 6 or matching / len(reference_components) < 0.75:
        return None
    changed = [index for index, (left, right) in enumerate(zip(damaged_components, reference_components))
               if left != right]
    if not changed:
        return None
    if any(damaged_components[index] is not None for index in changed):
        return None
    paths = {
        target.matrix_column_index: _component_path_with_period(target.header_path, source.header_path)
        for target, source in zip(damaged_columns, reference_columns)
        if target.matrix_column_index in {
            damaged_columns[index].matrix_column_index for index in changed}
    }
    return {
        "header_paths": paths,
        "body_columns": [column.matrix_column_index for column in damaged_columns],
        "matching_columns": matching,
        "total_columns": len(reference_components),
        "changed_columns": [damaged_columns[index].matrix_column_index for index in changed],
    }


def _source(html):
    soup = BeautifulSoup(html or "", "html.parser")
    table = soup.find("table")
    if table is None: return None
    rows = []
    for row in table.find_all("tr"):
        cells = []
        for cell in row.find_all(["td", "th"], recursive=False):
            try:
                down, across = [int(cell.get(name, 1)) for name in ("rowspan", "colspan")]
            except (ValueError, TypeError): return None
            if down < 1 or across < 1: return None
            cells.append((_text(cell.get_text(" ", strip=True)), down, across))
        rows.append(cells)
    from .md_parser import _header_boundary
    from .schema import StatementKind
    grid = _expand(rows)
    if grid is None: return None
    start = _header_boundary(grid, StatementKind.EQUITY_CHANGES)
    if not start: return None
    if any(r + down > start for r, row in enumerate(rows[:start]) for _, down, _ in row): return None
    # Header recovery cannot repair body rowspans/colspans or missing amounts.
    # Every data lane must have direct source cells and preserve its index.
    if any(down != 1 or across != 1 for row in rows[start:] for _, down, across in row): return None
    header = _paths(_expand(rows[:start]))
    notes = {i for i, path in header.items() if any(re.search(r"行次|栏次|列次|序号|附注|注释", x) for x in path)}
    populated = sorted({i for row in grid[start:] for i, value in enumerate(row)
                        if i and i not in notes and value})
    if not populated: return None
    if any(not re.fullmatch(r"[0-9,，.．\-—–−()（）]+", row[i])
           for row in grid[start:] for i in populated if i < len(row) and row[i]): return None
    return rows, start, populated, header


def _expand(rows, changes=()):
    replacements = {(r, c, attribute): value for r, c, attribute, value in changes}
    grid = {}
    for row_index, row in enumerate(rows):
        position = 0
        for cell_index, (text, down, across) in enumerate(row):
            down = replacements.get((row_index, cell_index, "rowspan"), down)
            across = replacements.get((row_index, cell_index, "colspan"), across)
            while (row_index, position) in grid: position += 1
            for r in range(row_index, min(len(rows), row_index + down)):
                for c in range(position, position + across):
                    if (r, c) in grid: return None
                    grid[r, c] = text
            position += across
    width = max((c for r, c in grid), default=-1) + 1
    return [[grid.get((r, c), "") for c in range(width)] for r in range(len(rows))]


def _paths(grid):
    if not grid: return {}
    return {i: list(dict.fromkeys(row[i] for row in grid if row[i])) for i in range(len(grid[0]))}


@lru_cache(maxsize=64)
def prove_equity_header_recovery(damaged_html, reference_html):
    """Return the unique minimum span edit proof, or None.

    Callers independently establish same scope and adjacent physical pages.
    The reference must be complete without any header repairs of its own.
    """
    source, reference = _source(damaged_html), _source(reference_html)
    if source is None or reference is None: return None
    rows, start, populated, original = source
    _, _, ref_columns, ref_paths = reference
    expected = [component_path(ref_paths.get(i, [])) for i in ref_columns]
    if len(populated) != len(ref_columns) or any(not p for p in expected): return None
    if len({tuple(p) for p in expected}) != len(expected): return None
    if [component_path(original.get(i, [])) for i in populated] == expected: return None
    edits = []
    for r, row in enumerate(rows[:start]):
        for c, (value, down, across) in enumerate(row):
            if not value or _period(value) or re.search(r"项目|行次|编制单位", value): continue
            for attribute, current in (("rowspan", down), ("colspan", across)):
                for change in (-1, 1):
                    new = current + change
                    if new < 1 or attribute == "rowspan" and r + new > start: continue
                    edits.append((r, c, attribute, new))
    for size in (1, 2):
        accepted = []
        for changes in combinations(edits, size):
            if len({e[:3] for e in changes}) != size: continue
            grid = _expand(rows[:start], changes)
            paths = _paths(grid)
            if [component_path(paths.get(i, [])) for i in populated] != expected: continue
            extra = [i for i, p in paths.items() if i > max(populated) and component_path(p)]
            if extra: continue
            accepted.append((paths, changes))
            if len(accepted) > 1: return None
        if accepted:
            paths, changes = accepted[0]
            return {"header_paths": {i: paths[i] for i in populated}, "body_columns": populated,
                    "header_end": start, "changes": [
                        {"row": r, "cell": c, "attribute": attribute,
                         "before": rows[r][c][1 if attribute == "rowspan" else 2], "after": new}
                        for r, c, attribute, new in changes],
                    "reference_header_sha256": hashlib.sha256(reference_html.encode()).hexdigest(),
                    "source_header_sha256": hashlib.sha256(damaged_html.encode()).hexdigest()}
    return None
