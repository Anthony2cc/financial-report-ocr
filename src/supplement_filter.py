"""Exclude cash-composition rows before financial amounts are consumed.

Only positive heading/detail evidence starts an excluded region. It ends at a
retained supplement heading or an unambiguous cash-change/indirect starting row.
Raw OCR and physical matrix row numbers remain available to the caller.
"""
from __future__ import annotations

from dataclasses import dataclass
import re

from bs4 import BeautifulSoup
from .table_structure import clean_subject_variants, compact, subtable_heading


@dataclass(frozen=True)
class SupplementRows:
    keep_indices: tuple
    excluded_indices: tuple
    first_subtype: str | None
    tail_subtype: str | None
    pure_composition: bool


def _label(text):
    return re.sub(r'^(?:[一二三四五六七八九十百\d]+[、.．]|[（(][一二三四五六七八九十百\d]+[）)]|其中[：:])', '', compact(clean_subject_variants(text)))


def cash_detail_heading(text):
    return bool(re.fullmatch(r'(?:\([a-z]\))?(?:收到|支付)的?其他与(?:经营|投资|筹资)活动有关的现金[:：]?',
                             _label(text), re.I))


def retained_subtype(text):
    value = _label(text)
    heading = subtable_heading(value)
    if heading and heading != 'cash_composition':
        return heading
    if value in {'净利润', '净亏损'}:
        return 'indirect_reconciliation'
    if re.fullmatch(r'(?:加|减)?[：:]?现金(?:等价物|及现金等价物)?的?(?:期末|期初|年末|年初)余额', value):
        return 'cash_change'
    return None


def _generic_prefix(row):
    values = [_label(v) for v in row if compact(v)]
    if not values:
        return True
    first = values[0]
    return (first in {'项目', '科目', '补充资料', '现金流量表补充资料'}
            or bool(re.match(r'(?:编制单位|金额单位|单位)[：:]', first))
            or all(re.fullmatch(r'(?:本|上)(?:期|年|年度)(?:金额|余额|发生额|数)?|(?:期末|期初|年末|年初)(?:余额|数)|[\d年月日度./\-]+', v) for v in values))


def filter_cash_composition_rows(matrix, initial_subtype=None):
    labels = [_label(row[0]) if row else '' for row in matrix]
    state = initial_subtype
    first = None
    keep, excluded = [], []
    retained_body = False
    details = {'库存现金', '可随时用于支付的银行存款', '可随时用于支付的其他货币资金'}
    for index, row in enumerate(matrix):
        label = labels[index]
        if _generic_prefix(row):
            # Preserve column headings in case a retained subtable follows a
            # composition continuation on this page; they carry no amounts.
            keep.append(index)
            continue
        heading = subtable_heading(label)
        supported = retained_subtype(label)
        lookahead = labels[index:index + 12]
        implicit = label == '现金' and (len(details.intersection(lookahead)) >= 2
            or '现金等价物' in lookahead and any(re.search(r'(?:期末|年末)现金(?:及|和)现金等价物余额', x) for x in lookahead))
        restricted = (label == '货币资金'
                      and any(re.search(r'减[:：]?.*(?:受到限制|受限|使用受限制)', value) for value in lookahead)
                      and any(re.search(r'现金及现金等价物的?(?:年末|期末)余额', value) for value in lookahead))
        if heading == 'cash_composition' or implicit or restricted:
            state = 'cash_composition'
        elif cash_detail_heading(label):
            state = 'unrelated_note'
        elif supported and not (state == 'cash_composition' and re.search(r'余额$', label)):
            state = supported
        if state in {'cash_composition', 'unrelated_note'}:
            excluded.append(index)
            continue
        keep.append(index)
        if not _generic_prefix(row):
            retained_body = True
            if first is None:
                first = state
    return SupplementRows(tuple(keep), tuple(excluded), first, state,
                          (bool(excluded) or initial_subtype in {'cash_composition', 'unrelated_note'}) and not retained_body)


def is_pure_cash_composition(html, context=None):
    """Conservative raw-table predicate for avoiding pointless OCR retries.

    A composition caption may be supplied separately. A mixed table with any
    retained financial rows always returns False, even if composition is broken.
    """
    soup = BeautifulSoup(html or '', 'html.parser')
    rows = [[cell.get_text(' ', strip=True) for cell in row.find_all(['td', 'th'], recursive=False)]
            for row in soup.find_all('tr')]
    initial = 'cash_composition' if context and subtable_heading(context) == 'cash_composition' else None
    return filter_cash_composition_rows(rows, initial).pure_composition
