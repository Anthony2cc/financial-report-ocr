"""Agent protocol and immutable review revisions with real phase-two/three processing."""
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import shutil
from types import SimpleNamespace
from uuid import UUID

import fitz
import pytest

import bootstrap
from scripts import agent_runner
from src import pipeline, xls_validation
from src.biff8_writer import TEMPLATE_SHA256
from src.file_lock import FileLock
from src.logical_tables import assemble_logical_tables
from src.mineru_client import MinerUClient
from src.schema import AmountUnit, Scope
from test_practical_delivery import cid, fixture as financial_fixture
from webapp.app import UploadConfig


ROOT = Path(__file__).resolve().parents[1]


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def forbid_ocr(*args, **kwargs):
    pytest.fail('Unexpected MinerU client or phase-one call')


@pytest.fixture
def cli(tmp_path, monkeypatch, capsys):
    root = tmp_path / '应用 目录'
    root.mkdir()
    report, _, _ = financial_fixture(root, rare=False, phantom=True, unit=AmountUnit.UNKNOWN)
    shutil.copyfile(ROOT / '报表模板.xls', root / '报表模板.xls')
    for fragment in report.statements:
        fragment.original_pdf_pages = [2]
        for row in fragment.rows:
            for cell in row.cells:
                cell.source.original_pdf_page_no = 2
    assemble_logical_tables(report)
    pdf = tmp_path / '原始 报表.pdf'
    with fitz.open() as document:
        for number in range(1, 14):
            document.new_page(width=144, height=144).insert_text((10, 30), f'Page {number}')
        document.save(pdf)
    calls = []

    def recognize(pdf_path, output_dir, **options):
        calls.append((pdf_path, output_dir, options))
        print('识别进度')
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / 'financial_report.json').write_text(report.model_dump_json(), encoding='utf-8')
        summary = {'phase1_structure_pass': True, 'original_pages': 13, 'mineru_cache_hit': True}
        (output_dir / 'run_summary.json').write_text(json.dumps(summary), encoding='utf-8')
        return summary

    def invoke(*args, status='ok'):
        code = agent_runner.main(list(map(str, args)))
        captured = capsys.readouterr()
        assert len(captured.out.splitlines()) == 1, captured.out
        result = json.loads(captured.out)
        assert result['schema'] == 'financial_ocr.agent.v1'
        assert result['status'] == status, result
        assert code == {'error': 1, 'review': 2}.get(status, 0)
        assert 'agent-test-private-token' not in captured.out + captured.err
        if args[0] == 'run' and calls:
            assert '识别进度' in captured.err
        return result

    def retry(job_id, revision, payload, *, pages=False, status='error', output=None):
        request = tmp_path / '复核 意见.json'
        if not pages:
            payload = {'schema': 'agent_review_request_v1', 'base_revision': revision, **payload}
        request.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8-sig')
        extra = ['--output', output] if output else []
        return invoke('retry', '--job', job_id, '--base-revision', revision,
                      '--page-config' if pages else '--overlay', request.name, '--offline', *extra, status=status)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(agent_runner, 'APP_ROOT', root)
    monkeypatch.setattr(MinerUClient, '__init__', forbid_ocr)
    monkeypatch.setattr(pipeline, 'run_pipeline', recognize)
    for name in ('MINERU_API_TOKEN', 'MINERU_TOKEN', 'FINANCIAL_TOKEN_FILE', 'FINANCIAL_DATA_DIR'):
        monkeypatch.delenv(name, raising=False)
    return SimpleNamespace(root=root, jobs=root / 'output/agent/jobs', pdf=pdf, calls=calls,
                           report=report, cell=cid(report, '幻觉金额'), invoke=invoke, retry=retry)


@pytest.fixture
def review_job(cli):
    result = cli.invoke('run', '--pdf', cli.pdf.name, '--offline', status='review')['jobs'][0]
    assert result['status'] == 'review' and result['revision'] == 1
    assert result['deliverables'] == [] and result['summary']['all_balanced'] is False
    assert 1 <= len(result['issues']) <= 5
    return cli.jobs / result['job_id']


