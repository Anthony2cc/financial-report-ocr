
import fitz
from fastapi.testclient import TestClient

from src.biff8_writer import sha256
from webapp.app import UploadConfig, create_app
from webapp.config import Settings
from webapp.store import Store


def test_new_uploads_wait_for_explicit_start(tmp_path):
    settings = Settings(data=tmp_path / 'data', cache=tmp_path / 'cache',
                        token_file=tmp_path / 'missing-token', offline=True,
                        local_probe='none')
    app = create_app(settings, start_worker=False)
    document = fitz.open()
    document.new_page()
    pdf_bytes = document.tobytes()
    document.close()

    with TestClient(app) as client:
        csrf = client.get('/api/session').json()['csrf_token']
        headers = {'X-CSRF-Token': csrf}
        response = client.post('/api/jobs', headers=headers,
                               files=[('files', ('report.pdf', pdf_bytes, 'application/pdf'))],
                               data={'config': '{}'})
        assert response.status_code == 202, response.text
        job = response.json()[0]
        assert job['state'] == 'staged'
        assert job['status_label'] == '待开始'
        assert not app.state.worker.wakeup.is_set()

        started = client.post('/api/jobs/start', headers=headers, json={})
        assert started.status_code == 200, started.text
        assert started.json() == {'started_count': 1}
        assert app.state.store.get(job['id'])['state'] == 'queued'
        assert app.state.worker.wakeup.is_set()

        again = client.post('/api/jobs/start', headers=headers, json={})
        assert again.json() == {'started_count': 0}


def test_upload_accepts_more_than_twenty_pdfs_and_long_filenames(tmp_path):
    settings = Settings(data=tmp_path / 'data', cache=tmp_path / 'cache',
                        token_file=tmp_path / 'missing-token', offline=True,
                        local_probe='none')
    app = create_app(settings, start_worker=False)
    document = fitz.open()
    document.new_page()
    pdf_bytes = document.tobytes()
    document.close()
    files = [('files', (f'{"财报" * 100}.pdf' if index == 0 else f'report-{index}.pdf',
                        pdf_bytes, 'application/pdf')) for index in range(21)]

    with TestClient(app) as client:
        csrf = client.get('/api/session').json()['csrf_token']
        response = client.post('/api/jobs', headers={'X-CSRF-Token': csrf},
                               files=files, data={'config': '{}'})

    assert response.status_code == 202, response.text
    jobs = response.json()
    assert len(jobs) == 21
    assert len(jobs[0]['filename']) > 180
    assert all(job['state'] == 'staged' for job in jobs)


def test_start_waiting_counts_and_releases_only_staged_jobs(tmp_path):
    store = Store(tmp_path / 'data')
    base = store.data / 'jobs' / 'one'
    base.mkdir(parents=True)
    source = base / 'source.pdf'
    source.write_bytes(b'pdf')
    store.create_many([{'id': 'one', 'filename': 'one.pdf', 'pdf_sha256': sha256(source),
                        'config': {'page_config': {}}}],staged=True)

    assert store.start_waiting() == 1
    assert store.start_waiting() == 0
    assert store.get('one')['state'] == 'queued'
    page = store.page()
    assert page['counts']['staged'] == 0
    assert page['counts']['active'] == 1


def test_manual_page_selection_is_claimed_before_probe_tasks(tmp_path):
    store = Store(tmp_path / 'data')
    entries = []
    for job_id, config in (
        ('probe', {'page_config': {}}),
        ('manual', {'page_config': UploadConfig(
            primary_scope='consolidated', main_pages={'consolidated': '2-5'},
            no_primary_supplement=True, audit_pages='1').engine_config(8)}),
    ):
        base = store.data / 'jobs' / job_id
        base.mkdir(parents=True)
        source = base / 'source.pdf'
        source.write_bytes(job_id.encode())
        entries.append({'id': job_id, 'filename': job_id + '.pdf',
                        'pdf_sha256': sha256(source), 'config': config})
    store.create_many(entries,staged=True)
    store.start_waiting()

    manual = store.claim()
    probe = store.claim()
    assert manual['job_id'] == 'manual'
    assert manual['manual_selection'] is True
    assert probe['job_id'] == 'probe'
    assert probe['manual_selection'] is False


