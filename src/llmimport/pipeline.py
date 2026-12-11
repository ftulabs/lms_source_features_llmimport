"""End-to-end orchestrator for the document-to-Moodle-XML pipeline."""

from __future__ import annotations

import asyncio
import re
import time
from typing import Literal
import uuid

from .backends import WorkerPool
from .config import Settings, settings as default_settings
from .exporters import render_moodle_xml, validate_moodle_xml
from .i18n import normalize_locale
from .ingest import preprocess_input
from .models import ExtractedQuestion, PipelineResult
from .progress import PAGE_QUEUED, PAGE_TEXT, JobProgress
from .stages import extract_questions, run_vision_stage, try_parse_rules


def sanitize_questions_for_moodle(questions: list[ExtractedQuestion]) -> list[ExtractedQuestion]:
    repaired: list[ExtractedQuestion] = []
    for q in questions:
        q = q.model_copy(deep=True)
        if q.qtype == "multichoice" and len(q.options) < 2:
            q.qtype = "essay"
            q.options = []
        elif q.qtype == "ddwtos":
            placeholders = [int(m) for m in re.findall(r"\[\[(\d+)\]\]", q.stem)]
            if not q.drag_choices or not placeholders or any(p < 1 or p > len(q.drag_choices) for p in placeholders):
                q.qtype = "essay"
                q.drag_choices = []
        elif q.qtype == "numerical" and q.accepted_answers:
            valid_nums = []
            for a in q.accepted_answers:
                cand = a.replace(",", ".").strip()
                try:
                    float(cand)
                    valid_nums.append(cand)
                except ValueError:
                    pass
            if valid_nums:
                q.accepted_answers = valid_nums
            else:
                q.qtype = "shortanswer"
        elif q.qtype == "match" and len(q.match_pairs) < 2:
            q.qtype = "essay"
            q.match_pairs = []
        repaired.append(q)
    return repaired


async def run_pipeline(
    raw_bytes: bytes,
    filename: str,
    cfg: Settings | None = None,
    category: str = "",
    include_ai_notice: bool | None = None,
    locale: str | None = None,
    pool: WorkerPool | None = None,
    job_id: str | None = None,
    progress: JobProgress | None = None,
) -> PipelineResult:
    active_cfg = cfg or default_settings
    active_locale = normalize_locale(locale, fallback=active_cfg.default_locale)
    active_job_id = job_id or f"job-{uuid.uuid4().hex[:8]}"
    t_total = time.monotonic()

    if progress is not None:
        progress.stage_start("ingest")
    # Parsing is CPU-bound, so keep it off the event loop and let status polls through.
    bundle = await asyncio.to_thread(preprocess_input, raw_bytes, filename, active_cfg)
    doc = bundle.doc
    if progress is not None:
        queued_pages = {item.page_index for item in bundle.ocr_queue}
        progress.set_pages([PAGE_QUEUED if p.index in queued_pages else PAGE_TEXT for p in doc.pages])
        progress.stage_done(
            "ingest",
            text_pages=len(doc.pages) - len(queued_pages),
            scan_pages=len(queued_pages),
        )

    vision_stats = await run_vision_stage(
        bundle, active_cfg, pool=pool, job_id=active_job_id, progress=progress
    )

    notice = active_cfg.include_ai_notice if include_ai_notice is None else include_ai_notice
    extraction_method: Literal["rule_based", "llm"] = "llm"
    llm_endpoint_used = ""
    questions: list[ExtractedQuestion] = []
    xml_str = ""
    report = None

    if progress is not None:
        if not active_cfg.enable_rule_parser:
            progress.stage_skip("rules", "disabled")
        else:
            progress.stage_start("rules")

    if active_cfg.enable_rule_parser:
        t_rules = time.monotonic()
        rule_questions, rule_ok = try_parse_rules(doc, locale=active_locale)
        if progress is not None:
            progress.stage_done("rules", complete=False)
        if rule_ok and rule_questions:
            cand_xml = render_moodle_xml(
                rule_questions,
                doc.figures,
                category=category,
                include_ai_notice=notice,
                locale=active_locale,
            )
            cand_report = validate_moodle_xml(cand_xml)
            if cand_report.valid:
                questions = rule_questions
                xml_str = cand_xml
                report = cand_report
                extraction_method = "rule_based"
                doc.timings_ms["rule_parse"] = round((time.monotonic() - t_rules) * 1000.0, 1)
                if progress is not None:
                    progress.stage_update("rules", complete=True)
                    progress.stage_skip("llm", "rules_complete")
                    progress.set_questions([(q.stem, q.qtype) for q in questions])

    if report is None:
        llm_meta: dict[str, str] = {}
        questions = await extract_questions(
            doc, active_cfg, pool=pool, job_id=active_job_id, meta_out=llm_meta, progress=progress
        )
        llm_endpoint_used = llm_meta.get("llm_endpoint_used", "")
        if progress is not None:
            progress.set_questions([(q.stem, q.qtype) for q in questions])

        t_render = time.monotonic()
        if progress is not None:
            progress.stage_start("export")
        xml_str = render_moodle_xml(
            questions,
            doc.figures,
            category=category,
            include_ai_notice=notice,
            locale=active_locale,
        )
        report = validate_moodle_xml(xml_str)

        if not report.valid and questions:
            questions = sanitize_questions_for_moodle(questions)
            xml_str = render_moodle_xml(
                questions,
                doc.figures,
                category=category,
                include_ai_notice=notice,
                locale=active_locale,
            )
            report = validate_moodle_xml(xml_str)

        doc.timings_ms["render_and_validate"] = round((time.monotonic() - t_render) * 1000.0, 1)
        if progress is not None:
            progress.stage_done("export")
    elif progress is not None:
        progress.stage_start("export")
        progress.stage_done("export", ms=0)

    doc.timings_ms["total"] = round((time.monotonic() - t_total) * 1000.0, 1)

    routes = sorted({p.route for p in doc.pages})
    figs_summary = [
        {
            "fig_id": f.fig_id,
            "page": f.page,
            "source": f.source,
            "kind": f.kind,
            "should_embed": f.should_embed,
            "width": f.width,
            "height": f.height,
            "description": f.description,
        }
        for f in doc.figures.values()
    ]

    return PipelineResult(
        filename=filename,
        file_type=doc.file_type,
        xml=xml_str,
        questions=questions,
        validation=report,
        figures_summary=figs_summary,
        timings_ms=doc.timings_ms,
        routes_used=routes,
        extraction_method=extraction_method,
        vision_workers_used=vision_stats.workers_used,
        vision_retries=vision_stats.retries,
        vision_probed_unhealthy=vision_stats.probed_unhealthy,
        vision_fallback_used=vision_stats.fallback_used,
        llm_endpoint_used=llm_endpoint_used,
        locale=active_locale,
    )
