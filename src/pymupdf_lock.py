"""Serialize PyMuPDF use within this process.

PyMuPDF's native API is not safe for concurrent calls from Python threads.
Document contexts and the few standalone pixmap/geometry operations share this
reentrant lock; network requests stay outside these contexts.
"""
from contextlib import contextmanager
from functools import wraps
import threading

import fitz

from .cancellation import check_cancelled


_document_lock = threading.RLock()


@contextmanager
def pymupdf_access():
    """Hold the process-wide PyMuPDF lock, checking cancellation while waiting."""
    while not _document_lock.acquire(timeout=0.1):
        check_cancelled()
    try:
        check_cancelled()
        yield
    finally:
        _document_lock.release()


@contextmanager
def open_document(*args, **kwargs):
    """Open and close one PyMuPDF document while holding the process lock."""
    with pymupdf_access():
        document = fitz.open(*args, **kwargs)
        try:
            yield document
        finally:
            document.close()


def pymupdf_locked(function):
    """Guard standalone PyMuPDF operations that do not hold a document."""
    @wraps(function)
    def guarded(*args, **kwargs):
        with pymupdf_access():
            return function(*args, **kwargs)
    return guarded
