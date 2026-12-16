"""Separate table presence from structural readiness; no financial balancing."""
from __future__ import annotations
import re
from .expectations import MAIN_KINDS, single_scope_mode
from .semantic_validation import validate_semantics
from .validation_scope import (active_structure_diagnostics, logical_structure_blockers,
                               column_is_comparative, fragment_is_comparative,
                               diagnostic_is_supplement_only)


_SCOPE_LABELS = {
    "consolidated": "合并",
    "parent": "母公司",
    "standalone": "单体",
    "unknown": "未确认",
}
_KIND_LABELS = {
    "balance_sheet": "资产负债表",
    "income_statement": "利润表",
    "cash_flow": "现金流量表",
    "equity_changes": "所有者权益变动表",
    "cash_flow_supplement": "现金流量表补充资料",
}


def _friendly_statement_ref(identifier):
    """Translate an internal ``scope/kind`` key for people reading the UI."""
    text = str(identifier or "")
    scope, separator, kind = re.split(r"([/:])", text, maxsplit=1) if re.search(r"[/:]", text) else (text, "", "")
    if not separator:
        return text or "未确认的报表"
    return f"{_SCOPE_LABELS.get(scope, '未确认')}口径 · {_KIND_LABELS.get(kind, '辅助报表')}"


def _friendly_message(message):
    """Remove structure prefixes and translate embedded scope/table IDs."""
    text = str(message or "")
    text = re.sub(r"^\[STRUCTURE_(?:BLOCK|NOTE)\]\s*[A-Z0-9_]+:\s*", "", text)

    def replace(match):
        return _friendly_statement_ref(match.group(0))

    pattern = r"(?:consolidated|parent|standalone|unknown)[/:](?:balance_sheet|income_statement|cash_flow|equity_changes|cash_flow_supplement)"
    return re.sub(pattern, replace, text)


