"""Concrete accounting periods shared by reconciliation and export.

Flow periods retain both boundaries.  A stock statement may be aligned with a
flow's closing date only where the caller explicitly permits endpoint matching.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import re
import unicodedata


_CHINESE_DIGITS = {
    "〇": "0", "零": "0", "○": "0", "O": "0", "Ｏ": "0",
    "一": "1", "二": "2", "三": "3", "四": "4", "五": "5",
    "六": "6", "七": "7", "八": "8", "九": "9",
}
_CHINESE_NUMBER_WORDS = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6,
    "七": 7, "八": 8, "九": 9, "十": 10, "十一": 11, "十二": 12,
}


def _chinese_number(value):
    """Parse the small integer range used by Chinese month/day headings."""
    if value.isdigit():
        return int(value)
    digits = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9}
    if value == "十":
        return 10
    if value.startswith("十"):
        return 10 + digits.get(value[1:], 0)
    if value.endswith("十"):
        return digits.get(value[:-1], 0) * 10
    if "十" in value:
        left, right = value.split("十", 1)
        return digits.get(left, 0) * 10 + digits.get(right, 0)
    return digits.get(value)


def normalize_period_text(value):
    """Normalize OCR Chinese year/month glyphs without changing source text."""
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value)))
    text = re.sub(r"(?P<year>[〇零○ＯO一二三四五六七八九]{4})年",
                  lambda m: "".join(_CHINESE_DIGITS[c] for c in m.group("year")) + "年", text)
    text = re.sub(
        r"(?<=[年月])([一二三四五六七八九十]{1,3})(?=[月日])",
        lambda match: str(_chinese_number(match.group(1)))
        if _chinese_number(match.group(1)) is not None else match.group(0),
        text,
    )
    return text


@dataclass(frozen=True)
class Period:
    start: date
    end: date
    instantaneous: bool = False

    @property
    def key(self):
        return self.end.isoformat() if self.instantaneous else self.start.isoformat() + '/' + self.end.isoformat()


def parse_period(value):
    """Parse annual, interim, and point-in-time report period headings.

    The more specific ``截至…止年度/…个月期间`` forms are handled before
    bare dates: otherwise a cumulative flow heading is mistaken for a stock
    date and loses its starting boundary.
    """
    if value is None:
        return None
    from calendar import monthrange

    text = normalize_period_text(value)
    text = re.sub(r'(?:金额|发生额|余额)$', '', text)

    def make_date(year, month, day):
        try:
            return date(int(year), int(month), int(day))
        except (ValueError, TypeError):
            return None

    def parse_chinese_month(value):
        if value.isdigit():
            return int(value)
        values = {'一': 1, '二': 2, '三': 3, '四': 4, '五': 5,
                  '六': 6, '七': 7, '八': 8, '九': 9, '十': 10,
                  '十一': 11, '十二': 12}
        return values.get(value)

    date_text = r'(?:\d{4}年\d{1,2}月\d{1,2}日|\d{4}[-/.]\d{1,2}[-/.]\d{1,2})'
    date_match = re.compile(r'(?P<year>\d{4})年(?P<month>\d{1,2})月(?P<day>\d{1,2})日')

    # An annual audit heading is an interval even though it ends on one date.
    annual_end = re.fullmatch(r'(?:截至)?(\d{4})年12月31日止年度?', text)
    if annual_end:
        year = int(annual_end[1])
        start, end = make_date(year, 1, 1), make_date(year, 12, 31)
        return Period(start, end) if start and end else None

    # Four-major-firm / Hong Kong-style cumulative flow headings.
    duration = re.fullmatch(
        r'(?:截至)?(?P<end>' + date_text + r')止(?P<months>\d+|十一|十二|一|二|三|四|五|六|七|八|九|十)个月期间',
        text)
    if duration:
        end_text = duration.group('end')
        match = date_match.fullmatch(end_text)
        if match:
            end = make_date(match.group('year'), match.group('month'), match.group('day'))
        else:
            end = make_date(*re.fullmatch(r'(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})', end_text).groups())
        months = parse_chinese_month(duration.group('months'))
        if end is None or months is None or not 1 <= months <= 12:
            return None
        start_year, rem = divmod(end.year * 12 + (end.month - 1) - (months - 1), 12)
        start = make_date(start_year, rem + 1, 1)
        return Period(start, end) if start else None

    # Exact report headings and common suffixes are allowed without changing
    # the distinction between an annual flow and an instant balance date.
    annual = re.fullmatch(r'(\d{4})(?:年(?:度)?)?', text)
    if annual:
        year = int(annual[1])
        if 1 <= year <= 9999:
            return Period(date(year, 1, 1), date(year, 12, 31))

    year_end = re.fullmatch(r'(\d{4})年末', text)
    if year_end:
        day = make_date(year_end[1], 12, 31)
        return Period(day, day, True) if day else None
    month_end = re.fullmatch(r'(\d{4})年(\d{1,2})月末', text)
    if month_end:
        year, month = map(int, month_end.groups())
        if 1 <= month <= 12:
            day = make_date(year, month, monthrange(year, month)[1])
            return Period(day, day, True) if day else None
        return None

    month_range = re.fullmatch(
        r'(\d{4})年(\d{1,2})月?(?:至|到|~|～|—|–|-|－)(\d{1,2})月', text)
    if month_range:
        year, first, last = map(int, month_range.groups())
        if 1 <= first <= last <= 12:
            start = make_date(year, first, 1)
            end = make_date(year, last, monthrange(year, last)[1])
            return Period(start, end) if start and end else None
        return None

    text = re.sub(r'(\d{4})年(\d{1,2})月(\d{1,2})日', r'\1-\2-\3', text)
    part = r'(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})'
    interval = re.fullmatch(part + r'(?:/|至|到|~|～|—|–|-|－)' + part, text)
    instant = re.fullmatch(part, text)
    try:
        if interval:
            start, end = date(*map(int, interval.groups()[:3])), date(*map(int, interval.groups()[3:]))
            return Period(start, end) if start <= end else None
        if instant:
            day = date(*map(int, instant.groups()))
            return Period(day, day, True)
    except ValueError:
        return None

    # A bare month is not a complete interval: only explicit month ranges are
    # promoted to periods, rather than guessing whether it means YTD or month.
    if re.fullmatch(r'\d{4}年\d{1,2}月', text):
        return None
    return None


def period_key(value):
    parsed = parse_period(value)
    return parsed.key if parsed else value


def periods_match(left, right, *, allow_endpoint=False):
    """Unknown dates only match unknown dates, never a concrete period."""
    if left is None or right is None:
        return left is None and right is None
    a, b = parse_period(left), parse_period(right)
    if a is None or b is None:
        return left == right
    if a.instantaneous == b.instantaneous:
        return a == b
    return allow_endpoint and a.end == b.end


def select_period_blocks(groups, requested=None):
    """Select one complete, consistent set of statement period blocks."""
    from itertools import combinations
    def matches(key, value, anchor):
        endpoint_anchored = key[0] in ('balance_sheet', 'equity_changes', 'cash_flow_supplement')
        return value is None or anchor is None or periods_match(value, anchor, allow_endpoint=endpoint_anchored)

    if requested is not None:
        groups = {key: [b for b in blocks if matches(key, b.period, requested)] for key, blocks in groups.items()}
        if any(not blocks for blocks in groups.values()):
            from .phase3_input import AdapterError
            raise AdapterError('PERIOD_MISSING', '报告期缺少对应的主表或补充资料，请核对原表期间与页码')
    if requested is None and any(b.period is None for blocks in groups.values() for b in blocks):
        unique = {key: blocks[0] for key, blocks in groups.items() if len(blocks) == 1}
        if len(unique) == len(groups):
            concrete = [(key, block.period) for key, block in unique.items() if block.period is not None]
            parsed = [(key, parse_period(value)) for key, value in concrete if parse_period(value)]
            flows = [period for key, period in parsed
                     if key[0] not in ('balance_sheet', 'equity_changes', 'cash_flow_supplement')]
            compatible = len(parsed) == len(concrete)
            for (key, left), (_, right) in combinations(parsed, 2):
                compatible &= periods_match(left, right,
                                            allow_endpoint=key[0] in ('balance_sheet', 'equity_changes', 'cash_flow_supplement'))
            if compatible and len(flows) <= 1:
                return unique
    known = {period_key(b.period): b.period for blocks in groups.values() for b in blocks if b.period is not None}
    durations = {key: value for key, value in known.items()
                 if parse_period(value) and not parse_period(value).instantaneous}
    anchors = list((durations or known).values()) or [None]
    solutions = {}
    for anchor in anchors:
        selected = {key: [b for b in blocks if matches(key, b.period, anchor)] for key, blocks in groups.items()}
        if any(len(blocks) != 1 for blocks in selected.values()):
            continue
        solution = {key: blocks[0] for key, blocks in selected.items()}
        signature = tuple((key, b.identifier) for key, b in sorted(solution.items()))
        solutions[signature] = solution
    if len(solutions) != 1:
        from .phase3_input import AdapterError
        raise AdapterError('PERIOD_AMBIGUOUS', '各表报告期无法唯一对齐，可能同时包含季度与累计金额；请核对原 PDF 的期间和金额列')
    return next(iter(solutions.values()))
