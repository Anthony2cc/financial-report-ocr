from types import SimpleNamespace

import fitz

from src import acceptance
from src.acceptance import assess_report
from src.md_assembly import assemble_fragments
from src.md_parser import Block, parse_document
from src.expectations import derive_expectations, read_audit_text
from src.pdf_processor import has_complete_manual_page_config, has_main_page_selection, process_pdf
from src.schema import FinancialReport, SourceLocation
from webapp.app import UploadConfig
from webapp.config import Settings


def _blank_pdf(path, count=8):
    document = fitz.open()
    for _ in range(count):
        document.new_page()
    document.save(path)
    document.close()


def _complete_config():
    return {
        "main_pages": {"consolidated": "2-5"},
        "consolidated": {"cash_flow_supplement": "6"},
        "audit_pages": "1",
        "require_cash_flow_supplement": False,
    }


def test_complete_manual_page_config_skips_full_pdf_probe(tmp_path):
    source = tmp_path / "source.pdf"
    _blank_pdf(source)
    calls = []

    def probe(page, physical_page):
        calls.append(physical_page)
        raise AssertionError("complete manual selection must not invoke local OCR")

    config = _complete_config()
    assert has_complete_manual_page_config(config)
    selection = process_pdf(source, tmp_path / "out", config, probe=probe)

    assert calls == []
    assert selection.manifest["manual_selection_fast_path"] is True
    assert selection.manifest["text_page_count"] == 0
    assert selection.manifest["probed_pages"] == []
    assert selection.manifest["selected_original_pages"]
    assert selection.manifest["statements"]


def test_supplied_main_range_skips_full_document_probe_when_supplement_is_blank(tmp_path):
    source = tmp_path / "source.pdf"
    _blank_pdf(source, count=4)
    calls = []
    config = {
        "main_pages": {"consolidated": "2-3"},
        "audit_pages": "1",
        "require_cash_flow_supplement": False,
    }
    assert not has_complete_manual_page_config(config)
    assert has_main_page_selection(config)

    selection = process_pdf(source, tmp_path / "out", config,
                            probe=lambda page, number: calls.append(number) or "")

    assert calls == []
    assert selection.manifest["manual_selection_fast_path"] is False
    assert selection.manifest["page_selection_fast_path"] is True


def test_no_main_range_sends_original_full_pdf_without_local_probe(tmp_path):
    source = tmp_path / "source.pdf"
    _blank_pdf(source, count=4)
    calls = []

    selection = process_pdf(source, tmp_path / "out", probe=lambda *_: calls.append(True) or "")

    assert calls == []
    assert selection.merged_pdf_path == source.resolve()
    assert selection.page_map == {"1": 1, "2": 2, "3": 3, "4": 4}
    assert selection.manifest["full_document"] is True
    assert selection.manifest["selected_original_pages"] == [1, 2, 3, 4]
    assert selection.manifest["audit_pages"] == []


def test_full_document_scope_detection_reads_audit_clause_after_page_five(tmp_path):
    content_path = tmp_path / "content_list.json"
    content_path.write_text(
        '[{"type":"text","page_idx":5,"text":"我们审计了示例公司合并财务报表，包括资产负债表、利润表、现金流量表和所有者权益变动表。"}]',
        encoding="utf-8",
    )

    audit_text = read_audit_text(content_path, {"full_document": True, "audit_pages": []}, {"6": 6})
    expectations = derive_expectations({}, audit_text)

    assert "我们审计了" in audit_text
    assert expectations["expected_scopes"] == ["consolidated"]
    assert expectations["expectation_status"] == "confirmed"


def test_audited_statement_inventory_accepts_equity_change_situation_table():
    expectations = derive_expectations(
        {},
        "我们审计了示例公司合并财务报表，包括资产负债表、利润表、现金流量表和所有者权益变动情况表。",
    )

    assert expectations["expected_scopes"] == ["consolidated"]
    assert "consolidated/equity_changes" in expectations["expected_statement_keys"]


