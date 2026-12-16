"""Whole-task publication and source-locatable phase-three review contracts."""
from copy import deepcopy
from decimal import Decimal
import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
import zipfile

import fitz
import pytest
from fastapi.testclient import TestClient

from scripts.self_evolve import evaluate_report
from src.export_diagnostics import cell_id, current_sources
from src.logical_tables import assemble_logical_tables
from src.md_parser import Block, _parse_table
from src.phase3_input import load_phase2_bundle
from src.schema import (AmountUnit, FinancialCell, FinancialReport, LogicalCell, LogicalRow,
                        LogicalStatement, PeriodBlock, Scope, SourceLocation, StatementKind)
from src.xls_adapter import Mapper, export_reports
from webapp.app import create_app
from webapp.config import Settings
from webapp.store import Store, complete_delivery
from webapp.views import detail_view
from test_practical_delivery import fixture as financial_fixture, cid
from test_web_revalidation import _worker

ROOT = Path(__file__).resolve().parents[1]


def ready_result():
    scopes = ['consolidated', 'parent']
    return {'scopes': scopes,
            'summary': {'all_balanced': True, 'scopes': {s: {'all_balanced': True} for s in scopes}},
            'export': {'status': 'exported', 'scopes': {s: 'exported' for s in scopes}, 'blockers': []},
            'workbooks': [{'scope': s, 'path': s + '.xls', 'verified': True} for s in scopes]}


@pytest.mark.parametrize('change', [
    lambda r: r['workbooks'].pop(0),
    lambda r: r['workbooks'][0].pop('verified'),
    lambda r: r['workbooks'][0].update(verified=False),
    lambda r: r['workbooks'].append(deepcopy(r['workbooks'][0])),
    lambda r: r['summary'].update(all_balanced=False),
    lambda r: r['summary']['scopes']['consolidated'].update(all_balanced=False),
    lambda r: r['export'].update(status='partial'),
    lambda r: r['export']['scopes'].update(consolidated='review'),
    lambda r: r.update(export_warnings=[{'severity': 'blocking', 'code': 'MAPPING_AMBIGUOUS'}]),
    lambda r: r.update(structural_blockers=[{'code': 'PERIOD_AMBIGUOUS'}]),
    lambda r: r['export']['blockers'].append({'severity': 'blocking', 'code': 'FORMULA_MISMATCH'}),
])
def test_complete_delivery_rejects_every_incomplete_or_blocked_scope(change):
    result = ready_result()
    assert complete_delivery(result)
    change(result)
    assert not complete_delivery(result)


@pytest.mark.parametrize('state', ['staged', 'queued', 'ocr', 'reconciling', 'exporting', 'review', 'failed'])
def test_verified_books_never_make_nonbalanced_state_downloadable(tmp_path, state):
    store = Store(tmp_path)
    job = store.decode({'config': '{}', 'error': None, 'state': state, 'revision': 1,
                        'requested_revision': 1, 'result': json.dumps(ready_result())})
    assert job['download_available'] is False


