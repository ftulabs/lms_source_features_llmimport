"""Deterministic Moodle 4.4 XML renderer.

Renders ExtractedQuestion and ExtractedFigure objects into UTF-8 Moodle XML
with CDATA, MathJax-safe HTML, clean minimal HTML styling, OTSL and
Markdown table rendering, localized notices, and base64 @@PLUGINFILE@@ media.
"""

from __future__ import annotations

import html
import re

from lxml import etree

from ..i18n import DEFAULT_LOCALE, get_text
from ..models import ExtractedFigure, ExtractedQuestion

MOODLE_LEGAL_FRACTIONS = {
    1: "100",
    2: "50",
    3: "33.33333",
    4: "25",
    5: "20",
    6: "16.66667",
    7: "14.28571",
    8: "12.5",
    9: "11.11111",
    10: "10",
}

_OTSL_CELL_RE = re.compile(r"<(?:fcel|ecel|lcel|ucel)>")
_OTSL_BLOCK_RE = re.compile(r"(?:<[feul]cel>|<nl>)[\s\S]*?(?:<[feul]cel>|<nl>)[^\n]*")


def _ai_notice_html(locale: str) -> str:
    msg = html.escape(get_text("ai_notice", locale))
    return (
        '<div class="alert alert-warning" style="font-size:0.9em;color:#856404;'
        'background-color:#fff3cd;padding:6px 10px;border-radius:4px;margin-bottom:10px;">'
        f"<em>{msg}</em></div>"
    )


def _cdata(text: str) -> etree.CDATA:
    safe = (text or "").replace("]]>", "]]]]><![CDATA[>")
    return etree.CDATA(safe)


def _add_text_el(parent: etree._Element, tag: str, value: str, use_cdata: bool = False) -> etree._Element:
    el = etree.SubElement(parent, tag)
    el.text = _cdata(value) if use_cdata else value
    return el


def _add_formatted_text(
    parent: etree._Element,
    tag: str,
    html_body: str,
    figures: list[ExtractedFigure] | None = None,
    fmt: str = "html",
) -> etree._Element:
    el = etree.SubElement(parent, tag, format=fmt)
    _add_text_el(el, "text", html_body, use_cdata=True)
    if figures:
        seen: set[str] = set()
        for fig in figures:
            if fig.fig_id in seen or not fig.b64_data:
                continue
            seen.add(fig.fig_id)
            f_el = etree.SubElement(el, "file", name=fig.fig_id, path="/", encoding="base64")
            f_el.text = fig.b64_data
    return el


def _render_otsl_table(otsl: str) -> str:
    """Render OTSL table tags (<fcel>/<ecel>/<nl>) emitted by OCR models into HTML."""
    rows = [r.strip() for r in otsl.strip().split("<nl>") if r.strip()]
    if not rows:
        return ""
    out = [
        '<div style="overflow-x:auto;margin:10px 0;">'
        '<table style="border-collapse:collapse;border:1px solid #cbd5e1;font-size:14px;"><tbody>'
    ]
    for r_idx, row in enumerate(rows):
        matches = list(_OTSL_CELL_RE.finditer(row))
        if not matches:
            out.append(f'<tr><td style="border:1px solid #cbd5e1;padding:6px 10px;">{html.escape(row)}</td></tr>')
            continue
        tag = "th" if r_idx == 0 else "td"
        bg = "background:#f1f5f9;font-weight:600;" if r_idx == 0 else ""
        cells: list[str] = []
        for idx, m in enumerate(matches):
            cell_tag = m.group(0)
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(row)
            cell_text = row[m.end() : end].strip()
            content = "&nbsp;" if cell_tag == "<ecel>" or not cell_text else html.escape(cell_text)
            align = "text-align:center;" if len(cell_text) <= 4 else ""
            cells.append(f'<{tag} style="border:1px solid #cbd5e1;padding:6px 10px;{bg}{align}">{content}</{tag}>')
        out.append("<tr>" + "".join(cells) + "</tr>")
    out.append("</tbody></table></div>")
    return "".join(out)


