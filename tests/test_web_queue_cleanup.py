"""Queue cleanup owns only temporary task files and waits for active writers."""
import json
import threading

import pytest
import fitz
from fastapi.testclient import TestClient

from src.biff8_writer import sha256
from webapp.cleanup import QueueCleaner
from webapp.app import create_app
from webapp.config import Settings
from webapp.service import SerialWorker
from webapp.store import Conflict, Store


class IdleWorker:
    def __init__(self):
        self.cancel_event = threading.Event()
        self.notifications = 0

    def cancel_current(self):
        self.cancel_event.set()

    def reset_cancellation(self):
        self.cancel_event.clear()

    def notify(self):
        self.notifications += 1


def setup(tmp_path):
    settings = Settings(data=tmp_path / 'data', cache=tmp_path / 'shared-cache',
                        token_file=tmp_path / 'missing-token', offline=True)
    store = Store(settings.data)
    worker = IdleWorker()
    return settings, store, worker, QueueCleaner(settings, store, worker)


def add_job(store, job_id):
    base = store.data / 'jobs' / job_id
    base.mkdir(parents=True)
    source = base / 'source.pdf'
    source.write_bytes(b'test PDF content')
    store.create_many([{'id': job_id, 'filename': job_id + '.pdf',
                        'config': {'page_config': {}}, 'pdf_sha256': sha256(source)}])
    return base


def finish_cleanup(cleaner):
    cleaner.wait(timeout=5)
    state = cleaner.status()
    assert state['status'] != 'clearing', state
    return state


def symlink_or_skip(source, target):
    try:
        target.symlink_to(source, target_is_directory=source.is_dir())
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f'Symbolic links unavailable: {exc}')


def test_clear_removes_completed_queued_orphans_and_all_records_only(tmp_path):
    settings, store, worker, cleaner = setup(tmp_path)
    completed = add_job(store, 'completed')
    task = store.claim()
    external = tmp_path / 'external.pdf'
    external.write_bytes(b'external source must survive')
    settings.cache.mkdir()
    (settings.cache / 'shared.json').write_text('shared cache')
    (completed / 'cache' / 'mineru').mkdir(parents=True)
    (completed / 'cache' / 'mineru' / 'result.json').write_text('task cache')
    # Published evidence may reference shared inputs. Cleanup must never follow
    # those paths, including arbitrary downloadable paths in older records.
    store.finish(task, {'workbooks': [{'path': str(external)}], 'ledger': str(external),
                        'phase1': str(settings.cache)}, 'balanced')
    add_job(store, 'queued')
    (store.data / 'jobs' / 'abandoned-upload').mkdir()
    (store.data / 'jobs' / 'abandoned-upload' / 'partial').write_text('partial')
    observed = []

    def invalidate():
        assert store.list() == []
        with pytest.raises(Conflict):
            with store.mutation_guard():
                pass
        observed.append('invalidated')

    cleaner.on_cleared = invalidate
    started = cleaner.start()
    assert started['status'] == 'clearing'
    assert started['operation_id']
    state = finish_cleanup(cleaner)
    assert state['status'] == 'complete'
    assert (state['deleted_count'], state['total_count'], state['remaining_count']) == (3, 3, 0)
    assert state['errors'] == []
    assert observed == ['invalidated']
    assert not worker.cancel_event.is_set()
    assert list((store.data / 'jobs').iterdir()) == []
    assert external.read_bytes() == b'external source must survive'
    assert (settings.cache / 'shared.json').read_text() == 'shared cache'
    with store.db() as db:
        for table in ('jobs', 'queue', 'events', 'revisions'):
            assert db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == 0


def test_clear_waits_for_upload_lease_and_rejects_new_mutations(tmp_path):
    settings, store, worker, cleaner = setup(tmp_path)
    base = add_job(store, 'existing')
    with store.mutation_guard():
        cleaner.start()
        assert worker.cancel_event.is_set()
        with pytest.raises(Conflict):
            cleaner.start()
        for operation in (store.claim, lambda: store.create_many([]),
                          lambda: store.enqueue('existing', 1, 'retry', {})):
            with pytest.raises(Conflict):
                operation()
        cleaner.wait(timeout=.02)
        assert cleaner.status()['status'] == 'clearing'
        assert (base / 'source.pdf').exists()
        # An upload admitted before clearing may finish filesystem writes while
        # its DB publication is rejected. The post-drain snapshot includes it.
        partial = store.data / 'jobs' / 'late-upload'
        partial.mkdir()
        (partial / 'source.pdf').write_bytes(b'last in-flight upload bytes')
    assert finish_cleanup(cleaner)['deleted_count'] == 2
    with store.mutation_guard():
        pass