def test_full_document_parser_uses_late_audit_clause_to_assign_scope(tmp_path):
    markdown_path = tmp_path / "full.md"
    page_map_path = tmp_path / "page_map.json"
    content_path = tmp_path / "content_list.json"
    selection_path = tmp_path / "selection.json"
    markdown_path.write_text("审计报告正文", encoding="utf-8")
    page_map_path.write_text('{"6": 6}', encoding="utf-8")
    content_path.write_text(
        '[{"type":"text","page_idx":5,"text":"我们审计了示例公司合并财务报表，包括资产负债表、利润表、现金流量表和所有者权益变动表。"}]',
        encoding="utf-8",
    )
    selection_path.write_text(
        '{"full_document":true,"audit_pages":[],"user_page_config":{},"statements":[]}',
        encoding="utf-8",
    )

    report = parse_document(markdown_path, page_map_path, content_list_path=content_path,
                            selection_path=selection_path)

    assert [scope.value for scope in report.expected_scopes] == ["consolidated"]
    assert report.expectation_status == "confirmed"


def test_review_engagement_clause_supplies_scoped_primary_statement_inventory():
    expectations = derive_expectations({},
        "我们审阅了示例公司合并财务报表，包括资产负债表、利润表、现金流量表和所有者权益变动表。")

    assert expectations["expected_scopes"] == ["consolidated"]
    assert expectations["expectation_status"] == "confirmed"
    assert expectations["expected_statement_keys"] == [
        "consolidated/balance_sheet", "consolidated/income_statement",
        "consolidated/cash_flow", "consolidated/equity_changes"]


def test_scope_is_not_inferred_from_financial_statement_mentions_outside_audit_clause():
    expectations = derive_expectations({}, "本公司合并财务报表附注中列示合并资产负债表和利润表。")

    assert expectations["expected_scopes"] == []
    assert expectations["expectation_status"] == "unresolved"


def test_manual_range_can_select_more_than_eighty_pages(tmp_path):
    source = tmp_path / "source.pdf"
    _blank_pdf(source, count=100)
    config = {"main_pages": {"consolidated": "10-90"},
              "require_cash_flow_supplement": False}

    selection = process_pdf(source, tmp_path / "out", config)

    assert selection.manifest["selected_page_count"] > 80
    assert selection.manifest["selected_original_pages"][0] == 1
    assert selection.manifest["selected_original_pages"] == list(range(1, 91))


def test_upload_config_defaults_to_unscoped_automatic_detection():
    config = UploadConfig().engine_config(8)

    assert config == {"require_cash_flow_supplement": False}
    assert not has_main_page_selection(config)


def test_upload_size_limit_is_opt_in():
    assert Settings().max_upload_mb is None
    assert Settings(max_upload_mb=250).max_upload_mb == 250


def test_automatic_scope_keeps_user_supplied_main_page_range(tmp_path):
    source = tmp_path / "source.pdf"
    _blank_pdf(source, count=8)
    config = UploadConfig(primary_scope="auto", main_pages={"auto": "2-5"}).engine_config(8)

    assert config["auto_main_pages"] == "2-5"
    assert not config.get("expected_scopes")
    assert has_main_page_selection(config)
    selection = process_pdf(source, tmp_path / "out", config)
    assert selection.manifest["page_selection_fast_path"] is True
    assert {item["scope"] for item in selection.manifest["statements"]} == {
        "consolidated", "parent", "standalone",
    }


def test_automatic_single_statement_page_range_uses_page_selection(tmp_path):
    source = tmp_path / "source.pdf"
    _blank_pdf(source, count=8)
    config = UploadConfig(primary_scope="auto", pages={"auto": {"balance_sheet": "3-4"}}).engine_config(8)

    assert has_main_page_selection(config)
    selection = process_pdf(source, tmp_path / "out", config)

    assert selection.manifest["full_document"] is False
    assert selection.manifest["page_selection_fast_path"] is True
    assert {item["source"] for item in selection.manifest["statements"]} == {"auto_manual"}


