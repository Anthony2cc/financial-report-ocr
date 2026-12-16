"""Exercise real process locks and the launcher without starting a web server."""
import errno
import os
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

import start_web
from src import file_lock
from src.cancellation import TaskCancelled, cancellation_scope
from src.file_lock import FileLock, FileLockTimeout


ROOT = Path(__file__).resolve().parents[1]


def test_file_lock_excludes_other_process_and_reuses_lock_file_after_release(tmp_path):
    path = tmp_path / 'worker.lock'
    script = '''
import sys
from src.file_lock import FileLock, FileLockTimeout
try:
    with FileLock(sys.argv[1], timeout=.05, poll_interval=.01):
        print('acquired')
except FileLockTimeout:
    print('busy')
    raise SystemExit(3)
'''
    with FileLock(path):
        held = subprocess.run([sys.executable, '-c', script, str(path)], cwd=ROOT,
                              capture_output=True, text=True, timeout=5)
        assert held.returncode == 3, held.stderr
        assert held.stdout.strip() == 'busy'
    assert path.is_file()  # Never unlink the lock inode while peers may wait.
    released = subprocess.run([sys.executable, '-c', script, str(path)], cwd=ROOT,
                              capture_output=True, text=True, timeout=5)
    assert released.returncode == 0, released.stderr
    assert released.stdout.strip() == 'acquired'


def test_os_releases_lock_when_owner_process_terminates(tmp_path):
    path = tmp_path / 'cache.lock'
    script = '''
import sys
from src.file_lock import FileLock
lock = FileLock(sys.argv[1]).acquire()
print('ready', flush=True)
sys.stdin.read()
'''
    process = subprocess.Popen([sys.executable, '-c', script, str(path)], cwd=ROOT,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True)
    try:
        assert process.stdout.readline().strip() == 'ready'
        with pytest.raises(FileLockTimeout):
            FileLock(path).acquire()
        process.kill()
        process.wait(timeout=5)
        with FileLock(path, timeout=1):
            assert path.exists()
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=5)


def test_waiting_for_file_lock_cancels_promptly_and_closes_attempt_handle(tmp_path, monkeypatch):
    path = tmp_path / 'cache.lock'
    owner = FileLock(path).acquire()
    contender = FileLock(path, timeout=30, poll_interval=20)
    cancel, attempted, finished = threading.Event(), threading.Event(), threading.Event()
    handles, outcomes = [], []
    original = file_lock._lock_file

    def observe(stream):
        handles.append(stream)
        attempted.set()
        return original(stream)

    monkeypatch.setattr(file_lock, '_lock_file', observe)

    def wait_for_lock():
        try:
            with cancellation_scope(cancel):
                contender.acquire()
        except TaskCancelled:
            outcomes.append('cancelled')
        finally:
            finished.set()

    thread = threading.Thread(target=wait_for_lock)
    thread.start()
    try:
        assert attempted.wait(2)
        cancel.set()
        assert finished.wait(2), 'cancellation waited for the 20-second lock poll'
        assert outcomes == ['cancelled']
        assert contender._stream is None
        assert handles and all(handle.closed for handle in handles)
    finally:
        cancel.set()
        owner.release()
        thread.join(timeout=3)
        contender.release()


def test_non_contention_lock_error_propagates_and_closes_file(tmp_path, monkeypatch):
    handles = []

    def broken(stream):
        handles.append(stream)
        raise OSError(errno.EIO, 'test I/O failure')

    monkeypatch.setattr(file_lock, '_lock_file', broken)
    lock = FileLock(tmp_path / 'broken.lock', timeout=10)
    with pytest.raises(OSError) as error:
        lock.acquire()
    assert error.value.errno == errno.EIO
    assert all(stream.closed for stream in handles)
    assert lock._stream is None