def test_check_is_local_and_redacted_and_rejects_unofficial_template(cli, monkeypatch):
    monkeypatch.setenv('MINERU_API_TOKEN', 'agent-test-private-token')
    assert not cli.invoke('check', '--no-install', status='review')['venv']['healthy']
    python = bootstrap.venv_python(cli.root)
    python.parent.mkdir(parents=True)
    python.touch()
    monkeypatch.setattr(bootstrap, '_check_imports', lambda interpreter, extras: interpreter == python and extras == 'web')
    response = cli.invoke('check', '--no-install')
    assert response['venv']['healthy']
    assert response['mineru'] == {'configured': True, 'source': 'env'}
    assert response['template']['sha256'] == TEMPLATE_SHA256
    assert response['template']['sha256_ok'] and response['template']['formula_count'] == 26
    assert response['rules']['ok'] and not cli.calls
    (cli.root / '报表模板.xls').write_bytes(b'not the template')
    (cli.root / 'rules/glyph_rules.json').write_text('{', encoding='utf-8')
    failed = cli.invoke('check', status='review')
    assert not failed['template']['sha256_ok'] and not failed['rules']['ok']


def test_protocol_still_emits_one_safe_json_if_credential_lookup_fails(cli, monkeypatch):
    def broken_config(root):
        raise RuntimeError('agent-test-private-token')

    monkeypatch.setattr(agent_runner, 'resolve_mineru_credential', broken_config)
    assert cli.invoke('check', '--no-install', status='error')['error']['code'] == 'CREDENTIAL_CONFIG_ERROR'


@pytest.mark.parametrize('bad', [float('nan'), '\udcff'])
def test_protocol_rejects_unencodable_response_without_a_traceback(cli, monkeypatch, bad):
    monkeypatch.setattr(agent_runner, '_check', lambda args, root: {'status': 'ok', 'bad': bad})
    assert cli.invoke('check', status='error')['error']['code'] == 'INVALID_RESPONSE'


@pytest.mark.parametrize('flag', ['--template', '--rules', '--mapping'])
def test_arbitrary_financial_overrides_are_rejected_as_json(cli, flag):
    response = cli.invoke('run', '--pdf', cli.pdf, flag, 'other', status='error')
    assert response['error']['code'] == 'INVALID_ARGUMENTS' and not cli.calls


def test_batch_failure_isolated_and_defaults_match_web_upload(cli):
    batch = cli.invoke('run', '--pdf', 'missing.pdf', '--pdf', cli.pdf.name, '--pdf', cli.pdf,
                       '--offline', '--output', '交付', status='review')
    failed, first, second = batch['jobs']
    assert failed['error']['code'] == 'PDF_INVALID'
    assert first['job_id'] != second['job_id'] and len(cli.calls) == 2
    for result, (source, generation, options) in zip((first, second), cli.calls):
        job = cli.jobs / result['job_id']
        assert UUID(job.name).hex == job.name
        assert Path(result['source_pdf']) == cli.pdf
        assert source == job / 'source.pdf' and source.read_bytes() == cli.pdf.read_bytes()
        assert generation == job / 'phase1/gen_001'
        assert options['page_config'] == UploadConfig().engine_config(13)
        assert options['offline'] is True and options['token'] is None
        assert options['cache_dir'] == cli.root / 'cache/mineru'
        assert (job / 'revisions/0001/phase2/run.json').is_file()
        assert (job / 'revisions/0001/phase3/export_summary.json').is_file()
        assert not list((job / 'published').glob('*.xls'))
    assert not list(Path('交付').glob('*.xls'))


def test_unresolvable_pdf_path_isolated_before_batch_processing(cli, monkeypatch):
    absolute = agent_runner._absolute

    def resolve(value):
        if value == 'bad.pdf':
            raise RuntimeError('Cannot resolve path')
        return absolute(value)

    monkeypatch.setattr(agent_runner, '_absolute', resolve)
    batch = cli.invoke('run', '--pdf', 'bad.pdf', '--pdf', cli.pdf.name, '--offline', status='review')
    failed, processed = batch['jobs']
    assert failed['source_pdf'] == 'bad.pdf' and failed['error']['code'] == 'PDF_INVALID'
    assert not failed['deliverables'] and failed['job_id'] is None
    assert processed['source_pdf'] == str(cli.pdf) and processed['job_id'] and len(cli.calls) == 1


