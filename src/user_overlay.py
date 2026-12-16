"""Apply versioned human decisions to a copy of an OCR report, never its source."""
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path

FORMAT = 'user_review_overlay_v1'


def read_overlay(path=None):
    """Read cell/metadata decisions; legacy manual table/mapping keys are ignored."""
    if not path:
        return {'format': FORMAT, 'facts': [], 'metadata_overrides': [], 'subject_overrides': []}
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    if data.get('format') not in (FORMAT, 'source_visual_review_facts_v1'):
        raise ValueError('不支持的用户修改记录版本')
    return {'format': FORMAT, 'facts': deepcopy(data.get('facts', [])),
            'metadata_overrides': deepcopy(data.get('metadata_overrides', [])),
            'subject_overrides': deepcopy(data.get('subject_overrides', []))}


def apply_report_overlay(report, ledger):
    """Apply only verified cell values and basic metadata to a copy of the OCR report.

    Old ledgers may still carry table/unit/scope/period/mapping decisions. They
    are deliberately ignored: automatic recognition owns those dimensions now.
    """
    report = report.model_copy(deep=True)
    fragments = {f.statement_id: f for f in report.statements}
    from .subject_corrections import decode_row_id, subject_text
    from .md_parser import normalize_subject
    for item in ledger.get('subject_overrides', []):
        fid, row_index = decode_row_id(item['row_id'])
        fragment = fragments.get(fid)
        if fragment is None or row_index >= len(fragment.rows):
            raise ValueError('用户修改对应的科目行不存在')
        row = fragment.rows[row_index]
        if row.row_type != 'account':
            raise ValueError('仅可修改普通科目名称，标题与分节行不可修改')
        row.subject_raw = subject_text(item['value'])
        row.subject_normalized, row.special_markers = normalize_subject(row.subject_raw)
        row.subject_reviewed = True
        for cell in row.cells:
            cell.row_subject = row.subject_raw
    facts = deepcopy(ledger.get('facts', []))
    for fact in facts:
        fid, row_index, column_id = json.loads(fact['cell_id'])
        fragment = fragments.get(fid)
        if fragment is None or not 0 <= row_index < len(fragment.rows):
            raise ValueError('用户修改对应的行不存在')
        cell = next((c for c in fragment.rows[row_index].cells if c.column_identifier == column_id), None)
        if cell is None:
            raise ValueError('用户修改对应的单元格不存在')
        if 'value_source_unit' in fact:
            raw = fact['value_source_unit']
            cell.value = Decimal(raw) if raw != '' else None
            cell.missing_reason = None if raw != '' else 'blank'
        else:  # Old visual ledgers remain readable, without hashes or images.
            value = fact.get('observed_value_yuan')
            cell.value = Decimal(str(value)) / cell.unit_multiplier_to_yuan if value is not None and cell.unit_multiplier_to_yuan else None
            cell.missing_reason = None if cell.value is not None else 'blank'
    # Rebuild on every revision so old immutable phase-one caches also receive
    # the latest evidence-based subject corrections. Reviewed names are locked.
    from .logical_tables import assemble_logical_tables
    assemble_logical_tables(report)
    scopes = list(dict.fromkeys(f.scope for f in report.statements))
    report.basic_info.included_scopes = scopes
    report.basic_info.statement_units = {f.statement_id: f.unit for f in report.statements}
    return report
