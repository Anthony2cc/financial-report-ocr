"""Streaming keeps archive bounds, cleanup, and validated artifact publication."""
import hashlib
import io
import json
import zipfile

import pytest

from src import mineru_client
from src.mineru_client import MinerUClient, MinerUError


def archive(members=None):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_DEFLATED) as zipped:
        for name, value in (members or {'result/full.md': '# result',
            'result/content_list.json': '[]', 'result/middle.json': '{"pdf_info": []}'}).items():
            zipped.writestr(name, value)
    return stream.getvalue()


class Response:
    closed = False
    def __init__(self, content, fail=False):
        self.data, self.fail = content, fail
    def iter_content(self, size):
        for i in range(0, len(self.data), 17):
            yield self.data[i:i+17]
            if self.fail:
                raise RuntimeError('interrupted download')
    def close(self):
        self.closed = True


def client_response(tmp_path, monkeypatch, data, fail=False):
    client = MinerUClient('test', tmp_path)
    response = Response(data, fail)
    monkeypatch.setattr(client, '_request', lambda *args, **kwargs: response)
    return client, response


def test_streaming_uses_seekable_file_and_preserves_artifact_hashes(tmp_path, monkeypatch):
    client, response = client_response(tmp_path, monkeypatch, archive())
    extract = client._extract
    def check_file(value, directory):
        assert not isinstance(value, (bytes, bytearray)) and value.seekable()
        return extract(value, directory)
    monkeypatch.setattr(client, '_extract', check_file)
    hashes = client._download_artifacts('https://example.invalid/result', tmp_path)
    assert response.closed
    assert set(hashes) == {'full.md', 'content_list.json', 'layout.json'}
    assert all(hashlib.sha256((tmp_path/name).read_bytes()).hexdigest() == digest for name, digest in hashes.items())
    assert {p.name for p in tmp_path.iterdir()} == set(hashes)


@pytest.mark.parametrize('mode', ['oversize', 'interrupted', 'bad_zip'])
def test_failed_streaming_closes_response_and_cleans_temporary_file(tmp_path, monkeypatch, mode):
    data = b'not zip' if mode == 'bad_zip' else archive()
    client, response = client_response(tmp_path, monkeypatch, data, fail=mode == 'interrupted')
    if mode == 'oversize':
        monkeypatch.setattr(mineru_client, '_MAX_ARCHIVE_BYTES', 16)
    with pytest.raises((MinerUError, RuntimeError)):
        client._download_artifacts('https://example.invalid/result', tmp_path)
    assert response.closed and list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('members', [
    {'a/full.md': '# one', 'b/full.md': '# two'},
    {'full.md': '# new', 'content_list.json': '[]', 'middle.json': '{}', 'layout.json': '{}'},
])
def test_invalid_archive_preserves_all_previous_artifacts(tmp_path, members):
    names = ('full.md', 'content_list.json', 'layout.json')
    for name in names:
        (tmp_path/name).write_bytes(b'original')
    client = MinerUClient('test', tmp_path)
    with pytest.raises(MinerUError):
        client._extract(io.BytesIO(archive(members)), tmp_path)
    assert {p.name for p in tmp_path.iterdir()} == set(names)
    assert all((tmp_path/name).read_bytes() == b'original' for name in names)
