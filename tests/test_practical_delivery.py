"""Production contracts: editable review, independent strict delivery, no replay."""
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
import shutil
from types import SimpleNamespace

import fitz
import pytest
from fastapi.testclient import TestClient

from scripts.self_evolve import evaluate_report
from src.md_parser import Block, _parse_table, apply_unit_defaults
from src.logical_tables import assemble_logical_tables
from src.schema import AmountUnit, FinancialReport, Scope, SourceLocation, StatementKind, TextEvidence
from src.xls_adapter import export_reports, audit_number_line
from src.phase3_input import load_phase2_bundle
from src.user_overlay import apply_report_overlay, read_overlay
from webapp.review import ReviewRequest, build_review, validate_request
from webapp.views import detail_view, detail_content_version
from webapp.config import Settings
from webapp.app import create_app
from webapp.service import SerialWorker

ROOT = Path(__file__).resolve().parents[1]


def fixture(tmp_path, *, scope=Scope.STANDALONE, unit=AmountUnit.YUAN, rare=True, phantom=False,
            details=None):
    rules = tmp_path/'rules'
    shutil.copytree(ROOT/'rules', rules)
    accounting = json.loads((rules/'accounting_rules.json').read_text())
    accounting['rules'] = [
        {'id': 'assets', 'description': '流动资产明细合计', 'kind': 'balance_sheet', 'type': 'section_sum',
         'start': 'current_assets_section', 'end': 'current_assets_total', 'target': 'current_assets_total'},
        {'id': 'balance', 'description': '资产等于负债及权益', 'kind': 'balance_sheet', 'type': 'linear',
         'target': 'assets_total', 'terms': [{'subject': 'liabilities_total'}, {'subject': 'equity_total'}]}]
    (rules/'accounting_rules.json').write_text(json.dumps(accounting, ensure_ascii=False))
    values = [('流动资产', ''), ('货币资金', '10'), ('生僻流动项目' if rare else '其他流动资产', '5'),
              ('流动资产合计', '15'), ('非流动资产合计', '0'), ('资产总计', '15'),
              ('流动负债合计', '0'), ('非流动负债合计', '0'), ('负债合计', '0'),
              ('实收资本', '15'), ('所有者权益合计', '15'), ('负债和所有者权益总计', '15')]
    if phantom:
        values.insert(3, ('幻觉金额', '9'))
    for index, (label, amount) in enumerate(details or []):
        values.insert(2 + index, (label, amount))
    body = '<table><tr><td>项目</td><td>本期金额</td><td>上期金额</td></tr>' + ''.join(
        '<tr><td>'+label+'</td><td>'+amount+'</td><td>0</td></tr>' for label, amount in values) + '</table>'
    fragment = _parse_table(Block('', SourceLocation(), body), StatementKind.BALANCE_SHEET,
                            scope, '资产负债表', unit, unit.value, 1)
    report = FinancialReport(markdown_file='source.md', statements=[fragment])
    assemble_logical_tables(report)
    apply_unit_defaults(report)
    phase1 = tmp_path/'phase1'
    phase1.mkdir()
    (phase1/'financial_report.json').write_text(report.model_dump_json())
    (phase1/'run_summary.json').write_text('{}')
    return report, phase1, rules


def cid(report, subject, role='current'):
    f = report.statements[0]
    col = next(c.identifier for c in f.columns if c.period_role == role)
    index = next(i for i, r in enumerate(f.rows) if r.subject_raw == subject)
    return json.dumps([f.statement_id, index, col], ensure_ascii=False, separators=(',', ':'))


