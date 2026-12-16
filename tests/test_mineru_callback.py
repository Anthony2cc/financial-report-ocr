"""Signed callbacks must remain task-bound, durable and cancellation-safe."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import threading
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from src import mineru_client
from src.cancellation import TaskCancelled, cancellation_scope
from src.mineru_client import MinerUClient, MinerUError
from webapp.app import create_app
from webapp.config import Settings
from webapp.mineru_callback import CallbackError, CallbackInbox, MAX_CALLBACK_BYTES
from webapp.store import Conflict, Store
from test_processing_progress import Response, Transport, blank_pdf, completed


UID = 'account-123'
PUBLIC_URL = 'https://ocr.example.com'
JOB = 'a' * 32
DATA_ID = 'b' * 64


def create_job(store, job=JOB):
    store.create_many([{'id': job, 'filename': '财务报告.pdf', 'pdf_sha256': DATA_ID,
                        'config': {'page_config': {}}}])


def result_data(data_id=DATA_ID, state='done', batch_id='batch'):
    item = {'data_id': data_id, 'state': state, 'file_name': '财务报告.pdf'}
    if state == 'done':
        item['full_zip_url'] = 'https://download.invalid/private-signed-link'
    return {'batch_id': batch_id, 'extract_result': [item]}


def envelope(fields, data=None, *, uid=UID, raw=None):
    content = raw if raw is not None else json.dumps(data, ensure_ascii=False)
    checksum = hashlib.sha256((uid + fields['seed'] + content).encode('utf-8')).hexdigest()
    return {'checksum': checksum, 'content': content}


@pytest.fixture
def callback(tmp_path):
    store = Store(tmp_path / 'data')
    create_job(store)
    inbox = CallbackInbox(store)
    channel = inbox.channel(JOB, uid=UID, public_url=PUBLIC_URL)
    registration, fields = channel.register(DATA_ID)
    return SimpleNamespace(store=store, inbox=inbox, channel=channel,
                           registration=registration, fields=fields)


def receive(ctx, data=None, **kwargs):
    ctx.inbox.receive(ctx.registration, envelope(ctx.fields, data or result_data(), **kwargs))


def test_signature_uses_original_unicode_content_without_reserialization(callback):
    ctx = callback
    ctx.channel.bind(ctx.registration, 'batch', DATA_ID)
    raw = json.dumps(result_data(), ensure_ascii=False, indent=3) + '\n '
    receive(ctx, raw=raw)
    stored = ctx.channel.result(ctx.registration)
    assert stored['extract_result'][0]['data_id'] == DATA_ID
    assert set(stored['extract_result'][0]) == {'data_id', 'state', 'full_zip_url'}
    changed = envelope(ctx.fields, raw=raw)
    changed['content'] = raw.strip()
    with pytest.raises(CallbackError) as error:
        ctx.inbox.receive(ctx.registration, changed)
    assert error.value.status == 403


@pytest.mark.parametrize('mutation,status', [
    (lambda data: data.update(batch_id='another-batch'), 409),
    (lambda data: data['extract_result'][0].update(data_id='another-file'), 422),
    (lambda data: data['extract_result'].append(dict(data['extract_result'][0])), 422),
    (lambda data: data.pop('batch_id'), 422),
    (lambda data: data['extract_result'][0].update(state='invented'), 422),
    (lambda data: data['extract_result'][0].update(full_zip_url='file:///tmp/private'), 422),
])
def test_signed_wrong_task_or_invalid_result_is_rejected(callback, mutation, status):
    ctx = callback
    ctx.channel.bind(ctx.registration, 'batch', DATA_ID)
    data = result_data()
    mutation(data)
    with pytest.raises(CallbackError) as error:
        receive(ctx, data)
    assert error.value.status == status
    assert ctx.channel.result(ctx.registration) is None


def test_early_duplicate_and_out_of_order_notifications_keep_first_terminal(callback):
    ctx = callback
    receive(ctx)
    assert ctx.channel.result(ctx.registration) is None  # Not yet bound by API response.
    assert ctx.channel.bind(ctx.registration, 'batch', DATA_ID)
    expected = ctx.channel.result(ctx.registration)
    receive(ctx)
    receive(ctx, result_data(state='running'))
    receive(ctx, result_data(state='failed'))
    assert ctx.channel.result(ctx.registration) == expected
    ctx.channel.consumed(ctx.registration)
    receive(ctx)
    assert ctx.channel.result(ctx.registration) is None
    with ctx.store.db() as db:
        row = db.execute('SELECT * FROM mineru_callbacks').fetchone()
    assert row['consumed'] == 1 and row['result_json'] is None


def test_early_wrong_batch_cannot_be_consumed_after_official_binding(callback):
    ctx = callback
    receive(ctx, result_data(batch_id='wrong'))
    assert ctx.channel.bind(ctx.registration, 'batch', DATA_ID)
    assert ctx.channel.result(ctx.registration) is None
    receive(ctx)
    assert ctx.channel.result(ctx.registration)['batch_id'] == 'batch'


def test_restart_and_changed_configuration_reuse_submission_uid_seed(callback):
    ctx = callback
    ctx.channel.bind(ctx.registration, 'batch', DATA_ID)
    restarted = Store(ctx.store.data)
    inbox = CallbackInbox(restarted)
    channel = inbox.channel(JOB, uid='new-account', public_url='https://new.example.com')
    registration, fields = channel.register(DATA_ID, ctx.registration)
    assert registration == ctx.registration and fields == ctx.fields
    with pytest.raises(CallbackError) as error:
        inbox.receive(registration, envelope(fields, result_data(), uid='new-account'))
    assert error.value.status == 403
    inbox.receive(registration, envelope(fields, result_data()))
    assert channel.result(registration)['extract_result'][0]['state'] == 'done'
    # The payload remains durable across another process/Store instance.
    again = CallbackInbox(Store(ctx.store.data)).channel(JOB)
    assert again.bind(registration, 'batch', DATA_ID)
    assert again.result(registration) == channel.result(registration)


def test_channels_cannot_read_consume_or_rebind_another_jobs_result(callback):
    ctx = callback
    other_job = 'c' * 32
    create_job(ctx.store, other_job)
    other = ctx.inbox.channel(other_job, uid=UID, public_url=PUBLIC_URL)
    ctx.channel.bind(ctx.registration, 'batch', DATA_ID)
    receive(ctx)
    assert not other.bind(ctx.registration, 'batch', DATA_ID)
    assert other.result(ctx.registration) is None
    other.consumed(ctx.registration)
    assert ctx.channel.result(ctx.registration)
    registration, _ = other.register(DATA_ID, ctx.registration)
    assert registration != ctx.registration


def test_clear_gate_and_deleted_jobs_reject_late_callbacks_without_recreation(callback):
    ctx = callback
    ctx.store.begin_clear()
    try:
        with pytest.raises(Conflict):
            receive(ctx)
        ctx.store.prepare_cleanup()
        ctx.store.delete_job(JOB)
    finally:
        ctx.store.end_clear()
    with pytest.raises(CallbackError) as error:
        receive(ctx)
    assert error.value.status == 404
    with ctx.store.db() as db:
        assert db.execute('SELECT count(*) FROM mineru_callbacks').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM jobs').fetchone()[0] == 0
    assert not (ctx.store.data / 'jobs' / JOB).exists()


def test_wait_wakes_on_callback_and_observes_cancellation(callback):
    ctx = callback
    ctx.channel.bind(ctx.registration, 'batch', DATA_ID)
    started = threading.Event()
    def wait():
        started.set()
        ctx.channel.wait(ctx.registration, 20)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(wait)
        assert started.wait(1)
        receive(ctx)
        future.result(timeout=2)
    ctx.channel.consumed(ctx.registration)
    cancelled = threading.Event()
    with cancellation_scope(cancelled):
        cancelled.set()
        with pytest.raises(TaskCancelled):
            ctx.channel.wait(ctx.registration, 20)


@pytest.fixture
def web(tmp_path):
    settings = Settings(data=tmp_path / 'web', token_file=tmp_path / 'absent',
                        username='admin', password='test-password', local_probe='none')
    app = create_app(settings, start_worker=False)
    create_job(app.state.store)
    channel = app.state.callback_inbox.channel(JOB, uid=UID, public_url=PUBLIC_URL)
    registration, fields = channel.register(DATA_ID)
    channel.bind(registration, 'batch', DATA_ID)
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, app=app, channel=channel,
                              registration=registration, fields=fields,
                              path='/api/mineru/callback/' + registration,
                              auth=('admin', 'test-password'))


def test_callback_has_narrow_basic_auth_and_csrf_exemption(web):
    response = web.client.post(web.path, json=envelope(web.fields, result_data()),
                               headers={'Origin': 'https://mineru.net'})
    assert response.status_code == 200 and response.json() == {'ok': True}
    assert web.channel.result(web.registration)
    assert web.client.get(web.path).status_code == 401
    assert web.client.post(web.path + '/unexpected', json={}).status_code == 401
    assert web.client.post('/api/jobs/start').status_code == 401
    assert web.client.post('/api/jobs/start', auth=web.auth).status_code == 403
    assert web.client.post(web.path, json={'checksum': '0' * 64, 'content': '{}'}).status_code == 403
    assert web.client.post('/api/mineru/callback/' + '0' * 48,
                           json=envelope(web.fields, result_data())).status_code == 404


@pytest.mark.parametrize('body,content_type,status', [
    (b'{}', 'text/plain', 415),
    (b'\xff', 'application/json', 422),
    (b'[]', 'application/json', 422),
    (b'{', 'application/json', 422),
    (b'x' * (MAX_CALLBACK_BYTES + 1), 'application/json', 413),
])
def test_http_receiver_rejects_invalid_or_oversize_body(web, body, content_type, status):
    response = web.client.post(web.path, content=body, headers={'Content-Type': content_type})
    assert response.status_code == status


def test_callback_config_requires_csrf_and_survives_restart(web):
    endpoint = '/api/config/mineru/callback'
    data = {'uid': 'second-account', 'public_url': 'https://new.example.com/'}
    assert web.client.post(endpoint, json=data, auth=web.auth).status_code == 403
    csrf = web.client.get('/api/session', auth=web.auth).json()['csrf_token']
    response = web.client.post(endpoint, json=data, auth=web.auth, headers={'x-csrf-token': csrf})
    assert response.status_code == 200 and response.json()['enabled']
    settings = Settings(data=web.app.state.settings.data)
    assert settings.callback_config()['uid'] == data['uid']
    assert settings.callback_config()['public_url'] == 'https://new.example.com'
    # A pre-existing registration still verifies the original account.
    assert web.client.post(web.path, json=envelope(web.fields, result_data())).status_code == 200


class CallbackTransport(Transport):
    def __init__(self, inbox, statuses=(), *, deliver=True):
        super().__init__(statuses)
        self.inbox, self.deliver, self.submission = inbox, deliver, None

    def request(self, method, url, **kwargs):
        if method == 'POST':
            self.submission = kwargs['json']
        if method == 'PUT' and self.deliver:
            registration = self.submission['callback'].rsplit('/', 1)[-1]
            self.inbox.receive(registration, envelope(self.submission,
                result_data(data_id=self.submission['files'][0]['data_id'])))
        return super().request(method, url, **kwargs)


def test_client_receives_callback_downloads_without_query_and_preserves_model_policy(callback, tmp_path):
    ctx = callback
    source = blank_pdf(tmp_path / 'source.pdf', count=1)
    transport = CallbackTransport(ctx.inbox)
    messages = []
    client = MinerUClient('private-token', cache_dir=tmp_path / 'cache', session=transport,
                         callback=ctx.channel, callback_fallback_interval=180, progress=messages.append)
    alternate = client.with_model('pipeline')
    assert alternate.callback is ctx.channel and alternate.callback_fallback_interval == 180
    assert alternate.options_hash != client.options_hash
    result = client.parse(source)
    assert result.markdown_path.read_text() == '# 财务报表'
    assert not any('extract-results' in url for _, url, _ in transport.calls)
    assert [method for method, _, _ in transport.calls] == ['POST', 'PUT', 'GET']
    assert any('已收到并验证' in message for message in messages)
    assert 'private-signed-link' not in '\n'.join(messages)
    assert all(not headers for _, url, headers in transport.calls if 'invalid' in url)
    count = len(transport.calls)
    assert client.parse(source).cache_hit and len(transport.calls) == count


@pytest.fixture
def fake_clock(monkeypatch):
    clock = SimpleNamespace(now=0.)
    monkeypatch.setattr(mineru_client, 'time', SimpleNamespace(
        monotonic=lambda: clock.now, strftime=time.strftime, gmtime=time.gmtime))
    monkeypatch.setattr(mineru_client, 'cancellable_sleep', lambda seconds: setattr(clock, 'now', clock.now + seconds))
    return clock


def test_missing_callback_uses_only_low_frequency_query(callback, tmp_path, monkeypatch, fake_clock):
    ctx = callback
    source = blank_pdf(tmp_path / 'source.pdf', count=1)
    transport = CallbackTransport(ctx.inbox, [{'state': 'pending'}, completed()], deliver=False)
    query_times = []
    original_request = transport.request
    def request(method, url, **kwargs):
        if 'extract-results' in url:
            query_times.append(fake_clock.now)
        return original_request(method, url, **kwargs)
    monkeypatch.setattr(transport, 'request', request)
    monkeypatch.setattr(ctx.channel, 'wait', lambda _id, seconds: setattr(fake_clock, 'now', fake_clock.now + seconds))
    client = MinerUClient('token', cache_dir=tmp_path / 'cache', session=transport,
                         callback=ctx.channel, callback_fallback_interval=120, timeout=300)
    assert client.parse(source).markdown_path.is_file()
    assert query_times == [120, 240]


def test_timeout_restart_resumes_registered_callback_without_upload_or_query(callback, tmp_path, monkeypatch, fake_clock):
    ctx = callback
    source = blank_pdf(tmp_path / 'source.pdf', count=1)
    transport = CallbackTransport(ctx.inbox, deliver=False)
    monkeypatch.setattr(ctx.channel, 'wait', lambda _id, seconds: setattr(fake_clock, 'now', fake_clock.now + seconds))
    client = MinerUClient('token', cache_dir=tmp_path / 'cache', session=transport,
                         callback=ctx.channel, timeout=30)
    with pytest.raises(MinerUError, match='超时'):
        client.parse(source)
    registration = transport.submission['callback'].rsplit('/', 1)[-1]
    ctx.inbox.receive(registration, envelope(transport.submission,
        result_data(data_id=transport.submission['files'][0]['data_id'])))
    restarted = CallbackInbox(Store(ctx.store.data)).channel(JOB, uid='changed', public_url='https://changed.example.com')
    resumed = MinerUClient('token', cache_dir=tmp_path / 'cache', session=transport,
                          callback=restarted, timeout=30)
    assert resumed.parse(source).markdown_path.is_file()
    assert [method for method, _, _ in transport.calls] == ['POST', 'PUT', 'GET']
    assert not any('extract-results' in url for _, url, _ in transport.calls)


def test_single_file_notification_and_failed_result_are_terminal(callback):
    ctx = callback
    ctx.channel.bind(ctx.registration, 'batch', DATA_ID)
    item = result_data(state='failed')['extract_result'][0]
    item['err_msg'] = 'private vendor details'
    receive(ctx, item)
    result = ctx.channel.result(ctx.registration)
    assert result['extract_result'] == [{'data_id': DATA_ID, 'state': 'failed'}]
    assert 'private vendor details' not in json.dumps(result)


@pytest.mark.parametrize('raw', ['not-json', '[]', 'null'])
def test_correct_signature_does_not_make_invalid_content_acceptable(callback, raw):
    with pytest.raises(CallbackError) as error:
        receive(callback, raw=raw)
    assert error.value.status == 422
    assert callback.channel.result(callback.registration) is None


def test_incomplete_callback_configuration_retains_polling(callback, tmp_path, fake_clock):
    ctx = callback
    source = blank_pdf(tmp_path / 'source.pdf', count=1)
    transport = Transport([completed()])
    channel = ctx.inbox.channel(JOB, uid=UID)  # No publicly reachable origin.
    messages = []
    result = MinerUClient('token', cache_dir=tmp_path / 'cache', session=transport,
                         callback=channel, progress=messages.append).parse(source)
    assert result.markdown_path.is_file()
    assert sum('extract-results' in url for _, url, _ in transport.calls) == 1
    assert any('自动查询 MinerU 识别结果' in message for message in messages)
    assert not any('已启用 MinerU 回调' in message for message in messages)