def test_issues_keep_distinct_missing_table_reasons_and_hide_prior_amounts():
    from src.export_diagnostics import export_issue

    missing = {'rule_id': 'input.EXPECTED_TABLE_MISSING', 'description': '结构待人工确认'}
    reasons = ['母公司口径 · 利润表', '母公司口径 · 现金流量表']
    issues = [agent_runner._issue(dict(missing, reason=reason)) for reason in reasons]
    assert [item['message'] for item in issues] == reasons
    assert issues[0]['issue_id'] != issues[1]['issue_id']
    period = export_issue('PERIOD_MISSING', '未识别本期列', kind='balance_sheet', sources=[{
        'cell_id': 'prior-cell', 'page': 3, 'subject': '资产总计', 'value': '123.45', 'unit': '元'}])
    assert '123.45' in period['message']
    issue = agent_runner._public_issue(agent_runner._issue(period))
    assert issue['kind'] == 'balance_sheet' and issue['pages'] == [3]
    assert '报告期' in issue['message'] and '123.45' not in json.dumps(issue)


def test_inspect_render_and_overlay_verify_without_ocr_or_key(cli, review_job, monkeypatch):
    identifier = review_job.name
    snapshot = review_job / 'phase1/gen_001/financial_report.json'
    original = snapshot.read_bytes()
    cli.pdf.unlink()
    monkeypatch.setattr(pipeline, 'run_pipeline', forbid_ocr)
    issues = cli.invoke('inspect', '--job', identifier, '--limit', 1)['diagnostics']
    assert len(issues) == 1
    issue = issues[0]
    assert {'issue_id', 'code', 'scope', 'kind', 'pages', 'difference_yuan', 'next_action'} <= issue.keys()
    assert issue['pages'] == [2] and Decimal(issue['difference_yuan']) == 9
    detail = cli.invoke('inspect', '--job', identifier, '--issue', issue['issue_id'])
    assert 'financial_report' not in detail and detail['unit_defaulted']
    assert all(row['period_role'] == 'current' for row in detail['rows'])
    row = next(row for row in detail['rows'] if row['cell_id'] == cli.cell)
    assert row['subject'] == '幻觉金额' and row['row_id'] and row['column_label']
    assert row['raw_text'] == row['source_value'] == row['effective_value_yuan'] == '9'
    assert row['source_unit'] == '元' and row['unit_multiplier'] == '1' and row['unit_defaulted']
    assert row['amount_editable'] and row['subject_editable'] and 'edit_amount' in row['allowed_actions']
    assert [Decimal(row[key]) for key in ('expected_yuan', 'actual_yuan', 'difference_yuan')] == [24, 15, 9]
    assert row['original_pdf_page_no'] == 2
    pages = cli.invoke('render-pages', '--job', identifier, '--pages', '2,4-5')['pages']
    assert [item['page'] for item in pages] == [2, 4, 5]
    for item in pages:
        image = Path(item['path'])
        assert image.is_absolute() and image.parent == review_job / 'evidence'
        assert item['dpi'] == 180 and image.read_bytes().startswith(b'\x89PNG')
        assert item['sha256'] == hashlib.sha256(image.read_bytes()).hexdigest()
    evidence = [{'issue_id': issue['issue_id'], 'page': 2, 'sha256': pages[0]['sha256']}]
    payload = {'edits': [{'cell_id': row['cell_id'], 'value': ''}], 'evidence': evidence,
               'reason': '原 PDF 第 2 页该格空白'}
    result = cli.retry(identifier, 1, payload, status='verified', output='交付 成果')
    assert result['revision'] == 2 and result['gate']['passed']
    assert len(result['deliverables']) == 1 and len(cli.calls) == 1
    book = result['deliverables'][0]
    assert book['formula_total'] == 26 and book['formula_disclosed'] == book['formula_exact_zero'] == 8
    assert book['formula_not_disclosed'] == 18 and book['formula_tokens_preserved'] and book['integrity_pass']
    external, published = Path(book['path']), Path(book['published_path'])
    assert external.parent == Path.cwd() / '交付 成果' and published.parent == review_job / 'published'
    assert external.read_bytes() == published.read_bytes()
    assert hashlib.sha256(external.read_bytes()).hexdigest() == book['sha256']
    assert snapshot.read_bytes() == original and not (review_job / 'phase1/gen_002').exists()
    manifest = read_json(review_job / 'manifest.json')
    ledger = read_json(Path(manifest['current_ledger']))
    assert ledger['format'] == 'user_review_overlay_v1'
    fact = ledger['facts'][0]
    assert fact['original_raw_text'] == fact['original_value_yuan'] == '9'
    assert fact['original_pdf_page_no'] == 2 and fact['value_source_unit'] == ''
    assert fact['review_origin'] == 'agent_visual_review' and fact['reviewed_at'] and fact['evidence'] == evidence
    assert ledger['web_review']['review_origin'] == 'agent_visual_review'
    revised = cli.invoke('inspect', '--job', identifier, '--limit', 100)
    cleared = next(item for item in revised['rows'] if item['cell_id'] == cli.cell)
    assert cleared['raw_text'] == cleared['source_value'] == '9' and cleared['effective_value_yuan'] is None
    assert cli.retry(identifier, 2, payload)['error']['code'] == 'NO_CHANGES'
    assert cli.retry(identifier, 1, payload)['error']['code'] == 'REVISION_CONFLICT'
    assert not (review_job / 'revisions/0003').exists()


