"""Small, dependency-free and safe renderer for MinerU Markdown previews.

MinerU emits Markdown mixed with HTML tables. Only the structure needed for
review is interpreted; source HTML attributes and other tags are never copied
into the page. The original source is retained in an escaped <pre> block.
"""
from __future__ import annotations

import html
import re
from urllib.parse import quote

from bs4 import BeautifulSoup


_TABLE_RE = re.compile(r"<table\b[^>]*>.*?</table\s*>", re.IGNORECASE | re.DOTALL)
_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
_RAW_IMAGE_RE = re.compile(r"<img\b[^>]*?/?>", re.IGNORECASE)
_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_UL_RE = re.compile(r"^\s*[-+*]\s+(.+)$")
_OL_RE = re.compile(r"^\s*\d+[.)]\s+(.+)$")
_SPAN_RE = re.compile(r"^\s*(\d{1,3})\s*$")


def _inline(text: str) -> str:
    """Render a tiny safe subset of inline Markdown after escaping source."""
    placeholders = []

    def image_placeholder(match):
        label = match.group(1).strip()
        value = f'<span class="image-placeholder">[图像块：{html.escape(label or "MinerU 图片")}，请查看原始 Markdown]</span>'
        placeholders.append(value)
        return f"\x00{len(placeholders) - 1}\x00"

    text = _IMAGE_RE.sub(image_placeholder, text)
    text = _RAW_IMAGE_RE.sub("[图像块，请查看原始 Markdown]", text)
    value = html.escape(text, quote=False)

    # Inline code is protected from later emphasis substitutions.
    code_values = []
    def protect_code(match):
        code_values.append(f'<code>{match.group(1)}</code>')
        return f"\x01{len(code_values) - 1}\x01"
    value = re.sub(r"`([^`]+)`", protect_code, value)
    value = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: "<strong>" + (m.group(1) or m.group(2)) + "</strong>", value)
    value = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)|(?<!_)_([^_\n]+)_(?!_)",
                   lambda m: "<em>" + (m.group(1) or m.group(2)) + "</em>", value)
    for index, code in enumerate(code_values):
        value = value.replace(f"\x01{index}\x01", code)
    for index, placeholder in enumerate(placeholders):
        value = value.replace(f"\x00{index}\x00", placeholder)
    return value


def _span(cell, name: str) -> str:
    match = _SPAN_RE.fullmatch(str(cell.get(name, "")))
    if not match:
        return ""
    number = min(100, max(1, int(match.group(1))))
    return f' {name}="{number}"' if number > 1 else ""


def _render_table(source: str) -> str:
    soup = BeautifulSoup(source, "html.parser")
    table = soup.find("table")
    if table is None:
        return f'<pre class="unknown-html">{html.escape(source)}</pre>'

    rows = table.find_all("tr")
    if not rows:
        return '<div class="empty-table">[MinerU 表格为空]</div>'

    rendered = []
    for row_index, row in enumerate(rows):
        cells = row.find_all(["th", "td"], recursive=False)
        if not cells:
            continue
        row_cells = []
        for cell in cells:
            # Cell text is escaped; links, images, styles and event attributes
            # from OCR output are discarded. Valid spans preserve table shape.
            tag = "th" if row_index == 0 or cell.name == "th" else "td"
            text = cell.get_text(" ", strip=True)
            row_cells.append(f"<{tag}{_span(cell, 'colspan')}{_span(cell, 'rowspan')}>{html.escape(text, quote=False)}</{tag}>")
        if row_cells:
            rendered.append("<tr>" + "".join(row_cells) + "</tr>")

    if not rendered:
        return '<div class="empty-table">[MinerU 表格为空]</div>'
    return '<div class="table-scroll"><table class="mineru-table"><tbody>' + "".join(rendered) + '</tbody></table></div>'


def _render_text(source: str) -> str:
    lines = source.splitlines()
    out = []
    paragraph = []
    list_tag = None
    code_lines = []
    in_code = False

    def close_list():
        nonlocal list_tag
        if list_tag:
            out.append(f"</{list_tag}>")
            list_tag = None

    def flush_paragraph():
        if paragraph:
            out.append('<p>' + "<br>\n".join(_inline(line) for line in paragraph) + "</p>")
            paragraph.clear()

    for line in lines:
        if line.strip().startswith("```"):
            flush_paragraph()
            close_list()
            if in_code:
                out.append("<pre><code>" + html.escape("\n".join(code_lines), quote=False) + "</code></pre>")
                code_lines.clear()
                in_code = False
            else:
                in_code = True
            continue
        if in_code:
            code_lines.append(line)
            continue
        if not line.strip():
            flush_paragraph()
            close_list()
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            flush_paragraph()
            close_list()
            level = len(heading.group(1))
            out.append(f"<h{level}>" + _inline(heading.group(2)) + f"</h{level}>")
            continue
        if re.fullmatch(r"\s{0,3}(?:-{3,}|\*{3,}|_{3,})\s*", line):
            flush_paragraph()
            close_list()
            out.append("<hr>")
            continue
        if line.lstrip().startswith(">"):
            flush_paragraph()
            close_list()
            out.append("<blockquote>" + _inline(line.lstrip()[1:].lstrip()) + "</blockquote>")
            continue
        unordered = _UL_RE.match(line)
        ordered = _OL_RE.match(line)
        next_tag = "ul" if unordered else "ol" if ordered else None
        if next_tag:
            flush_paragraph()
            if list_tag != next_tag:
                close_list()
                list_tag = next_tag
                out.append(f"<{list_tag}>")
            out.append("<li>" + _inline((unordered or ordered).group(1)) + "</li>")
            continue
        close_list()
        # MinerU image blocks can reference assets not included in the OCR
        # artifact cache. Never resolve arbitrary relative/remote image URLs.
        image_only = _IMAGE_RE.fullmatch(line.strip())
        if image_only:
            flush_paragraph()
            out.append('<p class="image-placeholder">[图像块：请查看原始 Markdown]</p>')
        else:
            paragraph.append(line)
    flush_paragraph()
    close_list()
    if in_code:
        out.append("<pre><code>" + html.escape("\n".join(code_lines), quote=False) + "</code></pre>")
    return "\n".join(out)


def render_mineru_markdown(markdown: str, *, title: str, job_id: str) -> str:
    """Return a self-contained safe HTML document for the OCR Markdown."""
    escaped_title = html.escape(title, quote=True)
    raw_url = f"/api/jobs/{quote(job_id, safe='')}/source.md"
    sections = []
    offset = 0
    for match in _TABLE_RE.finditer(markdown):
        text = markdown[offset:match.start()]
        if text.strip():
            sections.append(_render_text(text))
        sections.append(_render_table(match.group(0)))
        offset = match.end()
    tail = markdown[offset:]
    if tail.strip():
        sections.append(_render_text(tail))
    rendered = "\n".join(sections) or '<p class="empty">MinerU 未返回可显示的 Markdown 内容。</p>'
    raw = html.escape(markdown, quote=False)
    return f'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light"><title>初始识别结果 · {escaped_title}</title>
<link rel="stylesheet" href="/static/markdown-preview.css"></head>
<body><header class="preview-top"><div><a href="/jobs/{quote(job_id, safe='')}">← 返回任务</a><h1>初始识别结果</h1><p>{escaped_title} · MinerU 返回的 Markdown</p></div><a class="raw-link" href="{html.escape(raw_url, quote=True)}" target="_blank" rel="noopener">查看原始 Markdown</a></header>
<main class="preview-content">{rendered}<details class="raw-source"><summary>展开原始 Markdown 文本</summary><pre>{raw}</pre></details></main></body></html>'''
