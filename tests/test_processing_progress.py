"""Progress must explain remote waits without changing selection or task ownership."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
import threading
import time
from types import SimpleNamespace
import zipfile

import fitz
from fastapi.testclient import TestClient
import pytest
import requests

from src import mineru_client, pipeline
from src.cancellation import TaskCancelled
from src.mineru_client import MinerUClient, MinerUError, file_sha256
from webapp.app import create_app
from webapp.config import Settings


def blank_pdf(path, count=8):
    with fitz.open() as document:
        for _ in range(count):
            document.new_page()
        document.save(path)
    return path


class Response:
    def __init__(self, data=None, content=b'', status=200):
        self.data, self.content, self.status_code = data, content, status
        self.closed = False

    def json(self):
        return {'code': 0, 'data': self.data}

    def iter_content(self, size):
        yield self.content

    def close(self):
        self.closed = True


class Transport:
    def __init__(self, statuses):
        self.statuses, self.calls = iter(statuses), []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs['headers']))
        if method == 'POST':
            return Response({'batch_id': 'batch', 'file_urls': ['https://upload.invalid/secret-link']})
        if method == 'PUT':
            return Response()
        if 'extract-results' in url:
            return Response({'extract_result': [next(self.statuses)]})
        assert 'download.invalid' in url
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as zipped:
            zipped.writestr('full.md', '# 财务报表')
            zipped.writestr('content_list.json', '[]')
            zipped.writestr('layout.json', '{}')
        return Response(content=archive.getvalue())


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=0.)
    monkeypatch.setattr(mineru_client, 'time', SimpleNamespace(
        monotonic=lambda: clock.now, strftime=time.strftime, gmtime=time.gmtime))
    monkeypatch.setattr(mineru_client, 'cancellable_sleep', lambda seconds: setattr(clock, 'now', clock.now + seconds))
    return clock


def completed():
    return {'state': 'done', 'full_zip_url': 'https://download.invalid/secret-link'}


def test_remote_wait_heartbeat_download_and_cache_logs(tmp_path, clock):
    source = blank_pdf(tmp_path / 'source.pdf')
    session = Transport([{'state': 'pending'}] * 4 + [
        {'state': 'running', 'extract_progress': {'extracted_pages': 2, 'total_pages': 8}}, completed()])
    messages = []
    client = MinerUClient('private-token', cache_dir=tmp_path / 'cache', session=session,
                         poll_interval=10, timeout=100, progress=messages.append)
    result = client.parse(source)
    assert not result.cache_hit and result.markdown_path.read_text() == '# 财务报表'
    pending = [message for message in messages if '远端排队中' in message]
    assert len(pending) == 2  # First response, then 30s heartbeat; not every poll.
    assert '已等待 30 秒' in pending[-1]
    assert any('已识别 2 / 8 页' in message for message in messages)
    for stage in ('上传成功', '开始下载结果', '正在解压', '保存到本地缓存'):
        assert any(stage in message for message in messages)
    persisted = (result.cache_dir / 'task.json').read_text()
    assert json.loads(persisted)['remote_state'] == 'done'
    assert all(secret not in '\n'.join(messages) + persisted for secret in ('private-token', 'secret-link'))
    assert all(not headers for _, url, headers in session.calls if 'invalid' in url)
    requests_before = len(session.calls)
    assert client.parse(source).cache_hit
    assert len(session.calls) == requests_before and '命中' in messages[-1]


@pytest.mark.parametrize('remote_state', ['pending', {'unexpected': 'private-server-content'}])
def test_timeout_logs_and_resume_keep_uploaded_task(tmp_path, clock, remote_state):
    source = blank_pdf(tmp_path / 'source.pdf')
    session = Transport([{'state': remote_state}] * 2 + [completed()])
    messages = []
    client = MinerUClient('private-token', cache_dir=tmp_path / 'cache', session=session,
                         poll_interval=10, timeout=20, progress=messages.append)
    with pytest.raises(MinerUError, match='超时'):
        client.parse(source)
    assert '已保留远端任务' in messages[-1]
    assert 'private-server-content' not in '\n'.join(messages)
    assert not client.parse(source).cache_hit
    assert any('恢复已上传' in message for message in messages)
    assert [method for method, _, _ in session.calls].count('PUT') == 1
    assert [method for method, _, _ in session.calls].count('POST') == 1


def test_network_retry_logs_are_sanitized(clock):
    messages = []
    responses = iter([requests.ConnectionError('https://private.invalid/secret'), Response(status=503), Response()])

    def request(*args, **kwargs):
        value = next(responses)
        if isinstance(value, Exception):
            raise value
        return value

    client = MinerUClient(session=SimpleNamespace(request=request), progress=messages.append)
    response = client._request('GET', 'https://private.invalid/secret')
    response.close()
    assert len(messages) == 2 and '第 2 次' in messages[0] and 'HTTP 503' in messages[1]
    assert 'secret' not in '\n'.join(messages)


@pytest.mark.parametrize('transient_status', [429, 502, 503, 504])
def test_file_url_batch_post_retries_network_and_transient_http_errors(clock, transient_status):
    messages = []
    responses = iter([
        requests.ConnectionError('https://private.invalid/signed-url'),
        Response(status=transient_status),
        Response({'batch_id': 'batch', 'file_urls': ['https://upload.invalid/signed-url']}),
    ])
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, url))
        value = next(responses)
        if isinstance(value, Exception):
            raise value
        return value

    client = MinerUClient('private-token', session=SimpleNamespace(request=request), progress=messages.append)
    response = client._request(
        'POST', 'https://mineru.invalid/api/v4/file-urls/batch',
        json={'files': [{'name': 'report.pdf'}]},
    )
    response.close()

    assert len(calls) == 3
    assert all(method == 'POST' for method, _ in calls)
    assert '准备第 2 次请求' in messages[0]
    assert '准备第 3 次请求' in messages[1]
    assert 'private-token' not in '\n'.join(messages)
    assert 'signed-url' not in '\n'.join(messages)


def test_file_url_batch_post_final_network_error_keeps_type_in_log_only(caplog, clock):
    messages = []
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, url))
        raise requests.exceptions.SSLError('Bearer private-token https://mineru.invalid/signed-url')

    client = MinerUClient('private-token', session=SimpleNamespace(request=request), progress=messages.append)
    with pytest.raises(MinerUError, match='连接 MinerU 识别服务失败') as error:
        client._request('POST', 'https://mineru.invalid/api/v4/file-urls/batch')

    assert len(calls) == 3
    assert 'private-token' not in str(error.value)
    assert 'signed-url' not in str(error.value)
    assert 'SSLError' in caplog.text
    assert 'private-token' not in caplog.text
    assert 'signed-url' not in caplog.text
    assert messages == ['网络连接暂未成功，准备第 2 次请求', '网络连接暂未成功，准备第 3 次请求']


def test_cancellation_from_progress_closes_retry_response():
    response = Response(status=503)

    def cancel(_message):
        raise TaskCancelled()

    client = MinerUClient(session=SimpleNamespace(request=lambda *args, **kwargs: response), progress=cancel)
    with pytest.raises(TaskCancelled):
        client._request('GET', 'https://api.invalid')
    assert response.closed


def test_pipeline_manual_fast_path_logs_zero_probe_before_mineru(tmp_path, monkeypatch):
    source = blank_pdf(tmp_path / 'source.pdf')
    messages = []

    def stop_at_remote(self, pdf):
        assert pdf.is_file()
        self.progress('已进入 MinerU')
        raise RuntimeError('stop before network')

    def reject_probe(*args):
        pytest.fail('fully specified pages must skip probing')

    monkeypatch.setattr(MinerUClient, 'parse', stop_at_remote)
    with pytest.raises(RuntimeError, match='stop before network'):
        pipeline.run_pipeline(source, tmp_path / 'out', probe=reject_probe,
                              page_config={'main_pages': {'standalone': '2-5'},
                                           'standalone': {'cash_flow_supplement': '6'}, 'audit_pages': '1'},
                              progress=messages.append)
    assert '跳过全书探测' in messages[0]
    assert '上传前本地页码探测 0 页' in messages[1] and '原 PDF 物理页' in messages[1]
    assert messages[-1] == '已进入 MinerU'


def test_parallel_worker_logs_reach_only_their_job_incrementally(tmp_path, monkeypatch):
    settings = Settings(data=tmp_path / 'data', cache=tmp_path / 'cache', offline=True,
                        token_file=tmp_path / 'absent', local_probe='tesseract')
    app = create_app(settings, start_worker=False)
    store, worker = app.state.store, app.state.worker
    ids = ['a' * 32, 'b' * 32]
    for job_id in ids:
        base = settings.data / 'jobs' / job_id
        base.mkdir(parents=True)
        source = blank_pdf(base / 'source.pdf')
        store.create_many([{'id': job_id, 'filename': job_id + '.pdf', 'pdf_sha256': file_sha256(source),
                            'config': {'ui': {}, 'page_config': {'main_pages': {'standalone': '2-5'},
                                                               'standalone': {'cash_flow_supplement': '6'},
                                                               'audit_pages': '1'}}}])
    cursors = {job_id: store.history(job_id)[-1]['seq'] for job_id in ids}
    tasks = [store.claim(), store.claim()]
    barrier = threading.Barrier(2)

    def reject_probe(*args, **kwargs):
        pytest.fail('worker must not even create a probe for full manual pages')

    monkeypatch.setattr('src.local_probe.make_local_probe', reject_probe)

    def fake_pipeline(source, output, **kwargs):
        assert kwargs['probe'] is None
        kwargs['on_ocr_started']()
        barrier.wait(timeout=3)
        kwargs['progress']('远端排队 ' + source.parent.name)
        return {'phase1_structure_pass': True}

    worker.pipeline = fake_pipeline
    with ThreadPoolExecutor(max_workers=2) as pool:
        prepared = list(pool.map(worker._prepare_ocr, tasks))
    assert all('error' not in value for value in prepared)
    with TestClient(app) as client:
        for job_id in ids:
            response = client.get(f'/api/jobs/{job_id}/state?after_event={cursors[job_id]}')
            assert response.status_code == 200
            data = response.json()
            own = '远端排队 ' + job_id
            assert data['events'][-1]['message'] == own and data['job']['progress'] == own
            assert all(event['seq'] > cursors[job_id] for event in data['events'])
            again = client.get(f'/api/jobs/{job_id}/state?after_event={data["event_cursor"]}').json()
            assert again['events'] == []
