from decimal import Decimal
import json

import fitz
import pytest

from src.phase3_input import AdapterError, load_phase2_bundle
from src.reconciler import VALIDATION_POLICY_VERSION
from src.schema import (AmountUnit, Column, FinancialCell, FinancialReport, FinancialStatement, LogicalCell,
                        LogicalRow, LogicalStatement, PeriodBlock, Scope, SourceLocation, StatementKind)
from src.xls_adapter import _cell_id, build_mapping_plan, export_reports
from webapp.config import Settings
from webapp.views import detail_view


def test_export_rejects_unvalidated_comparison_period_before_reading_files(tmp_path):
    with pytest.raises(AdapterError, match='仅校验和导出报告期'):
        export_reports(tmp_path / 'missing', tmp_path / 'out', period_role='prior')
    with pytest.raises(AdapterError, match='仅校验和导出报告期'):
        build_mapping_plan(None, scope='standalone', period_role='prior')
    assert not (tmp_path / 'out').exists()


def test_export_reads_current_revision_without_replaying_policy_sidecars(tmp_path):
    report = FinancialReport(markdown_file='source.md')
    (tmp_path/'financial_report.json').write_text(report.model_dump_json())
    (tmp_path/'run.json').write_text(json.dumps({'input_registration': {'financial_report_path': 'financial_report.json'},
                                               'summary': {'all_balanced': False}, 'repair_logs': []}))
    (tmp_path/'effective_values.json').write_text('[]')
    bundle = load_phase2_bundle(tmp_path, rules_dir=tmp_path/'missing-rules')
    assert bundle.report.markdown_file == str(tmp_path/'source.md')
    assert bundle.report.model_dump(exclude={'markdown_file'}) == report.model_dump(exclude={'markdown_file'})
    assert bundle.fingerprints == {}


def test_detail_view_projects_current_tables_and_required_prior_dependencies(tmp_path):
    phase1, phase2 = tmp_path / 'phase1', tmp_path / 'phase2'
    phase1.mkdir(); phase2.mkdir()
    blocks, effective, fragments = [], [], []
    for ordinal, (role, required, period) in enumerate([
        ('current', True, '2025'), ('prior', False, '2024'), ('prior', True, '2024-12-31')]):
        key = f'{role}:{ordinal}'
        page = ordinal + 1
        fragment_id = f'balance-{ordinal}'
        unit = AmountUnit.YUAN if role == 'current' else AmountUnit.TEN_THOUSAND_YUAN
        multiplier = Decimal(1) if role == 'current' else Decimal(10000)
        title = '本期资产负债表' if role == 'current' else '比较期资产负债表'
        cell = FinancialCell(raw_text='10', value=Decimal(10), unit=unit,
            unit_multiplier_to_yuan=multiplier, table_kind=StatementKind.BALANCE_SHEET,
            table_name=title, scope=Scope.STANDALONE, row_subject='现金',
            column_identifier=key, column_label=role, source=SourceLocation(original_pdf_page_no=page))
        ref = LogicalCell(fragment_id=fragment_id, fragment_row_index=ordinal,
                          semantic_column_identifier=key, cell=cell)
        blocks.append(PeriodBlock(identifier=key, period=period, period_role=role,
            columns=[Column(identifier=key, label=role, matrix_column_index=ordinal, semantic_identifier=key)],
            fragment_ids=[fragment_id],
            rows=[LogicalRow(row_id=key, subject_raw='现金', subject_normalized='现金', cells={key: ref})]))
        fragments.append(FinancialStatement(statement_id=fragment_id, kind=StatementKind.BALANCE_SHEET,
            scope=Scope.STANDALONE, title=title, unit=unit, original_pdf_pages=[page]))
        effective.append({'cell_id': _cell_id(ref), 'effective_value_yuan': str(Decimal(10) * multiplier),
                          'repaired': False, 'metadata': {'validation_required': required}})
    report = FinancialReport(markdown_file='synthetic', statements=fragments,
        logical_statements=[LogicalStatement(logical_statement_id='balance', scope=Scope.STANDALONE,
            kind=StatementKind.BALANCE_SHEET, period_blocks=blocks)])
    (phase1 / 'financial_report.json').write_text(report.model_dump_json())
    (phase1 / 'run_summary.json').write_text('{}')
    (phase2 / 'effective_values.json').write_text(json.dumps(effective))
    (phase2 / 'run.json').write_text(json.dumps({'summary': {'validation_period': 'current'}}))
    source = tmp_path / 'jobs/test/source.pdf'
    source.parent.mkdir(parents=True)
    with fitz.open() as pdf:
        pdf.new_page(); pdf.new_page(); pdf.new_page(); pdf.save(source)
    job = {'id': 'test', 'phase1_path': str(phase1), 'state': 'review',
           'result': {'phase1': str(phase1), 'phase2': str(phase2)}}
    view = detail_view(job, Settings(data=tmp_path))
    assert len(view['tables']) == 1
    table = view['tables'][0]
    assert table['validation_included'] is True
    assert table['title'] == '本期资产负债表'
    assert table['unit'] == '元'
    assert table['period'] == '2025'
    assert [column['period_role'] for column in table['columns']] == ['current']
    cells = [table['rows'][0]['cells'][column['id']] for column in table['columns']]
    assert [c['editable'] for c in cells] == [True]
    assert [c['value'] for c in cells] == ['10']
    assert table['pages'] == [1]
    assert 'prior_matrix' not in table
    dependencies = view['validation_dependencies']
    assert len(dependencies) == 1
    dependency = dependencies[0]
    assert dependency['period'] == '2024-12-31'
    assert dependency['title'] == '比较期资产负债表'
    dependency_cells = [cell for row in dependency['rows'] for cell in row['cells'].values()]
    assert len(dependency_cells) == 1
    assert dependency_cells[0]['editable'] is True
    assert dependency_cells[0]['period_role'] == 'prior'
    assert dependency_cells[0]['page'] == 3
    assert dependency_cells[0]['value'] == '10'
    assert dependency['columns'][0]['period_role'] == 'prior'
    assert not any(cell['page'] == 2 for row in dependency['rows'] for cell in row['cells'].values())
    from webapp.review import ReviewRequest, validate_request
    payload = validate_request(ReviewRequest(base_revision=1,
        edits=[{'cell_id': dependency_cells[0]['id'], 'value': '11'}]), view)
    assert payload['edits'][0]['cell_id'] == dependency_cells[0]['id']
