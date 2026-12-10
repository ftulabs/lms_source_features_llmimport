"""DOCX ingestion with OMML-to-LaTeX conversion, answer highlights, tables, and media."""

from __future__ import annotations

import base64
import hashlib
import io
import time
from typing import Any

from docx import Document
from lxml import etree

from ..config import Settings
from ..models import ExtractedFigure, ProcessedDocument, ProcessedPage
from .common import PreprocessedBundle, normalize_image_bytes

NS_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
NS_M = "http://schemas.openxmlformats.org/officeDocument/2006/math"
NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS_V = "urn:schemas-microsoft-com:vml"

OMML_SYMBOL_MAP = {
    "×": r"\times ",
    "÷": r"\div ",
    "±": r"\pm ",
    "≤": r"\le ",
    "≥": r"\ge ",
    "≠": r"\ne ",
    "≈": r"\approx ",
    "∞": r"\infty ",
    "∈": r"\in ",
    "∉": r"\notin ",
    "⊂": r"\subset ",
    "⊆": r"\subseteq ",
    "∪": r"\cup ",
    "∩": r"\cap ",
    "ℝ": r"\mathbb{R}",
    "ℕ": r"\mathbb{N}",
    "ℤ": r"\mathbb{Z}",
    "ℚ": r"\mathbb{Q}",
    "→": r"\to ",
    "⇒": r"\Rightarrow ",
    "⇔": r"\Leftrightarrow ",
    "∀": r"\forall ",
    "∃": r"\exists ",
    "π": r"\pi ",
    "α": r"\alpha ",
    "β": r"\beta ",
    "γ": r"\gamma ",
    "δ": r"\delta ",
    "Δ": r"\Delta ",
    "θ": r"\theta ",
    "λ": r"\lambda ",
    "φ": r"\varphi ",
    "ϕ": r"\phi ",
    "ω": r"\omega ",
    "∑": r"\sum ",
    "∫": r"\int ",
    "∏": r"\prod ",
    "⊥": r"\perp ",
    "∥": r"\parallel ",
    "∠": r"\angle ",
    "°": r"^\circ",
    "−": "-",
}


def _omml_to_latex(el: etree._Element) -> str:
    tag = etree.QName(el).localname

    if tag == "t":
        txt = el.text or ""
        for k, v in OMML_SYMBOL_MAP.items():
            txt = txt.replace(k, v)
        return txt

    if tag == "f":
        num = el.find(f"{{{NS_M}}}num")
        den = el.find(f"{{{NS_M}}}den")
        return rf"\frac{{{_omml_children(num)}}}{{{_omml_children(den)}}}"

    if tag == "sSup":
        return f"{_omml_children(el.find(f'{{{NS_M}}}e'))}^{{{_omml_children(el.find(f'{{{NS_M}}}sup'))}}}"

    if tag == "sSub":
        return f"{_omml_children(el.find(f'{{{NS_M}}}e'))}_{{{_omml_children(el.find(f'{{{NS_M}}}sub'))}}}"

    if tag == "sSubSup":
        base = _omml_children(el.find(f"{{{NS_M}}}e"))
        sub = _omml_children(el.find(f"{{{NS_M}}}sub"))
        sup = _omml_children(el.find(f"{{{NS_M}}}sup"))
        return f"{base}_{{{sub}}}^{{{sup}}}"

    if tag == "rad":
        deg_s = _omml_children(el.find(f"{{{NS_M}}}deg")).strip()
        e_s = _omml_children(el.find(f"{{{NS_M}}}e"))
        return rf"\sqrt[{deg_s}]{{{e_s}}}" if deg_s else rf"\sqrt{{{e_s}}}"

    if tag == "nary":
        pr = el.find(f"{{{NS_M}}}naryPr")
        chr_el = pr.find(f"{{{NS_M}}}chr") if pr is not None else None
        op_char = chr_el.get(f"{{{NS_M}}}val", "∫") if chr_el is not None else "∫"
        res = OMML_SYMBOL_MAP.get(op_char, r"\int ")
        sub_s = _omml_children(el.find(f"{{{NS_M}}}sub")).strip()
        sup_s = _omml_children(el.find(f"{{{NS_M}}}sup")).strip()
        e_el = el.find(f"{{{NS_M}}}e")
        if sub_s:
            res += f"_{{{sub_s}}}"
        if sup_s:
            res += f"^{{{sup_s}}}"
        if e_el is not None:
            res += f" {_omml_children(e_el)}"
        return res

    if tag == "d":
        pr = el.find(f"{{{NS_M}}}dPr")
        beg, end = "(", ")"
        if pr is not None:
            b_el = pr.find(f"{{{NS_M}}}begChr")
            e_el = pr.find(f"{{{NS_M}}}endChr")
            if b_el is not None:
                beg = b_el.get(f"{{{NS_M}}}val", "(")
            if e_el is not None:
                end = e_el.get(f"{{{NS_M}}}val", ")")
        inner = ", ".join(_omml_children(c) for c in el.findall(f"{{{NS_M}}}e"))
        return rf"\left{beg}{inner}\right{end}"

    if tag == "m":
        rows = [" & ".join(_omml_children(e).strip() for e in mr.findall(f"{{{NS_M}}}e")) for mr in el.findall(f"{{{NS_M}}}mr")]
        return r"\begin{pmatrix}" + r" \\ ".join(rows) + r"\end{pmatrix}"

    if tag in ("rPr", "ctrlPr", "fPr", "dPr", "naryPr", "radPr", "sSupPr", "sSubPr", "mPr"):
        return ""

    return _omml_children(el)


