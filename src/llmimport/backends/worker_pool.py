"""Fair-scheduled, multi-slot worker pool for distributed inference endpoints.

Dispatches work across any pool of OpenAI-compatible endpoints (CPU nodes,
GPU nodes, or mixed clusters) using round-robin fairness across concurrent jobs,
pluggable health/load probing, configurable per-worker concurrency slots, peer
retries on failure, and fallback only when zero healthy workers remain.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import time
from typing import Any, Awaitable, Callable

import httpx

from .probes import WorkerProbe, build_probe


@dataclass
class DispatchOutcome:
    value: Any
    worker_url: str
    attempts: int
    used_fallback: bool
    elapsed_ms: float


@dataclass
class _PendingTask:
    job_id: str
    fn: Callable[[httpx.AsyncClient, str, str], Awaitable[Any]]
    future: asyncio.Future[DispatchOutcome]
    excluded: set[str] = field(default_factory=set)
    attempts: int = 0


class WorkerPool:
    def __init__(
        self,
        worker_urls: list[str],
        worker_model: str,
        fallback_url: str,
        fallback_model: str,
        max_retries: int = 2,
        cooldown_s: float = 60.0,
        slots_per_node: int = 1,
        probe: WorkerProbe | None = None,
        probe_name: str = "auto",
        probe_timeout_s: float = 2.0,
        probe_batch_size: int = 16,
    ) -> None:
        self.worker_urls = [u.rstrip("/") for u in worker_urls if u.strip()]
        self.worker_model = worker_model
        self.fallback_url = fallback_url.rstrip("/")
        self.fallback_model = fallback_model
        self.max_retries = max_retries
        self.cooldown_s = cooldown_s
        self.slots_per_node = max(1, slots_per_node)
        self.probe: WorkerProbe = probe or build_probe(probe_name, slots_per_node=self.slots_per_node)
        self.probe_timeout_s = probe_timeout_s
        self.probe_batch_size = max(1, probe_batch_size)

        self._lock = asyncio.Lock()
        self._in_flight: dict[str, int] = {}
        self._unhealthy_until: dict[str, float] = {}
        self._rr_cursor: int = 0
        self.probed_unhealthy_count: int = 0

        self._job_order: deque[str] = deque()
        self._job_queues: dict[str, deque[_PendingTask]] = {}
        self._notify = asyncio.Event()
        self._scheduler_task: asyncio.Task[None] | None = None
        self._client: httpx.AsyncClient | None = None

    async def _try_acquire_worker(self, client: httpx.AsyncClient, excluded: set[str]) -> str | None:
        now = time.monotonic()
        candidates: list[str] = []
        async with self._lock:
            n = len(self.worker_urls)
            if n == 0:
                return None
            for offset in range(n):
                idx = (self._rr_cursor + offset) % n
                u = self.worker_urls[idx]
                if u in excluded or self._in_flight.get(u, 0) >= self.slots_per_node:
                    continue
                if self._unhealthy_until.get(u, 0.0) > now:
                    continue
                candidates.append(u)

        # Probe in small concurrent batches, in round-robin order. A pool of machines that are
        # switched off would otherwise cost one probe timeout per machine on every cycle.
        for start in range(0, len(candidates), self.probe_batch_size):
            batch = candidates[start : start + self.probe_batch_size]
            states = await asyncio.gather(
                *(self.probe.probe(client, u, self.probe_timeout_s) for u in batch)
            )
            for u, state in zip(batch, states):
                if state == "unhealthy":
                    async with self._lock:
                        self._unhealthy_until[u] = time.monotonic() + self.cooldown_s
                        self.probed_unhealthy_count += 1
                    continue
                if state == "busy":
                    continue
                async with self._lock:
                    if self._in_flight.get(u, 0) < self.slots_per_node:
                        self._in_flight[u] = self._in_flight.get(u, 0) + 1
                        self._rr_cursor = (self.worker_urls.index(u) + 1) % len(self.worker_urls)
                        return u
        return None

    async def _all_workers_down(self, excluded: set[str]) -> bool:
        now = time.monotonic()
        async with self._lock:
            for u in self.worker_urls:
                if u in excluded:
                    continue
                if self._unhealthy_until.get(u, 0.0) <= now:
                    return False
            return True

    def _enqueue_locked(self, task: _PendingTask, front: bool = False) -> None:
        if task.job_id not in self._job_queues:
            self._job_queues[task.job_id] = deque()
            self._job_order.append(task.job_id)
        if front:
            self._job_queues[task.job_id].appendleft(task)
        else:
            self._job_queues[task.job_id].append(task)
        self._notify.set()

    def _pop_next_locked(self) -> _PendingTask | None:
        while self._job_order:
            jid = self._job_order.popleft()
            q = self._job_queues.get(jid)
            if not q:
                self._job_queues.pop(jid, None)
                continue
            task = q.popleft()
            if q:
                self._job_order.append(jid)
            else:
                self._job_queues.pop(jid, None)
            return task
        return None

    async def _run_on_endpoint(
        self,
        task: _PendingTask,
        url: str,
        model: str,
        used_fallback: bool,
    ) -> None:
        assert self._client is not None
        t0 = time.monotonic()
        task.attempts += 1
        try:
            val = await task.fn(self._client, url, model)
            elapsed = round((time.monotonic() - t0) * 1000.0, 1)
            if not task.future.done():
                task.future.set_result(
                    DispatchOutcome(
                        value=val,
                        worker_url=url,
                        attempts=task.attempts,
                        used_fallback=used_fallback,
                        elapsed_ms=elapsed,
                    )
                )
        except Exception as exc:
            if not used_fallback:
                async with self._lock:
                    self._unhealthy_until[url] = time.monotonic() + self.cooldown_s
                task.excluded.add(url)
                if task.attempts <= self.max_retries:
                    async with self._lock:
                        self._enqueue_locked(task, front=True)
                    return
            if not task.future.done():
                task.future.set_exception(exc)
        finally:
            if not used_fallback:
                async with self._lock:
                    cur = self._in_flight.get(url, 0)
                    if cur <= 1:
                        self._in_flight.pop(url, None)
                    else:
                        self._in_flight[url] = cur - 1
            self._notify.set()

    async def _scheduler_loop(self) -> None:
        assert self._client is not None
        while True:
            await self._notify.wait()
            self._notify.clear()

            while True:
                async with self._lock:
                    task = self._pop_next_locked()
                if task is None:
                    break

                if not self.worker_urls:
                    asyncio.create_task(
                        self._run_on_endpoint(task, self.fallback_url, self.fallback_model, used_fallback=True)
                    )
                    continue

                worker = await self._try_acquire_worker(self._client, task.excluded)
                if worker is not None:
                    asyncio.create_task(
                        self._run_on_endpoint(task, worker, self.worker_model, used_fallback=False)
                    )
                    continue

                if await self._all_workers_down(task.excluded):
                    asyncio.create_task(
                        self._run_on_endpoint(task, self.fallback_url, self.fallback_model, used_fallback=True)
                    )
                    continue

                async with self._lock:
                    self._enqueue_locked(task, front=True)
                await asyncio.sleep(0.25)
                break

    def _ensure_started(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient()
        if self._scheduler_task is None or self._scheduler_task.done():
            self._scheduler_task = asyncio.create_task(self._scheduler_loop())

    async def submit(
        self,
        job_id: str,
        fn: Callable[[httpx.AsyncClient, str, str], Awaitable[Any]],
    ) -> DispatchOutcome:
        self._ensure_started()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[DispatchOutcome] = loop.create_future()
        task = _PendingTask(job_id=job_id, fn=fn, future=fut)
        async with self._lock:
            self._enqueue_locked(task)
        return await fut

    async def close(self) -> None:
        if self._scheduler_task is not None:
            self._scheduler_task.cancel()
            try:
                await self._scheduler_task
            except asyncio.CancelledError:
                pass
            self._scheduler_task = None
        if self._client is not None:
            await self._client.aclose()
            self._client = None
