from fastapi.testclient import TestClient

from webapp.app import create_app
from webapp.config import Settings


class CountingWorker:
    def __init__(self, *_args):
        self.notifications = 0

    def notify(self):
        self.notifications += 1


def test_retry_failed_keeps_saved_pdf_and_page_config_and_skips_cleanup_errors(tmp_path):
    settings = Settings(data=tmp_path / 'data', cache=tmp_path / 'cache', offline=True)
    worker = CountingWorker()
    app = create_app(settings, start_worker=False, worker_factory=lambda *_args: worker)
    store = app.state.store
    job_ids = ('eligible', 'cleanup-pending', 'cleanup-failed', 'review', 'balanced')
    configs = {
        job_id: {'ui': {'primary_scope': 'consolidated'},
                 'page_config': {'main_pages': {'consolidated': '1-15, 70-71'}}}
        for job_id in job_ids
    }
    entries = []
    originals = {}
    for job_id in job_ids:
        folder = store.data / 'jobs' / job_id
        folder.mkdir(parents=True)
        source = folder / 'source.pdf'
        originals[job_id] = f'original PDF bytes for {job_id}'.encode()
        source.write_bytes(originals[job_id])
        entries.append({'id': job_id, 'filename': f'{job_id}.pdf', 'pdf_sha256': 'hash',
                        'config': configs[job_id]})
    store.create_many(entries)

    states = ('failed', 'failed', 'failed', 'review', 'balanced')
    errors = (
        {'code': 'WORKER_FAILURE', 'message': 'temporarily failed'},
        {'code': 'CLEANUP_PENDING', 'message': 'cleanup in progress'},
        {'code': 'CLEANUP_FAILED', 'message': 'cleanup failed'},
        None,
        None,
    )
    for state, error in zip(states, errors):
        task = store.claim()
        store.finish(task, {}, state, error)

    with TestClient(app) as client:
        csrf = {'x-csrf-token': client.get('/api/session').json()['csrf_token']}
        assert client.post('/api/jobs/retry-failed').status_code == 403

        response = client.post('/api/jobs/retry-failed', headers=csrf)
        assert response.status_code == 200
        assert response.json() == {'retried_count': 1}

    retried = store.get('eligible')
    assert retried['state'] == 'queued'
    assert retried['requested_revision'] == 2
    assert retried['config'] == configs['eligible']
    assert (store.data / 'jobs' / 'eligible' / 'source.pdf').read_bytes() == originals['eligible']
    with store.db() as db:
        queue_rows = list(db.execute("SELECT revision,kind,payload,state,manual_selection FROM queue "
                                      "WHERE job_id='eligible' ORDER BY revision"))
        assert [(row['revision'], row['kind'], row['state']) for row in queue_rows] == [
            (1, 'initial', 'done'), (2, 'retry', 'queued')]
        assert queue_rows[-1]['payload'] == '{}'
        assert queue_rows[-1]['manual_selection'] == 1
    assert store.get('cleanup-pending')['state'] == 'failed'
    assert store.get('cleanup-failed')['state'] == 'failed'
    assert store.get('review')['state'] == 'review'
    assert store.get('balanced')['state'] == 'balanced'
    assert worker.notifications == 1