def test_unknown_unit_defaults_to_yuan_and_review_keeps_only_cells_and_metadata(tmp_path, monkeypatch):
    report, phase1, rules = fixture(tmp_path, unit=AmountUnit.UNKNOWN, rare=False)
    assert report.statements[0].unit == AmountUnit.YUAN
    assert any('已默认按元处理' in warning for warning in report.statements[0].extraction_warnings)
    initial = evaluate_report(phase1/'financial_report.json', rules, output=tmp_path/'initial')
    assert initial['summary']['all_balanced'], initial['diagnostics']
    source = tmp_path/'jobs/test/source.pdf'
    source.parent.mkdir(parents=True)
    with fitz.open() as pdf:
        pdf.new_page(); pdf.save(source)
    settings = Settings(data=tmp_path)
    job = {'id': 'test', 'state': 'review', 'revision': 1, 'phase1_path': str(phase1),
           'result': {'phase1': str(phase1), 'phase2': str(tmp_path/'initial')}}
    view = detail_view(job, settings)
    current = [c for t in view['tables'] for r in t['rows'] for c in r['cells'].values() if c['period_role']=='current']
    assert all(c['editable'] for c in current[1:])
    assert all(c['page'] is None for c in current)
    request = ReviewRequest(base_revision=1,
        metadata=[{'field': 'audit_report_number', 'value': '测试审字[2025]001号'}])
    payload = validate_request(request, view)
    ledger = build_review(phase1/'financial_report.json', None, payload, tmp_path/'review', rules)
    from scripts import self_evolve
    monkeypatch.setattr(self_evolve, 'export_evidence', lambda *a, **k: pytest.fail('Production must not render PNGs'))
    result = evaluate_report(phase1/'financial_report.json', rules, output=tmp_path/'phase2', source_review=ledger)
    assert result['summary']['all_balanced'], result['diagnostics']
    monkeypatch.setattr(self_evolve, 'evaluate_report', lambda *a, **k: pytest.fail('Phase three replayed calibration'))
    exported = export_reports(tmp_path/'phase2', tmp_path/'xls', template=ROOT/'报表模板.xls', mapping_path=rules/'cas_mapping.json')
    assert exported['workbooks'], exported['blockers']
    assert exported['workbooks'][0]['verified']
    assert not list(tmp_path.rglob('*.png'))
    original = FinancialReport.model_validate_json((phase1/'financial_report.json').read_text())
    assert original.statements[0].unit == AmountUnit.YUAN
    assert any('已默认按元处理' in warning for warning in original.statements[0].extraction_warnings)
    saved = read_overlay(ledger)
    assert saved['format'] == 'user_review_overlay_v1'
    assert not any('sha256' in key or 'proof_image' in key for fact in saved['facts'] for key in fact)


def test_clearing_hallucinated_number_keeps_template_default_and_reset_restores_ocr(tmp_path):
    report, phase1, rules = fixture(tmp_path, rare=False, phantom=True)
    identifier = cid(report, '幻觉金额')
    assert not evaluate_report(phase1/'financial_report.json', rules)['summary']['all_balanced']
    ledger = build_review(phase1/'financial_report.json', None,
        {'base_revision': 1, 'edits': [{'cell_id': identifier, 'value': ''}]}, tmp_path/'review', rules)
    result = evaluate_report(phase1/'financial_report.json', rules, output=tmp_path/'phase2', source_review=ledger)
    assert result['summary']['all_balanced'], result['diagnostics']
    bundle = load_phase2_bundle(tmp_path/'phase2')
    assert bundle.effective[identifier]['metadata']['user_cleared']
    assert bundle.effective[identifier]['effective_value_yuan'] == '0'
    exported = export_reports(tmp_path/'phase2', tmp_path/'xls', template=ROOT/'报表模板.xls', mapping_path=rules/'cas_mapping.json')
    assert exported['workbooks'], exported['blockers']
    plan = json.loads((tmp_path/'xls/standalone/mapping_plan.json').read_text())
    assert not any(s['cell_id']==identifier for e in plan['entries'] if e['status']=='write' for s in e['sources'])
    reset = build_review(phase1/'financial_report.json', ledger,
        {'base_revision': 2, 'reset_cells': [identifier]}, tmp_path/'reset', rules)
    assert not evaluate_report(phase1/'financial_report.json', rules, source_review=reset)['summary']['all_balanced']