@pytest.mark.parametrize('blocked_stage', ['ocr', 'reconciling', 'exporting'])
def test_running_task_stops_before_next_stage_and_files_wait_for_exit(tmp_path, blocked_stage):
    settings, store, _, _ = setup(tmp_path)
    from dataclasses import replace
    settings = replace(settings, ocr_concurrency=1)  # isolate cancellation of one task; parallel cleanup has separate coverage
    base = add_job(store, 'running')
    add_job(store, 'waiting')
    entered, release = threading.Event(), threading.Event()
    calls = []
    cache_paths = []

    def stage(name, output):
        calls.append(name)
        output.mkdir(parents=True, exist_ok=True)
        if name == blocked_stage:
            entered.set()
            assert release.wait(5), 'test did not release the simulated in-flight stage'
            # A native operation or HTTP response can still write before its
            # next cancellation check. The lease protects this write.
            (output / 'last-write.txt').write_text('safe until the stage exits')

    def pipeline(source, output, **kwargs):
        cache_paths.append(kwargs['cache_dir'])
        stage('ocr', output)
        (output / 'financial_report.json').write_text(json.dumps({'logical_statements': []}))
        return {'phase1_structure_pass': True}

    def evaluator(report, rules, *, output, **kwargs):
        stage('reconciling', output)
        return {'summary': {'all_balanced': True}}

    def exporter(source, output, **kwargs):
        stage('exporting', output)
        return {'workbooks': []}

    worker = SerialWorker(settings, store, pipeline=pipeline, evaluator=evaluator, exporter=exporter)
    cleaner = QueueCleaner(settings, store, worker)
    worker.start()
    try:
        assert entered.wait(5), 'worker never reached the selected stage'
        cleaner.start()
        cleaner.wait(timeout=.02)
        assert cleaner.status()['status'] == 'clearing'
        assert (base / 'source.pdf').is_file()
        release.set()
        state = finish_cleanup(cleaner)
        assert state['status'] == 'complete'
        assert state['deleted_count'] == 2
        expected = ['ocr', 'reconciling', 'exporting']
        assert calls == expected[:expected.index(blocked_stage) + 1]
        assert cache_paths == [base / 'cache' / 'mineru']
        assert store.list() == []
        assert list((settings.data / 'jobs').iterdir()) == []
    finally:
        release.set()
        cleaner.wait(timeout=5)
        worker.stop()


def test_partial_file_failure_keeps_retryable_record_and_never_requeues(tmp_path, monkeypatch):
    _, store, _, cleaner = setup(tmp_path)
    failed_dir = add_job(store, 'a-failed')
    task = store.claim()
    store.finish(task, {'workbooks': [{'path': str(failed_dir / 'result.xls')}]}, 'balanced')
    add_job(store, 'z-deleted')
    original = cleaner._remove_task

    def fail_one(root, job_id):
        if job_id == 'a-failed':
            raise PermissionError('test locked file')
        original(root, job_id)

    monkeypatch.setattr(cleaner, '_remove_task', fail_one)
    cleaner.start()
    state = finish_cleanup(cleaner)
    assert state['status'] == 'failed'
    assert (state['deleted_count'], state['remaining_count']) == (1, 1)
    assert state['errors'] == [{'job_id': 'a-failed', 'message': 'test locked file'}]
    remaining = store.get('a-failed')
    assert remaining['state'] == 'failed'
    assert remaining['result'] == {}
    assert not remaining['download_available']
    store.recover()
    assert store.claim() is None
    assert (failed_dir / 'source.pdf').exists()
    monkeypatch.setattr(cleaner, '_remove_task', original)
    cleaner.start()
    assert finish_cleanup(cleaner)['status'] == 'complete'
    assert store.list() == []


def test_database_delete_failure_preserves_record_after_files_deleted(tmp_path, monkeypatch):
    _, store, _, cleaner = setup(tmp_path)
    base = add_job(store, 'job')
    original = store.delete_job
    monkeypatch.setattr(store, 'delete_job', lambda job: (_ for _ in ()).throw(RuntimeError('test database failure')))
    cleaner.start()
    assert finish_cleanup(cleaner)['status'] == 'failed'
    assert not base.exists()
    assert store.get('job')['error']['code'] == 'CLEANUP_FAILED'
    with store.db() as db:
        assert db.execute('SELECT state FROM queue').fetchone()[0] == 'cancelled'
    assert store.claim() is None
    monkeypatch.setattr(store, 'delete_job', original)
    cleaner.start()
    assert finish_cleanup(cleaner)['status'] == 'complete'
    assert store.list() == []


