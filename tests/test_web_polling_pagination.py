from pathlib import Path
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from webapp.app import create_app
from webapp.config import Settings
from webapp.store import Store, Conflict
from webapp import views


def entries(count):
    return [{'id': f'{i:032x}', 'filename': f'report-{i}.pdf', 'pdf_sha256': 'x',
             'config': {'ui': {}, 'page_config': {}}} for i in range(count)]


def test_cursor_pages_are_stable_with_ties_new_jobs_and_search(tmp_path):
    store = Store(tmp_path)
    store.create_many(entries(7))
    with store.db() as db:
        db.execute("UPDATE jobs SET created_at='2026-01-01'")
    first = store.page(limit=3)
    assert [j['id'] for j in first['jobs']] == [f'{i:032x}' for i in (6, 5, 4)]
    store.create_many([{'id': 'new', 'filename': 'new.pdf', 'pdf_sha256': 'x', 'config': {}}])
    second = store.page(limit=3, cursor=first['next_cursor'])
    third = store.page(limit=3, cursor=second['next_cursor'])
    assert [j['id'] for j in second['jobs'] + third['jobs']] == [f'{i:032x}' for i in (3, 2, 1, 0)]
    assert third['next_cursor'] is None
    assert first['counts'] == {'total': 7, 'active': 7, 'staged': 0, 'review': 0, 'failed': 0}
    assert [j['filename'] for j in store.page(query='report-2')['jobs']] == ['report-2.pdf']
    assert store.page(query='%')['jobs'] == []  # Search is literal, not SQL LIKE.
    for cursor in ('not-a-cursor', 'W10=', 'x' * 1025):
        with pytest.raises(ValueError):
            store.page(cursor=cursor)


def test_queue_indexes_keep_fifo_and_revision_conflicts(tmp_path):
    store = Store(tmp_path)
    store.create_many(entries(3))
    assert [store.claim()['job_id'] for _ in range(3)] == [f'{i:032x}' for i in range(3)]
    assert store.claim() is None
    with store.db() as db:
        plan = str([tuple(r) for r in db.execute("EXPLAIN QUERY PLAN SELECT * FROM queue WHERE state='queued' ORDER BY seq LIMIT 1")])
    assert 'queue_state_seq' in plan
    with pytest.raises(Conflict):
        store.enqueue(f'{0:032x}', 1, 'review', {})


def test_detail_state_is_lightweight_and_published_content_invalidates(tmp_path, monkeypatch):
    settings = Settings(data=tmp_path, cache=tmp_path / 'cache')
    worker = lambda *args: SimpleNamespace(notify=lambda: None)
    app = create_app(settings, start_worker=False, worker_factory=worker)
    store = app.state.store
    store.create_many(entries(1))
    job_id = f'{0:032x}'
    task = store.claim()
    calls = []
    def projection(job, settings):
        calls.append(job['revision'])
        return {'job': job, 'tables': [{'revision': job['revision']}], 'summary': {}, 'manual_cells': []}
    monkeypatch.setattr(views, 'detail_view', projection)
    phase1 = tmp_path / 'phase1'
    phase1.mkdir()
    with TestClient(app) as client:
        first = client.get(f'/api/jobs/{job_id}').json()
        assert len(calls) == 1
        cursor = first['event_cursor']
        store.stage(task, 'ocr', 'OCR progress', phase1)
        state = client.get(f'/api/jobs/{job_id}/state?after_event={cursor}').json()
        assert state['job']['progress'] == 'OCR progress'
        assert len(state['events']) == 1
        assert 'tables' not in state
        assert len(calls) == 1
        # Initial files becoming available changes content even before finish.
        version_before = state['content_version']
        (phase1 / 'financial_report.json').write_text('{}')
        available = client.get(f'/api/jobs/{job_id}/state?after_event={state["event_cursor"]}').json()
        assert available['content_version'] != version_before
        assert available['events'] == []
        assert len(calls) == 1
        store.finish(task, {'phase1': str(phase1), 'workbooks': [], 'summary': {}}, 'failed',
                     {'code': 'TEST_FAILURE', 'message': 'failed'})
        failure = client.get(f'/api/jobs/{job_id}/state').json()
        assert failure['job']['error']['code'] == 'TEST_FAILURE'
        assert failure['content_version'] != available['content_version']
        completed = client.get(f'/api/jobs/{job_id}').json()
        repeated = client.get(f'/api/jobs/{job_id}').json()
        assert completed == repeated
        assert len(calls) == 2
        # Enqueue only changes status/requested revision; old published content
        # can be reused while the optimistic concurrency revision stays fresh.
        store.enqueue(job_id, 1, 'review', {})
        queued = client.get(f'/api/jobs/{job_id}/state').json()
        assert queued['job']['requested_revision'] == 2
        assert queued['content_version'] != completed['content_version']
        assert client.get(f'/api/jobs/{job_id}').json()['job']['state'] == 'queued'
        assert len(calls) == 3
        with pytest.raises(Conflict):
            store.enqueue(job_id, 1, 'review', {})
        page = client.get('/api/jobs/page?limit=1').json()
        assert page['jobs'][0]['id'] == job_id
        assert client.get('/api/jobs/page?limit=0').status_code == 422


