import fitz

from src.acceptance import assess_report
from src.expectations import MAIN_KINDS, derive_expectations
from src.md_assembly import assemble_fragments
from src.md_parser import Block
from src.pdf_processor import PDFSelectionError, process_pdf
from src.schema import FinancialReport, SourceLocation
from webapp.app import UploadConfig


def financial_table(title, kind):
    rows = {
        "balance_sheet": ["流动资产", "货币资金", "资产总计", "流动负债", "负债合计"],
        "income_statement": ["营业收入", "营业利润", "利润总额", "净利润"],
        "cash_flow": ["经营活动产生的现金流量净额", "投资活动产生的现金流量净额",
                      "筹资活动产生的现金流量净额", "现金及现金等价物净增加额"],
        "equity_changes": ["上年年末余额", "本年增减变动金额", "本年年末余额"],
    }[kind]
    body = ("<table><tr><td colspan='3'>" + title + "</td></tr>"
            "<tr><td>项目</td><td>2025年</td><td>2024年</td></tr>")
    body += "".join(f"<tr><td>{label}</td><td>100</td><td>90</td></tr>" for label in rows)
    return "<table>" + body.removeprefix("<table>") + "</table>"


def grouped_manifest(scopes, pages, *, individual=False):
    statements = [{"scope": scope, "kind": kind, "core_pages": pages,
                   "buffered_pages": pages, "source": "manual_group"}
                  for scope in scopes for kind in MAIN_KINDS]
    config = {"main_pages": {scope: f"{pages[0]}-{pages[-1]}" for scope in scopes}}
    if individual:
        config["individual_scope"] = True
    return {"statements": statements, "user_page_config": config}


def test_upload_config_migrates_individual_choice_to_single_nonconsolidated():
    selected = UploadConfig(primary_scope="individual", main_pages={"individual": "5-16"},
                            pages={"individual": {"cash_flow_supplement": "101-102"}}).engine_config(125)
    assert selected["single_scope"] is True
    assert selected["main_pages"] == {"standalone": "5-16"}
    assert selected["standalone"]["cash_flow_supplement"] == "101-102"
    assert derive_expectations(selected)["expected_scopes"] == ["standalone"]


def test_consolidated_and_parent_ranges_may_overlap(tmp_path):
    config = UploadConfig(primary_scope="consolidated", include_parent=True,
                          main_pages={"consolidated": "5-14", "parent": "7-16"})
    selected = config.engine_config(125)
    assert selected["main_pages"] == {"consolidated": "5-14", "parent": "7-16"}
    assert derive_expectations(selected)["expected_scopes"] == ["consolidated", "parent"]

    source = tmp_path / "source.pdf"
    with fitz.open() as doc:
        for _ in range(20):
            doc.new_page()
        doc.save(source)
    result = process_pdf(source, tmp_path / "selected", page_config=selected)
    assert {item["scope"] for item in result.manifest["statements"]} == {"consolidated", "parent"}
    assert all(item["source"] == "manual_group" for item in result.manifest["statements"])
    assert set(result.manifest["selected_original_pages"]) >= set(range(5, 17))


def test_group_range_admits_four_titled_tables_and_preserves_explicit_mother_scope():
    pages = [5, 6, 7, 8]
    manifest = grouped_manifest(["standalone"], pages, individual=True)
    blocks = [Block("\n".join([title, financial_table(title, kind)]),
                 SourceLocation(original_pdf_page_no=page, sub_pdf_page_no=page),
                 financial_table(title, kind))
              for page, (kind, title) in zip(pages, [
                  ("balance_sheet", "母公司资产负债表"),
                  ("income_statement", "母公司利润表"),
                  ("cash_flow", "母公司现金流量表"),
                  ("equity_changes", "母公司所有者权益变动表"),
              ])]
    report = FinancialReport(markdown_file="synthetic")
    assemble_fragments(report, blocks, manifest, "单位：元")
    assert report.coverage() == {"parent": list(MAIN_KINDS)}
    assert not report.structural_diagnostics
    assert all(statement.admission == "core" for statement in report.statements)


