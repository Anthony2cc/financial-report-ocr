"""Keep comparative data visible while gating the reporting period.

A prior label alone never exempts an unknown/inferred column. Balance-sheet
opening columns remain dependencies of reporting-period equity/cash checks.
"""
from __future__ import annotations

import re
from .periods import parse_period


def _value(value):
    return getattr(value, 'value', value)


def _friendly_statement_ref(identifier):
    text = str(identifier or "")
    scope, sep, kind = text.partition(":")
    if not sep:
        scope, sep, kind = text.partition("/")
    scopes = {"consolidated": "合并", "parent": "母公司", "standalone": "单体", "unknown": "未确认"}
    kinds = {
        "balance_sheet": "资产负债表", "income_statement": "利润表",
        "cash_flow": "现金流量表", "equity_changes": "所有者权益变动表",
        "cash_flow_supplement": "现金流量表补充资料",
    }
    if not sep:
        return "未确认的报表范围"
    return f"{scopes.get(scope, '未确认')}口径 · {kinds.get(kind, '辅助报表')}"


def _message_scope(message):
    """Recover a scope from a translated diagnostic without exposing IDs."""
    text = str(message or "")
    for value, label in (("consolidated", "合并"), ("parent", "母公司"),
                         ("standalone", "单体"), ("unknown", "未确认")):
        if text.startswith(label + "口径") or text.startswith(label + " ·"):
            return value
    return None


def diagnostic_is_supplement_only(report, diagnostic):
    """Whether a blocker is confined to the optional cash-flow supplement.

    This is used by the four-main-statements delivery gate and by the phase-two
    graph builder. It deliberately keeps report-wide identity/provenance errors
    blocking, and never exempts retired cash-composition data.
    """
    def get(name, default=None):
        return diagnostic.get(name, default) if isinstance(diagnostic, dict) else getattr(diagnostic, name, default)

    code = get('code', '')
    if code == 'RETIRED_CASH_COMPOSITION':
        return False
    fragments = {f.statement_id: f for f in getattr(report, 'statements', [])}
    ids = list(get('fragment_ids', []) or [])
    if ids:
        known = [fragments.get(fid) for fid in ids]
        if all(fragment is not None and _value(fragment.kind) == 'cash_flow_supplement' for fragment in known):
            return True
        return False

    message = str(get('message', ''))
    logical_ids = {logical.logical_statement_id for logical in getattr(report, 'logical_statements', [])
                   if _value(logical.kind) == 'cash_flow_supplement'}
    if any(message == identifier or message.startswith(identifier + '/')
           or message.startswith(identifier + '缺少')
           or message == _friendly_statement_ref(identifier)
           or message.startswith(_friendly_statement_ref(identifier) + '缺少')
           or message.startswith(_friendly_statement_ref(identifier) + '：')
           for identifier in logical_ids):
        return True
    if code in ('SUPPLEMENT_MISSING', 'EXPECTED_SUBTABLE_MISSING', 'DECLARED_SUBTABLE_MISSING',
                'SUPPLEMENT_CORE_PAGE_UNRESOLVED'):
        return True
    expected_subtables = getattr(report, 'expected_subtable_keys', [])
    if any(key in message or _friendly_statement_ref(key) in message for key in expected_subtables):
        return True

    pages = set(get('original_pdf_pages', []) or [])
    supplement_pages = {page for fragment in fragments.values()
                        if _value(fragment.kind) == 'cash_flow_supplement'
                        for page in fragment.original_pdf_pages}
    return bool(pages and pages <= supplement_pages)


