"""Structural continuation evidence shared by selection and parsing."""
from __future__ import annotations
import re
import unicodedata


def compact(text):
    return re.sub(r"\s+", "", text).replace("（", "(").replace("）", ")")


def clean_subject_variants(value):
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = re.sub(r"\s+", "", text)
    text = re.sub(r"[/／]\([^()]{1,12}\)|\([^()]{1,12}\)[/／]", "", text)
    text = re.sub(r"\((?:附注|注释)(?:[^()]|\([^()]*\))*\)\s*$", "", text)
    text = re.sub(r"(?:(?:\([0-9]{1,3}\)|\([a-z]\))\s*)+$", "", text, flags=re.I)
    text = re.sub(r"[-−－—–]净额\s*$", "", text)
    text = (text.replace("其它", "其他").replace("所收到", "收到")
            .replace("所收回", "收回").replace("所支付", "支付"))
    return re.sub(
        r"^(?:附注|注释)?[一二三四五六七八九十百零\d]{1,3}"
        r"(?=收到|支付|经营|投资|筹资|现金|营业|资产|负债|所有者|股东)", "", text)


def equity_milestone_subject(raw, normalized):
    source = compact(unicodedata.normalize("NFKC", str(raw or "")))
    milestone = re.fullmatch(
        r"(?:\d{4}年\d{1,2}月\d{1,2}日(?:余额)?|\d{4}年度?增减变动(?:额|金额)?)", source)
    standard = compact(unicodedata.normalize("NFKC", str(normalized or "")))
    if milestone and re.fullmatch(
            r"(?:[一二三四][、.])?(?:上年年末余额|本年年初余额|本年增减变动金额|本年年末余额)", standard):
        return normalized
    return raw


def empty_section_heading(kind, normalized):
    """Recognize only complete non-monetary headings, with optional OCR digits.

    Callers must first prove every amount cell is blank/dash. A colon separates
    a stray stamp/identifier from a known heading; never strip digits from an
    account name, subtotal, amount or arbitrary trailing text.
    """
    patterns = {
        "cash_flow": r"(?:经营|投资|筹资)活动(?:中)?(?:产生(?:[/／]\(使用\))?|使用(?:[/／]\(产生\))?)的现金流量",
        "balance_sheet": r"(?:非)?流动(?:资产|负债)|(?:所有者|股东)权益(?:[（(]或?(?:股东|所有者)权益[）)])?",
        "cash_flow_supplement": r"调整",
    }
    pattern = patterns.get(kind)
    match = re.fullmatch(r"(" + pattern + r")(?:[:：][0-9]*)?", normalized) if pattern else None
    return match.group(1) if match else None


def terminal_observed(kind, subjects):
    labels = [compact(clean_subject_variants(subject)) for subject in subjects]
    text = "\n".join(labels)
    if kind == "balance_sheet":
        combined = re.search(r"负债(?:和|及|与).*(?:所有者|股东)权益.*(?:总计|合计)", text)
        # Some complete statements end with an equity total and omit the
        # duplicate combined total. Require all three independently labelled
        # totals before admitting that layout; amounts are checked in phase two.
        separate = (re.search(r"资产(?:总计|合计)", text)
                    and re.search(r"(?:^|\n)负债(?:合计|总计)", text)
                    and re.search(r"(?:所有者|股东)权益(?:合计|总计)", text))
        return bool(combined or separate)
    if kind == "income_statement":
        last = next((subject for subject in reversed(labels) if subject), "")
        return bool(re.search(
            r"(?:净利润|净亏损|持续经营净利润|终止经营净利润|归属于母公司所有者的净利润|"
            r"少数股东损益|综合收益总额|归属于母公司所有者的综合收益总额|"
            r"归属于少数股东的综合收益总额|基本每股收益|稀释每股收益|每股收益)$", last)
            or re.search(r"归属于(?:母公司所有者|母公司股东|少数股东)的(?:综合(?:收益|亏损)(?:总额)?|净(?:利润|亏损))$", last))
    if kind == "cash_flow":
        # Standard-form statements end with closing cash, while several
        # enterprise/accounting-firm forms end at net cash increase. Only the
        # final non-empty row is accepted so an intermediate subtotal cannot
        # hide a genuinely truncated table.
        last = next((subject for subject in reversed(labels) if subject), "")
        return bool(re.search(
            r"(?:(?:期末|年末))?现金(?:及|和)现金等价物(?:(?:期末|年末)?余额|净增加(?:[/／]?\(?减少\)?)?额)$",
            last))
    if kind == "equity_changes":
        last = next((subject for subject in reversed(labels) if subject), "")
        return bool(re.search(r"(?:(?:本年|本期|本年度|上年|上期))?(?:年末|期末|末)余额$|\d{4}年12月31日(?:余额)?$", last))
    return bool(re.search(r"经营活动产生的现金流量净额|现金(?:及|和)现金等价物净增加(?:[/／]?\(?减少\)?)?额|年末现金(?:及|和)现金等价物余额", text))


def cash_change_terminal_observed(subjects):
    text = "\n".join(compact(clean_subject_variants(subject)) for subject in subjects)
    return bool(re.search(
        r"现金(?:(?:及|和)现金等价物)?的?净(?:增加|变动)(?:[/／]?\(?减少\)?)?(?:额|情况)", text))


def subtable_heading(text):
    raw = compact(clean_subject_variants(text))
    if re.fullmatch(r"\([a-z]\)现金(?:及现金等价物)?", raw, flags=re.I): return "cash_composition"
    text = re.sub(r"^\([a-z]\)", "", raw, flags=re.I)
    if re.search(r"现金(?:及|和)现金等价物的?(?:构成|构成情况)", text): return "cash_composition"
    if re.search(r"现金(?:(?:及|和)现金等价物)?的?(?:净)?(?:变动|增减|增加)(?:情况|额)?", text): return "cash_change"
    if "不涉及现金收支" in text: return "non_cash"
    if re.search(r"净(?:利润|亏损)调节|间接(?:法|流量法)|将净(?:利润|亏损)", text): return "indirect_reconciliation"
    return None


def generic_text_continuation(previous_text, next_text, kind):
    """Detection hint only; detailed OCR must confirm cells/columns later."""
    previous, following = compact(previous_text), compact(next_text)
    if re.search(r"财务报表附注|重要会计政策|公司基本情况", following[:180]):
        return False
    title = {"balance_sheet": "资产负债表", "income_statement": "利润表", "cash_flow": "现金流量表",
             "equity_changes": "权益变动表", "cash_flow_supplement": "补充资料"}[kind]
    if title in following and re.search(r"续[表)]?|接上", following): return True
    if terminal_observed(kind, previous_text.splitlines()): return False
    # Headings/period grids provide continuity even when body keywords disappear.
    periods = r"期末余额|期初余额|本期金额|上期金额|本期发生额|上期发生额|本年金额|上年金额"
    old_headers, new_headers = set(re.findall(periods, previous)), set(re.findall(periods, following))
    if old_headers and new_headers and old_headers == new_headers:
        amount_tokens = re.findall(
            r"(?<!\d)(?:\(?-?\d{1,3}(?:,\d{3})+(?:\.\d+)?\)?|\(?-?\d+(?:\.\d+)?\)?)(?!\d)",
            next_text)
        strong_amount = any(re.search(r"\d[,.]\d", token) for token in amount_tokens)
        return len(amount_tokens) >= 2 or strong_amount
    return False