def test_interleaved_consolidated_and_parent_tables_are_classified_by_titles():
    scope_names = {"consolidated": "合并", "parent": "母公司"}
    pages = list(range(5, 13))
    manifest = grouped_manifest(["consolidated", "parent"], pages)
    blocks = []
    kinds = list(MAIN_KINDS)
    for index, page in enumerate(pages):
        scope = "consolidated" if index % 2 == 0 else "parent"
        kind = kinds[index // 2]
        title = scope_names[scope] + {
            "balance_sheet": "资产负债表", "income_statement": "利润表",
            "cash_flow": "现金流量表", "equity_changes": "所有者权益变动表",
        }[kind]
        html = financial_table(title, kind)
        blocks.append(Block(title, SourceLocation(original_pdf_page_no=page, sub_pdf_page_no=page), html))
    report = FinancialReport(markdown_file="synthetic")
    assemble_fragments(report, blocks, manifest, "单位：元")
    assert report.coverage() == {"consolidated": list(MAIN_KINDS), "parent": list(MAIN_KINDS)}
    assert not report.structural_diagnostics


def test_titleless_group_table_uses_minority_interest_as_consolidated_evidence():
    pages = [5]
    manifest = grouped_manifest(["consolidated", "parent"], pages)
    # Scope evidence belongs to a real component column, not an arbitrary
    # row containing the words 少数股东权益 in a two-column note.
    html = ("<table><tr><td rowspan='2'>项目</td><td colspan='3'>2025年度</td></tr>"
            "<tr><td>实收资本</td><td>少数股东权益</td><td>所有者权益合计</td></tr>"
            "<tr><td>一、上年年末余额</td><td>100</td><td>2</td><td>102</td></tr>"
            "<tr><td>本年增减变动金额</td><td>10</td><td>0</td><td>10</td></tr>"
            "<tr><td>本年年末余额</td><td>110</td><td>2</td><td>112</td></tr></table>")
    block = Block("", SourceLocation(original_pdf_page_no=5, sub_pdf_page_no=5), html)
    block.text = block.table_view.text
    report = FinancialReport(markdown_file="synthetic")
    assemble_fragments(report, [block], manifest, "单位：元")
    assert report.coverage() == {"consolidated": ["equity_changes"]}
    assert not report.structural_diagnostics


def test_minority_interest_does_not_override_non_equity_table_scope():
    pages = [5]
    manifest = grouped_manifest(["standalone"], pages, individual=True)
    html = ("<table><tr><td colspan='3'>利润表</td></tr>"
            "<tr><td>项目</td><td>本期金额</td><td>上期金额</td></tr>"
            "<tr><td>营业收入</td><td>100</td><td>90</td></tr>"
            "<tr><td>净利润</td><td>10</td><td>9</td></tr>"
            "<tr><td>少数股东损益</td><td>2</td><td>1</td></tr></table>")
    block = Block("利润表\n营业收入\n净利润\n少数股东损益",
                  SourceLocation(original_pdf_page_no=5, sub_pdf_page_no=5), html)
    report = FinancialReport(markdown_file="synthetic")
    assemble_fragments(report, [block], manifest, "单位：元")
    assert report.coverage() == {"standalone": ["income_statement"]}
    assert not report.structural_diagnostics


def test_grouped_pages_are_candidates_and_only_an_explicit_inventory_requires_missing_tables():
    pages = [5, 6, 7, 8]
    manifest = grouped_manifest(["standalone"], pages)
    blocks = []
    for page, kind in zip(pages[:3], MAIN_KINDS[:3]):
        title = {"balance_sheet": "资产负债表", "income_statement": "利润表",
                 "cash_flow": "现金流量表"}[kind]
        blocks.append(Block(title, SourceLocation(original_pdf_page_no=page, sub_pdf_page_no=page),
                            financial_table(title, kind)))
    report = FinancialReport(markdown_file="synthetic")
    assemble_fragments(report, blocks, manifest, "单位：元")
    expectations = derive_expectations(manifest["user_page_config"])
    configured = {**manifest, "user_page_config": {
        **manifest["user_page_config"], "require_cash_flow_supplement": False}}
    quality = assess_report(report, configured, expectations)
    assert quality["missing_tables"] == {"standalone": []}
    assert "EXPECTED_TABLE_MISSING" not in {item['code'] for item in quality['structural_blockers']}
    assert "UNRESOLVED_CORE_PAGE" not in {item.code for item in report.structural_diagnostics}
    required = assess_report(report, configured, {
        **expectations, 'expectation_status': 'confirmed',
        'expected_statement_keys': ['standalone/' + kind for kind in MAIN_KINDS]})
    assert required["missing_tables"] == {"standalone": ["equity_changes"]}
    assert "EXPECTED_TABLE_MISSING" in {item['code'] for item in required['structural_blockers']}


def test_ambiguous_financial_table_in_group_range_is_blocked():
    pages = [5]
    manifest = grouped_manifest(["consolidated", "parent"], pages)
    html = ("<table><tr><td>项目</td><td>2025年</td></tr>"
            "<tr><td>流动资产</td><td>1</td></tr><tr><td>货币资金</td><td>1</td></tr>"
            "<tr><td>营业收入</td><td>1</td></tr><tr><td>净利润</td><td>1</td></tr>"
            "<tr><td>经营活动</td><td>1</td></tr><tr><td>投资活动</td><td>1</td></tr>"
            "<tr><td>年初余额</td><td>1</td></tr><tr><td>本年年末余额</td><td>1</td></tr></table>")
    block = Block("项目\n流动资产\n货币资金\n营业收入\n净利润\n经营活动\n投资活动\n年初余额\n本年年末余额",
                  SourceLocation(original_pdf_page_no=5, sub_pdf_page_no=5), html)
    report = FinancialReport(markdown_file="synthetic")
    assemble_fragments(report, [block], manifest, "单位：元")
    assert "UNRESOLVED_GROUP_TABLE" in {item.code for item in report.structural_diagnostics}


def test_group_page_ranges_are_validated_against_original_pdf(tmp_path):
    source = tmp_path / "source.pdf"
    with fitz.open() as doc:
        doc.new_page()
        doc.save(source)
    try:
        process_pdf(source, tmp_path / "out", page_config={
            "standalone": {kind: "" for kind in MAIN_KINDS},
            "main_pages": {"standalone": "2-3"}, "individual_scope": True,
        })
    except PDFSelectionError as exc:
        assert "物理页码必须位于 1-1" in str(exc)
    else:
        raise AssertionError("Out-of-range page group was accepted")
