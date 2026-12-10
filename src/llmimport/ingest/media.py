"""Standalone image and plain-text ingestion handlers."""

from __future__ import annotations

import time

from ..config import Settings
from ..models import ProcessedDocument, ProcessedPage
from .common import PendingOCRPage, PreprocessedBundle, normalize_image_bytes


def process_image(raw_bytes: bytes, filename: str, settings: Settings) -> PreprocessedBundle:
    t0 = time.monotonic()
    norm_bytes, mime, w, h = normalize_image_bytes(raw_bytes, max_edge=settings.max_image_edge, prefer_png=False)
    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
    page = ProcessedPage(
        index=1,
        route="full_ocr",
        text="",
        notes=[f"image normalized to {w}x{h} ({mime})"],
    )
    processed = ProcessedDocument(
        filename=filename,
        file_type="image",
        pages=[page],
        figures={},
        timings_ms={"doc_processing": elapsed_ms},
    )
    ocr_queue = [
        PendingOCRPage(
            page_index=1,
            image_bytes=norm_bytes,
            mime_type=mime,
            route="full_ocr",
        )
    ]
    return PreprocessedBundle(doc=processed, ocr_queue=ocr_queue)


def process_text(raw_bytes: bytes, filename: str, settings: Settings) -> PreprocessedBundle:
    del settings
    t0 = time.monotonic()
    txt = raw_bytes.decode("utf-8", errors="replace").strip()
    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
    processed = ProcessedDocument(
        filename=filename,
        file_type="text",
        pages=[ProcessedPage(index=1, route="native_text", text=txt)],
        figures={},
        timings_ms={"doc_processing": elapsed_ms},
    )
    return PreprocessedBundle(doc=processed, ocr_queue=[])