def test_render_and_inspect_reject_invalid_bounds_and_identifiers(cli, review_job):
    for pages, dpi in [('1-13', 72), ('1', 71), ('1', 301), ('14', 180), ('0', 180)]:
        cli.invoke('render-pages', '--job', review_job.name, '--pages', pages, '--dpi', dpi, status='error')
    assert not list((review_job / 'evidence').iterdir())
    assert cli.invoke('inspect', '--job', '../other', status='error')['error']['code'] == 'INVALID_JOB_ID'
    assert cli.invoke('inspect', '--job', review_job.name, '--issue', 'unknown',
                      status='error')['error']['code'] == 'ISSUE_NOT_FOUND'


def test_overlay_rejects_invalid_or_readonly_edits_without_spending_budget(cli, review_job):
    edit = {'cell_id': cli.cell, 'value': ''}
    for request in [
        {'schema': 'unknown', 'edits': [edit]},
        {'edits': [{'cell_id': cli.cell, 'value': '1,126,425,889,68'}]},
        {'edits': [{'cell_id': cid(cli.report, '幻觉金额', 'prior'), 'value': '12'}]},
        {'edits': [edit, edit]}, {'edits': [edit], 'reset_cells': [cli.cell]},
        {'metadata': [{'field': 'audit_date', 'value': '2025-02-30'}]},
        {'metadata': [{'field': 'audit_date', 'value': '2025-02-28', 'original_pdf_page_no': 14}]},
        {'subject_overrides': [{'row_id': '["unknown",1]', 'value': '货币资金'}]},
        {'edits': [edit], 'evidence': [{'page': 14}]},
    ]:
        assert cli.retry(review_job.name, 1, request)['error']['code']
    no_change = cli.retry(review_job.name, 1, {'edits': [{'cell_id': cli.cell, 'value': '9.00'}]})
    assert no_change['error']['code'] == 'NO_CHANGES'
    manifest = read_json(review_job / 'manifest.json')
    assert manifest['overlay_retries'] == 0 and manifest['revision'] == 1
    assert not (review_job / 'revisions/0002').exists() and len(cli.calls) == 1


