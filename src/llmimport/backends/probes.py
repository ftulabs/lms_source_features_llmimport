"""Pluggable worker health and load probes for heterogeneous inference backends."""

from __future__ import annotations

import re
from typing import Literal, Protocol

import httpx

ProbeState = Literal["idle", "busy", "unhealthy"]

_LLAMACPP_PROC_RE = re.compile(r"^llamacpp:requests_processing\s+([0-9.]+)", re.MULTILINE)
_VLLM_RUNNING_RE = re.compile(r"^vllm:num_requests_running(?:\{[^}]*\})?\s+([0-9.]+)", re.MULTILINE)


def root_url(base_v1_url: str) -> str:
    clean = base_v1_url.rstrip("/")
    return clean[:-3] if clean.endswith("/v1") else clean


class WorkerProbe(Protocol):
    async def probe(self, client: httpx.AsyncClient, base_v1_url: str, timeout_s: float) -> ProbeState: ...


class NoopProbe:
    async def probe(self, client: httpx.AsyncClient, base_v1_url: str, timeout_s: float) -> ProbeState:
        return "idle"


class OpenAIProbe:
    """Generic readiness probe for any OpenAI-compatible HTTP endpoint."""

    async def probe(self, client: httpx.AsyncClient, base_v1_url: str, timeout_s: float) -> ProbeState:
        root = root_url(base_v1_url)
        for target in (f"{root}/health", f"{base_v1_url.rstrip('/')}/models"):
            try:
                r = await client.get(target, timeout=timeout_s)
                if r.status_code == 200:
                    return "idle"
            except Exception:
                continue
        return "unhealthy"


class LlamaCppProbe:
    def __init__(self, max_running: int = 1) -> None:
        self.max_running = max(1, max_running)

    async def probe(self, client: httpx.AsyncClient, base_v1_url: str, timeout_s: float) -> ProbeState:
        root = root_url(base_v1_url)
        try:
            r = await client.get(f"{root}/health", timeout=timeout_s)
            if r.status_code != 200:
                return "unhealthy"
        except Exception:
            return "unhealthy"

        try:
            rm = await client.get(f"{root}/metrics", timeout=timeout_s)
            if rm.status_code == 200:
                m = _LLAMACPP_PROC_RE.search(rm.text)
                if m and float(m.group(1)) >= self.max_running:
                    return "busy"
        except Exception:
            pass
        return "idle"


class VLLMProbe:
    def __init__(self, max_running: int = 1) -> None:
        self.max_running = max(1, max_running)

    async def probe(self, client: httpx.AsyncClient, base_v1_url: str, timeout_s: float) -> ProbeState:
        root = root_url(base_v1_url)
        try:
            r = await client.get(f"{root}/health", timeout=timeout_s)
            if r.status_code != 200:
                return "unhealthy"
        except Exception:
            return "unhealthy"

        try:
            rm = await client.get(f"{root}/metrics", timeout=timeout_s)
            if rm.status_code == 200:
                m = _VLLM_RUNNING_RE.search(rm.text)
                if m and float(m.group(1)) >= self.max_running:
                    return "busy"
        except Exception:
            pass
        return "idle"


class AutoProbe:
    """Backend-agnostic probe checking /health or /v1/models and optional Prometheus metrics."""

    def __init__(self, max_running: int = 1) -> None:
        self.max_running = max(1, max_running)

    async def probe(self, client: httpx.AsyncClient, base_v1_url: str, timeout_s: float) -> ProbeState:
        root = root_url(base_v1_url)
        healthy = False
        for target in (f"{root}/health", f"{base_v1_url.rstrip('/')}/models"):
            try:
                r = await client.get(target, timeout=timeout_s)
                if r.status_code == 200:
                    healthy = True
                    break
            except Exception:
                continue
        if not healthy:
            return "unhealthy"

        try:
            rm = await client.get(f"{root}/metrics", timeout=timeout_s)
            if rm.status_code == 200:
                for pattern in (_LLAMACPP_PROC_RE, _VLLM_RUNNING_RE):
                    m = pattern.search(rm.text)
                    if m and float(m.group(1)) >= self.max_running:
                        return "busy"
        except Exception:
            pass
        return "idle"


def build_probe(name: str, slots_per_node: int = 1) -> WorkerProbe:
    key = (name or "auto").strip().lower()
    if key == "none":
        return NoopProbe()
    if key == "openai":
        return OpenAIProbe()
    if key == "llamacpp":
        return LlamaCppProbe(max_running=slots_per_node)
    if key == "vllm":
        return VLLMProbe(max_running=slots_per_node)
    return AutoProbe(max_running=slots_per_node)