def test_windows_lock_and_unlock_always_target_same_byte(tmp_path, monkeypatch):
    calls = []
    with (tmp_path / 'lock').open('w+b') as stream:
        stream.write(b'abcdefghij')
        fake_msvcrt = SimpleNamespace(LK_NBLCK=11, LK_UNLCK=12,
            locking=lambda fd, mode, size: calls.append((fd, mode, size, stream.tell())))
        monkeypatch.setitem(sys.modules, 'msvcrt', fake_msvcrt)
        monkeypatch.setattr(file_lock, 'os', SimpleNamespace(name='nt'))
        file_lock._lock_file(stream)
        stream.seek(7)
        file_lock._unlock_file(stream)
        assert calls == [(stream.fileno(), 11, 1, 0), (stream.fileno(), 12, 1, 0)]


def test_venv_python_selects_native_windows_and_posix_paths(tmp_path):
    assert start_web.venv_python(tmp_path, 'nt') == tmp_path / '.venv' / 'Scripts' / 'python.exe'
    assert start_web.venv_python(tmp_path, 'posix') == tmp_path / '.venv' / 'bin' / 'python'


@pytest.mark.parametrize('host', ['127.0.0.1', 'localhost', '::1'])
def test_loopback_bind_works_without_credentials(host):
    assert start_web.validate_bind({'FINANCIAL_HOST': host}) == (host, 8000)


@pytest.mark.parametrize('credentials', [{}, {'FINANCIAL_WEB_USER': 'user'},
                                       {'FINANCIAL_WEB_PASSWORD': 'password'}])
def test_network_bind_requires_both_username_and_password(credentials):
    with pytest.raises(ValueError, match='network bind'):
        start_web.validate_bind({'FINANCIAL_HOST': '0.0.0.0', **credentials})


@pytest.mark.parametrize('port', ['0', '65536', 'not-an-integer', '3.5'])
def test_invalid_port_rejected_before_server_start(port):
    with pytest.raises(ValueError, match='1 to 65535'):
        start_web.validate_bind({'FINANCIAL_PORT': port})


def test_dotenv_bom_precedence_and_shell_text_are_safe(tmp_path, monkeypatch):
    import uvicorn
    monkeypatch.setattr(start_web, 'ROOT', tmp_path)
    marker = tmp_path / 'must-not-exist'
    shell_text = f'$(touch "{marker}"); `touch "{marker}"`'
    (tmp_path / '.env').write_text(
        'FINANCIAL_HOST=0.0.0.0\nFINANCIAL_PORT=9123\n'
        'FINANCIAL_WEB_USER=local-user\n'
        f"FINANCIAL_WEB_PASSWORD='{shell_text}'\n", encoding='utf-8-sig')
    for name in ('FINANCIAL_HOST', 'FINANCIAL_PORT', 'FINANCIAL_WEB_USER', 'FINANCIAL_WEB_PASSWORD'):
        monkeypatch.setenv(name, 'previous')
    calls = []
    def run(server):
        server.started = True
        calls.append(server.config)
    monkeypatch.setattr(uvicorn.Server, 'run', run)
    assert start_web.run_server(launch_browser=False) == 0
    assert not marker.exists()
    assert os.environ['FINANCIAL_WEB_PASSWORD'] == shell_text
    assert len(calls) == 1
    config = calls[0]
    assert config.app == 'webapp.app:create_app'
    assert config.factory and config.host == '0.0.0.0' and config.port == 9123 and config.workers == 1


def test_check_validates_env_without_creating_database_or_starting_server(tmp_path, monkeypatch):
    import uvicorn
    monkeypatch.setattr(start_web, 'ROOT', tmp_path)
    data = tmp_path / 'unused-data'
    (tmp_path / '.env').write_text(f'FINANCIAL_DATA_DIR={data}\nFINANCIAL_LOCAL_PROBE=none\n')
    # Track every dotenv-mutated key in monkeypatch so values introduced by
    # load_dotenv are also removed again if the parent process had none.
    for key, value in {'FINANCIAL_DATA_DIR': str(tmp_path / 'previous-data'),
                       'FINANCIAL_LOCAL_PROBE': 'none', 'FINANCIAL_HOST': '127.0.0.1',
                       'FINANCIAL_PORT': '8000', 'FINANCIAL_PROBE_TIMEOUT': '45'}.items():
        monkeypatch.setenv(key, value)
    calls = []
    monkeypatch.setattr(uvicorn, 'run', lambda *args, **kwargs: calls.append(args))
    assert start_web.run_server(check=True) == 0
    assert not data.exists()
    assert calls == []