def test_symlink_children_are_removed_without_following_external_target(tmp_path):
    _, store, _, cleaner = setup(tmp_path)
    external = tmp_path / 'external'
    external.mkdir()
    (external / 'keep.txt').write_text('external data')
    normal = add_job(store, 'normal')
    symlink_or_skip(external, normal / 'external-evidence')
    symlink_or_skip(external, store.data / 'jobs' / 'orphan-link')
    store.create_many([{'id': 'linked-job', 'filename': 'linked.pdf', 'config': {}, 'pdf_sha256': 'x'}])
    symlink_or_skip(external, store.data / 'jobs' / 'linked-job')
    cleaner.start()
    assert finish_cleanup(cleaner)['status'] == 'complete'
    assert (external / 'keep.txt').read_text() == 'external data'
    assert list((store.data / 'jobs').iterdir()) == []


def test_symlink_jobs_root_is_rejected_and_all_queued_jobs_stay_stopped(tmp_path):
    _, store, _, cleaner = setup(tmp_path)
    external = tmp_path / 'external'
    external.mkdir()
    (external / 'source.pdf').write_bytes(b'outside')
    symlink_or_skip(external, store.data / 'jobs')
    store.create_many([{'id': 'job', 'filename': 'job.pdf', 'config': {}, 'pdf_sha256': 'x'}])
    cleaner.start()
    state = finish_cleanup(cleaner)
    assert state['status'] == 'failed'
    assert state['remaining_count'] == 1
    assert (external / 'source.pdf').read_bytes() == b'outside'
    assert store.get('job')['error']['code'] == 'CLEANUP_FAILED'
    assert store.claim() is None


@pytest.mark.parametrize('job_id', ['../outside', 'C:outside', '..', 'a\\outside'])
def test_invalid_job_id_cannot_escape_task_root(tmp_path, job_id):
    _, store, _, cleaner = setup(tmp_path)
    external = store.data / 'outside'
    external.mkdir()
    (external / 'keep').write_text('outside')
    store.create_many([{'id': job_id, 'filename': 'job.pdf', 'config': {}, 'pdf_sha256': 'x'}])
    cleaner.start()
    state = finish_cleanup(cleaner)
    assert state['status'] == 'failed'
    assert state['remaining_count'] == 1
    assert (external / 'keep').read_text() == 'outside'
    assert store.claim() is None


def test_thread_start_failure_releases_gate_and_retry_can_succeed(tmp_path, monkeypatch):
    _, store, worker, cleaner = setup(tmp_path)
    add_job(store, 'job')
    with monkeypatch.context() as context:
        context.setattr(threading.Thread, 'start', lambda self: (_ for _ in ()).throw(RuntimeError('cannot start')))
        with pytest.raises(RuntimeError, match='cannot start'):
            cleaner.start()
    assert cleaner.status()['status'] == 'failed'
    assert not worker.cancel_event.is_set()
    cleaner.wait(timeout=.01)  # An unstarted Thread must not be joined.
    with store.mutation_guard():
        pass
    cleaner.start()
    assert finish_cleanup(cleaner)['status'] == 'complete'


def test_callback_failure_is_reported_but_releases_admission_gate(tmp_path):
    _, store, worker, cleaner = setup(tmp_path)
    add_job(store, 'job')
    cleaner.on_cleared = lambda: (_ for _ in ()).throw(RuntimeError('cache unavailable'))
    cleaner.start()
    state = finish_cleanup(cleaner)
    assert state['status'] == 'failed'
    assert state['remaining_count'] == 0
    assert state['errors'] == [{'message': 'cache unavailable'}]
    assert not worker.cancel_event.is_set()
    with store.mutation_guard():
        pass


def test_cleanup_stop_is_persistent_before_any_file_is_removed(tmp_path):
    _, store, _, _ = setup(tmp_path)
    first = add_job(store, 'running')
    add_job(store, 'queued')
    store.claim()
    assert store.prepare_cleanup() == ['running', 'queued']
    # Model a process interruption after the stop transaction but before file
    # deletion. Restart recovery must not automatically restart either job.
    reopened = Store(store.data)
    reopened.recover()
    assert reopened.claim() is None
    assert all(job['state'] == 'failed' for job in reopened.list())
    assert (first / 'source.pdf').is_file()
    with pytest.raises(Conflict, match='清理未完成'):
        reopened.enqueue('running', 1, 'retry', {})