def test_download_route_cannot_bypass_partial_gate_by_requesting_ready_parent(tmp_path):
    app = create_app(Settings(data=tmp_path, offline=True), start_worker=False)
    store = app.state.store
    job_id = 'a' * 32
    base = tmp_path / 'jobs' / job_id
    (base / 'revisions').mkdir(parents=True)
    store.create_many([{'id': job_id, 'filename': 'sample.pdf', 'pdf_sha256': 'unused', 'config': {}}])
    task = store.claim()
    complete = ready_result()
    for book in complete['workbooks']:
        path = base / book['path']
        path.write_bytes(book['scope'].encode())
        book.update(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    partial = deepcopy(complete)
    partial['workbooks'] = [partial['workbooks'][1]]
    partial['export'].update(status='partial', scopes={'consolidated': 'review', 'parent': 'exported'})
    store.finish(task, complete, 'balanced')
    with TestClient(app) as client:
        for state, result in [('review', partial), ('balanced', partial), ('review', complete)]:
            # Simulate stale or inconsistent legacy publication records, too.
            with store.db() as db:
                db.execute('UPDATE jobs SET state=?,result=? WHERE id=?', (state, json.dumps(result), job_id))
            for suffix in ('', '?scope=parent'):
                response = client.get(f'/api/jobs/{job_id}/download' + suffix)
                assert response.status_code == 409, response.text
                assert '所有口径' in response.json()['detail']
        with store.db() as db:
            db.execute('UPDATE jobs SET state=?,result=? WHERE id=?', ('balanced', json.dumps(complete), job_id))
        response = client.get(f'/api/jobs/{job_id}/download')
        assert response.status_code == 200
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            workbooks = [name for name in archive.namelist() if name.endswith('.xls')]
            assert len(workbooks) == 2
            assert {archive.read(name) for name in workbooks} == {b'parent', b'consolidated'}


def test_serial_worker_retains_partial_artifact_but_never_publishes_balanced_task(tmp_path):
    worker, store, _, task, prepared = _worker(tmp_path, balanced=True)
    path = prepared['phase1'] / 'financial_report.json'
    path.write_text(json.dumps({'logical_statements': [{'scope': s} for s in ('consolidated', 'parent')]}))
    worker.exporter = lambda *a, **k: {'status': 'partial', 'scopes': {'parent': 'exported', 'consolidated': 'review'},
        'workbooks': [{'scope': 'parent', 'path': 'parent.xls', 'verified': True}],
        'blockers': [{'code': 'MAPPING_AMBIGUOUS', 'severity': 'blocking', 'scope': 'consolidated'}]}
    worker._execute(task, prepared)
    result, state, error = store.finished
    assert error is None and state == 'review'
    assert result['workbooks'][0]['verified'] and not complete_delivery(result)


def mapper_from_rows(tmp_path, values, kind='balance_sheet', header=None):
    header = header or ['项目', '本期金额', '上期金额']
    section = [['流动资产：', '', '']] if kind == 'balance_sheet' else []
    grid = [header] + section + [[subject, str(value), '999'] for subject, value in values]
    html = '<table>' + ''.join('<tr>' + ''.join('<td>' + text + '</td>' for text in row) + '</tr>' for row in grid) + '</table>'
    fragment = _parse_table(Block('', SourceLocation(original_pdf_page_no=7), html),
                            StatementKind(kind), Scope.PARENT, '源报表', AmountUnit.YUAN, '元', 1)
    report = FinancialReport(markdown_file='synthetic', statements=[fragment])
    assemble_logical_tables(report)
    source = tmp_path / 'report.json'
    source.write_text(report.model_dump_json())
    evaluate_report(source, ROOT / 'rules', output=tmp_path / 'phase2')
    bundle = load_phase2_bundle(tmp_path / 'phase2')
    mapper = Mapper(bundle, json.loads((ROOT / 'rules/cas_mapping.json').read_text()), 'parent')
    return mapper, report, html


@pytest.mark.parametrize('kind,values,code,title', [
    ('balance_sheet', [('应收账款', 100), ('应收账款', 200)], 'MAPPING_AMBIGUOUS', '资产负债表'),
    ('balance_sheet', [('生僻流动项目', 100)], 'UNMAPPED_AMOUNT', '资产负债表'),
    ('balance_sheet', [('应收账款及合同资产', 100)], 'COMBINED_ITEMS_UNSPLIT', '资产负债表'),
    ('income_statement', [('资产减值损失', 100)], 'SIGN_AMBIGUOUS', '利润表'),
])
def test_mapping_blockers_name_scope_subject_page_amount_and_current_cells(tmp_path, kind, values, code, title):
    mapper, report, original = mapper_from_rows(tmp_path, values, kind)
    mapper.map_rules()
    mapper.unmapped()
    issue = next(item for item in mapper.diagnostics if item['code'] == code)
    assert issue['severity'] == 'blocking'
    assert all(text in issue['message'] for text in ['母公司口径', title, values[0][0], '第 7 页', '100'])
    if code == 'UNMAPPED_AMOUNT':
        assert all(text in issue['message'] for text in [
            '原表自创非标行', '对照原 PDF 修正科目名', '并入对应标准科目',
            '其他流动资产/其他非流动资产/其他应付款', '清空本行金额', '点击重校验',
        ])
    expected = {item['cell_id'] for item in current_sources(report) if item['value'] is not None}
    assert set(issue['suspect_cells']) == expected
    assert all(source['page'] == 7 and source['value'] != '999' for source in issue['sources'])
    assert report.statements[0].raw_table_html == original


def test_current_sources_expands_physical_row_across_current_blocks_not_prior():
    blocks, refs = [], []
    for column, period, role in [('q3', '2025-07-01/2025-09-30', 'current'),
                                 ('ytd', '2025-01-01/2025-09-30', 'current'),
                                 ('prior', '2024-01-01/2024-09-30', 'prior')]:
        cell = FinancialCell(raw_text='10', value=Decimal(10), unit=AmountUnit.YUAN,
            unit_multiplier_to_yuan=Decimal(1), table_kind=StatementKind.INCOME_STATEMENT,
            table_name='利润表', scope=Scope.PARENT, row_subject='营业收入', column_identifier=column,
            column_label=period, source=SourceLocation(original_pdf_page_no=7))
        ref = LogicalCell(fragment_id='income', fragment_row_index=2, semantic_column_identifier=column, cell=cell)
        refs.append(ref)
        blocks.append(PeriodBlock(identifier=column, period=period, period_role=role,
            rows=[LogicalRow(row_id='row', subject_raw='营业收入', subject_normalized='营业收入', cells={column: ref})]))
    report = FinancialReport(markdown_file='synthetic', logical_statements=[LogicalStatement(
        logical_statement_id='income', scope=Scope.PARENT, kind=StatementKind.INCOME_STATEMENT, period_blocks=blocks)])
    assert {s['cell_id'] for s in current_sources(report, ids=[cell_id(refs[0])])} == {cell_id(ref) for ref in refs[:2]}


def test_period_ambiguity_preserves_chinese_source_evidence(tmp_path):
    mapper, _, _ = mapper_from_rows(tmp_path, [('货币资金', 100)])
    mapper.bundle.report.logical_statements.append(deepcopy(mapper.bundle.report.logical_statements[0]))
    from src.phase3_input import AdapterError
    with pytest.raises(AdapterError) as caught:
        Mapper(mapper.bundle, mapper.config, 'parent')
    issue = caught.value.diagnostics[0]
    assert issue['code'] == 'PERIOD_AMBIGUOUS'
    assert all(text in issue['message'] for text in ['母公司口径', '资产负债表', '货币资金', '第 7 页', '100'])
    assert issue['suspect_cells']


@pytest.mark.parametrize('scope,label', [(Scope.PARENT, '母公司报表'), (Scope.STANDALONE, '单体报表')])
def test_single_scope_export_filename_and_workbook_label_match_source_scope(tmp_path, scope, label):
    import xlrd
    report, phase1, rules = financial_fixture(tmp_path, scope=scope, rare=False)
    evaluate_report(phase1 / 'financial_report.json', rules, output=tmp_path / 'phase2')
    result = export_reports(tmp_path / 'phase2', tmp_path / 'phase3', task_name='单套核对')
    assert result['status'] == 'exported' and len(result['workbooks']) == 1
    book = result['workbooks'][0]
    assert book['verified'] and Path(book['path']).name == '单套核对_' + label + '.xls'
    workbook = xlrd.open_workbook(book['path'])
    assert workbook.sheet_by_name('报表基本信息').cell_value(3, 3) == label


def test_formula_readback_failure_stays_unpublished_and_locates_all_contributors(tmp_path, monkeypatch):
    report, phase1, rules = financial_fixture(tmp_path, rare=False)
    evaluate_report(phase1 / 'financial_report.json', rules, output=tmp_path / 'phase2')
    total, cash = cid(report, '资产总计'), cid(report, '货币资金')
    monkeypatch.setattr('src.xls_validation.validate_workbook', lambda *a, **k: {
        'integrity_pass': True, 'errors': [], 'supplement_checks': [],
        'formula_mismatches': [{'sheet': '资产负债表', 'computed_yuan': '20', 'source_yuan': '15',
            'difference_yuan': '5', 'source_cell_ids': [total], 'contributing_source_cell_ids': [cash]}]})
    result = export_reports(tmp_path / 'phase2', tmp_path / 'phase3')
    assert result['status'] == 'blocked' and result['workbooks'] == []
    issue = next(item for item in result['blockers'] if item['code'] == 'FORMULA_MISMATCH')
    assert set(issue['suspect_cells']) == {total, cash}
    assert all(text in issue['message'] for text in ['单体口径', '资产负债表', '货币资金', '资产总计', '相差 5 元'])
    assert not list((tmp_path / 'phase3').rglob('*.xls'))


def make_view_pdf(data, job_id='test'):
    source = data / 'jobs' / job_id / 'source.pdf'
    source.parent.mkdir(parents=True, exist_ok=True)
    with fitz.open() as pdf:
        for _ in range(7):
            pdf.new_page()
        pdf.save(source)


def test_legacy_blocker_is_translated_and_input_rule_is_not_duplicated(tmp_path):
    report, phase1, rules = financial_fixture(tmp_path, rare=False)
    evaluate_report(phase1 / 'financial_report.json', rules, output=tmp_path / 'phase2')
    run = json.loads((tmp_path / 'phase2/run.json').read_text())
    cash = cid(report, '货币资金')
    input_issue = {'rule_id': 'input.PERIOD_AMBIGUOUS', 'status': 'blocked',
                   'description': '报告期金额列未确认', 'suspect_cells': [cash],
                   'metadata': {'scope': 'standalone', 'kind': 'balance_sheet'}}
    run['diagnostics'].append(input_issue)
    (tmp_path / 'phase2/run.json').write_text(json.dumps(run, ensure_ascii=False))
    make_view_pdf(tmp_path)
    result = {'phase1': str(phase1), 'phase2': str(tmp_path / 'phase2'), 'structural_blockers': [input_issue],
              'export_warnings': [{'code': 'MAPPING_AMBIGUOUS', 'scope': 'standalone',
                                   'severity': 'blocking', 'message': "balance_sheet: ['货币资金']"}]}
    before = deepcopy(result)
    view = detail_view({'id': 'test', 'state': 'review', 'result': result}, Settings(data=tmp_path))
    assert result == before  # Rendering cannot modify a published revision.
    assert len(view['structural_blockers']) == 1 and view['diagnostics'] == []
    issue = view['export_warnings'][0]
    assert issue['kind'] == 'balance_sheet' and issue['suspect_cells'] == [cash]
    assert 'balance_sheet:' not in issue['message'] and '货币资金' in issue['message']
    assert '单体口径' in issue['message'] and '资产负债表' in issue['message']


def test_subject_only_review_exports_and_reset_reblocks_without_source_mutation(tmp_path, monkeypatch):
    data = tmp_path / 'data'
    job_id = 'b' * 32
    base = data / 'jobs' / job_id
    base.mkdir(parents=True)
    report, phase1, rules = financial_fixture(base, rare=True)
    original = (phase1 / 'financial_report.json').read_bytes()
    make_view_pdf(data, job_id)
    run = evaluate_report(phase1 / 'financial_report.json', rules, output=base / 'phase2')
    exported = export_reports(base / 'phase2', base / 'phase3')
    assert run['summary']['all_balanced'] and exported['status'] == 'blocked'
    monkeypatch.setattr(Settings, 'rules', property(lambda self: rules))
    app = create_app(Settings(data=data, offline=True), start_worker=False)
    store = app.state.store
    store.create_many([{'id': job_id, 'filename': 'source.pdf', 'pdf_sha256': 'unused', 'config': {}}])
    task = store.claim()
    store.stage(task, 'reconciling', 'test', phase1)
    store.finish(task, {'phase1': str(phase1), 'phase2': str(base / 'phase2'), 'summary': run['summary'],
                        'scopes': ['standalone'], 'export': exported, 'workbooks': [],
                        'export_warnings': exported['blockers']}, 'review')
    with TestClient(app) as client:
        csrf = {'X-CSRF-Token': client.get('/api/session').json()['csrf_token']}
        detail = client.get('/api/jobs/' + job_id).json()
        row = next(row for table in detail['tables'] for row in table['rows'] if row['subject'] == '生僻流动项目')
        assert row['subject_editable']
        identity = row['subject_ids'][0]
        response = client.post(f'/api/jobs/{job_id}/revalidate', headers=csrf,
                               json={'base_revision': 1, 'subject_overrides': [{'row_id': identity, 'value': '其他流动资产'}]})
        assert response.status_code == 202, response.text
        assert client.get(f'/api/jobs/{job_id}/download').status_code == 409
        app.state.worker.execute(store.claim())
        detail = client.get('/api/jobs/' + job_id).json()
        assert detail['job']['state'] == 'balanced' and detail['job']['download_available']
        assert detail['manual_subjects'] == [identity]
        assert client.get(f'/api/jobs/{job_id}/download').status_code == 200
        ledger = json.loads(Path(store.get(job_id)['result']['ledger']).read_text())
        assert ledger['subject_overrides'][0]['value'] == '其他流动资产'
        response = client.post(f'/api/jobs/{job_id}/revalidate', headers=csrf,
                               json={'base_revision': 2, 'reset_subjects': [identity]})
        assert response.status_code == 202, response.text
        app.state.worker.execute(store.claim())
        detail = client.get('/api/jobs/' + job_id).json()
        assert detail['job']['state'] == 'review' and not detail['job']['download_available']
        assert detail['manual_subjects'] == []
        assert any(item['code'] == 'UNMAPPED_AMOUNT' for item in detail['export_warnings'])
    assert (phase1 / 'financial_report.json').read_bytes() == original
