"""Deterministic OCR normalization and rule-based question parser.

Normalizes raw OCR output into uniform Markdown with MathJax delimiters and
parses cleanly structured multiple-choice, drag-and-drop, and CodeRunner exams
directly in Python before escalating ambiguous documents to the LLM parser.
"""

from __future__ import annotations

import re

from ..i18n import DEFAULT_LOCALE, get_text
from ..models import (
    CodeTestCase,
    ExtractedQuestion,
    MCQOption,
    ProcessedDocument,
)

_PREAMBLE_RE = re.compile(
    r"^(?:Here is (?:the |a )?(?:complete |faithful )?transcription[^\n]*:\s*\n+)+",
    re.IGNORECASE,
)
_OUTER_MD_FENCE_RE = re.compile(r"^```(?:markdown|md)?\s*\n([\s\S]*?)\n```\s*$")
_PAGE_FOOTER_RE = re.compile(
    r"(?im)^(?:Trang\s+\d+\s*/\s*\d+(?:\s*[-–]\s*Mã đề[^\n]*)?|Page\s+\d+\s+of\s+\d+)\s*$"
)
_FIGURE_TAG_RE = re.compile(r"\[FIGURE:\s*([^\s|\]]+)[^\]]*\]")
_MARKED_RE = re.compile(r"\[MARKED:(.*?)\]")

_Q_HEADER_RE = re.compile(
    r"(?im)^(?:\*{1,2})?(?:#{1,4}\s*)?"
    r"((?:Câu|Bài|Question|Problem)\s*\d+\s*(?:\([^)\n]*\))?\s*[:.]"
    r"|Câu hỏi\s+[^\n:]{2,50}:)"
    r"(?:\*{1,2})?"
)
_ANSWER_SECTION_RE = re.compile(
    r"(?im)^(?:#+\s*(?:Câu|Question)\s*1\b"
    r"|ĐÁP ÁN(?:\s+VÀ\s+LỜI\s+GIẢI[^\n]*)?\s*$"
    r"|BẢNG\s+ĐÁP\s+ÁN[^\n]*$"
    r"|ANSWER\s+KEY\b[^\n]*$)"
)
_OPT_LINE_RE = re.compile(r"^(?:\*{1,2})?([A-F])\.\s*(.+?)(?:\*{1,2})?$")


def normalize_ocr_text(text: str) -> str:
    """Normalize worker OCR output into consistent Markdown and MathJax delimiters."""
    s = (text or "").strip()
    s = _PREAMBLE_RE.sub("", s).strip()
    m = _OUTER_MD_FENCE_RE.match(s)
    if m:
        s = m.group(1).strip()

    s = re.sub(
        r'<div[^>]*data-label="Page-(?:Header|Footer)"[^>]*>[\s\S]*?</div>',
        "",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"<math[^>]*display=[\"']block[\"'][^>]*>([\s\S]*?)</math>", r"\\[\1\\]", s)
    s = re.sub(r"<math[^>]*>([\s\S]*?)</math>", r"\\(\1\\)", s)

    # Convert dollar math delimiters outside fenced code blocks so literal symbols in code stay intact.
    parts = re.split(r"(```[\s\S]*?```)", s)
    for idx in range(0, len(parts), 2):
        seg = parts[idx]
        seg = re.sub(r"\$\$([\s\S]+?)\$\$", r"\\[\1\\]", seg)
        seg = re.sub(r"(?<!\\)\$([^\$\n]+?)(?<!\\)\$", r"\\(\1\\)", seg)
        seg = _PAGE_FOOTER_RE.sub("", seg)
        parts[idx] = seg
    s = "".join(parts)

    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def _extract_figures(text: str, valid_figs: set[str]) -> tuple[str, list[str]]:
    fig_ids: list[str] = []

    def _repl(match: re.Match[str]) -> str:
        fid = match.group(1).strip()
        if fid in valid_figs:
            if fid not in fig_ids:
                fig_ids.append(fid)
            return f"[[FIG:{fid}]]"
        return ""

    cleaned = _FIGURE_TAG_RE.sub(_repl, text)
    return cleaned.strip(), fig_ids


def _parse_grade(header: str) -> float:
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:điểm|points?|pts?)", header, re.IGNORECASE)
    if not m:
        return 1.0
    try:
        val = float(m.group(1).replace(",", "."))
        return val if val > 0 else 1.0
    except ValueError:
        return 1.0