def supplement_issue_scopes(report, diagnostics):
    """Return scopes whose supplement must be omitted from arithmetic checks."""
    if not diagnostics:
        return set()
    fragments = {f.statement_id: f for f in getattr(report, 'statements', [])}
    logicals = {logical.logical_statement_id: _value(logical.scope)
                for logical in getattr(report, 'logical_statements', [])
                if _value(logical.kind) == 'cash_flow_supplement'}
    scopes = set()
    for diagnostic in diagnostics:
        def get(name, default=None):
            return diagnostic.get(name, default) if isinstance(diagnostic, dict) else getattr(diagnostic, name, default)
        for fragment_id in get('fragment_ids', []) or []:
            fragment = fragments.get(fragment_id)
            if fragment is not None and _value(fragment.kind) == 'cash_flow_supplement':
                scopes.add(_value(fragment.scope))
        message = str(get('message', ''))
        if get('code', '') in ('SUPPLEMENT_CORE_PAGE_UNRESOLVED', 'SUPPLEMENT_MISSING'):
            scope = _message_scope(message) or message.split('/', 1)[0]
            if scope in ('standalone', 'parent', 'consolidated'):
                scopes.add(scope)
        for logical_id, scope in logicals.items():
            friendly = _friendly_statement_ref(logical_id)
            if (message == logical_id or message.startswith(logical_id + '/')
                    or message.startswith(logical_id + '缺少')
                    or message == friendly or message.startswith(friendly + '缺少')
                    or message.startswith(friendly + '：')):
                scopes.add(scope)
        for key in getattr(report, 'expected_subtable_keys', []):
            if key in message or _friendly_statement_ref(key) in message:
                scopes.add(key.split('/', 1)[0])
        pages = set(get('original_pdf_pages', []) or [])
        if pages:
            scopes.update(_value(fragment.scope) for fragment in fragments.values()
                          if _value(fragment.kind) == 'cash_flow_supplement'
                          and pages.intersection(fragment.original_pdf_pages))
    return scopes


def column_period_confirmed(report, fragment, column, visited=frozenset()):
    """Distinguish an unresolved guess from a proved continuation inheritance."""
    if (column.period_role == 'unknown' or any('PERIOD_CONFLICT' in x for x in column.period_evidence)
            or column.period is not None and parse_period(column.period) is None):
        return False
    if not column.period_inferred:
        return True
    if fragment.statement_id in visited or not fragment.continuation_of:
        return False
    previous = next((f for f in report.statements if f.statement_id == fragment.continuation_of), None)
    if (previous is None or previous.scope != fragment.scope or previous.kind != fragment.kind
            or not previous.original_pdf_pages or not fragment.original_pdf_pages
            or fragment.original_pdf_pages[0] not in (previous.original_pdf_pages[-1], previous.original_pdf_pages[-1] + 1)):
        return False
    inherited_source_ids = {
        evidence.rsplit('/', 1)[-1]
        for evidence in column.period_evidence
        if evidence.startswith('相邻确认续表仅补充缺失期间：'
                               + previous.statement_id + '/')
    }
    matches = [c for c in previous.columns if c.identifier == column.identifier
               and c.matrix_column_index == column.matrix_column_index
               and c.period_role == column.period_role and c.period == column.period
               and (c.label == column.label or c.identifier in inherited_source_ids)]
    return len(matches) == 1 and column_period_confirmed(report, previous, matches[0], visited | {fragment.statement_id})


def column_is_comparative(report, fragment, column):
    if (column.period_role != 'prior'
            or column.period_inferred and not column_period_confirmed(report, fragment, column)
            or any('PERIOD_CONFLICT' in x for x in column.period_evidence)):
        return False
    if column.period is not None and parse_period(column.period) is None:
        return False
    if any(e.startswith(('DEFAULT_TWO_COLUMNS:', 'USER_PERIOD_SELECTION')) for e in column.period_evidence):
        return True
    label = re.sub(r'\s+', '', ' '.join([column.label, *column.header_path]))
    period = parse_period(column.period)
    has_equity_period_proof = any(e.startswith('EQUITY_PERIOD_PROOF:') for e in column.period_evidence)
    has_confirmed_older_period = False
    if period is not None:
        for other in report.statements:
            if other.scope != fragment.scope:
                continue
            for current in other.columns:
                parsed = parse_period(current.period)
                if (current.period_role == 'current' and not current.period_inferred and parsed
                        and not any('PERIOD_CONFLICT' in e for e in current.period_evidence)
                        and period.end < parsed.end):
                    has_confirmed_older_period = True
                    break
            if has_confirmed_older_period:
                break
    if column.period_role == 'prior' and (has_equity_period_proof or has_confirmed_older_period):
        return True
    if re.search(r'本期|本年|本年度|当期|当年', label):
        return False
    # Explicit relative headers are sufficient even when absolute years are not
    # printed. Numeric dates require an independently confirmed current column.
    if re.search(r'上期|上年|上年度|去年|比较期', label):
        return True
    if period is None:
        return False
    for other in report.statements:
        if other.scope != fragment.scope or other.kind != fragment.kind:
            continue
        for current in other.columns:
            parsed = parse_period(current.period)
            if (current.period_role == 'current' and not current.period_inferred and parsed
                    and not any('PERIOD_CONFLICT' in x for x in current.period_evidence)
                    and period.end < parsed.end):
                return True
    return False


