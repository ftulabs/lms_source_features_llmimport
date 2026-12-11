"""Offline tests for the asynchronous job API and progress reporting."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from fastapi.testclient import TestClient
import httpx
import pytest

import llmimport.jobs as jobs_mod
import llmimport.stages.vision as vision_mod
from llmimport.backends import ChatCompletionResult, WorkerPool
from llmimport.config import Settings
from llmimport.ingest import preprocess_input
from llmimport.pipeline import run_pipeline
from llmimport.progress import JobProgress
from llmimport.server import app
import llmimport.server as srv

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

EXAM_TXT = (
    "Question 1: 2+2?\nA. 3\nB. 4\nC. 5\nD. 6\nAnswer: B\n\n"
    "Question 2: Capital of France?\nA. Rome\nB. Paris\nC. Berlin\nD. Madrid\nAnswer: B\n"
).encode()


def _wait_for(client: TestClient, job_id: str, states: tuple[str, ...], headers: dict | None = None) -> dict:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        doc = client.get(f"/api/v1/jobs/{job_id}", headers=headers or {}).json()
        if doc["state"] in states:
            return doc
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} never reached {states}: {doc}")


def test_job_runs_to_completion_and_serves_result():
    with TestClient(app) as client:
        r = client.post("/api/v1/jobs?locale=en", files={"file": ("exam.txt", EXAM_TXT, "text/plain")})
        assert r.status_code == 202
        job_id = r.json()["job"]

        doc = _wait_for(client, job_id, ("done", "failed"))
        assert doc["state"] == "done", doc
        assert doc["file"] == {"name": "exam.txt", "pages": 1, "bytes": len(EXAM_TXT)}
        assert set(doc["stages"]) == {"ingest", "ocr", "rules", "llm", "export"}
        assert doc["stages"]["ocr"] == {"state": "skipped", "reason": "text_layer"}
        assert doc["stages"]["llm"] == {"state": "skipped", "reason": "rules_complete"}
        assert doc["stages"]["rules"]["complete"] is True
        assert doc["stages"]["export"]["state"] == "done"
        assert doc["pages"] == ["text"]
        assert [q["n"] for q in doc["questions"]] == [1, 2]
        assert doc["result"]["question_count"] == 2
        assert doc["result"]["valid"] is True
        assert doc["result"]["extraction_method"] == "rule_based"
        assert doc["error"] is None

        res = client.get(f"/api/v1/jobs/{job_id}/result")
        assert res.status_code == 200
        body = res.json()
        assert '<question type="multichoice">' in body["xml"]
        assert body["validation"]["question_count"] == 2
        assert body["locale"] == "en"


def test_healthz_answers_without_calling_a_backend(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("healthz must not call a backend")

    monkeypatch.setattr(srv.httpx, "AsyncClient", boom)
    with TestClient(app) as client:
        assert client.get("/healthz").json() == {"status": "ok"}


def test_job_api_rejects_bad_requests():
    with TestClient(app) as client:
        assert client.get("/api/v1/jobs/nope").status_code == 404
        assert client.get("/api/v1/jobs/nope/result").status_code == 404
        assert client.delete("/api/v1/jobs/nope").status_code == 404
        empty = client.post("/api/v1/jobs", files={"file": ("a.txt", b"", "text/plain")})
        assert empty.status_code == 400
        bad_ext = client.post("/api/v1/jobs", files={"file": ("a.exe", b"MZ", "application/octet-stream")})
        assert bad_ext.status_code == 400
        assert "Unsupported file type" in bad_ext.json()["detail"]


def test_job_result_is_not_available_before_the_job_finishes(monkeypatch):
    async def slow_pipeline(*args, **kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr(jobs_mod, "run_pipeline", slow_pipeline)
    with TestClient(app) as client:
        job_id = client.post("/api/v1/jobs", files={"file": ("a.txt", EXAM_TXT, "text/plain")}).json()["job"]
        _wait_for(client, job_id, ("running",))
        assert client.get(f"/api/v1/jobs/{job_id}/result").status_code == 409


def test_job_cancel_stops_the_work(monkeypatch):
    async def slow_pipeline(*args, **kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr(jobs_mod, "run_pipeline", slow_pipeline)
    with TestClient(app) as client:
        job_id = client.post("/api/v1/jobs", files={"file": ("a.txt", EXAM_TXT, "text/plain")}).json()["job"]
        _wait_for(client, job_id, ("running",))
        r = client.delete(f"/api/v1/jobs/{job_id}")
        assert r.status_code == 200
        assert r.json() == {"job": job_id, "state": "cancelled"}
        assert client.get(f"/api/v1/jobs/{job_id}").json()["state"] == "cancelled"
        assert client.get(f"/api/v1/jobs/{job_id}/result").status_code == 410
        assert client.delete(f"/api/v1/jobs/{job_id}").json()["state"] == "cancelled"


def test_job_failure_is_reported_in_the_requested_language(monkeypatch):
    async def failing_pipeline(*args, **kwargs):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(jobs_mod, "run_pipeline", failing_pipeline)
    with TestClient(app) as client:
        job_id = client.post(
            "/api/v1/jobs?locale=vi", files={"file": ("a.txt", EXAM_TXT, "text/plain")}
        ).json()["job"]
        doc = _wait_for(client, job_id, ("failed",))
        assert doc["error"]["message"].startswith("Nhập đề không thành công")
        assert "connection refused" in doc["error"]["message"]
        assert client.get(f"/api/v1/jobs/{job_id}/result").status_code == 410


def test_unexpected_errors_do_not_leak_details(monkeypatch):
    async def crashing_pipeline(*args, **kwargs):
        raise RuntimeError("secret internal path /etc/whatever")

    monkeypatch.setattr(jobs_mod, "run_pipeline", crashing_pipeline)
    with TestClient(app) as client:
        job_id = client.post("/api/v1/jobs", files={"file": ("a.txt", EXAM_TXT, "text/plain")}).json()["job"]
        doc = _wait_for(client, job_id, ("failed",))
        assert "secret" not in doc["error"]["message"]


def test_job_api_requires_the_bearer_token_when_configured(monkeypatch):
    monkeypatch.setattr(srv.settings, "api_token", "s3cret-token")
    with TestClient(app) as client:
        files = {"file": ("a.txt", EXAM_TXT, "text/plain")}
        assert client.post("/api/v1/jobs", files=files).status_code == 401
        wrong = client.post("/api/v1/jobs", files=files, headers={"Authorization": "Bearer nope"})
        assert wrong.status_code == 401
        ok_headers = {"Authorization": "Bearer s3cret-token"}
        ok = client.post("/api/v1/jobs", files=files, headers=ok_headers)
        assert ok.status_code == 202
        job_id = ok.json()["job"]
        assert client.get(f"/api/v1/jobs/{job_id}").status_code == 401
        assert _wait_for(client, job_id, ("done",), headers=ok_headers)["state"] == "done"
        assert client.get("/health").status_code == 200


def test_queue_reports_how_many_jobs_run_ahead(monkeypatch):
    async def slow_pipeline(*args, **kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr(jobs_mod, "run_pipeline", slow_pipeline)
    monkeypatch.setattr(srv.settings, "job_concurrency", 1)
    with TestClient(app) as client:
        first = client.post("/api/v1/jobs", files={"file": ("a.txt", EXAM_TXT, "text/plain")}).json()["job"]
        _wait_for(client, first, ("running",))
        second = client.post("/api/v1/jobs", files={"file": ("b.txt", EXAM_TXT, "text/plain")}).json()["job"]
        doc = client.get(f"/api/v1/jobs/{second}").json()
        assert doc["state"] == "queued"
        assert doc["queue_ahead"] == 1
        client.delete(f"/api/v1/jobs/{second}")
        client.delete(f"/api/v1/jobs/{first}")


def test_store_is_bounded_and_finished_jobs_expire(monkeypatch):
    monkeypatch.setattr(srv.settings, "job_max_stored", 1)
    with TestClient(app) as client:
        first = client.post("/api/v1/jobs", files={"file": ("a.txt", EXAM_TXT, "text/plain")}).json()["job"]
        full = client.post("/api/v1/jobs", files={"file": ("b.txt", EXAM_TXT, "text/plain")})
        assert full.status_code == 503
        _wait_for(client, first, ("done",))
        monkeypatch.setattr(srv.settings, "job_ttl_s", 0.0)
        time.sleep(0.01)
        assert client.get(f"/api/v1/jobs/{first}").status_code == 404


def _scanned_settings(**overrides) -> Settings:
    base = dict(
        ocr_workers="http://x-01:8080/v1,http://x-02:8080/v1",
        worker_probe="none",
        llm_base_url="http://ml.invalid/v1",
        ocr_base_url="http://ml.invalid/v1",
        enable_figure_vision=False,
    )
    base.update(overrides)
    return Settings(**base)


async def test_ocr_progress_marks_pages_and_retry_on_another_worker(monkeypatch):
    calls: dict[str, int] = {}

    async def fake_chat(client, base_url, model, messages, **kwargs):
        calls[base_url] = calls.get(base_url, 0) + 1
        if base_url.startswith("http://x-01") and calls[base_url] == 1:
            raise httpx.ConnectError("worker went away")
        return ChatCompletionResult(content=EXAM_TXT.decode(), finish_reason="stop")

    monkeypatch.setattr(vision_mod, "post_chat_completion", fake_chat)
    cfg = _scanned_settings()
    raw = (FIXTURES_DIR / "scanned_2page_mix.pdf").read_bytes()
    bundle = preprocess_input(raw, "scan.pdf", cfg)
    scan_pages = len(bundle.ocr_queue)
    assert scan_pages >= 1

    progress = JobProgress("t1", "scan.pdf", len(raw))
    pool = WorkerPool(
        worker_urls=cfg.parsed_ocr_workers(),
        worker_model="m",
        fallback_url=cfg.effective_ocr_base_url(),
        fallback_model="m",
        probe_name="none",
    )
    try:
        result = await run_pipeline(raw, "scan.pdf", cfg, pool=pool, job_id="t1", progress=progress)
    finally:
        await pool.close()

    assert result.validation.valid
    assert progress.stages["ingest"]["scan_pages"] == scan_pages
    assert progress.stages["ocr"]["state"] == "done"
    assert progress.stages["ocr"]["done"] == scan_pages
    assert progress.stages["ocr"]["total"] == scan_pages
    assert set(progress.pages) <= {"text", "done"}
    assert "done" in progress.pages
    retries = [e for e in progress.events if e["kind"] == "retry"]
    assert retries, progress.events
    assert retries[0]["worker"] == "x-02"
    assert retries[0]["page"] >= 1
    assert all("8080" not in e["worker"] for e in progress.events)


async def test_failed_ocr_page_marks_the_stage_and_the_job_error(monkeypatch):
    async def always_fail(client, base_url, model, messages, **kwargs):
        raise httpx.ConnectError("no route to host")

    monkeypatch.setattr(vision_mod, "post_chat_completion", always_fail)
    cfg = _scanned_settings(ocr_workers="", ocr_max_retries=0)
    raw = (FIXTURES_DIR / "scanned_1page_dsa.pdf").read_bytes()
    progress = JobProgress("t2", "scan.pdf", len(raw))

    with pytest.raises(httpx.ConnectError):
        await run_pipeline(raw, "scan.pdf", cfg, job_id="t2", progress=progress)

    assert progress.stages["ocr"]["state"] == "failed"
    assert "failed" in progress.pages
    progress.mark_failed("The import failed.")
    assert progress.error["stage"] == "ocr"
    assert progress.state == "failed"


class _SlowDeadProbe:
    """A machine that is switched off: every probe runs into its timeout."""

    def __init__(self, delay_s: float) -> None:
        self.delay_s = delay_s
        self.calls = 0

    async def probe(self, client, base_v1_url, timeout_s):
        self.calls += 1
        await asyncio.sleep(self.delay_s)
        return "unhealthy"


async def test_pool_of_switched_off_machines_falls_back_after_one_probe_timeout():
    probe = _SlowDeadProbe(delay_s=0.2)
    pool = WorkerPool(
        worker_urls=[f"http://x-{n:02d}:8080/v1" for n in range(40)],
        worker_model="worker-model",
        fallback_url="http://ml.invalid/v1",
        fallback_model="gpu-model",
        cooldown_s=30.0,
        probe=probe,
        probe_batch_size=16,
    )

    async def fn(_client, url, model):
        return url

    try:
        t0 = time.monotonic()
        outcome = await pool.submit("job", fn)
        elapsed = time.monotonic() - t0
    finally:
        await pool.close()

    assert outcome.used_fallback is True
    assert pool.probed_unhealthy_count == 40
    # 40 sequential probes would take 8 s. Three concurrent batches take about 0.6 s.
    assert elapsed < 3.0, elapsed


async def test_unreachable_backend_does_not_fail_an_import_that_only_needs_a_figure_check(monkeypatch):
    async def always_fail(client, base_url, model, messages, **kwargs):
        raise httpx.ConnectError("no route to host")

    monkeypatch.setattr(vision_mod, "post_chat_completion", always_fail)
    cfg = _scanned_settings(ocr_workers="", ocr_max_retries=0, enable_figure_vision=True)
    sample = (FIXTURES_DIR / "rich_exam.docx").read_bytes()
    progress = JobProgress("t3", "rich_exam.docx", len(sample))

    result = await run_pipeline(sample, "rich_exam.docx", cfg, job_id="t3", progress=progress)

    assert result.validation.valid
    assert progress.stages["ocr"]["state"] == "done"
    assert any(e["kind"] == "figure_unchecked" for e in progress.events)