def _render_inline_md(text: str, figures_map: dict[str, ExtractedFigure], used_figs: list[ExtractedFigure]) -> str:
    tokens: list[tuple[str, str]] = []

    def _stash(rendered_html: str) -> str:
        key = f"@@TOK_{len(tokens)}@@"
        tokens.append((key, rendered_html))
        return key

    def _fig_sub(m: re.Match[str]) -> str:
        fid = m.group(1).strip()
        fig = figures_map.get(fid)
        if not fig or not fig.b64_data:
            return ""
        used_figs.append(fig)
        alt = html.escape(fig.description or fid, quote=True)
        return _stash(
            f'<p><img src="@@PLUGINFILE@@/{html.escape(fid, quote=True)}" alt="{alt}" '
            f'class="img-fluid" style="max-width:100%;height:auto;" /></p>'
        )

    s = re.sub(r"\[\[FIG:([^\]]+)\]\]", _fig_sub, text)
    if "<fcel>" in s:
        s = _OTSL_BLOCK_RE.sub(lambda m: _stash(_render_otsl_table(m.group(0))), s)

    s = re.sub(r"\\\[[\s\S]*?\\\]", lambda m: _stash(html.escape(m.group(0))), s)
    s = re.sub(r"\\\([\s\S]*?\\\)", lambda m: _stash(html.escape(m.group(0))), s)
    s = re.sub(r"`([^`\n]+)`", lambda m: _stash(f"<code>{html.escape(m.group(1))}</code>"), s)

    s = html.escape(s)
    s = re.sub(r"\*\*([^\*\n]+)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"(?<!\*)\*([^\*\n]+)\*(?!\*)", r"<em>\1</em>", s)

    for key, val in tokens:
        s = s.replace(key, val)
    return s


def _render_md_table(
    table_lines: list[str],
    figures_map: dict[str, ExtractedFigure],
    used_figs: list[ExtractedFigure],
) -> str:
    rows: list[list[str]] = []
    for ln in table_lines:
        stripped = ln.strip().strip("|")
        cells = [c.strip() for c in stripped.split("|")]
        if all(re.match(r"^:?-{2,}:?$", c) or c == "" for c in cells):
            continue
        rows.append(cells)
    if not rows:
        return ""
    out = [
        '<div style="overflow-x:auto;margin:10px 0;">'
        '<table style="border-collapse:collapse;border:1px solid #cbd5e1;font-size:14px;">'
    ]
    for r_idx, r in enumerate(rows):
        tag = "th" if r_idx == 0 else "td"
        bg = "background:#f1f5f9;font-weight:600;" if r_idx == 0 else ""
        cells_html = "".join(
            f'<{tag} style="border:1px solid #cbd5e1;padding:6px 10px;{bg}">'
            f'{_render_inline_md(c, figures_map, used_figs)}</{tag}>'
            for c in r
        )
        out.append(f"<tr>{cells_html}</tr>")
    out.append("</table></div>")
    return "".join(out)


def markdown_to_moodle_html(
    md: str,
    figures_map: dict[str, ExtractedFigure],
) -> tuple[str, list[ExtractedFigure]]:
    used_figs: list[ExtractedFigure] = []
    lines = (md or "").splitlines()
    html_parts: list[str] = []

    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if not stripped:
            i += 1
            continue

        if stripped.startswith("```"):
            lang = stripped[3:].strip()
            code_lines: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < len(lines):
                i += 1
            cls = f' class="language-{html.escape(lang, quote=True)}"' if lang else ""
            code_escaped = html.escape("\n".join(code_lines))
            html_parts.append(
                '<pre style="background:#f8f9fa;border:1px solid #e9ecef;border-left:3px solid #495057;'
                'padding:10px 14px;border-radius:3px;font-family:Consolas,Monaco,monospace;'
                f'font-size:13px;line-height:1.45;overflow-x:auto;margin:12px 0;"><code{cls}>{code_escaped}</code></pre>'
            )
            continue

        if stripped.startswith("|") and stripped.endswith("|") and stripped.count("|") >= 2:
            tbl_lines: list[str] = []
            while i < len(lines) and lines[i].strip().startswith("|") and lines[i].strip().endswith("|"):
                tbl_lines.append(lines[i])
                i += 1
            html_parts.append(_render_md_table(tbl_lines, figures_map, used_figs))
            continue

        if re.fullmatch(r"\[\[FIG:[^\]]+\]\]", stripped):
            html_parts.append(_render_inline_md(stripped, figures_map, used_figs))
            i += 1
            continue

        para_lines: list[str] = []
        while i < len(lines):
            cur = lines[i].strip()
            if (
                not cur
                or cur.startswith("```")
                or (cur.startswith("|") and cur.endswith("|") and cur.count("|") >= 2)
                or re.fullmatch(r"\[\[FIG:[^\]]+\]\]", cur)
            ):
                break
            para_lines.append(cur)
            i += 1
        rendered_lines = [_render_inline_md(pl, figures_map, used_figs) for pl in para_lines]
        html_parts.append("<p>" + "<br/>".join(rendered_lines) + "</p>")

    return "\n".join(html_parts), used_figs


def _default_name(q: ExtractedQuestion, idx: int, locale: str) -> str:
    if q.title:
        return q.title[:200]
    prefix = get_text("question_prefix", locale)
    return f"{prefix} {q.number}" if q.number else f"{prefix} {idx}"


def render_moodle_xml(
    questions: list[ExtractedQuestion],
    figures_map: dict[str, ExtractedFigure] | None = None,
    category: str = "",
    include_ai_notice: bool = False,
    locale: str = DEFAULT_LOCALE,
) -> str:
    figs = figures_map or {}
    quiz = etree.Element("quiz")
    notice_html = _ai_notice_html(locale) if include_ai_notice else ""

    if category:
        cat_q = etree.SubElement(quiz, "question", type="category")
        cat_el = etree.SubElement(cat_q, "category")
        _add_text_el(cat_el, "text", f"$course$/{category.strip('/')}")

    for idx, q in enumerate(questions, 1):
        q_el = etree.SubElement(quiz, "question", type=q.qtype)
        name_el = etree.SubElement(q_el, "name")
        _add_text_el(name_el, "text", _default_name(q, idx, locale), use_cdata=True)

        stem_html, used_figs = markdown_to_moodle_html(q.stem, figs)
        used_ids = {f.fig_id for f in used_figs}
        for fid in q.figure_ids:
            if fid not in used_ids and fid in figs and figs[fid].b64_data and figs[fid].should_embed:
                fig = figs[fid]
                used_figs.append(fig)
                alt = html.escape(fig.description or fid, quote=True)
                stem_html += (
                    f'\n<p><img src="@@PLUGINFILE@@/{html.escape(fid, quote=True)}" alt="{alt}" '
                    f'class="img-fluid" style="max-width:100%;height:auto;" /></p>'
                )

        if notice_html and q.qtype != "description":
            stem_html = f"{notice_html}\n{stem_html}"

        _add_formatted_text(q_el, "questiontext", stem_html, figures=used_figs)

        if q.general_feedback:
            fb_html, fb_figs = markdown_to_moodle_html(q.general_feedback, figs)
            _add_formatted_text(q_el, "generalfeedback", fb_html, figures=fb_figs)
        else:
            _add_formatted_text(q_el, "generalfeedback", "")

        grade_val = 0.0 if q.qtype == "description" else q.default_grade
        _add_text_el(q_el, "defaultgrade", f"{grade_val:.7f}")
        _add_text_el(q_el, "penalty", "0.3333333" if q.qtype != "description" else "0.0000000")
        _add_text_el(q_el, "hidden", "0")

        if q.qtype == "multichoice":
            correct_count = sum(1 for o in q.options if o.is_correct is True)
            single = q.single_answer and correct_count <= 1
            _add_text_el(q_el, "single", "true" if single else "false")
            _add_text_el(q_el, "shuffleanswers", "true")
            _add_text_el(q_el, "answernumbering", "ABCD")
            pos_frac = (
                MOODLE_LEGAL_FRACTIONS.get(correct_count, f"{100.0 / correct_count:.5f}")
                if correct_count > 0
                else "0"
            )

            for opt in q.options:
                frac = pos_frac if opt.is_correct is True else "0"
                ans_el = etree.SubElement(q_el, "answer", fraction=frac, format="html")
                opt_html, opt_figs = markdown_to_moodle_html(opt.text, figs)
                _add_text_el(ans_el, "text", opt_html, use_cdata=True)
                for f in opt_figs:
                    f_el = etree.SubElement(ans_el, "file", name=f.fig_id, path="/", encoding="base64")
                    f_el.text = f.b64_data
                _add_formatted_text(ans_el, "feedback", "")

        elif q.qtype == "truefalse":
            t_frac = "100" if q.truefalse_answer is True else "0"
            f_frac = "100" if q.truefalse_answer is False else "0"
            for label, frac in (("true", t_frac), ("false", f_frac)):
                ans_el = etree.SubElement(q_el, "answer", fraction=frac, format="moodle_auto_format")
                _add_text_el(ans_el, "text", label)
                _add_formatted_text(ans_el, "feedback", "")

        elif q.qtype == "shortanswer":
            _add_text_el(q_el, "usecase", "0")
            answers = q.accepted_answers or [""]
            for ans_txt in answers:
                frac = "100" if ans_txt else "0"
                ans_el = etree.SubElement(q_el, "answer", fraction=frac, format="moodle_auto_format")
                _add_text_el(ans_el, "text", ans_txt, use_cdata=True)
                _add_formatted_text(ans_el, "feedback", "")

        elif q.qtype == "numerical":
            answers = q.accepted_answers or ["0"]
            for ans_txt in answers:
                frac = "100" if q.accepted_answers else "0"
                ans_el = etree.SubElement(q_el, "answer", fraction=frac, format="moodle_auto_format")
                _add_text_el(ans_el, "text", ans_txt)
                _add_text_el(ans_el, "tolerance", str(q.numerical_tolerance))
                _add_formatted_text(ans_el, "feedback", "")

        elif q.qtype == "ddwtos":
            _add_text_el(q_el, "shuffleanswers", "1")
            for choice in q.drag_choices:
                db = etree.SubElement(q_el, "dragbox")
                _add_text_el(db, "text", choice, use_cdata=True)
                _add_text_el(db, "group", "1")

        elif q.qtype == "match":
            _add_text_el(q_el, "shuffleanswers", "true")
            for pair in q.match_pairs:
                sub = etree.SubElement(q_el, "subquestion", format="html")
                p_html, p_figs = markdown_to_moodle_html(pair.prompt, figs)
                _add_text_el(sub, "text", p_html, use_cdata=True)
                for f in p_figs:
                    f_el = etree.SubElement(sub, "file", name=f.fig_id, path="/", encoding="base64")
                    f_el.text = f.b64_data
                ans = etree.SubElement(sub, "answer")
                _add_text_el(ans, "text", pair.answer, use_cdata=True)

        elif q.qtype == "coderunner":
            _add_text_el(q_el, "coderunnertype", q.coderunner_type or "python3")
            _add_text_el(q_el, "prototypetype", "0")
            _add_text_el(q_el, "allornothing", "1")
            _add_text_el(q_el, "penaltyregime", "10, 20, ...")
            _add_text_el(q_el, "precheck", "0")
            _add_text_el(q_el, "hidecheck", "0")
            _add_text_el(q_el, "showsource", "0")
            _add_text_el(q_el, "answerboxlines", "18")
            _add_text_el(q_el, "answerboxcolumns", "100")
            _add_text_el(q_el, "answerpreload", "")
            _add_text_el(q_el, "globalextra", "")
            _add_text_el(q_el, "useace", "1")
            _add_text_el(q_el, "resultcolumns", "")
            _add_text_el(q_el, "template", "")
            _add_text_el(q_el, "iscombinatortemplate", "")
            _add_text_el(q_el, "allowmultiplestdins", "")
            _add_text_el(q_el, "answer", "")
            _add_text_el(q_el, "validateonsave", "1")
            _add_text_el(q_el, "testsplitterre", "")
            _add_text_el(q_el, "language", "")
            _add_text_el(q_el, "acelang", "")
            _add_text_el(q_el, "sandbox", "")
            _add_text_el(q_el, "grader", "")
            _add_text_el(q_el, "cputimelimitsecs", "")
            _add_text_el(q_el, "memlimitmb", "")
            _add_text_el(q_el, "sandboxparams", "")
            _add_text_el(q_el, "templateparams", "")
            _add_text_el(q_el, "hoisttemplateparams", "1")
            _add_text_el(q_el, "templateparamslang", "twig")
            _add_text_el(q_el, "templateparamsevalpertry", "0")
            _add_text_el(q_el, "templateparamsevald", "{}")
            _add_text_el(q_el, "twigall", "0")
            _add_text_el(q_el, "uiplugin", "")
            _add_text_el(q_el, "uiparameters", "")
            _add_text_el(q_el, "attachments", "0")
            _add_text_el(q_el, "attachmentsrequired", "0")
            _add_text_el(q_el, "maxfilesize", "10240")
            _add_text_el(q_el, "filenamesregex", "")
            _add_text_el(q_el, "filenamesexplain", "")
            _add_text_el(q_el, "displayfeedback", "1")
            _add_text_el(q_el, "giveupallowed", "0")
            _add_text_el(q_el, "prototypeextra", "")
            tcs_el = etree.SubElement(q_el, "testcases")
            for tc in q.testcases:
                tc_el = etree.SubElement(
                    tcs_el,
                    "testcase",
                    testtype="0",
                    useasexample="1" if tc.use_as_example else "0",
                    hiderestiffail="0",
                    mark="1.0000000",
                )
                for field_name, val in (
                    ("testcode", ""),
                    ("stdin", tc.stdin),
                    ("expected", tc.expected),
                    ("extra", tc.extra),
                    ("display", "SHOW"),
                ):
                    f_wrap = etree.SubElement(tc_el, field_name)
                    _add_text_el(f_wrap, "text", val, use_cdata=True)

        elif q.qtype == "essay":
            _add_text_el(q_el, "responseformat", "editor")
            _add_text_el(q_el, "responserequired", "1")
            _add_text_el(q_el, "responsefieldlines", "10")
            _add_text_el(q_el, "minwordlimit", "")
            _add_text_el(q_el, "maxwordlimit", "")
            _add_text_el(q_el, "attachments", "0")
            _add_text_el(q_el, "attachmentsrequired", "0")
            _add_text_el(q_el, "maxbytes", "0")
            _add_text_el(q_el, "filetypeslist", "")
            _add_formatted_text(q_el, "graderinfo", "")
            _add_formatted_text(q_el, "responsetemplate", "")

    xml_bytes = etree.tostring(
        quiz,
        xml_declaration=True,
        encoding="UTF-8",
        pretty_print=True,
    )
    return xml_bytes.decode("utf-8")
