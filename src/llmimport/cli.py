"""CLI entrypoint for converting documents to Moodle XML, validating XML, and serving the API."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys

import uvicorn

from .config import Settings
from .exporters import validate_moodle_xml
from .pipeline import run_pipeline


def _cmd_convert(args: argparse.Namespace) -> int:
    src = Path(args.input)
    if not src.is_file():
        print(f"Error: file not found: {src}", file=sys.stderr)
        return 1
    cfg = Settings()
    if args.llm_url:
        cfg.llm_base_url = args.llm_url
    if args.ocr_url:
        cfg.ocr_base_url = args.ocr_url
    if args.ocr_workers:
        cfg.ocr_workers = args.ocr_workers
    if args.model:
        cfg.llm_model = args.model
        cfg.ocr_model = args.model

    result = asyncio.run(
        run_pipeline(
            src.read_bytes(),
            src.name,
            cfg=cfg,
            category=args.category,
            include_ai_notice=not args.no_notice,
            locale=args.locale,
        )
    )
    out_path = Path(args.output) if args.output else src.with_suffix(".xml")
    out_path.write_text(result.xml, encoding="utf-8")
    if args.json_report:
        Path(args.json_report).write_text(
            json.dumps(result.model_dump(exclude={"xml"}), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    v = result.validation
    print(
        f"Wrote {out_path}: valid={v.valid} questions={v.question_count} types={v.by_type} "
        f"figures={v.embedded_figures} method={result.extraction_method} routes={result.routes_used} "
        f"total={result.timings_ms.get('total', 0)/1000:.2f}s"
    )
    for err in v.errors:
        print(f"  ERROR [{err.code}] {err.message}", file=sys.stderr)
    for warn in v.warnings[:10]:
        print(f"  WARN  [{warn.code}] {warn.question_name}: {warn.message}")
    return 0 if v.valid else 2


def _cmd_validate(args: argparse.Namespace) -> int:
    src = Path(args.xml_file)
    report = validate_moodle_xml(src.read_text(encoding="utf-8"))
    print(json.dumps(report.model_dump(), ensure_ascii=False, indent=2))
    return 0 if report.valid else 2


def _cmd_serve(args: argparse.Namespace) -> int:
    uvicorn.run("llmimport.server:app", host=args.host, port=args.port, reload=args.reload)
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="llmimport",
        description="Convert PDF, DOCX, image, and text exams into validated Moodle XML.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_conv = sub.add_parser("convert", help="Convert a document or image into Moodle XML")
    p_conv.add_argument("input", help="Path to PDF, DOCX, JPG, PNG, WEBP, TXT, or MD file")
    p_conv.add_argument("-o", "--output", help="Output .xml path (defaults to <input>.xml)")
    p_conv.add_argument("--category", default="", help="Optional Moodle question category")
    p_conv.add_argument("--locale", default=None, help="Output localization code (e.g. en, vi)")
    p_conv.add_argument("--no-notice", action="store_true", help="Omit AI review notice banner")
    p_conv.add_argument("--json-report", help="Optional path to write JSON validation metadata")
    p_conv.add_argument("--llm-url", help="Override primary LLM base URL")
    p_conv.add_argument("--ocr-url", help="Override fallback OCR base URL")
    p_conv.add_argument("--ocr-workers", help="Comma-separated distributed OCR worker /v1 URLs")
    p_conv.add_argument("--model", help="Override LLM/OCR model identifier")
    p_conv.set_defaults(func=_cmd_convert)

    p_val = sub.add_parser("validate", help="Validate an existing Moodle XML file")
    p_val.add_argument("xml_file", help="Path to Moodle XML file")
    p_val.set_defaults(func=_cmd_validate)

    p_srv = sub.add_parser("serve", help="Run the FastAPI service")
    p_srv.add_argument("--host", default="0.0.0.0")
    p_srv.add_argument("--port", type=int, default=8000)
    p_srv.add_argument("--reload", action="store_true")
    p_srv.set_defaults(func=_cmd_serve)

    args = parser.parse_args()
    raise SystemExit(args.func(args))


if __name__ == "__main__":
    main()