def test_scan_metadata_never_opens_pdf_and_missing_document_number_is_warning(tmp_path, monkeypatch):
    import src.xls_adapter as adapter
    monkeypatch.setattr('src.pymupdf_lock.open_document', lambda *a, **k: pytest.fail('PDF text-layer recheck'))
    evidence = TextEvidence(raw_text='审计报告\n测试公司\n示例审字（2023）第110A012032号')
    number, _ = audit_number_line('示例审字（2023）第110A012032号', evidence, {'source_pdf': str(tmp_path/'missing.pdf')})
    assert '110A012032' in number
    number, _ = audit_number_line('', TextEvidence(raw_text='审计报告\n无文号'), {})
    assert number is None


def test_two_scopes_keep_verified_workbook_when_other_is_unbalanced(tmp_path):
    report, phase1, rules = fixture(tmp_path, rare=False)
    first = report.statements[0]
    first.scope = Scope.CONSOLIDATED
    for row in first.rows:
        for cell in row.cells: cell.scope = Scope.CONSOLIDATED
    other = first.model_copy(deep=True)
    other.statement_id += '-parent'; other.scope = Scope.PARENT
    for row in other.rows:
        for cell in row.cells: cell.scope = Scope.PARENT
    cash = next(r for r in other.rows if r.subject_raw=='货币资金').cells[0]
    cash.value = Decimal('12.34567'); cash.raw_text = '12.34567'
    report.statements.append(other)
    assemble_logical_tables(report)
    (phase1/'financial_report.json').write_text(report.model_dump_json())
    result = evaluate_report(phase1/'financial_report.json', rules, output=tmp_path/'phase2')
    assert result['summary']['scopes']['consolidated']['all_balanced']
    assert not result['summary']['scopes']['parent']['all_balanced']
    output = tmp_path/'xls'; output.mkdir()
    exported = export_reports(tmp_path/'phase2', output, template=ROOT/'报表模板.xls', mapping_path=rules/'cas_mapping.json')
    assert exported['status'] == 'partial', exported
    assert [w['scope'] for w in exported['workbooks']] == ['consolidated']
    assert Path(exported['workbooks'][0]['path']).is_file()
    assert not list((output/'parent').glob('*.xls'))


def test_portable_revision_moves_without_original_source_or_rules(tmp_path):
    report, phase1, rules = fixture(tmp_path, rare=False)
    evaluate_report(phase1/'financial_report.json', rules, output=tmp_path/'phase2')
    moved = tmp_path/'moved'; moved.mkdir()
    shutil.move(str(tmp_path/'phase2'), moved/'phase2')
    shutil.rmtree(phase1)
    bundle = load_phase2_bundle(moved/'phase2', rules_dir=tmp_path/'no-rules')
    assert bundle.effective and bundle.report.statements


def test_legacy_table_overrides_are_ignored_and_view_projects_current_only(tmp_path):
    report, phase1, rules = fixture(tmp_path, rare=False)
    f = report.statements[0]
    original = [column.period_role for column in f.columns]
    revised = apply_report_overlay(report, {'table_overrides': [{'fragment_id': f.statement_id,
                                                                'current_column': f.columns[1].identifier}],
                                             'mappings': [{'cell_id': 'legacy', 'action': 'ignore'}]})
    assert [column.period_role for column in revised.statements[0].columns] == original
    evaluate_report(phase1/'financial_report.json', rules, output=tmp_path/'phase2')
    source = tmp_path/'jobs/test/source.pdf'
    source.parent.mkdir(parents=True)
    with fitz.open() as pdf:
        pdf.new_page(); pdf.save(source)
    view = detail_view({'id': 'test', 'state': 'review', 'revision': 1, 'phase1_path': str(phase1),
                        'result': {'phase1': str(phase1), 'phase2': str(tmp_path/'phase2')}}, Settings(data=tmp_path))
    assert 'table_settings' not in view and 'mapping_targets' not in view and 'manual_tables' not in view
    table = next(t for t in view['tables'] if t['kind'] == 'balance_sheet')
    assert [column['period_role'] for column in table['columns']] == ['current']
    row = next(item for item in table['rows'] if item['type'] == 'account')
    assert table['title'] == '资产负债表'
    assert table['unit'] == '元'
    assert all(cell['editable'] for cell in row['cells'].values())
    assert all(cell['period_role'] == 'current' for cell in row['cells'].values())
    assert not any('prior_matrix' in table for table in view['tables'])
    assert view['validation_dependencies'] == []


