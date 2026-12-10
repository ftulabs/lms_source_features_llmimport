"""Spec-compliant OpenAI chat completions client with configurable extra_body."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx


@dataclass
class ChatCompletionResult:
    content: str
    finish_reason: str | None


async def post_chat_completion(
    client: httpx.AsyncClient,
    base_url: str,
    model: str,
    messages: list[dict[str, Any]],
    *,
    api_key: str = "",
    timeout_s: float = 180.0,
    max_tokens: int = 4096,
    temperature: float = 0.0,
    response_format: dict[str, Any] | None = None,
    extra_body: dict[str, Any] | None = None,
) -> ChatCompletionResult:
    """Send a standard OpenAI /chat/completions request with optional vendor extensions."""
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if response_format is not None:
        payload["response_format"] = response_format
    if extra_body:
        payload.update(extra_body)

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    url = f"{base_url.rstrip('/')}/chat/completions"
    resp = await client.post(url, json=payload, headers=headers, timeout=timeout_s)
    resp.raise_for_status()
    data = resp.json()
    choice = data["choices"][0]
    return ChatCompletionResult(
        content=choice["message"]["content"] or "",
        finish_reason=choice.get("finish_reason"),
    )
