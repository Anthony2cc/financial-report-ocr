"""Cooperative cancellation scoped to one worker invocation.

Cancellation is deliberately outside Exception: ordinary OCR fallbacks must not
swallow a request to stop. Files are removed only after the worker releases its
lease, including any in-flight native rendering or HTTP call.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import time


class TaskCancelled(BaseException):
    pass


_event = ContextVar('financial_task_cancel_event', default=None)


@contextmanager
def cancellation_scope(event):
    token = _event.set(event)
    try:
        check_cancelled()
        yield
    finally:
        _event.reset(token)


def check_cancelled():
    event = _event.get()
    if event is not None and event.is_set():
        raise TaskCancelled('任务已请求停止')


def cancellable_sleep(seconds):
    event = _event.get()
    if event is None:
        time.sleep(seconds)
    elif event.wait(max(0, seconds)):
        raise TaskCancelled('任务已请求停止')
