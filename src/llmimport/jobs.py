"""In-memory asynchronous import jobs with a bounded queue and live progress.

Jobs live in the memory of a single replica. A restart drops them, which clients see as an
unknown job. Finished jobs are kept for ``job_ttl_s`` so the client can fetch the result.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import time
from typing import Any
import uuid

import httpx

from .backends import WorkerPool
from .config import Settings
from .i18n import get_text
from .pipeline import run_pipeline
from .progress import JobProgress

log = logging.getLogger("llmimport.jobs")

FINAL_STATES = ("done", "failed", "cancelled")


class TooManyJobs(RuntimeError):
    """Raised when the store holds more unfinished-or-unexpired jobs than allowed."""


@dataclass
class Job:
    progress: JobProgress
    locale: str
    raw: bytes | None
    category: str
    include_ai_notice: bool | None
    payload: dict[str, Any] | None = None
    task: asyncio.Task[None] | None = field(default=None, repr=False)

    @property
    def id(self) -> str:
        return self.progress.job_id

    @property
    def state(self) -> str:
        return self.progress.state


class JobManager:
    def __init__(self, cfg: Settings, pool: WorkerPool | None) -> None:
        self._cfg = cfg
        self._pool = pool
        self._jobs: dict[str, Job] = {}
        self._slots = asyncio.Semaphore(max(1, cfg.job_concurrency))

    # Submission and lookup ------------------------------------------------------------

    def submit(
        self,
        raw: bytes,
        filename: str,
        category: str,
        include_ai_notice: bool | None,
        locale: str,
    ) -> Job:
        self._purge()
        if len(self._jobs) >= max(1, self._cfg.job_max_stored):
            raise TooManyJobs
        job_id = uuid.uuid4().hex[:12]
        job = Job(
            progress=JobProgress(job_id=job_id, filename=filename, size_bytes=len(raw)),
            locale=locale,
            raw=raw,
            category=category,
            include_ai_notice=include_ai_notice,
        )
        self._jobs[job_id] = job
        job.task = asyncio.create_task(self._run(job), name=f"llmimport-job-{job_id}")
        return job

    def get(self, job_id: str) -> Job | None:
        self._purge()
        return self._jobs.get(job_id)

    def status(self, job: Job) -> dict[str, Any]:
        return job.progress.snapshot(queue_ahead=self._queue_ahead(job))

    async def cancel(self, job: Job) -> None:
        if job.state in FINAL_STATES:
            return
        job.progress.mark_cancelled()
        if job.task is not None and not job.task.done():
            job.task.cancel()
            try:
                await job.task
            except asyncio.CancelledError:
                pass
        job.raw = None

    async def close(self) -> None:
        tasks = [j.task for j in self._jobs.values() if j.task is not None and not j.task.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # Internals ------------------------------------------------------------------------

    def _queue_ahead(self, job: Job) -> int:
        if job.state != "queued":
            return 0
        running = sum(1 for j in self._jobs.values() if j.state == "running")
        waiting_before = sum(
            1 for j in self._jobs.values() if j.state == "queued" and j.progress.created < job.progress.created
        )
        return running + waiting_before

    def _purge(self) -> None:
        now = time.monotonic()
        expired = [
            jid
            for jid, j in self._jobs.items()
            if j.progress.finished is not None and now - j.progress.finished > self._cfg.job_ttl_s
        ]
        for jid in expired:
            self._jobs.pop(jid, None)

    async def _run(self, job: Job) -> None:
        progress = job.progress
        try:
            async with self._slots:
                progress.mark_running()
                raw, job.raw = job.raw or b"", None
                result = await run_pipeline(
                    raw,
                    progress.filename,
                    self._cfg,
                    category=job.category,
                    include_ai_notice=job.include_ai_notice,
                    locale=job.locale,
                    pool=self._pool,
                    job_id=job.id,
                    progress=progress,
                )
            job.payload = {
                "xml": result.xml,
                "validation": result.validation.model_dump(),
                "timings_ms": result.timings_ms,
                "routes_used": result.routes_used,
                "figures": result.figures_summary,
                "extraction_method": result.extraction_method,
                "vision_workers_used": result.vision_workers_used,
                "locale": result.locale,
            }
            report = result.validation
            progress.mark_done(
                {
                    "question_count": report.question_count,
                    "valid": report.valid,
                    "warnings": len(report.warnings),
                    "errors": len(report.errors),
                    "extraction_method": result.extraction_method,
                    "figures": report.embedded_figures,
                }
            )
        except asyncio.CancelledError:
            if progress.state not in FINAL_STATES:
                progress.mark_cancelled()
            raise
        except httpx.HTTPError as exc:
            log.warning("job %s failed upstream: %s", job.id, exc)
            progress.mark_failed(get_text("errors.job_failed_generic", job.locale, detail=_short(exc)))
        except ValueError as exc:
            progress.mark_failed(get_text("errors.job_failed_generic", job.locale, detail=str(exc)))
        except Exception:
            log.exception("job %s crashed", job.id)
            progress.mark_failed(get_text("errors.job_failed_internal", job.locale))
        finally:
            job.raw = None


def _short(exc: BaseException) -> str:
    text = str(exc).strip() or exc.__class__.__name__
    return text if len(text) <= 200 else text[:199] + "…"