def test_automatic_main_range_preserves_unresolved_scope_without_rejecting_table():
    rows = [
        ["项目", "本期金额", "上期金额"],
        ["流动资产", "", ""],
        ["货币资金", "100", "90"],
        ["应收账款", "20", "15"],
        ["资产总计", "120", "105"],
    ]
    html = "<table>" + "".join(
        "<tr>" + "".join(f"<td>{value}</td>" for value in row) + "</tr>"
        for row in rows
    ) + "</table>"
    source = SourceLocation(original_pdf_page_no=2, sub_pdf_page_no=2)
    block = Block("", source, html)
    block.text = block.table_view.text
    manifest = {
        "statements": [
            {"scope": scope, "kind": kind, "core_pages": [2], "buffered_pages": [2],
             "source": "auto_main_group"}
            for scope in ("consolidated", "parent", "standalone")
            for kind in ("balance_sheet", "income_statement", "cash_flow", "equity_changes")
        ],
        "user_page_config": {"auto_main_pages": "2-5"},
    }
    report = FinancialReport(markdown_file="synthetic")

    assemble_fragments(report, [block], manifest, block.text)

    assert report.coverage() == {"unknown": ["balance_sheet"]}
    assert not any(issue.code in {"UNRESOLVED_GROUP_TABLE", "UNRESOLVED_CORE_PAGE"}
                   for issue in report.structural_diagnostics)


def test_explicit_no_supplement_and_audit_pages_enable_fast_path(tmp_path):
    config = UploadConfig(primary_scope="consolidated", main_pages={"consolidated": "2-5"},
                          no_primary_supplement=True, audit_pages="1").engine_config(8)
    assert config["no_cash_flow_supplement_scopes"] == ["consolidated"]
    assert has_complete_manual_page_config(config)


def test_missing_audit_metadata_does_not_reject_complete_structure(monkeypatch):
    for name, value in {
        "active_structure_diagnostics": lambda report: [],
        "logical_structure_blockers": lambda report: [],
        "validate_semantics": lambda report: [],
        "fragment_is_comparative": lambda report, table: False,
        "column_is_comparative": lambda report, table, column: False,
    }.items():
        monkeypatch.setattr(acceptance, name, value)

    cell = SimpleNamespace(
        value=1,
        source=SimpleNamespace(original_pdf_page_no=1, sub_pdf_page_no=1),
        unit=SimpleNamespace(value="yuan"),
        column_identifier="current",
    )
    table = SimpleNamespace(
        columns=[], rows=[SimpleNamespace(cells=[cell])],
        scope=SimpleNamespace(value="consolidated"),
        kind=SimpleNamespace(value="balance_sheet"),
        extraction_warnings=[],
    )
    report = SimpleNamespace(
        coverage=lambda: {"consolidated": ["balance_sheet", "income_statement", "cash_flow", "equity_changes"]},
        statements=[table],
        diagnostics=["未提取审计报告编号", "未提取可确认的审计签署日期"],
        structural_diagnostics=[],
        page_map={"1": 1},
        basic_info=SimpleNamespace(audit_report_number=None, audit_date=None),
    )
    expectations = {
        "expected_scopes": ["consolidated"],
        "expected_statement_keys": [
            "consolidated/balance_sheet", "consolidated/income_statement",
            "consolidated/cash_flow", "consolidated/equity_changes",
        ],
        "expectation_status": "confirmed",
    }

    result = assess_report(report, {"user_page_config": {"require_cash_flow_supplement": False}}, expectations)

    assert result["phase1_structure_pass"] is True
    assert all(blocker["code"] != "AUDIT_METADATA_MISSING" for blocker in result["structural_blockers"])