def test_review_rejects_malformed_grouping_but_accepts_blank():
    assert ReviewRequest(base_revision=1, edits=[{'cell_id': 'x', 'value': ''}]).edits[0].value == ''
    with pytest.raises(ValueError):
        ReviewRequest(base_revision=1, edits=[{'cell_id': 'x', 'value': '1,234,567,89'}])


@pytest.mark.parametrize('legacy_absolute', [False, True])
def test_moved_data_dir_supports_detail_download_and_revalidation(tmp_path, monkeypatch, legacy_absolute):
    from webapp.store import Store
    old = tmp_path/'old'
    store = Store(old)
    job_id = 'a' * 32
    base = old/'jobs'/job_id
    base.mkdir(parents=True)
    report, phase1, rules = fixture(base, rare=False)
    with fitz.open() as pdf:
        pdf.new_page(); pdf.save(base/'source.pdf')
    store.create_many([{'id': job_id, 'filename': 'test.pdf', 'pdf_sha256': 'obsolete-hash',
                        'config': {'ui': {}, 'page_config': {}}}], staged=True)
    assert store.get(job_id)['state'] == 'staged'
    store.start_waiting()
    task = store.claim()
    store.stage(task, 'reconciling', 'test', phase1)
    run = evaluate_report(phase1/'financial_report.json', rules, output=base/'phase2')
    export = export_reports(base/'phase2', base/'phase3', template=ROOT/'报表模板.xls', mapping_path=rules/'cas_mapping.json')
    result = {'phase1': str(phase1), 'phase2': str(base/'phase2'), 'phase3': str(base/'phase3'),
              'summary': run['summary'], 'workbooks': export['workbooks'], 'scopes': ['standalone']}
    store.finish(task, result, 'balanced')  # Downloads require the whole task to be ready.
    with store.db() as db:
        raw = db.execute('SELECT result FROM jobs WHERE id=?', (job_id,)).fetchone()[0]
        assert str(old) not in raw
        if legacy_absolute:
            db.execute('UPDATE jobs SET result=?,phase1_path=? WHERE id=?', (json.dumps(result), str(phase1), job_id))
    moved = tmp_path/'moved'
    shutil.copytree(old, moved)  # Old tree still exists; must prefer the relocated task.
    settings = Settings(data=moved, offline=True)
    monkeypatch.setattr(Settings, 'rules', property(lambda self: moved/'jobs'/job_id/'rules'))
    app = create_app(settings, start_worker=False)
    monkeypatch.setattr('webapp.app.sha256', lambda *_: pytest.fail('GET endpoint rehashed content'))
    with TestClient(app) as client:
        csrf = {'X-CSRF-Token': client.get('/api/session').json()['csrf_token']}
        assert client.get('/api/jobs/'+job_id+'/source.pdf').status_code == 200
        detail = client.get('/api/jobs/'+job_id).json()
        assert detail['tables'] and detail['job']['download_available']
        assert client.get('/api/jobs/'+job_id+'/download').status_code == 200
        assert str(moved) in app.state.store.get(job_id)['phase1_path']
        response = client.post('/api/jobs/'+job_id+'/revalidate', headers=csrf, json={'base_revision': 1})
        assert response.status_code == 202, response.text
        assert client.post('/api/jobs/'+job_id+'/revalidate', headers=csrf, json={'base_revision': 1}).status_code == 409
        app.state.worker.execute(app.state.store.claim())
        current = client.get('/api/jobs/'+job_id).json()
        assert current['job']['revision'] == 2 and current['job']['download_available'], current['job']
        assert client.get('/api/jobs/'+job_id+'/download').status_code == 200
    assert not list(moved.rglob('*.png'))


