"""Stop the serial worker, drain writers, then remove task-owned artifacts."""
from __future__ import annotations

import copy
import os
import shutil
import stat
import threading
import uuid

from .store import Conflict


class QueueCleaner:
    def __init__(self, settings, store, worker, *, on_cleared=None):
        self.settings, self.store, self.worker = settings, store, worker
        self._lock = threading.Lock()
        self._thread = None
        self._state = self._empty_state()
        self.on_cleared = on_cleared

    @staticmethod
    def _empty_state():
        return {'status': 'idle', 'operation_id': None, 'deleted_count': 0,
                'total_count': 0, 'remaining_count': 0, 'errors': [], 'failed_jobs': []}

    def status(self):
        with self._lock:
            return copy.deepcopy(self._state)

    def start(self, scope='all'):
        if scope != 'all':
            raise ValueError('清理范围必须为全部任务')
        with self._lock:
            if self._state['status'] == 'clearing':
                raise Conflict('队列清理已在进行中')
            self.store.begin_clear()
            self._state = {**self._empty_state(), 'status': 'clearing',
                           'operation_id': uuid.uuid4().hex}
            try:
                self.worker.cancel_current()
                self._thread = threading.Thread(target=self._run, name='financial-queue-cleanup', daemon=False)
                self._thread.start()
            except BaseException:
                self._thread = None
                try:
                    self.worker.reset_cancellation()
                finally:
                    self.store.end_clear()
                    self._state['status'] = 'failed'
                    self._state['errors'] = [{'message': '无法启动队列清理线程'}]
                raise
            return copy.deepcopy(self._state)

    def wait(self, timeout=None):
        """Join before releasing the worker's process lock at server shutdown."""
        with self._lock:
            thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)

    @staticmethod
    def _safe_jobs_root(root):
        try:
            info = root.lstat()
        except FileNotFoundError:
            return
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400):
            raise ValueError('任务目录不能是符号链接；未清理任何链接目标')
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError('任务目录不是文件夹')

    @staticmethod
    def _remove_task(root, job_id):
        # Do not use result/ledger/evidence paths: those can reference shared
        # source PDFs, templates, rules, or caches outside the task directory.
        if not job_id or job_id in ('.', '..') or any(char in job_id for char in ('/', '\\', ':', '\0')):
            raise ValueError('任务ID不是安全的目录名称')
        target = root / job_id
        try:
            info = target.lstat()
        except FileNotFoundError:
            return
        if stat.S_ISLNK(info.st_mode):
            target.unlink()
        elif getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400):
            # Windows junctions must be removed as links, never traversed.
            if stat.S_ISDIR(info.st_mode):
                os.rmdir(target)
            else:
                target.unlink()
        elif stat.S_ISDIR(info.st_mode):
            shutil.rmtree(target)
        else:
            target.unlink(missing_ok=True)

    def _record_error(self, error, job_id=None):
        item = {'message': str(error)}
        if job_id is not None:
            item['job_id'] = job_id
        with self._lock:
            self._state['errors'].append(item)
            if job_id is not None:
                self._state['failed_jobs'].append({'id': job_id, 'error': str(error)})

    def _run(self):
        root = self.store.data / 'jobs'
        try:
            # Clearing closes admission synchronously in start(). Existing
            # uploads and worker stages retain their files until this drains.
            self.store.wait_for_idle()
            records = set(self.store.prepare_cleanup())
            self._safe_jobs_root(root)
            # Include abandoned upload/attempt directories from interrupted
            # older processes, but only direct children of the dedicated root.
            candidates = records | ({p.name for p in root.iterdir()} if root.exists() else set())
            with self._lock:
                self._state['total_count'] = len(candidates)
                self._state['remaining_count'] = len(candidates)
            for job_id in sorted(candidates):
                try:
                    self._safe_jobs_root(root)
                    self._remove_task(root, job_id)
                    if job_id in records:
                        self.store.delete_job(job_id)
                except Exception as exc:
                    self._record_error(exc, job_id)
                    if job_id in records:
                        try:
                            self.store.cleanup_failed(job_id, exc)
                        except Exception as state_error:
                            self._record_error(state_error, job_id)
                else:
                    with self._lock:
                        self._state['deleted_count'] += 1
                        self._state['remaining_count'] -= 1
        except Exception as exc:
            self._record_error(exc)
            # Global path failures also leave stopped tasks retryable and
            # prevent their queued entries from resuming on gate release.
            try:
                remaining = self.store.cleanup_job_ids()
                with self._lock:
                    self._state['remaining_count'] = len(remaining)
                    self._state['total_count'] = self._state['deleted_count'] + len(remaining)
                for job_id in remaining:
                    self.store.cleanup_failed(job_id, exc)
            except Exception as state_error:
                self._record_error(state_error)
        finally:
            for action in (self.on_cleared, self.worker.reset_cancellation):
                try:
                    if action is not None:
                        action()
                except Exception as exc:
                    self._record_error(exc)
            self.store.end_clear()
            try:
                self.worker.notify()
            except Exception as exc:
                self._record_error(exc)
            finally:
                with self._lock:
                    self._state['status'] = 'failed' if self._state['errors'] else 'complete'