def test_empty_report_does_not_pass_with_only_a_coverage_inventory(monkeypatch):
    for name, value in {
        "active_structure_diagnostics": lambda report: [],
        "logical_structure_blockers": lambda report: [],
        "validate_semantics": lambda report: [],
        "fragment_is_comparative": lambda report, table: False,
        "column_is_comparative": lambda report, table, column: False,
    }.items():
        monkeypatch.setattr(acceptance, name, value)

    report = SimpleNamespace(
        coverage=lambda: {"standalone": ["balance_sheet", "income_statement"]},
        statements=[], diagnostics=[], structural_diagnostics=[], page_map={},
        basic_info=SimpleNamespace(audit_report_number=None, audit_date=None),
    )
    result = assess_report(report, {"full_document": True}, {"expectation_status": "unresolved"})

    assert result["table_presence_pass"] is False
    assert any(blocker["code"] == "NO_VALID_AMOUNTS"
               for blocker in result["structural_blockers"])


def test_auto_main_range_retains_recognition_and_requires_actual_scope_for_calibration(monkeypatch):
    for name, value in {
        "active_structure_diagnostics": lambda report: [],
        "logical_structure_blockers": lambda report: [],
        "validate_semantics": lambda report: [],
        "fragment_is_comparative": lambda report, table: False,
        "column_is_comparative": lambda report, table, column: False,
    }.items():
        monkeypatch.setattr(acceptance, name, value)

    cell = SimpleNamespace(
        value=1,
        source=SimpleNamespace(original_pdf_page_no=2, sub_pdf_page_no=2),
        unit=SimpleNamespace(value="yuan"),
        column_identifier="current",
    )
    table = SimpleNamespace(
        columns=[], rows=[SimpleNamespace(cells=[cell])],
        scope=SimpleNamespace(value="unknown"),
        kind=SimpleNamespace(value="balance_sheet"),
        extraction_warnings=[],
    )
    report = SimpleNamespace(
        coverage=lambda: {"unknown": ["balance_sheet"]},
        statements=[table], diagnostics=[], structural_diagnostics=[], page_map={"2": 2},
        basic_info=SimpleNamespace(audit_report_number=None, audit_date=None),
    )
    candidates = [
        {"scope": scope, "kind": kind, "source": "auto_main_group"}
        for scope in ("consolidated", "parent", "standalone")
        for kind in ("balance_sheet", "income_statement", "cash_flow", "equity_changes")
    ]

    result = assess_report(
        report,
        {"statements": candidates, "user_page_config": {"auto_main_pages": "2-5"}},
        {"expectation_status": "unresolved"},
    )

    assert result["table_presence_pass"] is True
    assert result["recognition_pass"] is True
    assert result["phase2_ready"] is False
    assert any(blocker["code"] == "EXPECTED_SCOPE_UNRESOLVED"
               for blocker in result["structural_blockers"])


def test_overlapping_cash_flow_and_supplement_page_is_valid_manual_fast_path(tmp_path):
    source = tmp_path / "source.pdf"
    _blank_pdf(source, count=8)
    config = {
        "main_pages": {"consolidated": "2-5"},
        "consolidated": {"cash_flow_supplement": "5"},
        "audit_pages": "1",
        "require_cash_flow_supplement": False,
    }

    assert has_complete_manual_page_config(config)
    selection = process_pdf(source, tmp_path / "out", config,
                            probe=lambda *_: (_ for _ in ()).throw(
                                AssertionError("overlapping manual pages must skip local OCR")))
    assert selection.manifest["manual_selection_fast_path"] is True
    selected = selection.manifest["statements"]
    assert any(item["kind"] == "cash_flow" and 5 in item["core_pages"] for item in selected)
    assert any(item["kind"] == "cash_flow_supplement" and 5 in item["core_pages"] for item in selected)


def test_upload_config_accepts_same_physical_page_in_main_and_supplement_fields():
    config = UploadConfig(
        primary_scope="consolidated",
        main_pages={"consolidated": "2-6"},
        pages={"consolidated": {"cash_flow_supplement": "6"}},
        audit_pages="1",
    ).engine_config(8)

    assert config["main_pages"]["consolidated"] == "2-6"
    assert config["consolidated"]["cash_flow_supplement"] == "6"
    assert has_complete_manual_page_config(config)
