from datetime import date

from src.md_parser import (
    Block,
    _classify,
    _extract_basic_info,
    _extend_independent_equity_periods,
    _scope,
    normalize_subject,
)
from src.schema import Column, Scope, SourceLocation, StatementKind
from src.table_structure import empty_section_heading


def _column(index, component, period_role, period):
    return Column(
        identifier=f"column_{index}",
        label=f"{period}/{component}",
        header_path=[period, component],
        matrix_column_index=index,
        role=period_role,
        period=period,
        period_role=period_role,
    )


def test_orphan_row_number_punctuation_is_removed_without_touching_year_account():
    assert normalize_subject("、上年年末余额")[0] == "上年年末余额"
    assert normalize_subject(".本年年初余额")[0] == "本年年初余额"
    assert normalize_subject("1年内到期的非流动负债")[0] == "1年内到期的非流动负债"


def test_equity_change_table_variant_and_balance_section_heading_are_recognized():
    title = "2023年度公司所有者权益增减变动表"
    assert _classify(title) == StatementKind.EQUITY_CHANGES
    assert _scope(title) == Scope.PARENT
    assert empty_section_heading("balance_sheet", "所有者权益(或股东权益):") == "所有者权益(或股东权益)"


def test_independent_equity_total_inherits_preceding_period_group():
    columns = [
        _column(0, "实收资本", "current", "2023"),
        _column(1, "未分配利润", "current", "2023"),
        _column(2, "实收资本", "prior", "2022"),
        _column(3, "未分配利润", "prior", "2022"),
        Column(
            identifier="column_5",
            label="所有者权益合计",
            header_path=["所有者权益合计"],
            matrix_column_index=4,
            period_role="unknown",
        ),
    ]
    _extend_independent_equity_periods(columns)
    assert columns[-1].period_role == "prior"
    assert columns[-1].period == "2022"
    assert columns[-1].role == "prior"


def test_audit_date_ignores_later_authorization_and_old_standard_dates():
    blocks = [
        Block(
            "本准则于2006年2月15日之前颁布。",
            SourceLocation(sub_pdf_page_no=1, original_pdf_page_no=1),
        ),
        Block(
            "审计报告 2023年3月20日 注册会计师",
            SourceLocation(sub_pdf_page_no=2, original_pdf_page_no=2),
        ),
        Block(
            "合并资产负债表 2022年度",
            SourceLocation(sub_pdf_page_no=3, original_pdf_page_no=3),
            "<table><tr><td>项目</td><td>期末余额</td></tr></table>",
        ),
        Block(
            "授权委托书 自2023年1月1日至2023年12月31日有效",
            SourceLocation(sub_pdf_page_no=18, original_pdf_page_no=18),
        ),
    ]
    info = _extract_basic_info(blocks, {})
    assert info.audit_date == date(2023, 3, 20)
