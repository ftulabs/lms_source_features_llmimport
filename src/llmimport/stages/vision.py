"""Vision OCR transcription and figure classification/cropping stage."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import io
import json
import time
from typing import Any, Callable
import uuid

import httpx
from PIL import Image

from ..backends import DispatchOutcome, WorkerPool, post_chat_completion
from ..config import Settings
from ..ingest import PendingOCRPage, PreprocessedBundle
from ..models import ExtractedFigure
from ..progress import (
    PAGE_DONE,
    PAGE_FAILED,
    PAGE_RETRY,
    PAGE_RUNNING,
    JobProgress,
    worker_label,
)
from .rule_parser import normalize_ocr_text


@dataclass
class VisionDispatchStats:
    workers_used: list[str] = field(default_factory=list)
    retries: int = 0
    probed_unhealthy: int = 0
    fallback_used: bool = False


OCR_SYSTEM_PROMPT = """\
You are a high-precision academic exam OCR transcriber.
Rules:
1. Transcribe all printed exam text, question numbers, sub-questions, options (A/B/C/D), tables, and code blocks faithfully in Markdown.
2. Preserve diacritics, original wording, and source code verbatim. Wrap code blocks in fenced ```lang blocks.
3. Represent all mathematical expressions, fractions, square roots, integrals, exponents, subscripts, Greek letters, and set symbols in standard LaTeX using \\(...\\) for inline math and \\[...\\] for display math.
4. Represent tables using clean Markdown tables (| col | ... |).
5. Ignore diagonal watermarks, page headers and footers, and student handwritten pencil circles, checkmarks, or scratch notes. Never treat handwritten pencil marks as an official answer key.
6. If the page contains a printed figure, graph, geometric diagram, chart, or variation table that cannot be represented purely as text, insert `[VISUAL_FIGURE: brief description]` at the matching location (or use the provided `[FIGURE: fig_id]` tag if listed in the prompt).
7. Output only the transcribed Markdown content with no preamble or commentary.
"""

# Avoid maxLength and minItems constraints so strict JSON-schema grammar compilers accept these schemas.
FIGURE_ANALYSIS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["kind", "description", "extracted_content", "should_embed"],
    "properties": {
        "kind": {
            "type": "string",
            "enum": ["graph", "diagram", "chart", "table_image", "equation_image", "photo", "decorative"],
        },
        "description": {"type": "string"},
        "extracted_content": {"type": "string"},
        "should_embed": {"type": "boolean"},
    },
}

FIGURE_ANALYSIS_PROMPT = """\
Inspect this image extracted from an academic exam document and return JSON:
- kind:
  - "graph": coordinate plot, function graph, or variation table
  - "diagram": geometry figure, circuit, flowchart, tree/graph data structure, or schematic
  - "chart": bar, pie, line, or statistical chart
  - "table_image": rasterized data table
  - "equation_image": purely a mathematical formula with no diagram
  - "photo": photograph, map, or illustration needed to answer a question
  - "decorative": institution logo, header emblem, watermark, QR code, or ornamental border
- description: concise one-sentence alt text describing the figure.
- extracted_content:
  - For "equation_image": the exact LaTeX wrapped in \\(...\\).
  - For "table_image": clean Markdown table of the contents.
  - For "graph", "diagram", or "chart": key axis labels, points, or values visible.
  - For "decorative": empty string.
- should_embed:
  - true for "graph", "diagram", "chart", "photo", and complex "table_image".
  - false for "decorative" and simple "equation_image" replaced by LaTeX.
"""

PHOTO_FIGURE_DETECT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["figures"],
    "properties": {
        "figures": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["question_ref", "kind", "description", "bbox_1000"],
                "properties": {
                    "question_ref": {"type": "string"},
                    "kind": {"type": "string", "enum": ["graph", "diagram", "chart", "photo"]},
                    "description": {"type": "string"},
                    "bbox_1000": {
                        "type": "array",
                        "items": {"type": "integer"},
                    },
                },
            },
        }
    },
}


async def _dispatch_vision(
    pool: WorkerPool,
    job_id: str,
    sem: asyncio.Semaphore | None,
    settings: Settings,
    messages: list[dict[str, Any]],
    max_tokens: int,
    response_format: dict[str, Any] | None = None,
    on_attempt: Callable[[int, str], None] | None = None,
) -> DispatchOutcome:
    api_key = settings.effective_ocr_api_key()
    extra_body = settings.parsed_ocr_extra_body()
    attempts = 0

    async def _run(client: httpx.AsyncClient, base_url: str, model: str) -> str:
        nonlocal attempts
        attempts += 1
        if on_attempt is not None:
            on_attempt(attempts, base_url)

        async def _invoke() -> str:
            res = await post_chat_completion(
                client,
                base_url,
                model,
                messages,
                api_key=api_key,
                timeout_s=settings.ocr_timeout_s,
                max_tokens=max_tokens,
                temperature=0.0,
                response_format=response_format,
                extra_body=extra_body,
            )
            return res.content

        if sem is not None:
            async with sem:
                return await _invoke()
        return await _invoke()

    return await pool.submit(job_id, _run)


def _record_outcome(stats: VisionDispatchStats, outcome: DispatchOutcome) -> None:
    if outcome.worker_url and outcome.worker_url not in stats.workers_used:
        stats.workers_used.append(outcome.worker_url)
    if outcome.attempts > 1:
        stats.retries += outcome.attempts - 1
    if outcome.used_fallback:
        stats.fallback_used = True


async def _ocr_single_page(
    pool: WorkerPool,
    job_id: str,
    sem: asyncio.Semaphore | None,
    settings: Settings,
    item: PendingOCRPage,
    stats: VisionDispatchStats,
    progress: JobProgress | None = None,
) -> tuple[int, str]:
    b64 = base64.b64encode(item.image_bytes).decode("ascii")
    user_parts: list[dict[str, Any]] = [
        {"type": "image_url", "image_url": {"url": f"data:{item.mime_type};base64,{b64}"}}
    ]

    instruction = "Transcribe this exam page faithfully in Markdown following the system rules."
    if item.figure_ids:
        fig_list = ", ".join(item.figure_ids)
        instruction += (
            f"\nPre-extracted figure crops from this page are available with IDs: {fig_list}. "
            "Where a visual figure, graph, or diagram appears, insert `[FIGURE: <fig_id>]` in reading order."
        )
    if item.native_text_hint:
        hint = item.native_text_hint[:3000]
        instruction += (
            "\nThe raw PDF text layer contains corrupted equations or symbols. Use the page image as ground truth "
            f"for all formulas, tables, and structure. Raw text hint:\n```\n{hint}\n```"
        )

    user_parts.append({"type": "text", "text": instruction})
    messages = [
        {"role": "system", "content": OCR_SYSTEM_PROMPT},
        {"role": "user", "content": user_parts},
    ]

    def _on_attempt(attempt: int, base_url: str) -> None:
        if progress is None:
            return
        if attempt == 1:
            progress.page_state(item.page_index, PAGE_RUNNING)
        else:
            progress.page_state(item.page_index, PAGE_RETRY)
            progress.event("retry", page=item.page_index, worker=worker_label(base_url))

    try:
        outcome = await _dispatch_vision(
            pool, job_id, sem, settings, messages, max_tokens=settings.ocr_max_tokens, on_attempt=_on_attempt
        )
    except Exception:
        if progress is not None:
            progress.page_state(item.page_index, PAGE_FAILED)
        raise
    _record_outcome(stats, outcome)
    if progress is not None:
        progress.page_state(item.page_index, PAGE_DONE)
        progress.stage_update("ocr", done=progress.count_pages(PAGE_DONE))
        if outcome.used_fallback:
            progress.event("fallback", page=item.page_index, worker=worker_label(outcome.worker_url))
    return item.page_index, normalize_ocr_text(outcome.value)


async def _analyze_single_figure(
    pool: WorkerPool,
    job_id: str,
    sem: asyncio.Semaphore | None,
    settings: Settings,
    fig: ExtractedFigure,
    stats: VisionDispatchStats,
    progress: JobProgress | None = None,
) -> None:
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": f"data:{fig.mime_type};base64,{fig.b64_data}"}},
                {"type": "text", "text": FIGURE_ANALYSIS_PROMPT},
            ],
        }
    ]
    rf = {
        "type": "json_schema",
        "json_schema": {"name": "figure_analysis", "schema": FIGURE_ANALYSIS_SCHEMA, "strict": True},
    }
    try:
        outcome = await _dispatch_vision(pool, job_id, sem, settings, messages, max_tokens=512, response_format=rf)
    except Exception:
        # A figure that cannot be classified is kept as an unknown figure. Failing the whole import
        # because a logo could not be checked would be worse than embedding it.
        fig.kind = "unknown"
        fig.should_embed = True
        if progress is not None:
            progress.event("figure_unchecked", page=fig.page)
        return
    _record_outcome(stats, outcome)
    try:
        parsed = json.loads(outcome.value)
        fig.kind = parsed["kind"]
        fig.description = parsed.get("description", "").strip()
        fig.extracted_content = parsed.get("extracted_content", "").strip()
        fig.should_embed = bool(parsed.get("should_embed", True))
        if fig.kind == "decorative":
            fig.should_embed = False
    except Exception:
        fig.kind = "unknown"
        fig.should_embed = True


async def _crop_figures_from_photo(
    pool: WorkerPool,
    job_id: str,
    sem: asyncio.Semaphore | None,
    settings: Settings,
    item: PendingOCRPage,
    ocr_text: str,
    stats: VisionDispatchStats,
) -> list[ExtractedFigure]:
    if "[VISUAL_FIGURE:" not in ocr_text:
        return []

    b64 = base64.b64encode(item.image_bytes).decode("ascii")
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": f"data:{item.mime_type};base64,{b64}"}},
                {
                    "type": "text",
                    "text": (
                        "Locate every non-text visual figure (graph, geometry diagram, chart, or photo, "
                        "excluding plain text and tables) on this page. Return bbox_1000 as "
                        "[ymin, xmin, ymax, xmax] scaled 0..1000."
                    ),
                },
            ],
        }
    ]
    rf = {
        "type": "json_schema",
        "json_schema": {"name": "photo_figures", "schema": PHOTO_FIGURE_DETECT_SCHEMA, "strict": True},
    }
    outcome = await _dispatch_vision(pool, job_id, sem, settings, messages, max_tokens=512, response_format=rf)
    _record_outcome(stats, outcome)

    cropped: list[ExtractedFigure] = []
    try:
        data = json.loads(outcome.value)
        with Image.open(io.BytesIO(item.image_bytes)) as im:
            w, h = im.size
            for idx, f in enumerate(data.get("figures", []), 1):
                bbox = f.get("bbox_1000", [])
                if not isinstance(bbox, list) or len(bbox) != 4:
                    continue
                ymin, xmin, ymax, xmax = bbox
                if ymax <= ymin + 30 or xmax <= xmin + 30:
                    continue
                x0 = max(0, int(xmin * w / 1000))
                y0 = max(0, int(ymin * h / 1000))
                x1 = min(w, int(xmax * w / 1000))
                y1 = min(h, int(ymax * h / 1000))
                crop = im.crop((x0, y0, x1, y1))
                buf = io.BytesIO()
                crop.save(buf, format="PNG", optimize=True)
                fig_id = f"fig_img_p{item.page_index}_{idx}.png"
                cropped.append(
                    ExtractedFigure(
                        fig_id=fig_id,
                        mime_type="image/png",
                        b64_data=base64.b64encode(buf.getvalue()).decode("ascii"),
                        width=crop.width,
                        height=crop.height,
                        page=item.page_index,
                        source="image_crop",
                        kind=f["kind"],
                        description=f["description"],
                        should_embed=True,
                    )
                )
    except Exception:
        return []
    return cropped


async def run_vision_stage(
    bundle: PreprocessedBundle,
    settings: Settings,
    pool: WorkerPool | None = None,
    job_id: str | None = None,
    progress: JobProgress | None = None,
) -> VisionDispatchStats:
    doc = bundle.doc
    stats = VisionDispatchStats()
    pending_figs = [f for f in doc.figures.values() if f.kind == "unknown"]
    if not bundle.ocr_queue and not (pending_figs and settings.enable_figure_vision):
        if progress is not None:
            progress.stage_skip("ocr", "text_layer" if doc.pages else "no_pages")
        return stats
    if progress is not None:
        progress.stage_start("ocr", done=0, total=len(bundle.ocr_queue))

    owned_pool = pool is None
    active_pool = pool or WorkerPool(
        worker_urls=settings.parsed_ocr_workers(),
        worker_model=settings.effective_ocr_worker_model(),
        fallback_url=settings.effective_ocr_base_url(),
        fallback_model=settings.effective_ocr_model(),
        max_retries=settings.ocr_max_retries,
        cooldown_s=settings.worker_cooldown_s,
        slots_per_node=settings.worker_slots_per_node,
        probe_name=settings.worker_probe,
        probe_timeout_s=settings.worker_probe_timeout_s,
    )
    active_job_id = job_id or f"job-{uuid.uuid4().hex[:8]}"
    sem = None if active_pool.worker_urls else asyncio.Semaphore(max(1, settings.ocr_concurrency))
    probed_before = active_pool.probed_unhealthy_count

    try:
        if bundle.ocr_queue:
            t0 = time.monotonic()
            tasks = [
                _ocr_single_page(active_pool, active_job_id, sem, settings, item, stats, progress)
                for item in bundle.ocr_queue
            ]
            results = await asyncio.gather(*tasks)
            page_map = {p.index: p for p in doc.pages}
            item_map = {it.page_index: it for it in bundle.ocr_queue}

            for page_idx, ocr_text in results:
                page = page_map[page_idx]
                page.text = ocr_text
                if doc.file_type == "image" and settings.enable_figure_vision:
                    cropped = await _crop_figures_from_photo(
                        active_pool, active_job_id, sem, settings, item_map[page_idx], ocr_text, stats
                    )
                    for cf in cropped:
                        doc.figures[cf.fig_id] = cf
                        page.figures.append(cf)
                        page.text += f"\n\n[FIGURE: {cf.fig_id} | {cf.kind}: {cf.description}]"
            doc.timings_ms["ocr"] = round((time.monotonic() - t0) * 1000.0, 1)

        pending_figs = [f for f in doc.figures.values() if f.kind == "unknown"]
        if pending_figs and settings.enable_figure_vision:
            t1 = time.monotonic()
            await asyncio.gather(
                *[
                    _analyze_single_figure(active_pool, active_job_id, sem, settings, fig, stats, progress)
                    for fig in pending_figs
                ]
            )
            doc.timings_ms["figure_handling"] = round((time.monotonic() - t1) * 1000.0, 1)

            for page in doc.pages:
                for fig in page.figures:
                    tag = f"[FIGURE: {fig.fig_id}]"
                    if not fig.should_embed and fig.kind == "decorative":
                        page.text = page.text.replace(tag, "")
                    elif fig.kind == "equation_image" and fig.extracted_content and not fig.should_embed:
                        page.text = page.text.replace(tag, f" {fig.extracted_content} ")
                    elif tag in page.text:
                        extra = f" | content: {fig.extracted_content}" if fig.extracted_content else ""
                        page.text = page.text.replace(
                            tag, f"[FIGURE: {fig.fig_id} | kind={fig.kind} | desc={fig.description}{extra}]"
                        )
                    elif fig.should_embed:
                        extra = f" | content: {fig.extracted_content}" if fig.extracted_content else ""
                        page.text += f"\n[FIGURE: {fig.fig_id} | kind={fig.kind} | desc={fig.description}{extra}]"
    except Exception:
        if progress is not None:
            progress.stage_update("ocr", state="failed")
        raise
    finally:
        stats.probed_unhealthy = max(0, active_pool.probed_unhealthy_count - probed_before)
        if owned_pool:
            await active_pool.close()

    if progress is not None:
        progress.stage_done(
            "ocr",
            done=len(bundle.ocr_queue),
            figures=len(pending_figs) if settings.enable_figure_vision else 0,
        )
    return stats
