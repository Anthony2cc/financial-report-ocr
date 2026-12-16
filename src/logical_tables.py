"""Assemble logical period/subtable views without modifying source cells."""
from __future__ import annotations
from collections import defaultdict
import re
from .schema import (LogicalStatement, PeriodBlock, LogicalRow, LogicalCell, SupplementSubtable,
                     StatementKind, StructureDiagnostic)
from .table_structure import terminal_observed, subtable_heading, cash_change_terminal_observed
from .supplement_filter import filter_cash_composition_rows, retained_subtype
from .periods import period_key, periods_match


def _problem(report, code, message, fragments, severity="blocking"):
    from .validation_scope import fragment_is_comparative
    if fragments and all(fragment_is_comparative(report, f) for f in fragments) and code != 'PERIOD_CONFLICT':
        return
    item = StructureDiagnostic(code=code, message=message, severity=severity, fragment_ids=[f.statement_id for f in fragments],
        original_pdf_pages=sorted({p for f in fragments for p in f.original_pdf_pages}))
    if any(d.code == item.code and d.message == item.message and d.fragment_ids == item.fragment_ids
           and d.original_pdf_pages == item.original_pdf_pages for d in report.structural_diagnostics):
        return
    report.structural_diagnostics.append(item)
    report.diagnostics.append("[STRUCTURE_" + ("BLOCK" if severity == "blocking" else "NOTE") + "] " + code + ": " + message)


