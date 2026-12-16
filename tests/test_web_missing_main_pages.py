import fitz
from fastapi.testclient import TestClient

from src.biff8_writer import sha256
from webapp.app import create_app, UploadConfig
from webapp.config import Settings
from webapp.service import SerialWorker


def test_missing_main_tables_are_published_to_detail_for_manual_page_retry(tmp_path):
    seen = {}

    def pipeline(source, output, **kwargs):
        seen.update(kwargs)
        return {
            "phase1_structure_pass": False,
            "missing_tables": {"standalone": ["equity_changes"]},
            "structural_blockers": [{"code": "EXPECTED_TABLE_MISSING", "message": "缺少所有者权益变动表"}],
        }

    def must_not_run(*args, **kwargs):
        raise AssertionError("A structurally incomplete report must not reconcile or export")

    settings = Settings(data=tmp_path / "data", cache=tmp_path / "cache",
                        token_file=tmp_path / "missing-token", offline=True)
    app = create_app(settings, start_worker=False,
                     worker_factory=lambda s, store: SerialWorker(
                         s, store, pipeline=pipeline, evaluator=must_not_run, exporter=must_not_run))
    job_id = "a" * 32
    base = settings.data / "jobs" / job_id
    base.mkdir(parents=True)
    with fitz.open() as pdf:
        pdf.new_page()
        source = base / "source.pdf"
        pdf.save(source)
    page_config = UploadConfig(primary_scope="individual", main_pages={"individual": "1-1"}).engine_config(1)
    app.state.store.create_many([{
        "id": job_id, "filename": "report.pdf", "pdf_sha256": sha256(source),
        "config": {"ui": {}, "page_config": page_config},
    }])

    task = app.state.store.claim()
    app.state.worker.execute(task)

    with TestClient(app) as client:
        detail = client.get("/api/jobs/" + job_id)
    assert detail.status_code == 200
    payload = detail.json()
    assert payload["job"]["state"] == "failed"
    assert '缺少所有者权益变动表' in payload['job']['error']['message']
    assert '补填“四大主表页码”后重新识别' in payload['job']['error']['message']
    assert payload["needs_page_input"] is True
    assert payload["missing_tables"] == {"standalone": ["equity_changes"]}
    assert payload["structural_blockers"][0]["code"] == "EXPECTED_TABLE_MISSING"
    assert seen["page_config"]["main_pages"] == {"standalone": "1-1"}
