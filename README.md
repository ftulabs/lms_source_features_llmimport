# llmimport

Modular, setup-agnostic document and image to Moodle 4.4 XML converter
supporting single-endpoint and distributed OpenAI-compatible inference
backends.

## Package Layout

```text
src/llmimport/
├── backends/
│   ├── openai_client.py   # Spec-compliant OpenAI chat client with optional extra_body
│   ├── probes.py          # Pluggable worker readiness probes (auto, openai, llamacpp, vllm, none)
│   └── worker_pool.py     # Fair round-robin, multi-slot worker pool with peer retries and fallback
├── ingest/
│   ├── common.py          # Shared bundle models and EXIF-safe image normalization
│   ├── docx.py            # DOCX, OMML-to-LaTeX, answer highlights, tables, and embedded media
│   ├── pdf.py             # Per-page native/OCR routing, logo deduplication, and vector figure crops
│   └── media.py           # Standalone image and plain-text ingestion
├── stages/
│   ├── vision.py          # Vision OCR transcription and figure classification/cropping
│   ├── rule_parser.py     # OCR normalization and deterministic rule-based question parser
│   └── llm_parser.py      # Structured LLM extraction with section carry-over and failover
├── exporters/
│   ├── moodle_xml.py      # Deterministic Moodle 4.4 XML renderer (MathJax, OTSL, @@PLUGINFILE@@)
│   └── validator.py       # Strict Moodle 4.4 XML structural, semantic, and media validator
├── locales/               # Split localization catalogs (en.json, vi.json)
├── config.py              # Environment-driven configuration (LLMIMPORT_*)
├── i18n.py                # Localization loader
├── models.py              # Shared domain models
├── pipeline.py            # End-to-end orchestrator
├── server.py              # FastAPI service and localized upload UI
└── cli.py                 # CLI entrypoint
```

## Design Principles

- **Code-first extraction:** Parse extractable DOCX and PDF text, OMML
  equations, tables, and cleanly structured exams deterministically before
  calling vision or language models.
- **Hardware- and backend-agnostic:** Works against any OpenAI-compatible API
  (single GPU, distributed CPU or GPU worker pool, vLLM, llama.cpp, Ollama, or
  hosted endpoints). Vendor-specific payload keys are never hardcoded and can
  be supplied via `LLMIMPORT_LLM_EXTRA_BODY` and `LLMIMPORT_OCR_EXTRA_BODY`.
- **Extensible ingestion and localization:** Register new file formats via
  `ingest.register_handler()` and add languages by placing a JSON catalog under
  `locales/`.

## Configuration

Copy `.env.example` to `.env` and configure `LLMIMPORT_*` variables. No cluster
addresses, hostnames, hardware topologies, or model names are hardcoded.

## Local Development

```bash
uv sync --extra dev
uv run pytest -v
uv run uvicorn main:app --host 0.0.0.0 --port 8000
```

CLI usage:

```bash
uv run llmimport convert path/to/exam.pdf -o exam.xml --locale en
uv run llmimport validate exam.xml
```

## LMS Integration

Kubernetes manifests and GHCR image builds live in
`lms_cicd_features_llmimport`, and the Moodle question-format plugin lives in
`lms_source_moodle`.