def test_confirmed_blank_can_resolve_an_unparseable_amount(cli):
    phantom = next(row for row in cli.report.statements[0].rows if row.subject_raw == '幻觉金额')
    phantom.cells[0].raw_text = '???'
    phantom.cells[0].value = None
    phantom.cells[0].missing_reason = 'unparseable'
    assemble_logical_tables(cli.report)
    job = cli.invoke('run', '--pdf', cli.pdf, '--offline', status='review')['jobs'][0]
    payload = {'edits': [{'cell_id': cli.cell, 'value': ''}]}
    revised = cli.retry(job['job_id'], 1, payload, status='verified')
    assert revised['revision'] == 2
    assert cli.retry(job['job_id'], 2, payload)['error']['code'] == 'NO_CHANGES'


def test_retry_lock_and_source_integrity_fail_closed(cli, review_job):
    edit = {'edits': [{'cell_id': cli.cell, 'value': ''}]}
    with FileLock(review_job / '.lock'):
        assert cli.retry(review_job.name, 1, edit)['error']['code'] == 'JOB_BUSY'
    path = review_job / 'phase1/gen_001/financial_report.json'
    path.write_bytes(path.read_bytes() + b' ')
    for payload, pages in [(edit, False), ({'main_pages': {'auto': '2-4'}}, True)]:
        error = cli.retry(review_job.name, 1, payload, pages=pages)['error']
        assert error['code'] == 'PHASE1_INTEGRITY_FAILED'
    (review_job / 'source.pdf').write_bytes(b'unexpected PDF')
    assert cli.retry(review_job.name, 1, edit)['error']['code'] == 'SOURCE_INTEGRITY_FAILED'
    assert len(cli.calls) == 1 and not (review_job / 'revisions/0002').exists()


def test_page_config_replaces_phase_one_resets_ledger_and_obeys_budget(cli, review_job):
    identifier = review_job.name
    edit = {'edits': [{'cell_id': cli.cell, 'value': ''}]}
    cli.retry(identifier, 1, edit, status='verified')
    first = read_json(review_job / 'manifest.json')
    old_ledger = Path(first['current_ledger'])
    assert old_ledger.is_file() and len(cli.calls) == 1
    assert cli.retry(identifier, 2, {}, pages=True)['error']['code'] == 'NO_CHANGES'
    cli.retry(identifier, 2, {'main_pages': {'auto': '2-14'}}, pages=True)
    config = {'primary_scope': 'single', 'main_pages': {'single': '2-4'}}
    result = cli.retry(identifier, 2, config, pages=True, status='review')
    assert result['revision'] == 3 and result['deliverables'] == []
    assert cli.calls[-1][2]['page_config'] == UploadConfig.model_validate(config).engine_config(13)
    manifest = read_json(review_job / 'manifest.json')
    assert manifest['generation'] == 2 and manifest['current_ledger'] is None
    assert manifest['overlay_retries'] == manifest['page_retries'] == 1 and old_ledger.is_file()
    assert len(manifest['phase1_generations']) == 2 and (review_job / 'phase1/gen_002').is_dir()
    assert read_json(review_job / 'revisions/0003/phase2/run.json')['source_review']['facts'] == []
    equivalent = {'primary_scope': 'single', 'main_pages': {'single': '2,3,4'}}
    assert cli.retry(identifier, 3, equivalent, pages=True)['error']['code'] == 'NO_CHANGES'
    cli.retry(identifier, 3, {'main_pages': {'auto': '3-5'}}, pages=True, status='review')
    assert cli.retry(identifier, 4, config, pages=True)['error']['code'] == 'PAGE_CONFIG_LIMIT'
    assert len(cli.calls) == 3 and not (review_job / 'phase1/gen_004').exists()


def test_overlay_merges_and_resets_without_exceeding_three_retries(cli, review_job):
    identifier = review_job.name
    edit = {'edits': [{'cell_id': cli.cell, 'value': ''}]}
    cli.retry(identifier, 1, edit, status='verified')
    metadata = {'metadata': [{'field': 'audit_date', 'value': '2025-02-28', 'original_pdf_page_no': 1}]}
    cli.retry(identifier, 2, metadata, status='verified')
    merged = read_json(Path(read_json(review_job / 'manifest.json')['current_ledger']))
    assert merged['facts'][0]['cell_id'] == cli.cell and merged['facts'][0]['base_revision'] == 1
    assert merged['metadata_overrides'][0]['review_origin'] == 'agent_visual_review'
    cli.retry(identifier, 3, {'reset_cells': [cli.cell]}, status='review')
    assert cli.retry(identifier, 4, edit)['error']['code'] == 'OVERLAY_LIMIT'
    assert len(cli.calls) == 1 and not (review_job / 'revisions/0005').exists()