def test_job_page_filters_status_and_counts_failed_jobs(tmp_path):
    settings = Settings(data=tmp_path, cache=tmp_path / 'cache')
    app = create_app(settings, start_worker=False)
    store = app.state.store
    store.create_many(entries(6), staged=True)
    states = {
        '00000000000000000000000000000000': ('staged', None),
        '00000000000000000000000000000001': ('queued', None),
        '00000000000000000000000000000002': ('ocr', None),
        '00000000000000000000000000000003': ('review', None),
        '00000000000000000000000000000004': ('failed', {'code': 'TEST_FAILURE'}),
        '00000000000000000000000000000005': ('failed', {'code': 'CLEANUP_FAILED'}),
    }
    with store.db() as db:
        for job_id, (state, error) in states.items():
            db.execute('UPDATE jobs SET state=?,error=? WHERE id=?',
                       (state, json.dumps(error, separators=(',', ':')) if error else None, job_id))

    with TestClient(app) as client:
        page = client.get('/api/jobs/page?status=failed').json()
        assert {job['state'] for job in page['jobs']} == {'failed'}
        assert len(page['jobs']) == 2
        assert page['counts'] == {'total': 6, 'active': 2, 'staged': 1, 'review': 1, 'failed': 2}
        assert all(job['config']['page_config'] == {} for job in page['jobs'])
        active = client.get('/api/jobs/page?status=active').json()
        assert {job['state'] for job in active['jobs']} == {'queued', 'ocr'}
        assert len(client.get('/api/jobs/page?status=staged').json()['jobs']) == 1
        assert len(client.get('/api/jobs/page?status=review').json()['jobs']) == 1
        assert len(client.get('/api/jobs/page?status=all').json()['jobs']) == 6
        assert client.get('/api/jobs/page?status=unknown').status_code == 422

def test_detail_cache_is_bounded_and_file_replacement_invalidates(tmp_path, monkeypatch):
    settings = Settings(data=tmp_path)
    phase1 = tmp_path / 'phase1'
    phase1.mkdir()
    report = phase1 / 'financial_report.json'
    report.write_text('first')
    job = {'id': 'test', 'revision': 1, 'result': {'phase1': str(phase1)}}
    cache = views.DetailViewCache(max_entries=2)
    monkeypatch.setattr(views, 'detail_view', lambda *args: {'job': job, 'tables': [report.read_text()]})
    def replace_report(content):
        replacement = report.with_suffix('.tmp')
        replacement.write_text(content)
        replacement.replace(report)

    old = views.detail_content_version(job, settings)
    assert cache.get(job, settings, old)['tables'] == ['first']
    replace_report('other')
    new = views.detail_content_version(job, settings)
    assert new != old
    assert cache.get(job, settings, new)['tables'] == ['other']
    replace_report('third')
    third = views.detail_content_version(job, settings)
    assert third not in (old, new)
    assert cache.get(job, settings, third)['tables'] == ['third']
    assert len(cache.entries) == 2
    assert (job['id'], old) not in cache.entries
    previous = views.detail_content_version(job, settings)
    job['result']['export_warnings'] = [{'code': 'BLOCKED', 'message': 'new warning'}]
    assert views.detail_content_version(job, settings) != previous


def test_initial_ocr_does_not_read_partial_report_and_releases_cached_empty_view(tmp_path):
    import fitz
    settings = Settings(data=tmp_path)
    phase1 = tmp_path / 'phase1'
    phase1.mkdir()
    # Even if a summary has been created but not fully written, OCR state is
    # authoritative until the worker publishes the next stage.
    (phase1 / 'financial_report.json').write_text('{')
    (phase1 / 'run_summary.json').write_text('{')
    source = tmp_path / 'jobs/test/source.pdf'
    source.parent.mkdir(parents=True)
    with fitz.open() as pdf:
        pdf.new_page()
        pdf.save(source)
    job = {'id': 'test', 'state': 'ocr', 'revision': 0, 'result': {}, 'phase1_path': str(phase1)}
    version = views.detail_content_version(job, settings)
    assert views.detail_view(job, settings)['tables'] == []
    job['state'] = 'reconciling'
    assert views.detail_content_version(job, settings) != version
