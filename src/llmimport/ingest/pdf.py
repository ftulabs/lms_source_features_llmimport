"""PDF ingestion with per-page OCR routing, logo deduplication, and figure extraction."""

from __future__ import annotations

import base64
import hashlib
import re
import time

import pymupdf as fitz

from ..config import Settings
from ..models import ExtractedFigure, ProcessedDocument, ProcessedPage
from .common import PendingOCRPage, PreprocessedBundle, normalize_image_bytes


def _count_pua_and_broken_math(text: str) -> tuple[float, int]:
    """Detect private-use glyph corruption from legacy equation fonts in PDF text layers."""
    non_ws = [c for c in text if not c.isspace()]
    if not non_ws:
        return 0.0, 0
    pua = sum(1 for c in non_ws if (0xE000 <= ord(c) <= 0xF8FF) or c == "\ufffd")
    pua_ratio = pua / len(non_ws)

    broken = 0
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if re.search(r"(?:^|\s)[A-D]\.\s*=\s*$", s) or (re.search(r"=\s*$", s) and len(s) < 60):
            broken += 1
        elif re.match(r"^[=+\-−×÷/]+$", s):
            broken += 1
    return pua_ratio, broken


def _cluster_vector_figures(page: fitz.Page) -> list[fitz.Rect]:
    drawings = page.get_drawings()
    if len(drawings) < 8:
        return []
    pw, ph = page.rect.width, page.rect.height
    page_area = pw * ph

    rects: list[fitz.Rect] = []
    for d in drawings:
        r = fitz.Rect(d["rect"])
        if r.is_empty or (r.width < 1 and r.height < 1):
            continue
        if r.get_area() > 0.75 * page_area:
            continue
        if r.y1 < ph * 0.05 or r.y0 > ph * 0.95:
            continue
        if r.height < 2.5 and r.width > pw * 0.55:
            continue
        rects.append(r)

    if len(rects) < 8:
        return []

    margin = 14.0
    clusters: list[tuple[fitz.Rect, int]] = []
    for r in rects:
        expanded = fitz.Rect(r.x0 - margin, r.y0 - margin, r.x1 + margin, r.y1 + margin)
        merged_idx = [i for i, (cr, _) in enumerate(clusters) if cr.intersects(expanded)]
        if not merged_idx:
            clusters.append((fitz.Rect(r), 1))
        else:
            new_r = fitz.Rect(r)
            count = 1
            for idx in reversed(merged_idx):
                cr, cnt = clusters.pop(idx)
                new_r |= cr
                count += cnt
            clusters.append((new_r, count))

    fig_rects: list[fitz.Rect] = []
    for cr, cnt in clusters:
        if cnt >= 10 and cr.width >= 75 and cr.height >= 55 and cr.get_area() <= 0.65 * page_area:
            fig_rects.append(
                fitz.Rect(
                    max(0, cr.x0 - 16),
                    max(0, cr.y0 - 14),
                    min(pw, cr.x1 + 16),
                    min(ph, cr.y1 + 14),
                )
            )
    return fig_rects


def _extract_pdf_page_figures(
    pdf: fitz.Document,
    page: fitz.Page,
    page_num: int,
    max_edge: int,
    ignored_xrefs: set[int] | None = None,
) -> list[ExtractedFigure]:
    figs: list[ExtractedFigure] = []
    pw, ph = page.rect.width, page.rect.height
    page_area = pw * ph
    seen_rects: list[fitz.Rect] = []
    skip_xrefs = ignored_xrefs or set()

    for img_info in page.get_images(full=True):
        xref = img_info[0]
        if xref in skip_xrefs:
            continue
        rects = page.get_image_rects(xref)
        if not rects:
            continue
        r = rects[0]
        if r.width < 45 or r.height < 45 or r.get_area() > 0.80 * page_area:
            continue
        try:
            base_img = pdf.extract_image(xref)
            norm_bytes, mime, w, h = normalize_image_bytes(base_img["image"], max_edge=max_edge, prefer_png=True)
        except Exception:
            continue
        if w < 45 or h < 45:
            continue
        fig_id = f"fig_p{page_num}_{len(figs) + 1}.png"
        figs.append(
            ExtractedFigure(
                fig_id=fig_id,
                mime_type=mime,
                b64_data=base64.b64encode(norm_bytes).decode("ascii"),
                width=w,
                height=h,
                page=page_num,
                source="pdf_embedded",
            )
        )
        seen_rects.append(r)

    for vrect in _cluster_vector_figures(page):
        if any((vrect & sr).get_area() > 0.5 * vrect.get_area() for sr in seen_rects):
            continue
        try:
            pix = page.get_pixmap(clip=vrect, dpi=180, alpha=False)
            norm_bytes, mime, w, h = normalize_image_bytes(pix.tobytes("png"), max_edge=max_edge, prefer_png=True)
        except Exception:
            continue
        fig_id = f"fig_p{page_num}_{len(figs) + 1}.png"
        figs.append(
            ExtractedFigure(
                fig_id=fig_id,
                mime_type=mime,
                b64_data=base64.b64encode(norm_bytes).decode("ascii"),
                width=w,
                height=h,
                page=page_num,
                source="pdf_vector_crop",
            )
        )
        seen_rects.append(vrect)

    return figs