def assess_report(report, manifest, expectations=None):
    expectation = expectations or {}
    coverage = report.coverage()
    present = {f"{scope}/{kind}" for scope, kinds in coverage.items() for kind in kinds}
    scopes = expectation.get("expected_scopes") or [getattr(s,"value",s) for s in getattr(report,"expected_scopes",[])]
    confirmed = expectation.get("expectation_status", getattr(report,"expectation_status","unresolved")) == "confirmed"
    # Candidate regions carry optional scope hints. Only explicit inventories
    # and individual table selectors make statements required.
    auto_candidate_sources = {"auto_main_group", "auto_manual"}
    if not scopes:
        scopes = sorted({s["scope"] for s in manifest.get("statements", [])
                         if s["kind"] in MAIN_KINDS and s.get("source") not in auto_candidate_sources})
    expected_keys = expectation.get("expected_statement_keys", getattr(report, "expected_statement_keys", []))
    single_target = None
    if single_scope_mode(manifest.get('user_page_config', {})):
        resolved = [getattr(scope, 'value', scope) for scope in getattr(report, 'expected_scopes', [])]
        single_target = next((scope for scope in resolved if scope in ('parent', 'standalone')), None)
        if single_target:
            scopes = [single_target]
            expected_keys = [single_target + '/' + key.split('/', 1)[1] for key in expected_keys]
    explicit_main_keys = {key for key in expected_keys if key.rsplit("/", 1)[-1] in MAIN_KINDS}
    required = set(explicit_main_keys)
    # A grouped range supplies candidate pages for each main table. It is not
    # an assertion that every kind was included in the audited report.
    required.update(f"{single_target or s['scope']}/{s['kind']}" for s in manifest.get("statements", [])
                    if s.get("kind") in MAIN_KINDS
                    and s.get("source") not in ("manual_group", *auto_candidate_sources))
    auto_requested_kinds = {s["kind"] for s in manifest.get("statements", [])
                            if s.get("source") == "auto_manual" and s.get("kind") in MAIN_KINDS}
    if auto_requested_kinds - {key.rsplit("/", 1)[-1] for key in present}:
        required.update(f"unknown/{kind}" for kind in auto_requested_kinds
                        if kind not in {key.rsplit("/", 1)[-1] for key in present})
    missing_scopes = sorted(set(scopes) | {key.split("/", 1)[0] for key in required - present})
    missing = {scope: sorted(key.split("/", 1)[1] for key in required - present
                             if key.startswith(scope + "/")) for scope in missing_scopes}
    tables = [table for table in report.statements
              if getattr(getattr(table, "kind", None), "value", getattr(table, "kind", None)) in MAIN_KINDS
              and not fragment_is_comparative(report, table)]
    def active_cells(table):
        columns = {c.identifier: c for c in table.columns}
        return [cell for row in table.rows for cell in row.cells
                if cell.column_identifier not in columns or not column_is_comparative(report, table, columns[cell.column_identifier])]
    cells = [cell for table in tables for cell in active_cells(table)]
    blockers = []
    def block(code,message):
        if not any(d["code"] == code and d["message"] == message for d in blockers):
            blockers.append({"code":code,"message":message})
    if any(getattr(table.scope, "value", table.scope) == "unknown" for table in tables):
        block("EXPECTED_SCOPE_UNRESOLVED", "已提取表格的口径尚未确认")
    if required-present:
        missing_labels = "、".join(_friendly_statement_ref(key) for key in sorted(required-present))
        block("EXPECTED_TABLE_MISSING", "缺少预期报表：" + missing_labels)
    user_config = manifest.get("user_page_config", {})
    supplement_warnings = []
    def supplement_warning(code, message, pages=None):
        item = {"code": code, "message": message, "severity": "warning"}
        if pages: item["original_pdf_pages"] = list(pages)
        if item not in supplement_warnings: supplement_warnings.append(item)

    structure_diagnostics = active_structure_diagnostics(report)
    semantic_diagnostics = validate_semantics(report)
    logical_diagnostics = logical_structure_blockers(report)
    all_gate_diagnostics = structure_diagnostics + logical_diagnostics + semantic_diagnostics
    for diagnostic in all_gate_diagnostics:
        if diagnostic_is_supplement_only(report, diagnostic):
            supplement_warning(diagnostic.get("code", "SUPPLEMENT_STRUCTURE"),
                              _friendly_message(diagnostic.get("message", "补充资料结构尚未确认")),
                              diagnostic.get("original_pdf_pages"))
        else:
            block(diagnostic["code"], _friendly_message(diagnostic["message"]))

    no_supplement_scopes = set(user_config.get("no_cash_flow_supplement_scopes", []))
    required_supplement_scopes = set(scopes) - no_supplement_scopes
    if (user_config.get("require_cash_flow_supplement",True) and required_supplement_scopes
            and not any(f"{scope}/cash_flow_supplement" in present for scope in required_supplement_scopes)):
        supplement_warning("SUPPLEMENT_MISSING", "没有识别到任何口径的现金流量表补充资料")
    recognition_warnings = [d.model_dump(mode="json") for d in report.structural_diagnostics
                            if d.severity != "blocking"]
    structured_messages = {"[STRUCTURE_" + ("BLOCK" if d.severity == "blocking" else "NOTE")
                           + "] " + d.code + ": " + d.message for d in report.structural_diagnostics}
    for message in list(report.diagnostics) + list(manifest.get("warnings", [])):
        if message not in structured_messages:
            recognition_warnings.append({"code": "RECOGNITION_NOTE", "message": _friendly_message(message), "severity": "warning"})
    if not any(cell.value is not None for cell in cells):
        block("NO_VALID_AMOUNTS", "所有报表金额都未能识别，请对照原 PDF 核对")
    for scope in scopes:
        for kind in MAIN_KINDS:
            matches = [t for t in tables if getattr(getattr(t,"scope",None),"value",None) == scope
                       and getattr(getattr(t,"kind",None),"value",None) == kind]
            if matches and not any(c.value is not None for t in matches for c in active_cells(t)):
                block("TABLE_NO_VALID_AMOUNTS",
                      _friendly_statement_ref(scope + "/" + kind) + "没有识别到有效金额")
    page_map = getattr(report,"page_map",{})
    for cell in cells:
        source = cell.source
        if getattr(getattr(cell,"unit",None),"value",None) == "unknown":
            block("AMOUNT_UNIT_UNRESOLVED", "未能确认报表金额单位，请核对原 PDF 单位")
    for table in tables:
        for row in table.rows:
            if re.fullmatch(r"栏次|列次|行次|序号",getattr(row,"subject_normalized","")):
                block("STRUCTURE_ROW_AS_MONEY", "表格中的行号、列号或序号被误识别成金额，请对照原 PDF 核对")
        if any("PERIOD_CONFLICT" in w for w in getattr(table,"extraction_warnings",[])):
            block("PERIOD_CONFLICT", "表头日期与“本期/上期”文字不一致，请核对表头")
    table_presence = bool(tables) and not bool(required - present)
    recognition_pass = bool(report.statements or getattr(report, "excluded_tables", []))
    ready = table_presence and not blockers
    return {"recognition_pass":recognition_pass, "recognition_warnings":recognition_warnings,
            "table_presence_pass":table_presence,"phase1_structure_pass":ready,"phase2_ready":ready,
            "phase1_presence_pass":ready,"expected_scopes":scopes,"expectation_confirmed":confirmed,
            "missing_tables":missing,"structural_blockers":blockers,
            "supplement_warnings":supplement_warnings}