def test_no_install_fails_without_creating_venv_or_running_commands(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(start_web, 'ROOT', tmp_path)
    monkeypatch.setattr(start_web, 'venv_python', lambda: tmp_path / '.venv' / 'bin' / 'python')
    monkeypatch.chdir(tmp_path)  # Restore the process cwd when this test exits.
    calls = []
    monkeypatch.setattr(start_web.venv, 'EnvBuilder', lambda **kwargs: calls.append(kwargs))
    monkeypatch.setattr(start_web.subprocess, 'run', lambda *args, **kwargs: calls.append(args))
    assert start_web.main(['--no-install']) == 1
    assert '.venv is missing' in capsys.readouterr().err
    assert calls == []
    assert not (tmp_path / '.venv').exists()


def test_windows_launcher_uses_argument_lists_and_waits_through_ctrl_c(tmp_path, monkeypatch):
    python = tmp_path / 'project with spaces' / '.venv' / 'Scripts' / 'python.exe'
    python.parent.mkdir(parents=True)
    python.touch()
    monkeypatch.setattr(start_web, 'ROOT', tmp_path)
    monkeypatch.setattr(start_web, 'venv_python', lambda: python)
    monkeypatch.setattr(start_web, 'os', SimpleNamespace(name='nt', chdir=lambda path: None, environ={}))
    commands, waits = [], []

    def run(command, **kwargs):
        commands.append((command, kwargs))
        return SimpleNamespace(returncode=0)

    def wait():
        waits.append(True)
        if len(waits) == 1:
            raise KeyboardInterrupt()
        return 7

    def popen(command, **kwargs):
        commands.append((command, kwargs))
        return SimpleNamespace(wait=wait)

    monkeypatch.setattr(start_web.subprocess, 'run', run)
    monkeypatch.setattr(start_web.subprocess, 'Popen', popen)
    assert start_web.main(['--no-install', '--check']) == 7
    assert start_web.os.environ['PYTHONUTF8'] == '1'
    assert commands[0][0] == [str(python), '-c', start_web.IMPORT_CHECK]
    assert commands[1][0] == [str(python), str(Path(start_web.__file__).resolve()), '--serve', '--check']
    assert all(not kwargs.get('shell', False) for _, kwargs in commands)
    assert waits == [True, True]


def test_missing_web_dependencies_install_into_selected_venv_only(tmp_path, monkeypatch):
    python = tmp_path / '.venv' / 'Scripts' / 'python.exe'
    python.parent.mkdir(parents=True)
    python.touch()
    monkeypatch.setattr(start_web, 'ROOT', tmp_path)
    monkeypatch.setattr(start_web, 'venv_python', lambda: python)
    monkeypatch.setattr(start_web, 'os', SimpleNamespace(name='nt', chdir=lambda path: None, environ={}))
    commands = []

    def run(command, **kwargs):
        commands.append((command, kwargs))
        return SimpleNamespace(returncode=1 if len(commands) == 1 else 0)

    monkeypatch.setattr(start_web.subprocess, 'run', run)
    monkeypatch.setattr(start_web.subprocess, 'Popen', lambda *a, **k: SimpleNamespace(wait=lambda: 0))
    assert start_web.main(['--check']) == 0
    assert commands[1] == ([str(python), '-m', 'pip', 'install', '.[web]'],
                           {'cwd': tmp_path, 'check': True})