def test_included_detail_is_not_double_counted_in_section_sum(tmp_path):
    from src.reconciler import build_graph, evaluate
    report, _, rules = fixture(tmp_path, rare=False, details=[('其中:库存现金', '3')])
    graph = build_graph(report, rules_dir=rules)
    equation = next(item for item in graph.equations if item.rule_id == 'assets')
    detail = cid(report, '其中:库存现金')
    assert detail not in equation.coefficients
    assert evaluate(graph)[0]['status'] == 'balanced'


def test_blank_dash_and_zero_unmapped_lanes_are_skipped_silently_and_detail_is_info():
    from src.xls_adapter import Mapper
    mapper = Mapper.__new__(Mapper)
    mapper.config = {'rules': [], 'presentation_children': {}, 'explicit_detail_children': {},
                     'unmapped_hints': {}, 'reference_totals': {}}
    mapper.used, mapper.diagnostics = set(), []
    mapper.scope = 'standalone'
    entries = [('空白', None, ''), ('横线', None, '——'), ('零值', Decimal('0'), '0'),
               ('其中:库存现金', Decimal('3'), '3')]
    rows = []
    for index, (subject, value, raw) in enumerate(entries):
        cell = SimpleNamespace(column_identifier='current', raw_text=raw)
        ref = SimpleNamespace(fragment_id='balance', fragment_row_index=index, cell=cell)
        rows.append({'row': SimpleNamespace(cells={'current': ref}, row_type='account', subject_raw=subject),
                     'subject': subject, 'context': '', 'classification': 'current_asset'})
    mapper.rows = {('balance_sheet', 'main'): rows}
    mapper.value = lambda ref: (Decimal('0') if ref.cell.raw_text == '0' else
                                Decimal('3') if ref.cell.raw_text == '3' else None)
    mapper.canonical = lambda subject: subject
    mapper.provenance = lambda ref, coefficient: {'cell_id': _id(ref)}
    mapper.detail_parents = lambda kind, subtype: {}
    mapper.unmapped()
    assert [item['subject'] for item in mapper.diagnostics] == ['其中:库存现金']
    assert mapper.diagnostics[0]['code'] == 'DETAIL_OR_ATTRIBUTION_REFERENCE'


def _id(ref):
    return json.dumps([ref.fragment_id, ref.fragment_row_index, ref.cell.column_identifier],
                      ensure_ascii=False, separators=(',', ':'))


def test_printed_precision_uses_only_formula_participants(tmp_path):
    from src.xls_adapter import attach_tolerances
    entries = [dict(sheet='资产负债表', address='C5', sources=[{'cell_id': 'cash'}]),
               dict(sheet='资产负债表', address='C19', sources=[{'cell_id': 'total'}], check_only=True)]
    effective = {key: {'cell_id': key, 'raw_text': value, 'unit_multiplier': '10000', 'metadata': {}}
                 for key, value in [('cash', '1.23'), ('total', '1.23'), ('unrelated', '0.123456')]}
    plan = attach_tolerances({'entries': entries}, SimpleNamespace(effective=effective), ROOT/'报表模板.xls')
    assert Decimal(plan['entries'][1]['tolerance_yuan']) == 100


def test_legacy_scope_override_is_ignored(tmp_path):
    from src.schema import StructureDiagnostic
    report, _, _ = fixture(tmp_path, scope=Scope.UNKNOWN)
    report.structural_diagnostics = [StructureDiagnostic(code='EXPECTED_SCOPE_UNRESOLVED', message='unknown', severity='blocking')]
    revised = apply_report_overlay(report, {'table_overrides': [{'fragment_id': report.statements[0].statement_id, 'scope': 'standalone'}]})
    assert revised.statements[0].scope == Scope.UNKNOWN
    assert revised.structural_diagnostics