def _omml_children(el: etree._Element | None) -> str:
    if el is None:
        return ""
    return "".join(_omml_to_latex(child) for child in el)


def _run_is_highlighted_answer(run_el: etree._Element) -> bool:
    rpr = run_el.find(f"{{{NS_W}}}rPr")
    if rpr is None:
        return False
    u = rpr.find(f"{{{NS_W}}}u")
    if u is not None and u.get(f"{{{NS_W}}}val", "single") != "none":
        return True
    color = rpr.find(f"{{{NS_W}}}color")
    if color is not None:
        val = (color.get(f"{{{NS_W}}}val") or "").upper()
        if val and val not in ("000000", "AUTO", "FFFFFF", "222222", "333333"):
            return True
    hl = rpr.find(f"{{{NS_W}}}highlight")
    if hl is not None and (hl.get(f"{{{NS_W}}}val") or "none") != "none":
        return True
    return False


def _extract_paragraph_text(
    p_el: etree._Element,
    doc_part: Any,
    figures: dict[str, ExtractedFigure],
    hash_to_fig: dict[str, str],
    max_edge: int,
) -> str:
    parts: list[str] = []

    def handle_blip(rid: str) -> None:
        if not rid or rid not in doc_part.related_parts:
            return
        blob = doc_part.related_parts[rid].blob
        digest = hashlib.sha1(blob).hexdigest()
        if digest in hash_to_fig:
            parts.append(f" [FIGURE: {hash_to_fig[digest]}] ")
            return
        try:
            norm_bytes, mime, w, h = normalize_image_bytes(blob, max_edge=max_edge, prefer_png=True)
        except Exception:
            return
        if w < 24 or h < 24:
            return
        fig_id = f"fig_docx_{len(figures) + 1}.png"
        figures[fig_id] = ExtractedFigure(
            fig_id=fig_id,
            mime_type=mime,
            b64_data=base64.b64encode(norm_bytes).decode("ascii"),
            width=w,
            height=h,
            page=1,
            source="docx_media",
        )
        hash_to_fig[digest] = fig_id
        parts.append(f" [FIGURE: {fig_id}] ")

    for child in p_el:
        lname = etree.QName(child).localname
        if lname == "r":
            for blip in child.findall(f".//{{{NS_A}}}blip"):
                rid = blip.get(f"{{{NS_R}}}embed") or blip.get(f"{{{NS_R}}}link")
                if rid:
                    handle_blip(rid)
            for imdata in child.findall(f".//{{{NS_V}}}imagedata"):
                rid = imdata.get(f"{{{NS_R}}}id")
                if rid:
                    handle_blip(rid)
            run_chunks: list[str] = []
            for rchild in child:
                rlname = etree.QName(rchild).localname
                if rlname == "t" and rchild.text:
                    run_chunks.append(rchild.text)
                elif rlname == "tab":
                    run_chunks.append("\t")
                elif rlname == "br":
                    run_chunks.append("\n")
            txt = "".join(run_chunks)
            if txt:
                parts.append(f"[MARKED:{txt}]" if (_run_is_highlighted_answer(child) and txt.strip()) else txt)
        elif lname == "oMath":
            latex = _omml_to_latex(child).strip()
            if latex:
                parts.append(rf"\({latex}\)")
        elif lname == "oMathPara":
            latex = _omml_to_latex(child).strip()
            if latex:
                parts.append(rf"\[{latex}\]")
        elif lname == "hyperlink":
            txt = "".join(child.itertext())
            if txt:
                parts.append(txt)

    return "".join(parts).strip()


def process_docx(raw_bytes: bytes, filename: str, settings: Settings) -> PreprocessedBundle:
    t0 = time.monotonic()
    doc = Document(io.BytesIO(raw_bytes))
    figures: dict[str, ExtractedFigure] = {}
    hash_to_fig: dict[str, str] = {}
    lines: list[str] = []

    for child in doc.element.body:
        lname = etree.QName(child).localname
        if lname == "p":
            txt = _extract_paragraph_text(child, doc.part, figures, hash_to_fig, settings.max_image_edge)
            if txt:
                lines.append(txt)
        elif lname == "tbl":
            rows_md: list[str] = []
            for tr in child.findall(f"{{{NS_W}}}tr"):
                cells = []
                for tc in tr.findall(f"{{{NS_W}}}tc"):
                    cell_parts = [
                        _extract_paragraph_text(p, doc.part, figures, hash_to_fig, settings.max_image_edge)
                        for p in tc.findall(f"{{{NS_W}}}p")
                    ]
                    cells.append(" ".join(p for p in cell_parts if p).replace("|", "\\|").replace("\n", " "))
                if cells:
                    rows_md.append("| " + " | ".join(cells) + " |")
            if rows_md:
                ncols = rows_md[0].count("|") - 1
                if ncols > 0:
                    sep = "| " + " | ".join(["---"] * ncols) + " |"
                    lines.append("\n".join([rows_md[0], sep, *rows_md[1:]]))

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
    page = ProcessedPage(
        index=1,
        route="docx_native",
        text="\n\n".join(lines),
        figures=list(figures.values()),
        notes=[f"extracted {len(figures)} embedded image(s) from docx"],
    )
    processed = ProcessedDocument(
        filename=filename,
        file_type="docx",
        pages=[page],
        figures=figures,
        timings_ms={"doc_processing": elapsed_ms},
    )
    return PreprocessedBundle(doc=processed, ocr_queue=[])