def test_partially_deleted_job_remains_readable_and_rejects_retry(tmp_path):
    settings, _, _, _ = setup(tmp_path)
    app = create_app(settings, start_worker=False)
    store = app.state.store
    folder = add_job(store, 'partial')
    store.prepare_cleanup()
    (folder/'source.pdf').unlink()
    store.cleanup_failed('partial', PermissionError('file busy'))
    with TestClient(app) as client:
        csrf = {'x-csrf-token': client.get('/api/session').json()['csrf_token']}
        detail = client.get('/api/jobs/partial')
        assert detail.status_code == 200
        assert detail.json()['job']['error']['code'] == 'CLEANUP_FAILED'
        assert detail.json()['page_count'] == 0
        assert client.get('/api/jobs/partial/source.pdf').status_code == 404
        assert client.post('/api/jobs/partial/retry',headers=csrf,
                           json={'base_revision':1,'config':{}}).status_code == 409


def pdf_bytes():
    with fitz.open() as pdf:
        pdf.new_page()
        return pdf.tobytes()


def test_clear_api_blocks_task_requests_then_accepts_fresh_upload(tmp_path):
    settings, _, _, _ = setup(tmp_path)
    app = create_app(settings, start_worker=False)
    store, cleaner = app.state.store, app.state.cleaner
    document = pdf_bytes()
    with TestClient(app) as client:
        csrf = {'x-csrf-token': client.get('/api/session').json()['csrf_token']}
        uploaded = client.post('/api/jobs', headers=csrf,
                               files={'files': ('original.pdf', document, 'application/pdf')})
        assert uploaded.status_code == 202
        job_id = uploaded.json()[0]['id']
        task = store.claim()
        workbook = settings.data / 'jobs' / job_id / 'result.xls'
        workbook.write_bytes(b'completed workbook')
        store.finish(task, {'summary': {'all_balanced': True}, 'scopes': ['standalone'],
                            'workbooks': [{'path': str(workbook), 'scope': 'standalone',
                                           'verified': True, 'sha256': sha256(workbook)}]}, 'balanced')
        assert client.get(f'/api/jobs/{job_id}/download').content == b'completed workbook'
        with store.mutation_guard():
            response = client.post('/api/jobs/clear', headers=csrf)
            assert response.status_code == 202
            assert response.json()['status'] == 'clearing'
            assert client.post('/api/jobs/clear', headers=csrf).status_code == 409
            assert client.get('/api/jobs/clear').json()['status'] == 'clearing'
            assert client.get('/api/jobs').status_code == 200
            assert client.get('/api/jobs/page').status_code == 200
            for suffix in ('', '/download', '/source.pdf', '/state'):
                response = client.get(f'/api/jobs/{job_id}{suffix}')
                assert response.status_code == 409, response.text
            for suffix in ('retry', 'revalidate'):
                response = client.post(f'/api/jobs/{job_id}/{suffix}', headers=csrf,
                                       json={'base_revision': 1})
                assert response.status_code == 409, response.text
            response = client.post('/api/jobs', headers=csrf,
                                   files={'files': ('blocked.pdf', document, 'application/pdf')})
            assert response.status_code == 409
            assert workbook.is_file()
        assert finish_cleanup(cleaner)['status'] == 'complete'
        assert client.get('/api/jobs').json() == []
        assert client.get(f'/api/jobs/{job_id}').status_code == 404
        assert client.get(f'/api/jobs/{job_id}/source.pdf').status_code == 404
        new = client.post('/api/jobs', headers=csrf,
                          files={'files': ('new.pdf', document, 'application/pdf')})
        assert new.status_code == 202
        new_id = new.json()[0]['id']
        assert new_id != job_id
        assert client.get(f'/api/jobs/{new_id}/source.pdf').content == document
        assert client.get('/api/jobs/clear').json()['status'] == 'complete'


def test_clear_api_requires_existing_basic_auth_and_csrf(tmp_path):
    settings, _, _, _ = setup(tmp_path)
    settings.username, settings.password = 'reviewer', 'local-test-password'
    app = create_app(settings, start_worker=False)
    base = add_job(app.state.store, 'protected')
    with TestClient(app) as client:
        assert client.get('/api/jobs/clear').status_code == 401
        assert client.post('/api/jobs/clear').status_code == 401
        auth = (settings.username, settings.password)
        csrf = client.get('/api/session', auth=auth).json()['csrf_token']
        assert client.post('/api/jobs/clear', auth=auth).status_code == 403
        assert client.post('/api/jobs/clear', auth=auth, headers={'x-csrf-token': 'wrong'}).status_code == 403
        assert client.post('/api/jobs/clear', auth=auth,
                           headers={'x-csrf-token': csrf, 'origin': 'https://untrusted.example'}).status_code == 403
        assert base.is_dir()
        assert app.state.cleaner.status()['status'] == 'idle'
        response = client.post('/api/jobs/clear', auth=auth, headers={'x-csrf-token': csrf})
        assert response.status_code == 202
        assert finish_cleanup(app.state.cleaner)['status'] == 'complete'
        assert not base.exists()
