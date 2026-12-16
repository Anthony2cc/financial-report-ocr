import json
from pathlib import Path
from types import SimpleNamespace

from webapp.review import ReviewRequest, validate_request
from webapp.service import SerialWorker
from webapp.store import Store


def test_revalidation_accepts_edits_without_reviewer_or_confirmation():
    request = ReviewRequest(
        base_revision=4,
        edits=[{'cell_id': 'cell-1', 'value': '125'}],
    )
    detail = {
        'page_count': 3,
        'tables': [{'rows': [{'cells': {'current': {'id': 'cell-1', 'editable': True}}}]}],
    }

    payload = validate_request(request, detail)

    assert payload['reviewer'] == ''
    assert payload['reason'] == ''
    assert payload['confirmed_source'] is False
    assert payload['edits'] == [{'cell_id': 'cell-1', 'value': '125'}]


def _worker(tmp_path, *, balanced):
    data = tmp_path / 'data'
    phase1 = data / 'jobs' / 'job-1' / 'phase1'
    phase1.mkdir(parents=True)
    (phase1 / 'financial_report.json').write_text(json.dumps({
        'logical_statements': [{'scope': 'consolidated'}],
    }), encoding='utf-8')
    settings = SimpleNamespace(data=data, rules=tmp_path / 'rules', template=tmp_path / 'template.xls')

    class FakeStore:
        def __init__(self):
            self.finished = None
            self.stages = []

        def get(self, _job_id):
            return {'id': 'job-1', 'filename': 'report.pdf', 'result': {}, 'phase1_path': None}

        def stage(self, _task, state, progress, _phase1=None):
            self.stages.append((state, progress))

        def finish(self, _task, result, state, error=None):
            self.finished = (result, state, error)

    store = FakeStore()
    export_calls = []

    def evaluator(_report, _rules, *, output, source_review=None):
        Path(output).mkdir(parents=True, exist_ok=True)
        return {'summary': {'all_balanced': balanced, 'admission_rejected': False,
                            'scopes': {'consolidated': {'all_balanced': balanced}}}}

    def exporter(*_args, **_kwargs):
        export_calls.append(True)
        return {'workbooks': [{'scope': 'consolidated', 'path': 'report.xls', 'sha256': 'digest',
                              'verified': True}] if balanced else [],
                'status': 'exported' if balanced else 'blocked',
                'scopes': {'consolidated': 'exported' if balanced else 'review'},
                'blockers': [] if balanced else [{'code': 'RECONCILIATION_UNBALANCED', 'severity': 'blocking'}]}

    worker = SerialWorker(settings, store, evaluator=evaluator, exporter=exporter)
    task = {'job_id': 'job-1', 'revision': 1, 'attempt': 1, 'kind': 'initial'}
    prepared = {
        'phase1': phase1,
        'summary': {'phase1_structure_pass': True},
    }
    return worker, store, export_calls, task, prepared


def test_unbalanced_revision_builds_mapping_diagnostics_without_workbook(tmp_path):
    worker, store, export_calls, task, prepared = _worker(tmp_path, balanced=False)

    worker._execute(task, prepared)

    result, state, error = store.finished
    assert state == 'review'
    assert error is None
    assert result['workbooks'] == []
    assert result['summary']['all_balanced'] is False
    assert export_calls == [True]
    assert any(stage == 'exporting' for stage, _ in store.stages)


def test_successful_revalidation_exports_and_becomes_downloadable(tmp_path):
    worker, store, export_calls, task, prepared = _worker(tmp_path, balanced=True)

    worker._execute(task, prepared)

    result, state, error = store.finished
    assert state == 'balanced'
    assert error is None
    assert result['summary']['all_balanced'] is True
    assert result['workbooks']
    assert export_calls == [True]
    assert any(stage == 'exporting' for stage, _ in store.stages)


def test_balanced_validation_without_workbook_reports_export_failure(tmp_path):
    worker, store, _export_calls, task, prepared = _worker(tmp_path, balanced=True)
    worker.exporter = lambda *_args, **_kwargs: {'workbooks': [], 'blockers': [
        {'code': 'EXPORT_BLOCKED', 'message': '模板校验失败', 'severity': 'blocking'},
    ]}

    worker._execute(task, prepared)

    result, state, error = store.finished
    assert state == 'review'
    assert error is None
    assert result['export_warnings'][0]['code'] == 'EXPORT_BLOCKED'
    assert result['summary']['all_balanced'] is True


def test_only_balanced_current_revision_is_downloadable(tmp_path):
    store = Store(tmp_path / 'store')
    common = {
        'config': '{}',
        'error': None,
        'revision': 7,
        'requested_revision': 7,
    }

    failed = store.decode({
        **common,
        'state': 'review',
        'result': json.dumps({'summary': {'all_balanced': False}, 'workbooks': [{'path': 'report.xls'}]}),
    })
    passed = store.decode({
        **common,
        'state': 'balanced',
        'result': json.dumps({'summary': {'all_balanced': True}, 'scopes': ['consolidated'],
                              'workbooks': [{'path': 'report.xls', 'scope': 'consolidated', 'verified': True}]}),
    })
    stale = store.decode({
        **common,
        'state': 'balanced',
        'requested_revision': 8,
        'result': json.dumps({'summary': {'all_balanced': True}, 'scopes': ['consolidated'],
                              'workbooks': [{'path': 'report.xls', 'scope': 'consolidated', 'verified': True}]}),
    })

    assert not failed['download_available']
    assert passed['download_available']
    assert not stale['download_available']