def _format_title(prefix: str, number: str, snippet: str) -> str:
    clean = snippet.strip()
    if number and clean:
        return f"{prefix} {number}: {clean[:70]}"
    if clean:
        return clean[:80]
    return f"{prefix} {number}".strip()


def _parse_mcq_block(
    number: str,
    body: str,
    grade: float,
    fig_ids: list[str],
    q_prefix: str,
) -> ExtractedQuestion | None:
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    stem_lines: list[str] = []
    options: list[MCQOption] = []
    explicit_correct: str | None = None
    marked_correct: list[str] = []

    for ln in lines:
        low = ln.lower()
        m_ans = re.match(
            r"^(?:\*{1,2})?(?:đáp án đúng|đáp án|correct answer|answer)\s*:\s*([A-F])\b",
            low,
            re.IGNORECASE,
        )
        if m_ans:
            explicit_correct = m_ans.group(1).upper()
            continue

        is_marked = False
        unmarked = ln
        if "[MARKED:" in ln:
            is_marked = True
            unmarked = _MARKED_RE.sub(r"\1", ln).strip()

        m_opt = _OPT_LINE_RE.match(unmarked)
        if m_opt:
            lbl = m_opt.group(1).upper()
            opt_txt = m_opt.group(2).strip()
            options.append(MCQOption(label=lbl, text=opt_txt, is_correct=None))
            if is_marked:
                marked_correct.append(lbl)
        else:
            if options:
                return None
            stem_lines.append(unmarked)

    if len(options) < 2 or not stem_lines:
        return None

    labels = [o.label for o in options]
    expected_labels = [chr(ord("A") + i) for i in range(len(options))]
    if labels != expected_labels:
        return None

    correct_set: set[str] = set()
    if explicit_correct:
        correct_set.add(explicit_correct)
    elif len(marked_correct) == 1:
        correct_set.add(marked_correct[0])

    if correct_set:
        for opt in options:
            opt.is_correct = opt.label in correct_set

    stem = "\n".join(stem_lines).strip()
    return ExtractedQuestion(
        number=number,
        title=_format_title(q_prefix, number, stem),
        qtype="multichoice",
        stem=stem,
        default_grade=grade,
        figure_ids=fig_ids,
        single_answer=len(correct_set) <= 1,
        options=options,
    )


def _parse_ddwtos_block(
    number: str,
    body: str,
    grade: float,
    fig_ids: list[str],
    q_prefix: str,
    dd_title: str,
) -> ExtractedQuestion | None:
    m_choices = re.search(r"(?im)^.*?(?:từ để kéo thả|word bank|choices?)\s*:\s*(.+)$", body)
    if not m_choices:
        return None
    choices = [c.strip() for c in re.findall(r"\[([^\[\]]+)\]", m_choices.group(1)) if c.strip()]
    if not choices:
        return None

    stem_raw = body[: m_choices.start()].strip()
    blanks = re.findall(r"_{3,}", stem_raw)
    if len(blanks) != len(choices):
        return None

    idx = 0

    def _sub_blank(_: re.Match[str]) -> str:
        nonlocal idx
        idx += 1
        return f"[[{idx}]]"

    stem = re.sub(r"_{3,}", _sub_blank, stem_raw)
    title = f"{q_prefix} {number}: {dd_title}" if number else dd_title
    return ExtractedQuestion(
        number=number,
        title=title,
        qtype="ddwtos",
        stem=stem,
        default_grade=grade,
        figure_ids=fig_ids,
        drag_choices=choices,
    )


def _parse_coderunner_testcases(body: str) -> tuple[str, list[CodeTestCase]]:
    tcs: list[CodeTestCase] = []

    table_re = re.compile(
        r"(?im)^\|\s*input\s*\|\s*output\s*\|\s*\n\|(?:\s*-+\s*\|){2}\s*\n((?:\|.*\|\s*\n?)+)"
    )
    m_tbl = table_re.search(body)
    if m_tbl:
        for row in m_tbl.group(1).strip().splitlines():
            cols = [c.strip() for c in row.strip().strip("|").split("|")]
            if len(cols) >= 2 and (cols[0] or cols[1]):
                tcs.append(CodeTestCase(stdin=cols[0], expected=cols[1]))
        cleaned = (body[: m_tbl.start()] + "\n" + body[m_tbl.end() :]).strip()
        return cleaned, tcs

    sample_re = re.compile(
        r"(?is)[ \t]*(?:Ví dụ|Testcase|Sample)\s*\d+[^\n]*\n+"
        r"[ \t]*Input\s*:\s*\n?(.*?)\n+[ \t]*Output\s*:\s*\n?(.*?)(?=\n+[ \t]*(?:Ví dụ|Testcase|Sample)\s*\d+|\Z)"
    )
    matches = list(sample_re.finditer(body))
    if matches:
        for m in matches:
            stdin = "\n".join(ln.strip() for ln in m.group(1).strip().splitlines())
            expected = "\n".join(ln.strip() for ln in m.group(2).strip().splitlines())
            if stdin or expected:
                tcs.append(CodeTestCase(stdin=stdin, expected=expected))
        cleaned = body[: matches[0].start()].strip()
        return cleaned, tcs

    return body.strip(), tcs


