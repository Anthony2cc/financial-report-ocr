"""Conservative titleless statement signatures from row and column labels.

These identify a table's kind, never its reporting scope or period. Shared
words (net profit, capital reserve, cash equivalents) are not sufficient.
Titles and confirmed continuation rules remain independent evidence.
"""
from __future__ import annotations

import re
import unicodedata

from .schema import StatementKind


def label_text(value):
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value)))
    text = re.sub(r"^(?:(?:[△▲☆★*※◎◇◆#]+)|(?:[一二三四五六七八九十百\d]+[、.])|"
                  r"(?:\([一二三四五六七八九十百\d]+\))|(?:(?:加|减|其中):))+", "", text)
    return text


def income_note_evidence(matrix):
    """Identify a segment-disclosure axis, not a second primary income table.

    Segment notes repeat profit totals but split columns by businesses/regions
    and eliminations. Period labels, note numbers and consolidated/parent axes
    alone are not evidence of a note. No issuer names or page positions matter.
    """
    rows = [[label_text(cell) for cell in row] for row in matrix]
    activity = r"(?:营业|主营业务)(?:总)?(?:收入|成本)(?:\(.*\))?"
    first = next((i for i, row in enumerate(rows) if row and re.fullmatch(activity, row[0])), None)
    if first is None:
        return None
    headings = {cell for row in rows[:first] for cell in row[1:] if cell}
    total = any(re.fullmatch(r"(?:分部)?(?:合计|总计)", cell) for cell in headings)
    elimination = any(re.fullmatch(r"(?:分部间|内部交易|内部)?抵[销消](?:金额)?", cell) for cell in headings)
    period_or_role = re.compile(
        r"(?:本|上|当)(?:年|期)(?:度|金额|发生额|累计金额)?|(?:期初|期末|年初|年末)(?:余额)?|"
        r"(?:19|20)\d{2}年.*|合并(?:金额|报表)?|母公司(?:金额|报表)?|单体(?:金额)?|"
        r"项目|科目|附注|注释|行次|序号|(?:分部)?(?:合计|总计)|(?:分部间|内部交易|内部)?抵[销消](?:金额)?")
    groups = {cell for cell in headings if not period_or_role.fullmatch(cell)}
    segment_rows = any(row and re.fullmatch(r"分部间(?:交易)?收入|分部(?:资产|负债|利润|收入)", row[0])
                       for row in rows[first:])
    if (segment_rows and (total or elimination or len(groups) >= 2)
            or len(groups) >= 2 and total and elimination):
        return "分部/多业务披露列与抵销或合计，不属于主利润表"
    return None


