"""Exercise the real Web API and worker with PDF samples (no OCR mocks).

Uses the ASGI client when the desktop preview cannot access macOS Documents.
No port or credentials dialog is needed. Only PDF upload and explicit start
are used; the same persistent store, CSRF middleware and worker run unchanged.
"""
import argparse
import json
from pathlib import Path
import time

from fastapi.testclient import TestClient
from webapp.app import create_app
from webapp.config import Settings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data', type=Path, required=True)
    parser.add_argument('--token-file', type=Path, required=True)
    parser.add_argument('pdfs', type=Path, nargs='+')
    args = parser.parse_args()
    settings = Settings(data=args.data.resolve(), token_file=args.token_file.resolve(), ocr_concurrency=2)
    app = create_app(settings)
    args.data.mkdir(parents=True, exist_ok=True)
    with TestClient(app) as client:
        session = client.get('/api/session').json()
        headers = {'X-CSRF-Token': session['csrf_token']}
        ids = []
        for pdf in args.pdfs:
            with pdf.open('rb') as stream:
                response = client.post('/api/jobs', files={'files': (pdf.name, stream, 'application/pdf')}, headers=headers)
            response.raise_for_status()
            job = response.json()[0]
            assert job['state'] == 'staged', job
            ids.append(job['id'])
            print('staged ' + job['id'], flush=True)
        (args.data/'sample_jobs.json').write_text(json.dumps(ids))
        response = client.post('/api/jobs/start', json={}, headers=headers)
        response.raise_for_status()
        assert response.json()['started_count'] == len(ids)
        deadline = time.monotonic() + 3600
        last = {}
        while time.monotonic() < deadline:
            done = True
            for job_id in ids:
                response = client.get('/api/jobs/' + job_id + '/state')
                response.raise_for_status()
                state = response.json()['job']
                signature = (state['state'], state['progress'])
                if last.get(job_id) != signature:
                    print(job_id + ' ' + ' | '.join(signature), flush=True)
                    last[job_id] = signature
                done &= state['state'] in ('balanced', 'review', 'failed')
            if done:
                break
            time.sleep(2.2)
        else:
            raise TimeoutError('Real-sample validation exceeded one hour')
        results = []
        for job_id in ids:
            detail = client.get('/api/jobs/' + job_id).json()
            path = args.data/('detail_' + job_id + '.json')
            path.write_text(json.dumps(detail, ensure_ascii=False, indent=2))
            job = detail['job']
            results.append({'id': job_id, 'filename': job['filename'], 'state': job['state'],
                            'summary': detail['summary'], 'export_warnings': detail['export_warnings'],
                            'download_available': job['download_available'], 'error': job.get('error')})
            if job['download_available']:
                download = client.get('/api/jobs/' + job_id + '/download')
                assert download.status_code == 200
        (args.data/'real_sample_results.json').write_text(json.dumps(results, ensure_ascii=False, indent=2))
        assert not list(args.data.glob('jobs/**/baseline_evidence/*.png'))
        assert not list(args.data.glob('jobs/**/evidence/*.png'))
        assert not list(args.data.glob('jobs/**/review/page_*.png'))
        print('REAL_SAMPLE_RUN_COMPLETE', flush=True)


if __name__ == '__main__':
    main()
