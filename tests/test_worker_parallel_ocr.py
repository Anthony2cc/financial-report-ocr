import threading
import time

import pytest

from src.biff8_writer import sha256
from src.cancellation import check_cancelled
from webapp.cleanup import QueueCleaner
from webapp.config import Settings
from webapp.service import SerialWorker
from webapp.store import Store


def setup_worker(tmp_path, ids, concurrency=2):
    settings = Settings(data=tmp_path / 'data', cache=tmp_path / 'cache',
                        token_file=tmp_path / 'missing-token', offline=True,
                        local_probe='none', ocr_concurrency=concurrency)
    store = Store(settings.data)
    entries = []
    for job_id in ids:
        directory = settings.data / 'jobs' / job_id
        directory.mkdir(parents=True)
        source = directory / 'source.pdf'
        source.write_bytes(job_id.encode())
        entries.append({'id': job_id, 'filename': job_id + '.pdf',
                        'pdf_sha256': sha256(source),
                        'config': {'ui': {}, 'page_config': {}}})
    store.create_many(entries)
    store.start_waiting()
    worker = SerialWorker(settings, store)
    cleaner = QueueCleaner(settings, store, worker)
    return settings, store, worker, cleaner


def test_scope_evidence_conflict_is_shown_in_job_error(tmp_path):
    _, store, worker, _ = setup_worker(tmp_path, ['scope-conflict'])
    message = '所有者权益变动表已识别，但少数股东权益实际金额与所选单体口径冲突'
    worker.pipeline = lambda *_args, **_kwargs: {
        'phase1_structure_pass': False,
        'missing_tables': {'standalone': ['equity_changes']},
        'structural_blockers': [{'code': 'SCOPE_CONTENT_CONFLICT', 'message': message}],
    }
    worker.execute(store.claim())
    job = store.get('scope-conflict')
    assert job['state'] == 'failed'
    assert job['error']['message'].startswith(message)


def test_recognized_tables_are_kept_for_review_when_scope_is_unconfirmed(tmp_path):
    settings, store, worker, _ = setup_worker(tmp_path, ['unconfirmed-scope'])
    task = store.claim()
    phase1 = settings.data / 'jobs' / task['job_id'] / 'phase1'
    phase1.mkdir()
    store.stage(task, 'ocr', 'OCR 完成', phase1)
    calls = []
    def evaluate(*args, **kwargs):
        calls.append('evaluate')
        return {'summary': {'all_balanced': False}}
    worker.evaluator = evaluate
    worker.exporter = lambda *a, **k: {'workbooks': []}
    worker._execute(task, prepared={
        'attempt': str(phase1.parent),
        'phase1': phase1,
        'summary': {
            'phase1_structure_pass': False,
            'expectation_confirmed': False,
            'statement_count': 1,
            'coverage': {'unknown': ['balance_sheet']},
            'missing_tables': {},
            'structural_blockers': [{'code': 'EXPECTED_SCOPE_UNRESOLVED', 'message': '口径待确认'}],
        },
    })

    job = store.get('unconfirmed-scope')

    assert job['state'] == 'review'
    assert job['error'] is None
    assert job['result']['needs_scope_confirmation'] is True
    assert calls == ['evaluate']  # Unknown scope no longer blocks calibration.
    assert job['result']['phase1'] == str(phase1)


def test_unclassified_tables_are_kept_as_review_results(tmp_path):
    settings, store, worker, _ = setup_worker(tmp_path, ['unclassified'])
    task = store.claim()
    phase1 = settings.data / 'jobs' / task['job_id'] / 'phase1'
    phase1.mkdir()
    store.stage(task, 'ocr', 'OCR 完成', phase1)
    worker._execute(task, prepared={
        'phase1': phase1,
        'summary': {
            'phase1_structure_pass': False,
            'recognition_pass': True,
            'statement_count': 0,
            'retained_table_count': 2,
            'coverage': {},
            'structural_blockers': [{'code': 'NO_VALID_AMOUNTS', 'message': '表格语义待确认'}],
        },
    })
    job = store.get('unclassified')
    assert job['state'] == 'review'
    assert job['error'] is None
    assert job['result']['phase1'] == str(phase1)


def test_ocr_runs_in_parallel_and_serial_stage_uses_ready_result_first(tmp_path):
    _, _, worker, _ = setup_worker(tmp_path, ['first', 'second', 'third'])
    guard = threading.Lock()
    active = 0
    max_active = 0
    serial_active = False
    ocr_done = {}
    serial_order = []

    def pipeline(source, output, **kwargs):
        nonlocal active, max_active
        job_id = source.parent.name
        with guard:
            active += 1
            max_active = max(max_active, active)
        time.sleep({'first': .12, 'second': .015, 'third': .02}[job_id])
        with guard:
            active -= 1
            ocr_done[job_id] = time.monotonic()
        return {'phase1_structure_pass': True}

    def serial_stage(task, prepared=None):
        nonlocal serial_active
        job_id = task['job_id']
        with guard:
            assert not serial_active
            serial_active = True
            serial_order.append(job_id)
        time.sleep(.01)
        with guard:
            serial_active = False
            if job_id == 'third':
                worker.stop_event.set()

    worker.pipeline = pipeline
    worker._execute = serial_stage
    worker.start()
    worker.thread.join(timeout=5)
    try:
        assert not worker.thread.is_alive()
        assert max_active == 2
        assert ocr_done['second'] < ocr_done['first']
        assert serial_order == ['second', 'third', 'first']
    finally:
        worker.stop()


