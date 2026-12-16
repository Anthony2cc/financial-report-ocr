"""Cancellation stops inherited subprocesses before task files are released."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from src import local_probe
from src.cancellation import TaskCancelled, cancellation_scope
from webapp.config import Settings


@pytest.mark.parametrize('value', [float('nan'), float('inf'), float('-inf'), 0, -1])
def test_nonfinite_or_nonpositive_timeout_rejected_before_process_or_file_access(value, monkeypatch):
    monkeypatch.setattr(local_probe.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(local_probe.subprocess, 'Popen', lambda *a, **k: pytest.fail('no process for invalid timeout'))
    with pytest.raises(ValueError, match='FINITE|finite|有限'):
        Settings(probe_timeout=value)
    for operation in (lambda: local_probe._run_command(['unused'], timeout=value),
                      lambda: local_probe.make_local_probe('unused.pdf', timeout=value),
                      lambda: local_probe.make_local_probe('unused.pdf', backend='vision', timeout=value)):
        with pytest.raises(local_probe.ProbeConfigurationError, match='finite'):
            operation()


@pytest.mark.skipif(os.name != 'posix', reason='POSIX compiler process groups')
@pytest.mark.parametrize('trigger', ['timeout', 'cancel', 'exited-parent'])
def test_probe_stops_descendant_that_ignores_term_and_inherits_output(tmp_path, trigger):
    ready = tmp_path / 'descendant-ready'
    late_write = tmp_path / 'must-not-be-written'
    child_code = '''
import os, pathlib, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
pathlib.Path(sys.argv[1]).write_text(str(os.getpid()))
time.sleep(1.2)
pathlib.Path(sys.argv[2]).write_text('late write')
'''
    driver_code = '''
import pathlib, subprocess, sys, time
child = subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2], sys.argv[3]])
while not pathlib.Path(sys.argv[2]).exists():
    time.sleep(.005)
if sys.argv[4] != 'exited-parent':
    time.sleep(30)
'''
    event = threading.Event()
    watcher_stop = threading.Event()

    def cancel_after_spawn():
        while not watcher_stop.wait(.005):
            if ready.exists():
                event.set()
                return

    watcher = threading.Thread(target=cancel_after_spawn)
    if trigger == 'cancel':
        watcher.start()
    started = time.monotonic()
    try:
        command = [sys.executable, '-c', driver_code, child_code, str(ready), str(late_write), trigger]
        with cancellation_scope(event):
            if trigger == 'exited-parent':
                assert local_probe._run_command(command, timeout=5).returncode == 0
            else:
                with pytest.raises(TaskCancelled if trigger == 'cancel' else RuntimeError):
                    local_probe._run_command(command, timeout=.4 if trigger == 'timeout' else 5)
        assert ready.exists(), 'driver never started its child'
        assert time.monotonic() - started < 3
        # Waiting past the child's intended write proves it cannot recreate an
        # artifact after the driver's cancellation releases the worker lease.
        time.sleep(1.3)
        assert not late_write.exists()
    finally:
        watcher_stop.set()
        if trigger == 'cancel':
            watcher.join(timeout=2)
        if ready.exists():
            try:
                os.kill(int(ready.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_windows_tree_stop_uses_bounded_argument_command_before_parent_kill(monkeypatch):
    actions = []
    monkeypatch.setattr(local_probe, 'os', SimpleNamespace(name='nt'))

    def taskkill(command, **kwargs):
        actions.append(('taskkill', command, kwargs))
        raise subprocess.TimeoutExpired(command, kwargs['timeout'])

    monkeypatch.setattr(local_probe.subprocess, 'run', taskkill)
    process = SimpleNamespace(pid=1234, poll=lambda: None,
                              kill=lambda: actions.append(('kill',)),
                              wait=lambda **kwargs: actions.append(('wait', kwargs)))
    local_probe._stop_command_tree(process)
    assert actions[0][1] == ['taskkill', '/PID', '1234', '/T', '/F']
    assert actions[0][2]['timeout'] == 5
    assert actions[0][2].get('shell', False) is False
    assert actions[1:] == [('kill',), ('wait', {'timeout': 2})]
