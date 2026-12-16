import json
from datetime import date

from src.md_parser import Block, _extract_basic_info, _load_page_local_tables
from src.schema import SourceLocation


def _table(rows, page):
    body = "<table>" + "".join(
        "<tr>" + "".join(f"<td>{value}</td>" for value in row) + "</tr>"
        for row in rows) + "</table>"
    return Block("", SourceLocation(sub_pdf_page_no=page, original_pdf_page_no=page), body)


def test_audit_metadata_boundary_uses_confirmed_main_table_and_ignores_future_notes():
    blocks = [
        Block("封面 2025年度审计报告", SourceLocation(original_pdf_page_no=1)),
        Block("目录 1. 资产负债表 4 / 2. 利润表 6",
              SourceLocation(original_pdf_page_no=2)),
        Block("审计报告\n示例审字(2026)123号\n我们审计了甲方建设有限公司财务报表。",
              SourceLocation(original_pdf_page_no=3)),
        Block("签字盖章页\n二〇二六年四月九日 注册会计师",
              SourceLocation(original_pdf_page_no=5)),
        _table([
            ["项目", "2025年12月31日", "2024年12月31日"],
            ["流动资产合计", "10", "9"], ["非流动资产合计", "5", "4"],
            ["资产总计", "15", "13"], ["流动负债合计", "3", "2"],
            ["所有者权益合计", "12", "11"], ["负债和所有者权益总计", "15", "13"],
        ], 6),
        Block("营业执照 营业期限至2037年12月31日",
              SourceLocation(original_pdf_page_no=20)),
        _table([["项目", "2037年12月31日"], ["账面余额", "99"]], 20),
    ]

    info = _extract_basic_info(blocks, {})

    assert info.audit_report_number == "示例审字(2026)123号"
    assert info.audit_date == date(2026, 4, 9)
    assert info.company_name == "甲方建设有限公司"


def test_layout_image_and_discarded_text_restore_only_statement_caption_and_period(tmp_path):
    content_path = tmp_path / "content_list.json"
    layout_path = tmp_path / "layout.json"
    content_path.write_text("[]", encoding="utf-8")
    table_html = "<table><tr><td>项目</td><td>本年金额</td></tr></table>"
    layout_path.write_text(json.dumps({"pdf_info": [{
        "page_idx": 0,
        "page_size": [100, 200],
        "preproc_blocks": [
            {"type": "image", "bbox": [2, 10, 10, 80], "lines": [{
                "bbox": [2, 10, 10, 60], "spans": [{"content": "所有者权益变动表"}]}]},
            {"type": "table", "bbox": [15, 10, 95, 190], "html": table_html},
        ],
        "discarded_blocks": [{"type": "footer", "bbox": [2, 70, 10, 95], "lines": [{
            "bbox": [2, 70, 10, 95], "spans": [{"content": "2024年12月"}]}]},
            {"type": "image", "bbox": [1, 100, 10, 130], "lines": [{
                "bbox": [1, 100, 10, 130], "spans": [{"content": "某企业成立于2014年8月30日"}]}]}],
    }]}), encoding="utf-8")

    blocks = _load_page_local_tables(layout_path, content_path, {"1": 11})
    restored = [block.text for block in blocks if not block.table_html]

    assert "所有者权益变动表" in restored
    assert "2024年12月" in restored
    assert not any("2014年8月30日" in text for text in restored)
    assert next(block for block in blocks if block.table_html).table_html == table_html


def test_audit_date_anchor_uses_interim_header_not_future_date_in_main_table_body():
    blocks = [
        Block("示例审字(2025)123号\n甲方建设有限公司股东会：",
              SourceLocation(original_pdf_page_no=2)),
        Block("注册会计师 二〇二五年八月一日", SourceLocation(original_pdf_page_no=4)),
        _table([
            ["项目", "2025-06-30", "2024-12-31"],
            ["流动资产合计", "10", "9"], ["非流动资产合计", "5", "4"],
            ["资产总计", "15", "13"], ["流动负债合计", "3", "2"],
            ["所有者权益合计", "12", "11"], ["负债和所有者权益总计", "15", "13"],
            ["长期应收款（收款日至2037年12月31日）", "2", "2"],
        ], 5),
    ]

    assert _extract_basic_info(blocks, {}).audit_date == date(2025, 8, 1)


def test_present_content_caption_is_not_duplicated_by_layout_image(tmp_path):
    content_path = tmp_path / "content_list.json"
    layout_path = tmp_path / "layout.json"
    content_path.write_text(json.dumps([{
        "type": "text", "page_idx": 0, "text": "# 所有者权益变动表\n2024年12月",
    }]), encoding="utf-8")
    layout_path.write_text(json.dumps({"pdf_info": [{
        "page_idx": 0, "page_size": [100, 200],
        "preproc_blocks": [
            {"type": "image", "bbox": [2, 10, 10, 80], "lines": [{
                "bbox": [2, 10, 10, 60], "spans": [{"content": "所有者权益变动表"}]}]},
            {"type": "table", "bbox": [15, 10, 95, 190],
             "html": "<table><tr><td>项目</td><td>本年金额</td></tr></table>"},
        ],
    }]}), encoding="utf-8")

    blocks = _load_page_local_tables(layout_path, content_path, {"1": 11})

    assert sum("所有者权益变动表" in block.text for block in blocks if not block.table_html) == 1
