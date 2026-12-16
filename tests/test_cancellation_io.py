import asyncio
import threading
from types import SimpleNamespace

import pytest

from src.cancellation import TaskCancelled, cancellation_scope, cancellable_sleep
from src.mineru_client import MinerUClient
from webapp.app import TaskFileLeaseMiddleware
from webapp.store import Store, Conflict


def test_poll_wait_wakes_immediately_on_cancel_and_scope_resets():
    event, started, finished = [threading.Event() for _ in range(3)]
    cancelled = []
    def run():
        try:
            with cancellation_scope(event):
                started.set()
                cancellable_sleep(60)
        except TaskCancelled:
            cancelled.append(True)
        # Resetting the context means this succeeds despite event being set.
        cancellable_sleep(0)
        finished.set()
    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert started.wait(2)
        event.set()
        assert finished.wait(2)
        assert cancelled == [True]
    finally:
        event.set()
        thread.join(2)


def test_inflight_http_response_is_closed_before_cancellation_returns(tmp_path):
    event = threading.Event()
    closed, calls = [], []
    response = SimpleNamespace(status_code=200, close=lambda: closed.append(True))
    def request(*args, **kwargs):
        calls.append(args)
        event.set()
        return response
    client = MinerUClient('fake', tmp_path, session=SimpleNamespace(request=request))
    with cancellation_scope(event):
        with pytest.raises(TaskCancelled):
            client._request('GET', 'https://example.invalid')
    assert closed == [True] and len(calls) == 1


def test_cancelled_download_closes_stream_and_leaves_no_archive(tmp_path, monkeypatch):
    event = threading.Event()
    closed = []
    def chunks(size):
        yield b'initial chunk'
        event.set()
        yield b'cancelled chunk'
    response = SimpleNamespace(iter_content=chunks, close=lambda: closed.append(True))
    client = MinerUClient('fake', tmp_path)
    monkeypatch.setattr(client, '_request', lambda *a, **k: response)
    with cancellation_scope(event):
        with pytest.raises(TaskCancelled):
            client._download_artifacts('https://example.invalid', tmp_path)
    assert closed == [True] and not list(tmp_path.iterdir())


@pytest.mark.parametrize('broken_transfer', [False, True])
def test_file_lease_spans_response_body_and_releases_even_on_disconnect(tmp_path, broken_transfer):
    store = Store(tmp_path)
    file = tmp_path / 'source.pdf'
    file.write_bytes(b'file body')
    drained = threading.Event()
    cleanup_threads = []
    async def app(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        assert not drained.is_set() and file.exists()
        if broken_transfer:
            raise ConnectionError('client disconnected')
        await send({'type': 'http.response.body', 'body': file.read_bytes()})
    async def send(message):
        if message['type'] == 'http.response.start':
            store.begin_clear()
            def cleanup():
                store.wait_for_idle()
                file.unlink()
                drained.set()
            thread = threading.Thread(target=cleanup)
            cleanup_threads.append(thread)
            thread.start()
            with pytest.raises(Conflict):
                with store.mutation_guard():
                    pytest.fail('admission must remain closed')
        else:
            assert message['body'] == b'file body'
            assert not drained.is_set()
    middleware = TaskFileLeaseMiddleware(app, store)
    async def run():
        await middleware({'type': 'http', 'method': 'GET', 'path': '/api/jobs/test/source.pdf'}, None, send)
    try:
        if broken_transfer:
            with pytest.raises(ConnectionError):
                asyncio.run(run())
        else:
            asyncio.run(run())
        assert drained.wait(2)
        assert not file.exists()
    finally:
        for thread in cleanup_threads:
            thread.join(2)
        store.end_clear()