def process_pdf(raw_bytes: bytes, filename: str, settings: Settings) -> PreprocessedBundle:
    t0 = time.monotonic()
    pdf = fitz.open(stream=raw_bytes, filetype="pdf")
    pages: list[ProcessedPage] = []
    all_figures: dict[str, ExtractedFigure] = {}
    ocr_queue: list[PendingOCRPage] = []

    try:
        # Skip repeated header, footer, or watermark images recurring across 3+ pages.
        ignored_xrefs: set[int] = set()
        if len(pdf) >= 4:
            xref_hash: dict[int, str] = {}
            hash_pages: dict[str, set[int]] = {}
            for pi in range(len(pdf)):
                for img_info in pdf[pi].get_images(full=True):
                    xref = img_info[0]
                    if xref not in xref_hash:
                        try:
                            blob = pdf.extract_image(xref)["image"]
                            xref_hash[xref] = hashlib.sha1(blob).hexdigest()
                        except Exception:
                            xref_hash[xref] = f"xref:{xref}"
                    hash_pages.setdefault(xref_hash[xref], set()).add(pi)
            repeated_hashes = {h for h, pset in hash_pages.items() if len(pset) >= 3}
            ignored_xrefs = {x for x, h in xref_hash.items() if h in repeated_hashes}

        for i in range(len(pdf)):
            page_num = i + 1
            page = pdf[i]
            native_text = page.get_text("text") or ""
            non_ws_chars = len(re.sub(r"\s+", "", native_text))
            pua_ratio, broken_math = _count_pua_and_broken_math(native_text)

            page_figs = _extract_pdf_page_figures(pdf, page, page_num, settings.max_image_edge, ignored_xrefs)
            for f in page_figs:
                all_figures[f.fig_id] = f

            notes: list[str] = []
            has_visuals = bool(page.get_images(full=True)) or len(page.get_drawings()) >= 8
            if non_ws_chars == 0 or (non_ws_chars < settings.pdf_min_native_chars and has_visuals):
                route = "full_ocr"
                notes.append(f"scanned or low-text page ({non_ws_chars} chars)")
            elif pua_ratio > settings.pdf_max_pua_ratio or broken_math >= 3:
                route = "hybrid_ocr"
                notes.append(f"corrupted equation layer detected (pua={pua_ratio:.4f}, broken_lines={broken_math})")
            else:
                route = "native_text"
                if page_figs:
                    notes.append(f"{len(page_figs)} figure(s) extracted alongside native text")

            if route in ("full_ocr", "hybrid_ocr"):
                pix = page.get_pixmap(dpi=settings.pdf_render_dpi, alpha=False)
                img_bytes, mime, _, _ = normalize_image_bytes(
                    pix.tobytes("png"), max_edge=settings.max_image_edge, prefer_png=False
                )
                ocr_queue.append(
                    PendingOCRPage(
                        page_index=page_num,
                        image_bytes=img_bytes,
                        mime_type=mime,
                        native_text_hint=native_text if route == "hybrid_ocr" else "",
                        figure_ids=[f.fig_id for f in page_figs],
                        route=route,
                    )
                )
                pages.append(ProcessedPage(index=page_num, route=route, text="", figures=page_figs, notes=notes))
            else:
                text_out = native_text.strip()
                if page_figs:
                    fig_tags = "\n".join(f"[FIGURE: {f.fig_id}]" for f in page_figs)
                    text_out = f"{text_out}\n\n{fig_tags}"
                pages.append(
                    ProcessedPage(index=page_num, route="native_text", text=text_out, figures=page_figs, notes=notes)
                )
    finally:
        pdf.close()

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
    processed = ProcessedDocument(
        filename=filename,
        file_type="pdf",
        pages=pages,
        figures=all_figures,
        timings_ms={"doc_processing": elapsed_ms},
    )
    return PreprocessedBundle(doc=processed, ocr_queue=ocr_queue)