def test_failed_valid_overlay_spends_budget_without_replacing_revision(cli, review_job, monkeypatch):
    attempts = []

    def fail_evaluation(report, rules, **options):
        attempts.append(options['source_review'])
        raise RuntimeError('evaluation failed')

    monkeypatch.setattr('scripts.self_evolve.evaluate_report', fail_evaluation)
    payload = {'edits': [{'cell_id': cli.cell, 'value': ''}]}
    for count in (1, 2, 3):
        assert cli.retry(review_job.name, 1, payload)['error']['code'] == 'RuntimeError'
        manifest = read_json(review_job / 'manifest.json')
        assert manifest['overlay_retries'] == count and manifest['revision'] == 1
        assert manifest['current_ledger'] is None and not (review_job / 'revisions/0002').exists()
    assert cli.retry(review_job.name, 1, payload)['error']['code'] == 'OVERLAY_LIMIT'
    assert len(attempts) == 3 and len(cli.calls) == 1


def test_failed_recognition_spends_page_budget_without_replacing_snapshot(cli, review_job, monkeypatch):
    attempted = []

    def fail_recognition(pdf, output, **options):
        attempted.append(options['page_config'])
        raise RuntimeError('agent-test-private-token')

    monkeypatch.setenv('MINERU_API_TOKEN', 'agent-test-private-token')
    monkeypatch.setattr(pipeline, 'run_pipeline', fail_recognition)
    config = {'main_pages': {'auto': '2-4'}}
    for count in (1, 2):
        result = cli.retry(review_job.name, 1, config, pages=True)
        assert result['error']['code'] != 'PAGE_CONFIG_LIMIT'
        manifest = read_json(review_job / 'manifest.json')
        assert manifest['page_retries'] == count and manifest['revision'] == manifest['generation'] == 1
        assert not (review_job / 'revisions/0002').exists()
    assert cli.retry(review_job.name, 1, config, pages=True)['error']['code'] == 'PAGE_CONFIG_LIMIT'
    assert len(attempted) == 2


@pytest.mark.parametrize('deviation', ['formula', 'supplement', 'tokens', 'missing_scope'])
def test_strict_gate_rejects_subcent_differences_or_incomplete_delivery(cli, monkeypatch, deviation):
    original = xls_validation.validate_workbook

    def read_back(template, workbook, plan):
        result = original(template, workbook, plan)
        if Path(workbook).name != '.pending.xls':
            if deviation == 'formula':
                disclosed = next(item for item in result['formula_comparisons'] if item['source_yuan'] is not None)
                disclosed['difference_yuan'] = '0.001'
            elif deviation == 'supplement':
                result['supplement_checks'] = [{'status': 'match', 'difference_yuan': '-0.001'}]
            elif deviation == 'tokens':
                result['formula_tokens_preserved'] = False
        return result

    monkeypatch.setattr(xls_validation, 'validate_workbook', read_back)
    if deviation == 'missing_scope':
        cli.report.expected_scopes = [Scope.STANDALONE, Scope.PARENT]
    phantom = next(row for row in cli.report.statements[0].rows if row.subject_raw == '幻觉金额')
    phantom.cells[0].raw_text = ''
    phantom.cells[0].value = None
    phantom.cells[0].missing_reason = 'blank'
    assemble_logical_tables(cli.report)
    result = cli.invoke('run', '--pdf', cli.pdf, '--offline', '--output', '交付', status='review')['jobs'][0]
    assert result['gate']['all_balanced'] is True and not result['gate']['passed']
    assert result['gate']['exported_scopes'] == ['standalone']
    assert result['deliverables'] == [] and not list(Path('交付').glob('*.xls'))
    assert not list((cli.jobs / result['job_id'] / 'published').glob('*.xls'))