def _parse_coderunner_block(
    number: str,
    header: str,
    body: str,
    grade: float,
    fig_ids: list[str],
    q_prefix: str,
) -> ExtractedQuestion | None:
    combined_low = (header + "\n" + body).lower()
    if not any(k in combined_low for k in ("coderunner", "icpc")):
        return None

    lang = "python3"
    if re.search(r"(?<!\w)c\+\+(?!\w)|\bcpp\b", combined_low):
        lang = "cpp_program"
    elif re.search(r"\bjava\b", combined_low):
        lang = "java_program"

    stem, tcs = _parse_coderunner_testcases(body)
    first_line = next((ln.strip() for ln in stem.splitlines() if ln.strip()), "")
    first_line = re.sub(r"^(?:Tên bài toán|Problem name)\s*:\s*", "", first_line, flags=re.IGNORECASE)
    return ExtractedQuestion(
        number=number,
        title=_format_title(q_prefix, number, first_line),
        qtype="coderunner",
        stem=stem,
        default_grade=grade,
        figure_ids=fig_ids,
        coderunner_type=lang,
        testcases=tcs,
    )


def try_parse_rules(
    doc: ProcessedDocument,
    locale: str = DEFAULT_LOCALE,
) -> tuple[list[ExtractedQuestion], bool]:
    """Attempt deterministic rule-based parsing of a preprocessed document.

    Returns (questions, True) only when every detected question block parses
    unambiguously; otherwise returns ([], False) so the pipeline escalates to
    LLM extraction.
    """
    full_text = "\n\n".join(p.text.strip() for p in doc.pages if p.text.strip())
    if not full_text:
        return [], False

    if re.search(r"(?im)^(?:PHẦN|PART)\s+(?:II|III)\b", full_text):
        return [], False

    code_solutions: dict[str, str] = {}
    m_ans = _ANSWER_SECTION_RE.search(full_text)
    if m_ans:
        tail = full_text[m_ans.start() :]
        if re.match(r"^#+\s*(?:Câu|Question)\s*1\b", tail, re.IGNORECASE):
            q_part = full_text[: m_ans.start()].strip()
            sol_matches = list(re.finditer(r"(?im)^#+\s*(?:Câu|Question)\s*(\d+)\b[^\n]*", tail))
            for idx, sm in enumerate(sol_matches):
                s_end = sol_matches[idx + 1].start() if idx + 1 < len(sol_matches) else len(tail)
                sol_body = tail[sm.end() : s_end].strip()
                if sol_body:
                    code_solutions[sm.group(1)] = f"```python\n{sol_body}\n```"
        else:
            return [], False
    else:
        q_part = full_text

    matches = list(_Q_HEADER_RE.finditer(q_part))
    if not matches:
        return [], False

    q_prefix = get_text("question_prefix", locale)
    dd_title = get_text("drag_drop_title", locale)
    valid_figs = {fid for fid, f in doc.figures.items() if f.should_embed}
    questions: list[ExtractedQuestion] = []

    for idx, m in enumerate(matches):
        header = m.group(1).strip()
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(q_part)
        raw_body = q_part[start:end].strip()
        if not raw_body:
            return [], False

        body, fig_ids = _extract_figures(raw_body, valid_figs)
        num_m = re.search(r"\d+", header)
        number = num_m.group(0) if num_m else str(idx + 1)
        grade = _parse_grade(header)

        q = _parse_mcq_block(number, body, grade, fig_ids, q_prefix)
        if q is None:
            q = _parse_ddwtos_block(number, body, grade, fig_ids, q_prefix, dd_title)
        if q is None:
            q = _parse_coderunner_block(number, header, body, grade, fig_ids, q_prefix)
        if q is None:
            return [], False

        if number in code_solutions and not q.general_feedback:
            q.general_feedback = code_solutions[number]
        questions.append(q)

    return questions, len(questions) > 0
