"""Validate and persist lightweight, revisioned user review overlays."""
from copy import deepcopy
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
from typing import Optional, Literal
import re

from pydantic import BaseModel, ConfigDict, Field, field_validator
from src.schema import FinancialReport
from src.user_overlay import FORMAT, read_overlay, apply_report_overlay
from .store import now


class Edit(BaseModel):
    model_config = ConfigDict(extra='forbid')
    cell_id: str = Field(max_length=1000)
    value: str = Field(max_length=80)

    @field_validator('value')
    @classmethod
    def amount(cls, value):
        value = value.strip().replace('−', '-')
        if not value:
            return ''
        # Do not undo parse_amount's malformed-thousands protection in the UI.
        from src.md_parser import parse_amount
        amount, reason = parse_amount(value)
        if amount is None or reason or not amount.is_finite() or abs(amount) > Decimal('1e16'):
            raise ValueError('请输入有效金额，或留空表示未披露')
        if amount.as_tuple().exponent < -8:
            raise ValueError('最多支持8位小数')
        return str(amount)


class MetadataEdit(BaseModel):
    model_config = ConfigDict(extra='forbid')
    field: Literal['audit_date', 'audit_report_number']
    value: str = Field(max_length=500)
    original_pdf_page_no: Optional[int] = Field(default=None, ge=1)

    @field_validator('value')
    @classmethod
    def text(cls, value):
        if any(ord(c) < 32 for c in value):
            raise ValueError('基本信息须为单行文字')
        return value.strip()


class SubjectEdit(BaseModel):
    model_config = ConfigDict(extra='forbid')
    row_id: str = Field(max_length=1000)
    value: str = Field(min_length=1, max_length=200)

    @field_validator('value')
    @classmethod
    def text(cls, value):
        from src.subject_corrections import subject_text
        return subject_text(value)

    @field_validator('row_id')
    @classmethod
    def identity(cls, value):
        from src.subject_corrections import decode_row_id, row_id
        return row_id(*decode_row_id(value))


class ReviewRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    base_revision: int = Field(ge=1)
    reviewer: str = Field(default='', max_length=80)
    reason: str = Field(default='', max_length=1000)
    confirmed_source: bool = False
    edits: list[Edit] = Field(default_factory=list, max_length=10000)
    metadata: list[MetadataEdit] = Field(default_factory=list, max_length=2)
    reset_cells: list[str] = Field(default_factory=list, max_length=10000)
    reset_metadata: list[str] = Field(default_factory=list, max_length=2)
    subject_overrides: list[SubjectEdit] = Field(default_factory=list, max_length=10000)
    reset_subjects: list[str] = Field(default_factory=list, max_length=10000)
    reset_all: bool = False


def validate_request(request, detail):
    for items, key, reset in ((request.edits, 'cell_id', request.reset_cells),
                              (request.metadata, 'field', request.reset_metadata),
                              (request.subject_overrides, 'row_id', request.reset_subjects)):
        ids = [getattr(item, key) for item in items]
        if len(ids) != len(set(ids)) or len(reset) != len(set(reset)) or set(ids) & set(reset):
            raise ValueError('重复或冲突的修改')
    if set(request.reset_metadata) - {'audit_date', 'audit_report_number'}:
        raise ValueError('未知基本信息字段')
    cells = {c['id']: c for t in detail['tables'] for row in t['rows'] for c in row['cells'].values()}
    for cell_id in [e.cell_id for e in request.edits] + request.reset_cells:
        if cell_id not in cells or not cells[cell_id]['editable']:
            raise ValueError('单元格不存在或属于只读比较期/标题')
    editable_subjects = {identity for table in detail['tables'] for row in table['rows']
                         if row.get('subject_editable') and row.get('type') == 'account'
                         for identity in row.get('subject_ids', [])}
    for identity in [edit.row_id for edit in request.subject_overrides] + request.reset_subjects:
        if identity not in editable_subjects:
            raise ValueError('科目行不存在或属于只读比较期/标题')
    for edit in request.metadata:
        if edit.original_pdf_page_no is not None and edit.original_pdf_page_no > detail['page_count']:
            raise ValueError('基本信息页码超出原始PDF')
        if edit.field == 'audit_date' and edit.value and date.fromisoformat(edit.value).isoformat() != edit.value:
            raise ValueError('日期格式须为 yyyy-mm-dd')
    return request.model_dump(mode='json')


def build_review(report_path, previous_ledger, payload, directory, rules_dir, previous_effective=None,
                 *, review_origin='user_web_review', evidence=None):
    request = ReviewRequest.model_validate(payload)
    report = FinancialReport.model_validate_json(Path(report_path).read_text(encoding='utf-8'))
    ledger = deepcopy(read_overlay(previous_ledger))
    if request.reset_all:
        ledger = read_overlay()
    def merge(name, changes, resets, key):
        values = {x[key]: x for x in ledger.get(name, [])}
        for identity in resets:
            values.pop(identity, None)
        for item in changes:
            values[item[key]] = {**values.get(item[key], {}), **item}
        ledger[name] = list(values.values())
    stamp = now()
    provenance = {'review_origin': review_origin, 'reviewed_at': stamp, 'base_revision': request.base_revision}
    if evidence is not None:
        provenance['evidence'] = evidence
    fragments = {f.statement_id: f for f in report.statements}
    facts = []
    for edit in request.edits:
        fid, row_index, column = json.loads(edit.cell_id)
        fragment = fragments.get(fid)
        if fragment is None or not 0 <= row_index < len(fragment.rows):
            raise ValueError('未知单元格')
        cell = next((c for c in fragment.rows[row_index].cells if c.column_identifier == column), None)
        if cell is None:
            raise ValueError('未知单元格')
        facts.append({'cell_id': edit.cell_id, 'value_source_unit': edit.value,
                      'original_raw_text': cell.raw_text,
                      'original_value_yuan': str(cell.value * cell.unit_multiplier_to_yuan) if cell.value is not None and cell.unit_multiplier_to_yuan else None,
                      'original_pdf_page_no': cell.source.original_pdf_page_no,
                      **provenance})
    from src.subject_corrections import decode_row_id
    subject_edits = []
    for edit in request.subject_overrides:
        fid, row_index = decode_row_id(edit.row_id)
        fragment = fragments.get(fid)
        if fragment is None or row_index >= len(fragment.rows) or fragment.rows[row_index].row_type != 'account':
            raise ValueError('未知科目行或科目行不可编辑')
        row = fragment.rows[row_index]
        subject_edits.append({'row_id': edit.row_id, 'value': edit.value,
                              'original_subject': (row.subject_correction or {}).get('original_subject', row.subject_raw),
                              'original_pdf_pages': sorted({cell.source.original_pdf_page_no for cell in row.cells
                                                            if cell.source.original_pdf_page_no}),
                              **provenance})
    merge('subject_overrides', subject_edits, request.reset_subjects, 'row_id')
    merge('facts', facts, request.reset_cells, 'cell_id')
    extra = provenance if review_origin != 'user_web_review' else {'reviewed_at': stamp}
    merge('metadata_overrides', [dict(edit.model_dump(mode='json'), **extra) for edit in request.metadata], request.reset_metadata, 'field')
    ledger.update(format=FORMAT, revision=request.base_revision + 1,
                  web_review={**extra, 'base_revision': request.base_revision, 'request': payload})
    # Validate structure without opening the PDF or producing visual evidence.
    apply_report_overlay(report, ledger)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / 'ledger.json'
    path.write_text(json.dumps(ledger, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return path