def fragment_is_comparative(report, fragment):
    columns = {c.identifier: c for c in fragment.columns}
    return bool(columns) and all(column_is_comparative(report, fragment, c) for c in columns.values()) and all(
        cell.column_identifier in columns for row in fragment.rows for cell in row.cells)


def block_is_comparative(report, logical, block):
    if block.period_role != 'prior' or not block.columns:
        return False
    fragments = {f.statement_id: f for f in report.statements}
    refs = [ref for row in block.rows for ref in row.cells.values()]
    if not refs:
        return False
    for ref in refs:
        f = fragments.get(ref.fragment_id)
        if f is None or f.scope != logical.scope or f.kind != logical.kind:
            return False
        column = next((c for c in f.columns if c.identifier == ref.cell.column_identifier), None)
        if column is None or not column_is_comparative(report, f, column):
            return False
    return all(c.period_role == 'prior' for c in block.columns)


def diagnostic_is_comparative(report, diagnostic):
    def get(name, default=None):
        return diagnostic.get(name, default) if isinstance(diagnostic, dict) else getattr(diagnostic, name, default)
    ids = get('fragment_ids', [])
    if 'PERIOD' in get('code', '') or get('code') in ('UNRESOLVED_CORE_PAGE', 'EXPECTED_TABLE_MISSING'):
        return False
    fragments = {f.statement_id: f for f in report.statements}
    if not ids or any(fid not in fragments or not fragment_is_comparative(report, fragments[fid]) for fid in ids):
        return False
    pages = {p for fid in ids for p in fragments[fid].original_pdf_pages}
    return set(get('original_pdf_pages', [])) <= pages


def active_structure_diagnostics(report):
    return [d.model_dump() if hasattr(d, 'model_dump') else dict(d)
            for d in report.structural_diagnostics
            if _value(getattr(d, 'severity', None)) == 'blocking' and not diagnostic_is_comparative(report, d)]


def retired_subtable_blockers(report):
    """Reject old extracted cash-composition data rather than hide it downstream.

    Phase one now discards this section before building financial cells. An old
    delivery must be parsed again so its cells, summaries and fingerprints all
    describe the same scope; removing only equations here would leave stale
    displayed/exported source amounts.
    """
    from .supplement_filter import filter_cash_composition_rows
    retained = any(sub.subtable_type == 'cash_composition'
                   for logical in report.logical_statements for sub in logical.subtables)
    expected = any(key.rsplit('/', 1)[-1] == 'cash_composition' for key in report.expected_subtable_keys)
    source_rows = any(fragment.subtable_type == 'cash_composition'
                      or bool(filter_cash_composition_rows([[row.subject_raw] for row in fragment.rows],
                                                           fragment.subtable_type).excluded_indices)
                      for fragment in report.statements if _value(fragment.kind) == 'cash_flow_supplement')
    if retained or expected or source_rows:
        return [{'code': 'RETIRED_CASH_COMPOSITION',
                 'message': '当前任务使用的是旧版识别数据，请点击“重新识别”更新后再校验导出'}]
    return []


def logical_structure_blockers(report):
    """Check period identity and usable references without assuming a table tail."""
    blockers = retired_subtable_blockers(report)
    if blockers:
        return blockers
    if not report.logical_statements:
        return [{'code': 'LOGICAL_STRUCTURE_MISSING', 'message': '未能整理出完整的报告期报表，请核对所选页码后重新识别'}]
    for logical in report.logical_statements:
        containers = [('main', logical.period_blocks)] + [(s.subtable_type, s.period_blocks) for s in logical.subtables]
        current_seen = False
        for subtype, blocks in containers:
            for block in blocks:
                if block_is_comparative(report, logical, block):
                    continue
                current_seen = current_seen or block.period_role == 'current'
                if block.period_role not in ('current', 'prior'):
                    blockers.append({'code': 'PERIOD_UNKNOWN', 'message': '部分金额列未能确认所属年份/期间，或表头期间文字与日期不一致'})
        if not current_seen:
            blockers.append({'code': 'CURRENT_PERIOD_MISSING',
                             'message': _friendly_statement_ref(logical.logical_statement_id) + '：未能确认报告期数据，请核对表头'})
    return blockers
