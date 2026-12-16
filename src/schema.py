"""Lossless, versioned financial statement interchange models for phase one.

Amounts remain in the source unit. Decimal values are serialized as strings so
downstream consumers cannot introduce binary floating point rounding silently.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field


class StatementKind(str, Enum):
    BALANCE_SHEET = "balance_sheet"
    INCOME_STATEMENT = "income_statement"
    CASH_FLOW = "cash_flow"
    EQUITY_CHANGES = "equity_changes"
    CASH_FLOW_SUPPLEMENT = "cash_flow_supplement"


class Scope(str, Enum):
    CONSOLIDATED = "consolidated"
    PARENT = "parent"
    STANDALONE = "standalone"
    UNKNOWN = "unknown"


class AmountUnit(str, Enum):
    YUAN = "元"
    THOUSAND_YUAN = "千元"
    TEN_THOUSAND_YUAN = "万元"
    MILLION_YUAN = "百万元"
    HUNDRED_MILLION_YUAN = "亿元"
    UNKNOWN = "unknown"

UNIT_MULTIPLIERS = {
    AmountUnit.YUAN: Decimal("1"),
    AmountUnit.THOUSAND_YUAN: Decimal("1000"),
    AmountUnit.TEN_THOUSAND_YUAN: Decimal("10000"),
    AmountUnit.MILLION_YUAN: Decimal("1000000"),
    AmountUnit.HUNDRED_MILLION_YUAN: Decimal("100000000"),
}


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SourceLocation(Model):
    original_pdf_page_no: Optional[int] = Field(default=None, ge=1)
    sub_pdf_page_no: Optional[int] = Field(default=None, ge=1)
    bbox: Optional[List[float]] = None
    bbox_coordinate_system: Optional[str] = None
    content_block_index: Optional[int] = Field(default=None, ge=0)
    layout_page_block_index: Optional[int] = Field(default=None, ge=0)
    table_index: Optional[int] = Field(default=None, ge=0)
    table_row_index: Optional[int] = Field(default=None, ge=0)
    table_column_index: Optional[int] = Field(default=None, ge=0)
    provenance: str = "unavailable"


class TextEvidence(Model):
    raw_text: str
    normalized_text: Optional[str] = None
    source: SourceLocation = Field(default_factory=SourceLocation)


class Column(Model):
    identifier: str
    label: str
    header_path: List[str] = Field(default_factory=list)
    role: str = "unknown"  # ending/opening/current/prior/equity_component
    period: Optional[str] = None
    matrix_column_index: int = Field(ge=0)
    header_matrix_column_index: Optional[int] = Field(default=None, ge=0)
    header_alignment_evidence: List[str] = Field(default_factory=list)
    scope: Optional[Scope] = None
    semantic_identifier: Optional[str] = None
    period_role: str = "unknown"
    period_evidence: List[str] = Field(default_factory=list)
    period_inferred: bool = False


class FinancialCell(Model):
    raw_text: str
    value: Optional[Decimal] = None
    missing_reason: Optional[str] = None  # blank/dash/unparseable
    extraction_note: Optional[str] = None
    unit: AmountUnit = AmountUnit.UNKNOWN
    unit_multiplier_to_yuan: Optional[Decimal] = None
    table_kind: StatementKind
    table_name: str
    scope: Scope
    row_subject: str
    column_identifier: str
    column_label: str
    source: SourceLocation


class StatementRow(Model):
    subject_raw: str
    subject_normalized: str
    special_markers: List[str] = Field(default_factory=list)
    is_section: bool = False
    row_type: str = "account"
    note_reference: Optional[str] = None
    subject_correction: Optional[dict] = None
    subject_reviewed: bool = False
    cells: List[FinancialCell] = Field(default_factory=list)


class StructureRow(Model):
    raw_cells: List[str]
    source: SourceLocation
    structure_type: str = "header"


class StructureDiagnostic(Model):
    code: str
    severity: str = "blocking"
    message: str
    fragment_ids: List[str] = Field(default_factory=list)
    original_pdf_pages: List[int] = Field(default_factory=list)


class FinancialStatement(Model):
    statement_id: str
    kind: StatementKind
    scope: Scope
    title: str
    unit: AmountUnit = AmountUnit.UNKNOWN
    unit_raw_text: Optional[str] = None
    columns: List[Column] = Field(default_factory=list)
    rows: List[StatementRow] = Field(default_factory=list)
    original_pdf_pages: List[int] = Field(default_factory=list)
    raw_table_html: Optional[str] = None
    extraction_warnings: List[str] = Field(default_factory=list)
    structure_rows: List[StructureRow] = Field(default_factory=list)
    logical_statement_id: Optional[str] = None
    fragment_order: Optional[int] = None
    admission: str = "core"
    continuation_of: Optional[str] = None
    subtable_type: Optional[str] = None
    terminal_observed: bool = False


class LogicalCell(Model):
    fragment_id: str
    fragment_row_index: int
    semantic_column_identifier: str
    cell: FinancialCell


class LogicalRow(Model):
    row_id: str
    subject_raw: str
    subject_normalized: str
    special_markers: List[str] = Field(default_factory=list)
    row_type: str = "account"
    note_reference: Optional[str] = None
    cells: Dict[str, LogicalCell] = Field(default_factory=dict)


class PeriodBlock(Model):
    identifier: str
    period: Optional[str] = None
    period_role: str
    columns: List[Column] = Field(default_factory=list)
    fragment_ids: List[str] = Field(default_factory=list)
    rows: List[LogicalRow] = Field(default_factory=list)
    terminal_observed: bool = False


class SupplementSubtable(Model):
    identifier: str
    subtable_type: str
    fragment_ids: List[str] = Field(default_factory=list)
    period_blocks: List[PeriodBlock] = Field(default_factory=list)


class LogicalStatement(Model):
    logical_statement_id: str
    scope: Scope
    kind: StatementKind
    fragment_ids: List[str] = Field(default_factory=list)
    period_blocks: List[PeriodBlock] = Field(default_factory=list)
    subtables: List[SupplementSubtable] = Field(default_factory=list)
    status: str = "unconfirmed"


class BasicInfo(Model):
    company_name: Optional[str] = None
    audit_report_number: Optional[str] = None
    audit_report_number_evidence: Optional[TextEvidence] = None
    audit_date: Optional[date] = None
    audit_date_evidence: Optional[TextEvidence] = None
    original_amount_unit: AmountUnit = AmountUnit.UNKNOWN
    statement_units: Dict[str, AmountUnit] = Field(default_factory=dict)
    included_scopes: List[Scope] = Field(default_factory=list)
    scope_mode: str = "unknown"  # standalone/consolidated_and_parent/consolidated_only
    has_parent_cash_flow_supplement: Optional[bool] = None


class ExcludedTable(Model):
    source: SourceLocation
    reason: str
    title: Optional[str] = None
    raw_table_html: Optional[str] = None
    raw_cells: List[List[str]] = Field(default_factory=list)


class FinancialReport(Model):
    schema_version: str = "1.2"
    source_pdf: Optional[str] = None
    markdown_file: str
    basic_info: BasicInfo = Field(default_factory=BasicInfo)
    statements: List[FinancialStatement] = Field(default_factory=list)
    page_map: Dict[str, int] = Field(default_factory=dict)
    excluded_tables: List[ExcludedTable] = Field(default_factory=list)
    diagnostics: List[str] = Field(default_factory=list)
    structural_diagnostics: List[StructureDiagnostic] = Field(default_factory=list)
    logical_statements: List[LogicalStatement] = Field(default_factory=list)
    expected_scopes: List[Scope] = Field(default_factory=list)
    expected_statement_keys: List[str] = Field(default_factory=list)
    expected_subtable_keys: List[str] = Field(default_factory=list)
    expectation_evidence: List[TextEvidence] = Field(default_factory=list)
    expectation_status: str = "unresolved"
    # Revision-local user decisions; never written back to the OCR source.
    user_mappings: Dict[str, dict] = Field(default_factory=dict)

    def coverage(self) -> Dict[str, List[str]]:
        """Presence inventory only; does not claim financial reconciliation."""
        result: Dict[str, List[str]] = {}
        for statement in self.statements:
            if statement.rows:
                result.setdefault(statement.scope.value, [])
                if statement.kind.value not in result[statement.scope.value]:
                    result[statement.scope.value].append(statement.kind.value)
        return result
