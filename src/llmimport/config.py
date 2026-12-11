"""Environment-driven, hardware- and backend-agnostic service configuration."""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="LLMIMPORT_", env_file=".env", extra="ignore")

    # Primary OpenAI-compatible LLM endpoint used for structured extraction.
    llm_base_url: str = "http://localhost:8080/v1"
    llm_api_key: str = ""
    llm_model: str = "default"
    llm_timeout_s: float = 180.0
    llm_concurrency: int = 4
    llm_max_tokens: int = 8192
    llm_response_format: Literal["auto", "json_object", "json_schema"] = "auto"
    # Optional JSON object merged into LLM chat payloads (for example backend-specific sampling params).
    llm_extra_body: str = "{}"

    # Optional distributed worker pool for vision OCR and failover (comma-separated /v1 URLs).
    # When empty, vision calls go directly to ocr_base_url (or llm_base_url when unset).
    ocr_workers: str = ""
    ocr_worker_model: str = ""
    ocr_base_url: str = ""
    ocr_api_key: str = ""
    ocr_model: str = ""
    ocr_timeout_s: float = 240.0
    ocr_concurrency: int = 4
    ocr_max_tokens: int = 4096
    ocr_max_retries: int = 2
    ocr_extra_body: str = "{}"

    # Generic worker pool scheduling and readiness probing.
    worker_probe: Literal["auto", "openai", "llamacpp", "vllm", "none"] = "auto"
    worker_slots_per_node: int = 1
    worker_cooldown_s: float = 60.0
    worker_probe_timeout_s: float = 2.0

    # Document processing, parsing, and localization options.
    default_locale: str = "en"
    enable_rule_parser: bool = True
    pdf_render_dpi: int = 150
    pdf_min_native_chars: int = 40
    pdf_max_pua_ratio: float = 0.004
    max_image_edge: int = 1600
    chunk_max_chars: int = 6000
    enable_figure_vision: bool = True
    include_ai_notice: bool = True
    max_upload_bytes: int = 50 * 1024 * 1024

    # Asynchronous import jobs. When api_token is set, /api/v1/jobs* requires it as a bearer token.
    api_token: str = ""
    job_concurrency: int = 2
    job_ttl_s: float = 3600.0
    job_max_stored: int = 100

    def parsed_ocr_workers(self) -> list[str]:
        if not self.ocr_workers.strip():
            return []
        return [u.strip().rstrip("/") for u in self.ocr_workers.split(",") if u.strip()]

    def effective_ocr_base_url(self) -> str:
        return (self.ocr_base_url.strip() or self.llm_base_url.strip()).rstrip("/")

    def effective_ocr_model(self) -> str:
        return self.ocr_model.strip() or self.llm_model.strip()

    def effective_ocr_worker_model(self) -> str:
        return self.ocr_worker_model.strip() or self.effective_ocr_model()

    def effective_ocr_api_key(self) -> str:
        return self.ocr_api_key or self.llm_api_key

    def parsed_llm_extra_body(self) -> dict[str, Any]:
        return _parse_extra_body(self.llm_extra_body)

    def parsed_ocr_extra_body(self) -> dict[str, Any]:
        return _parse_extra_body(self.ocr_extra_body)


def _parse_extra_body(raw: str) -> dict[str, Any]:
    s = (raw or "").strip()
    if not s:
        return {}
    try:
        parsed = json.loads(s)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


settings = Settings()