def test_probe_tasks_can_be_held_until_manual_selection_is_submitted(tmp_path):
    store = Store(tmp_path / 'data')
    entries = []
    for job_id, page_config in (
        ('probe', {}),
        ('manual', UploadConfig(primary_scope='consolidated',
                                main_pages={'consolidated': '2-5'},
                                no_primary_supplement=True,
                                audit_pages='1').engine_config(8)),
    ):
        base = store.data / 'jobs' / job_id
        base.mkdir(parents=True)
        source = base / 'source.pdf'
        source.write_bytes(job_id.encode())
        entries.append({'id': job_id, 'filename': job_id + '.pdf',
                        'pdf_sha256': sha256(source),
                        'config': {'page_config': page_config}})
    store.create_many(entries,staged=True)
    store.start_waiting()

    manual = store.claim_and_reserve(include_probe=False)
    assert manual['job_id'] == 'manual'
    assert store.claim_and_reserve(include_probe=False) is None
    store.end_operation()
    probe = store.claim_and_reserve(include_probe=True)
    assert probe['job_id'] == 'probe'
    store.end_operation()


def test_worker_submits_manual_pages_before_serial_probe_while_ocr_is_waiting(tmp_path):
    import threading

    from webapp.service import SerialWorker

    settings = Settings(data=tmp_path / 'data', cache=tmp_path / 'cache',
                        token_file=tmp_path / 'missing-token', offline=True,
                        local_probe='none', ocr_concurrency=2)
    store = Store(settings.data)
    entries = []
    manual_config = UploadConfig(primary_scope='consolidated',
                                 main_pages={'consolidated': '2-5'},
                                 no_primary_supplement=True,
                                 audit_pages='1').engine_config(8)
    for job_id, config in (('probe', {}), ('manual', manual_config)):
        base = settings.data / 'jobs' / job_id
        base.mkdir(parents=True)
        source = base / 'source.pdf'
        document = fitz.open()
        document.new_page()
        document.save(source)
        document.close()
        entries.append({'id': job_id, 'filename': job_id + '.pdf',
                        'pdf_sha256': sha256(source),
                        'config': {'page_config': config}})
    store.create_many(entries, staged=True)
    store.start_waiting()
    worker = SerialWorker(settings, store)
    order = []
    manual_submitted = threading.Event()
    probe_selected = threading.Event()
    finished = threading.Event()
    serial_done = []

    def pipeline(source, output, **kwargs):
        job_id = source.parent.name
        with kwargs['selection_lock']:
            if job_id == 'manual':
                order.append('manual_selection')
            else:
                assert manual_submitted.is_set()
                order.append('probe_selection')
            kwargs['on_ocr_started']()
            if job_id == 'manual':
                manual_submitted.set()
            else:
                probe_selected.set()
        if job_id == 'manual':
            assert probe_selected.wait(3)
            order.append('manual_ocr_completed')
        return {'phase1_structure_pass': True}

    def serial_stage(task, prepared=None):
        serial_done.append(task['job_id'])
        if len(serial_done) == 2:
            finished.set()
            worker.stop_event.set()

    worker.pipeline = pipeline
    worker._execute = serial_stage
    worker.start()
    worker.thread.join(timeout=5)
    try:
        assert finished.is_set()
        assert not worker.thread.is_alive()
        assert order[:2] == ['manual_selection', 'probe_selection']
        assert order.index('probe_selection') < order.index('manual_ocr_completed')
        assert set(serial_done) == {'manual', 'probe'}
    finally:
        worker.stop()
