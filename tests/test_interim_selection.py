import fitz

from src.expectations import derive_expectations
from src.pdf_processor import _scope, _title_hits, inspect_pdf


def test_single_company_audit_prose_independently_confirms_scope():
    for period in ("2025年度", "2025年1-6月", "2025年1-9月"):
        text = (
            "我们审计了测试科技有限公司（以下简称贵公司）财务报表，"
            f"包括2025年9月30日的资产负债表，{period}的利润表、现金流量表、"
            "所有者权益变动表以及相关财务报表附注。"
        )
        expected = derive_expectations(audit_text=text)
        assert expected["expected_scopes"] == ["standalone"]
        assert expected["expectation_status"] == "confirmed"
        assert len(expected["expected_statement_keys"]) == 4


def test_titles_and_incomplete_audit_prose_do_not_confirm_scope():
    for text in (
        "测试公司\n资产负债表\n利润表\n现金流量表",
        "我们审计了测试公司财务报表。目录：资产负债表、利润表、现金流量表。",
        "测试公司的财务报表包括资产负债表、利润表、现金流量表。",
    ):
        assert derive_expectations(audit_text=text)["expectation_status"] == "unresolved"


def test_interim_consolidated_audit_retains_both_scopes_and_four_tables():
    expected = derive_expectations(audit_text=(
        "我们审计了测试有限公司财务报表，包括2025年6月30日的合并及母公司资产负债表，"
        "2025年1-6月的合并及母公司利润表、现金流量表、所有者权益变动表。"
    ))
    assert expected["expected_scopes"] == ["consolidated", "parent"]
    assert len(expected["expected_statement_keys"]) == 8


def test_outline_cannot_override_readable_cover_evidence(tmp_path):
    path = tmp_path / "bad-outline.pdf"
    with fitz.open() as document:
        cover = document.new_page()
        cover.insert_text((40, 50), "Audit report cover and independent auditors introduction " * 3)
        document.new_page()
        document.set_toc([[1, "资产负债表", 1], [1, "利润表", 2]])
        document.save(path)
    inspected = inspect_pdf(path)
    assert [(item.kind, item.core_pages, item.source) for item in inspected.statements] == [
        ("income_statement", [2], "outline")
    ]


def test_equity_title_with_parenthetical_synonym_preserves_scope():
    for title in (
        "所有者权益（股东权益）变动表",
        "所有者权益(或股东权益)增减变动表",
        "股东权益（所有者权益）变动表",
    ):
        assert any(kind == "equity_changes" for kind, _ in _title_hits(title))
        assert _scope("合并" + title + "\n归属于母公司所有者权益") == "consolidated"


def test_rotated_equity_title_can_be_found_late_in_probe_order(tmp_path):
    path = tmp_path / "scanned-equity.pdf"
    with fitz.open() as document:
        document.new_page()
        document.save(path)
    text = "\n".join(["100.00"] * 10 + ["所有者权益（股东权益）变动表", "2025年度"])
    inspected = inspect_pdf(path, probe=lambda page, number: text)
    assert [(item.kind, item.core_pages) for item in inspected.statements] == [("equity_changes", [1])]
