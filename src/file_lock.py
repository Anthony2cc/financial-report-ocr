"""Cross-platform advisory file locks using the operating system's primitives.

Lock files are deliberately retained: unlinking a held file can let a second
process lock another inode at the same path. The OS releases locks on exit.
"""
from __future__ import annotations

import errno
import os
from pathlib import Path
import time


class FileLockTimeout(TimeoutError):
    """The requested lock remained held until its deadline."""


def _lock_file(stream):
    stream.seek(0)
    if os.name == 'nt':
        import msvcrt
        # Lock one byte from offset zero. Windows permits locking beyond EOF.
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_file(stream):
    stream.seek(0)
    if os.name == 'nt':
        import msvcrt
        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


class FileLock:
    def __init__(self, path, *, timeout=0, poll_interval=.1):
        if timeout < 0 or poll_interval <= 0:
            raise ValueError('Lock timeout must be nonnegative and poll interval positive.')
        self.path = Path(path)
        self.timeout = timeout
        self.poll_interval = poll_interval
        self._stream = None

    def acquire(self, timeout=None):
        from .cancellation import check_cancelled, cancellable_sleep
        if self._stream is not None:
            raise RuntimeError('This FileLock is already held; use a separate lock instance.')
        timeout = self.timeout if timeout is None else timeout
        if timeout < 0:
            raise ValueError('Lock timeout must be nonnegative.')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stream = self.path.open('a+b')
        deadline = time.monotonic() + timeout
        try:
            while True:
                check_cancelled()
                try:
                    _lock_file(stream)
                    self._stream = stream
                    return self
                except OSError as exc:
                    # Permission errors opening the file already propagate.
                    # These codes from locking mean another owner holds it.
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise FileLockTimeout('Another process holds the file lock.') from None
                    cancellable_sleep(min(self.poll_interval, remaining))
        except BaseException:
            stream.close()
            raise

    def release(self):
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                _unlock_file(stream)
            finally:
                stream.close()

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *_):
        self.release()