def test_clear_between_ocr_and_serial_stage_does_not_hang_worker(tmp_path):
    _, store, worker, cleaner = setup_worker(tmp_path, ['first', 'second'])
    reached_handoff = threading.Event()
    allow_handoff = threading.Event()
    second_started = threading.Event()
    serial_calls = []
    original_execute = worker.execute

    def gated_execute(task, prepared=None):
        if task['job_id'] == 'first':
            reached_handoff.set()
            assert allow_handoff.wait(3)
        original_execute(task, prepared=prepared)

    def serial_stage(task, prepared=None):
        serial_calls.append(task['job_id'])

    def pipeline(source, output, **kwargs):
        if source.parent.name == 'second':
            second_started.set()
            assert reached_handoff.wait(3)
            while True:
                check_cancelled()
                time.sleep(.01)
        return {'phase1_structure_pass': True}

    worker.pipeline = pipeline
    worker.execute = gated_execute
    worker._execute = serial_stage
    worker.start()
    try:
        assert reached_handoff.wait(3)
        assert second_started.wait(3)
        cleaner.start()
        allow_handoff.set()
        cleaner.wait(timeout=5)
        assert cleaner.status()['status'] == 'complete'
        assert store.list() == []
        assert serial_calls == []
        assert worker.thread.is_alive(), 'worker must resume after cleanup reopens queue admission'
    finally:
        allow_handoff.set()
        cleaner.wait(timeout=5)
        worker.stop()


def test_clear_from_serial_stage_waits_for_other_running_ocr(tmp_path):
    _, store, worker, cleaner = setup_worker(tmp_path, ['first', 'second'])
    second_started = threading.Event()
    serial_calls = []
    clear_started = threading.Event()

    def pipeline(source, output, **kwargs):
        if source.parent.name == 'second':
            second_started.set()
            while True:
                check_cancelled()
                time.sleep(.01)
        assert second_started.wait(3), 'the later OCR task should start in parallel'
        return {'phase1_structure_pass': True}

    def serial_stage(task, prepared=None):
        serial_calls.append(task['job_id'])
        if task['job_id'] == 'first':
            assert second_started.wait(3)
            cleaner.start()
            clear_started.set()

    worker.pipeline = pipeline
    worker._execute = serial_stage
    worker.start()
    try:
        assert clear_started.wait(3)
        cleaner.wait(timeout=5)
        assert cleaner.status()['status'] == 'complete'
        assert store.list() == []
        assert serial_calls == ['first']
        assert worker.thread.is_alive()
    finally:
        cleaner.wait(timeout=5)
        worker.stop()


def test_worker_serializes_pymupdf_but_overlaps_network_stage(tmp_path):
    from src.pymupdf_lock import open_document

    settings = Settings(data=tmp_path / 'data', cache=tmp_path / 'cache',
                       token_file=tmp_path / 'missing-token', offline=True,
                       local_probe='none', ocr_concurrency=2)
    store = Store(settings.data)
    entries = []
    for job_id in ('first', 'second'):
        directory = settings.data / 'jobs' / job_id
        directory.mkdir(parents=True)
        source = directory / 'source.pdf'
        with open_document() as document:
            page = document.new_page()
            page.insert_text((40, 40), job_id)
            document.save(source)
        entries.append({'id': job_id, 'filename': job_id + '.pdf',
                        'pdf_sha256': sha256(source),
                        'config': {'ui': {}, 'page_config': {}}})
    store.create_many(entries)
    store.start_waiting()
    worker = SerialWorker(settings, store)
    guard = threading.Lock()
    network_barrier = threading.Barrier(2)
    pdf_active = network_active = max_pdf_active = max_network_active = 0
    serial_order = []

    def pipeline(source, output, **kwargs):
        nonlocal pdf_active, network_active, max_pdf_active, max_network_active
        with open_document(source) as document:
            with guard:
                pdf_active += 1
                max_pdf_active = max(max_pdf_active, pdf_active)
            try:
                assert document.page_count == 1
                time.sleep(.04)
            finally:
                with guard:
                    pdf_active -= 1
        with guard:
            network_active += 1
            max_network_active = max(max_network_active, network_active)
        try:
            # Both tasks must reach this simulated remote OCR wait together.
            network_barrier.wait(timeout=3)
            time.sleep(.03)
        finally:
            with guard:
                network_active -= 1
        return {'phase1_structure_pass': True}

    def serial_stage(task, prepared=None):
        serial_order.append(task['job_id'])
        if task['job_id'] == 'second':
            worker.stop_event.set()

    worker.pipeline = pipeline
    worker._execute = serial_stage
    worker.start()
    worker.thread.join(timeout=5)
    try:
        assert not worker.thread.is_alive()
        assert max_pdf_active == 1
        assert max_network_active == 2
        assert set(serial_order) == {'first', 'second'}
    finally:
        worker.stop()
