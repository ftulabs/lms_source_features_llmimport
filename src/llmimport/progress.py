"""Live progress of one import job, shaped for a polling client.

The pipeline reports into a :class:`JobProgress` from the event loop thread only, so the
object needs no locking. :meth:`JobProgress.snapshot` renders the status document that the
job API returns.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import time
from typing import Any
from urllib.parse import urlparse

STAGES = ("ingest", "ocr", "rules", "llm", "export")

PAGE_TEXT = "text"
PAGE_QUEUED = "queued"
PAGE_RUNNING = "running"
PAGE_DONE = "done"
PAGE_RETRY = "retry"
PAGE_FAILED = "failed"

_MAX_EVENTS = 200
_QUESTION_PREVIEW_CHARS = 120


def worker_label(url: str) -> str:
    """Return the host part of a worker URL so status documents never carry full endpoints."""
    try:
        return urlparse(url).hostname or ""
    except ValueError:
        return ""


@dataclass
class JobProgress:
    job_id: str
    filename: str
    size_bytes: int
    created: float = field(default_factory=time.monotonic)
    started: float | None = None
    finished: float | None = None
    state: str = "queued"
    page_count: int | None = None
    stages: dict[str, dict[str, Any]] = field(
        default_factory=lambda: {name: {"state": "pending"} for name in STAGES}
    )
    pages: list[str] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    questions: list[dict[str, Any]] = field(default_factory=list)
    error: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    _stage_started: dict[str, float] = field(default_factory=dict)

    # Job lifecycle ---------------------------------------------------------------------

    def mark_running(self) -> None:
        self.state = "running"
        self.started = time.monotonic()

    def mark_done(self, summary: dict[str, Any]) -> None:
        self.state = "done"
        self.result = summary
        self.finished = time.monotonic()

    def mark_failed(self, message: str, stage: str | None = None, page: int | None = None) -> None:
        self.state = "failed"
        if stage is None:
            stage = next(
                (n for state in ("failed", "running") for n in STAGES if self.stages[n]["state"] == state),
                "ingest",
            )
        if self.stages[stage]["state"] in ("pending", "running"):
            self.stages[stage]["state"] = "failed"
        self.error = {"stage": stage, "page": page, "message": message}
        self.finished = time.monotonic()

    def mark_cancelled(self) -> None:
        self.state = "cancelled"
        self.finished = time.monotonic()

    # Stages ----------------------------------------------------------------------------

    def stage_start(self, name: str, **extra: Any) -> None:
        self._stage_started[name] = time.monotonic()
        self.stages[name].update(state="running", **extra)

    def stage_update(self, name: str, **extra: Any) -> None:
        self.stages[name].update(extra)

    def stage_done(self, name: str, **extra: Any) -> None:
        t0 = self._stage_started.get(name)
        if t0 is not None:
            extra.setdefault("ms", round((time.monotonic() - t0) * 1000.0))
        self.stages[name].update(state="done", **extra)

    def stage_skip(self, name: str, reason: str) -> None:
        """Mark a stage as not needed. `reason` is a short machine-readable code."""
        self.stages[name].update(state="skipped", reason=reason)

    # Pages and events ------------------------------------------------------------------

    def set_pages(self, states: list[str]) -> None:
        self.pages = list(states)
        self.page_count = len(states)

    def page_state(self, page_index: int, state: str) -> None:
        """Set one page (1-based). Quietly ignores pages outside the document."""
        if 1 <= page_index <= len(self.pages):
            self.pages[page_index - 1] = state

    def count_pages(self, *states: str) -> int:
        return sum(1 for s in self.pages if s in states)

    def event(self, kind: str, page: int | None = None, worker: str = "") -> None:
        at_ms = round((time.monotonic() - self.created) * 1000.0)
        self.events.append({"at_ms": at_ms, "page": page, "kind": kind, "worker": worker})
        if len(self.events) > _MAX_EVENTS:
            del self.events[: len(self.events) - _MAX_EVENTS]

    # Questions -------------------------------------------------------------------------

    def set_questions(self, items: list[tuple[str, str]]) -> None:
        """Replace the visible list with (stem, type) pairs, numbered from 1."""
        self.questions = [
            {"n": i, "text": _preview(stem), "type": qtype} for i, (stem, qtype) in enumerate(items, 1)
        ]

    # Rendering -------------------------------------------------------------------------

    def elapsed_ms(self) -> int:
        end = self.finished if self.finished is not None else time.monotonic()
        return round((end - self.created) * 1000.0)

    def snapshot(self, queue_ahead: int = 0) -> dict[str, Any]:
        return {
            "job": self.job_id,
            "state": self.state,
            "file": {"name": self.filename, "pages": self.page_count, "bytes": self.size_bytes},
            "queue_ahead": queue_ahead if self.state == "queued" else 0,
            "elapsed_ms": self.elapsed_ms(),
            "stages": {name: dict(self.stages[name]) for name in STAGES},
            "pages": list(self.pages),
            "events": list(self.events),
            "questions": list(self.questions),
            "error": self.error,
            "result": self.result,
        }


def _preview(stem: str) -> str:
    flat = " ".join(stem.split())
    if len(flat) <= _QUESTION_PREVIEW_CHARS:
        return flat
    return flat[: _QUESTION_PREVIEW_CHARS - 1].rstrip() + "…"