def main_table_signatures(matrix):
    """Return every strong match, so ambiguous evidence cannot pick a winner.

    Match individual labels, not a concatenation of captions, footnotes and
    amounts. A balance sheet can occupy two panels or two physical pages.
    Equity requires both movement rows and several *column* components, so
    ordinary balance-sheet equity accounts cannot identify a change matrix.
    """
    rows = [[label_text(cell) for cell in row] for row in matrix]
    labels = sorted({cell for row in rows for cell in row if cell})

    def hit(pattern):
        return next((label for label in labels if re.fullmatch(pattern, label)), None)

    matches = {}
    assets = hit(r"资产(?:总计|合计|总额)")
    asset_detail = hit(r"(?:非)?流动资产(?:合计|总计|:)?|货币资金")
    liabilities = hit(r"负债(?:合计|总计)|(?:非)?流动负债合计")
    liability_detail = hit(r"(?:非)?流动负债:?|应付账款|短期借款|长期借款")
    balance_total = hit(r"负债(?:和|及|与)(?:所有者|股东)权益(?:\(.*\))?(?:总计|合计)")
    current_assets = hit(r"流动资产合计")
    current_liabilities = hit(r"流动负债合计")
    balance_accounts = {"货币资金", "应收账款", "存货", "短期借款", "应付账款"}
    account_hits = balance_accounts & set(labels)
    has_balance_period = any(cell in {"期末余额", "年初余额", "期初余额"} for cell in labels)
    note_features = any(re.search(r"账龄|构成|分类|账面余额|账面价值|坏账准备", cell) for cell in labels)
    incomplete_balance_page = (
        not note_features and (current_assets and current_liabilities
                               or current_assets and len(account_hits) >= 2 and has_balance_period))
    if ((assets and asset_detail) or (liabilities and liability_detail and balance_total)
            or incomplete_balance_page):
        matches[StatementKind.BALANCE_SHEET] = tuple(
            value for value in (assets, asset_detail, liabilities, liability_detail, balance_total,
                                current_assets, current_liabilities) if value)

    income_totals = [hit(pattern) for pattern in (
        r"营业利润(?:\(.*\))?", r"利润总额(?:\(.*\))?", r"净(?:利润|亏损)(?:\(.*\))?",
    )]
    income_activity = hit(r"(?:营业|主营业务)(?:总)?(?:收入|成本)(?:\(.*\))?")
    if sum(bool(value) for value in income_totals) >= 2 and income_activity and not income_note_evidence(matrix):
        matches[StatementKind.INCOME_STATEMENT] = tuple(
            value for value in [income_activity, *income_totals] if value)

    cash_groups = [hit(activity + r"活动(?:产生的)?现金流量(?:净额)?[:：]?")
                   for activity in ("经营", "投资", "筹资")]
    cash_receipts = [hit(pattern) for pattern in (
        r"销售商品[、,]?提供劳务收到的现金", r"购买商品[、,]?接受劳务支付的现金",
        r"(?:经营|投资|筹资)活动现金流入小计", r"(?:经营|投资|筹资)活动现金流出小计",
        r"(?:收回投资|吸收投资|取得借款)(?:所)?收到的现金", r"偿还债务(?:所)?支付的现金",
    )]
    if sum(bool(value) for value in cash_groups) >= 2 or (
            any(cash_groups) and sum(bool(value) for value in cash_receipts) >= 2):
        matches[StatementKind.CASH_FLOW] = tuple(value for value in cash_groups + cash_receipts if value)

    # Identify the row-label axis before searching component headings. Merely
    # listing capital reserve / retained earnings down a note is insufficient.
    movement_patterns = (
        r"(?:上年年末|上期(?:期末|末)|本年年初|本期期初|期初)余额",
        r"(?:本年|本期|当期)增减变动(?:金额)?(?:\(.*\))?",
        r"(?:本年年末|本期(?:期末|末)|期末)余额",
        r"(?:所有者|股东)投入和减少资本", r"(?:所有者|股东)权益内部结转",
        r"利润分配", r"综合收益总额",
    )
    movement_rows = []
    for index, row in enumerate(rows):
        first = next((cell for cell in row if cell), "")
        groups = {i for i, pattern in enumerate(movement_patterns) if re.fullmatch(pattern, first)}
        if groups:
            movement_rows.append((index, first, groups))
    if movement_rows:
        groups = set().union(*(item[2] for item in movement_rows))
        headers = rows[:movement_rows[0][0]]
        component_patterns = (
            r"实收资本(?:\(.*\))?|股本", r"资本公积", r"盈余公积", r"未分配利润",
            r"其他综合收益", r"专项储备", r"(?:所有者|股东)权益合计",
        )
        components = []
        component_columns = set()
        for pattern in component_patterns:
            located = [(col, cell) for row in headers for col, cell in enumerate(row)
                       if re.fullmatch(pattern, cell)]
            if located:
                components.append(located[0][1])
                component_columns.update(col for col, _ in located)
        if (len(components) >= 2 and len(component_columns) >= 2
                and len(groups) >= 2 and groups & {1, 3, 4}
                and groups & {0, 2, 5, 6}):
            matches[StatementKind.EQUITY_CHANGES] = tuple(components + [item[1] for item in movement_rows])
    return matches