def assemble_logical_tables(report, manifest=None):
    from .validation_scope import block_is_comparative, column_is_comparative
    from .subject_corrections import repair_subjects
    repair_subjects(report)
    # Also handles callers assembling already-parsed fragments directly.
    retained, tails = [], {}
    for fragment in report.statements:
        if fragment.kind == StatementKind.CASH_FLOW_SUPPLEMENT:
            last = tails.get(fragment.scope)
            page = fragment.original_pdf_pages[0] if fragment.original_pdf_pages else None
            initial = fragment.subtable_type or (last[1] if last and page is not None and last[0] in (page, page - 1) else None)
            selection = filter_cash_composition_rows([[row.subject_raw] for row in fragment.rows], initial)
            tails[fragment.scope] = (fragment.original_pdf_pages[-1] if fragment.original_pdf_pages else page, selection.tail_subtype)
            fragment.rows = [fragment.rows[i] for i in selection.keep_indices]
            if not fragment.rows:
                continue
            if fragment.subtable_type == 'cash_composition':
                fragment.subtable_type = selection.first_subtype
        retained.append(fragment)
    report.statements = retained
    report.expected_subtable_keys = [key for key in report.expected_subtable_keys if not key.endswith('/cash_composition')]
    report.logical_statements = []
    groups = defaultdict(list)
    for fragment in report.statements:
        groups[(fragment.scope.value, fragment.kind.value)].append(fragment)
    for (scope, kind), fragments in groups.items():
        logical = LogicalStatement(logical_statement_id=scope + ":" + kind,
            scope=fragments[0].scope, kind=fragments[0].kind)
        report.logical_statements.append(logical)
        dates = defaultdict(set)
        for fragment in fragments:
            for c in fragment.columns:
                if c.period: dates[c.period_role].add(period_key(c.period))
                if any("PERIOD_CONFLICT" in evidence for evidence in c.period_evidence):
                    _problem(report, "PERIOD_CONFLICT", "期间日期与本/上期文字冲突", [fragment])
        by_id = {fragment.statement_id: fragment for fragment in fragments}
        for fragment in fragments:
            previous = by_id.get(fragment.continuation_of)
            if previous is None:
                continue
            for role in dates:
                before = {period_key(c.period) for c in previous.columns if c.period_role == role and c.period}
                after = {period_key(c.period) for c in fragment.columns if c.period_role == role and c.period}
                if before and after and not any(periods_match(left, right,
                        allow_endpoint=kind == 'cash_flow_supplement') for left in before for right in after):
                    _problem(report, "PERIOD_CONFLICT", "已关联续表的期间日期不一致", [previous, fragment])
        containers = {}
        subtype = "indirect_reconciliation"
        for order, fragment in enumerate(fragments):
            fragment.logical_statement_id = logical.logical_statement_id
            fragment.fragment_order = order
            logical.fragment_ids.append(fragment.statement_id)
            if fragment.subtable_type in ('indirect_reconciliation', 'non_cash', 'cash_change'):
                subtype = fragment.subtable_type
            for row_index, row in enumerate(fragment.rows):
                if kind == "cash_flow_supplement":
                    heading = retained_subtype(row.subject_raw)
                    if heading: subtype = heading
                    container_type = subtype
                else:
                    container_type = "main"
                if container_type not in containers:
                    containers[container_type] = {}
                block_rows = {}
                for cell in row.cells:
                    column = next((c for c in fragment.columns if c.identifier == cell.column_identifier), None)
                    if column is None:
                        _problem(report, "UNRESOLVED_COLUMN", "表格列头与金额列未能对齐，请对照原 PDF 核对表头", [fragment]); continue
                    known_dates = dates[column.period_role]
                    period = period_key(column.period) if column.period else (next(iter(known_dates)) if len(known_dates) == 1 else None)
                    period_id = column.period_role + ":" + (period or column.period_role)
                    blocks = containers[container_type]
                    if period_id not in blocks:
                        blocks[period_id] = PeriodBlock(identifier=period_id, period=period, period_role=column.period_role)
                    block = blocks[period_id]
                    if fragment.statement_id not in block.fragment_ids: block.fragment_ids.append(fragment.statement_id)
                    component = (column.semantic_identifier or column.identifier).split(":", 2)[-1]
                    semantic_id = period_id + ":" + component
                    if not any(c.semantic_identifier == semantic_id for c in block.columns):
                        normalized_column = column.model_copy(deep=True)
                        normalized_column.semantic_identifier = semantic_id
                        block.columns.append(normalized_column)
                    if period_id not in block_rows:
                        logical_row = LogicalRow(row_id=f"{fragment.statement_id}:{row_index}:{container_type}",
                            subject_raw=row.subject_raw, subject_normalized=row.subject_normalized,
                            special_markers=row.special_markers, row_type=row.row_type,
                            note_reference=row.note_reference)
                        block_rows[period_id] = logical_row
                        block.rows.append(logical_row)
                    logical_row = block_rows[period_id]
                    if semantic_id in logical_row.cells:
                        if not column_is_comparative(report, fragment, column):
                            _problem(report, "AMBIGUOUS_COLUMN", "同一张表存在重复的报告期列头，无法唯一区分金额列", [fragment])
                        semantic_id += ":matrix_" + str(cell.source.table_column_index)
                    logical_row.cells[semantic_id] = LogicalCell(fragment_id=fragment.statement_id,
                        fragment_row_index=row_index, semantic_column_identifier=semantic_id, cell=cell)
        if kind == "cash_flow_supplement":
            for subtype_name, period_map in containers.items():
                subtable = SupplementSubtable(identifier=logical.logical_statement_id + ":" + subtype_name,
                    subtable_type=subtype_name, period_blocks=list(period_map.values()))
                subtable.fragment_ids = list(dict.fromkeys(f for b in subtable.period_blocks for f in b.fragment_ids))
                logical.subtables.append(subtable)
                for block in subtable.period_blocks:
                    labels = [row.subject_normalized for row in block.rows]
                    if subtype_name == "indirect_reconciliation":
                        block.terminal_observed = any("经营活动产生的现金流量净额" in s for s in labels)
                    elif subtype_name == "cash_change":
                        block.terminal_observed = cash_change_terminal_observed(labels)
                    else: block.terminal_observed = True
                    if not block.terminal_observed and not block_is_comparative(report, logical, block):
                        _problem(report, "TABLE_END_UNRECOGNIZED", "现金流量表补充资料末尾格式未能确认，已保留全部明细行",
                                 [f for f in fragments if f.statement_id in block.fragment_ids], severity="warning")
        else:
            logical.period_blocks = list(containers.get("main", {}).values())
            for block in logical.period_blocks:
                block.terminal_observed = terminal_observed(kind, [row.subject_normalized for row in block.rows])
                if not block.terminal_observed and not block_is_comparative(report, logical, block):
                    _problem(report, "TABLE_END_UNRECOGNIZED", "主表末尾格式未能确认，已保留全部明细行",
                             [f for f in fragments if f.statement_id in block.fragment_ids], severity="warning")
        relevant = [d for d in report.structural_diagnostics if d.severity == "blocking" and set(d.fragment_ids) & set(logical.fragment_ids)]
        logical.status = "blocked" if relevant else "complete"
    observed_subtables = {logical.scope.value+"/"+sub.subtable_type for logical in report.logical_statements for sub in logical.subtables}
    for missing in set(report.expected_subtable_keys)-observed_subtables:
        matching = [f for f in report.statements if f.scope.value==missing.split("/",1)[0] and f.kind==StatementKind.CASH_FLOW_SUPPLEMENT]
        _problem(report,"DECLARED_SUBTABLE_MISSING","原文包含现金流量表补充资料，但未完整提取到对应表格，请核对补充资料页码",matching)
        for logical in report.logical_statements:
            if logical.scope.value==missing.split("/",1)[0] and logical.kind==StatementKind.CASH_FLOW_SUPPLEMENT: logical.status="blocked"
    return report.logical_statements
