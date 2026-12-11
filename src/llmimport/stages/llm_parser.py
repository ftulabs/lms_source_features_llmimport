"""Structured LLM question extractor with section carry-over and worker failover."""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Awaitable

import httpx

from ..backends import WorkerPool, post_chat_completion
from ..config import Settings
from ..models import (
    AnswerKeyEntry,
    CodeTestCase,
    ExtractedQuestion,
    MatchPair,
    MCQOption,
    ProcessedDocument,
)
from ..progress import JobProgress

EXTRACTION_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["questions", "answer_keys"],
    "properties": {
        "questions": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["number", "qtype", "stem"],
                "properties": {
                    "number": {"type": "string"},
                    "section": {"type": "string"},
                    "title": {"type": "string"},
                    "qtype": {
                        "type": "string",
                        "enum": [
                            "multichoice",
                            "truefalse",
                            "shortanswer",
                            "numerical",
                            "ddwtos",
                            "match",
                            "coderunner",
                            "essay",
                            "description",
                        ],
                    },
                    "stem": {"type": "string"},
                    "default_grade": {"type": "number"},
                    "figure_ids": {"type": "array", "items": {"type": "string"}},
                    "single_answer": {"type": "boolean"},
                    "options": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["label", "text", "is_correct"],
                            "properties": {
                                "label": {"type": "string"},
                                "text": {"type": "string"},
                                "is_correct": {"type": "string", "enum": ["true", "false", "unknown"]},
                            },
                        },
                    },
                    "truefalse_answer": {"type": "string", "enum": ["true", "false", "unknown"]},
                    "accepted_answers": {"type": "array", "items": {"type": "string"}},
                    "numerical_tolerance": {"type": "number"},
                    "drag_choices": {"type": "array", "items": {"type": "string"}},
                    "match_pairs": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["prompt", "answer"],
                            "properties": {
                                "prompt": {"type": "string"},
                                "answer": {"type": "string"},
                            },
                        },
                    },
                    "coderunner_type": {
                        "type": "string",
                        "enum": ["python3", "cpp_program", "c_program", "java_program", "nodejs", "sql"],
                    },
                    "testcases": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["stdin", "expected"],
                            "properties": {
                                "stdin": {"type": "string"},
                                "expected": {"type": "string"},
                            },
                        },
                    },
                    "general_feedback": {"type": "string"},
                },
            },
        },
        "answer_keys": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["number", "section", "answer", "explanation"],
                "properties": {
                    "number": {"type": "string"},
                    "section": {"type": "string"},
                    "answer": {"type": "string"},
                    "explanation": {"type": "string"},
                },
            },
        },
    },
}

EXTRACTION_SYSTEM_PROMPT = """\
You are an expert exam parser converting academic documents into structured JSON for Moodle XML export.

Output a single JSON object with exact top-level keys:
{
  "questions": [
    {
      "number": "1",
      "section": "",
      "title": "Concise title (<= 100 chars)",
      "qtype": "multichoice|truefalse|shortanswer|numerical|ddwtos|match|coderunner|essay|description",
      "stem": "Question prompt with LaTeX \\\\(...\\\\) / \\\\[...\\\\] and optional [[FIG:fig_id]]",
      "default_grade": 1.0,
      "figure_ids": ["fig_id"],
      "single_answer": true,
      "options": [{"label": "A", "text": "...", "is_correct": "true|false|unknown"}],
      "truefalse_answer": "true|false|unknown",
      "accepted_answers": ["..."],
      "numerical_tolerance": 0.0,
      "drag_choices": ["..."],
      "match_pairs": [{"prompt": "...", "answer": "..."}],
      "coderunner_type": "python3|cpp_program|c_program|java_program|nodejs|sql",
      "testcases": [{"stdin": "...", "expected": "..."}],
      "general_feedback": ""
    }
  ],
  "answer_keys": [
    {"number": "1", "section": "PART I", "answer": "B", "explanation": "..."}
  ]
}

STRICT RULES:
1. Extract every actual exam question into `questions`. Never emit raw XML.
2. Classify `qtype` strictly by question format:
   - `multichoice`: Multiple-choice items with A/B/C/D options, regardless of subject.
   - `ddwtos`: Fill-in-the-blank or word-bank questions (`_____` with `[Choice1] [Choice2]`). Replace each blank in `stem` with `[[1]]`, `[[2]]`, ... in order and list choices in `drag_choices`.
   - `coderunner`: Programming tasks asking for a runnable program or function. Set `coderunner_type` to `cpp_program` for C++, `c_program` for C, `java_program` for Java, otherwise `python3`. Put only concrete sample I/O pairs in `testcases`, never prose I/O specifications.
   - `truefalse`: Single True/False statement. For multi-statement True/False blocks with several sub-statements under one prompt, keep them together as one `essay` question.
   - `shortanswer`: Short non-numeric text answer.
   - `numerical`: Short numeric answer.
   - `match`: Two-column matching.
   - `essay`: Written, proof, trace, or mixed theoretical/coding questions where automated stdin/stdout grading does not apply.
3. Answer keys without hallucination:
   - Set `is_correct: "true"` (and others `"false"`) only when the document explicitly provides an official answer key or marked option (`[MARKED:...]`).
   - If no official key exists, set `is_correct: "unknown"` on every option.
   - Put standalone Answer Key or Worked Solution sections only in `answer_keys` and never duplicate them into `questions`.
4. Figures and math:
   - Attach any literal `[FIGURE: fig_id ...]` tag to `figure_ids` and place `[[FIG:fig_id]]` in `stem`.
   - Preserve all LaTeX (`\\(...\\)`, `\\[...\\]`), Markdown tables, and fenced code blocks verbatim.
   - Extract explicit point values into `default_grade` (default `1.0`).
5. Put only the bare question number or letter in `number` (for example `"1"`, `"41"`, `"A"`).
6. Keep `section` consistent with the active section header (including carried-over `<!-- ACTIVE SECTION: ... -->` markers).
7. Omit unused optional fields on each question object to keep output compact.
"""

_SECTION_LINE_RE = re.compile(
    r"(?im)^(?:\*{1,2})?(?:#{1,4}\s*)?"
    r"((?:PH[ẦA]N|PART)\s+(?:[IVX]+|\d+)[^\n]{0,80}"
    r"|ĐÁP ÁN(?:\s+VÀ\s+LỜI\s+GIẢI[^\n]{0,80})?"
    r"|BẢNG\s+ĐÁP\s+ÁN[^\n]{0,80}"
    r"|ANSWER\s+KEY[^\n]{0,80})"
)


def _track_section_context(text: str, active_answer_mode: bool, active_section: str) -> tuple[bool, str]:
    ans_mode = active_answer_mode
    sec = active_section
    for m in _SECTION_LINE_RE.finditer(text):
        heading = re.sub(r"\*+", "", m.group(1)).strip()
        upper = heading.upper()
        if any(tok in upper for tok in ("ĐÁP ÁN", "ANSWER KEY")):
            ans_mode = True
            sec = ""
        else:
            sec = heading
    return ans_mode, sec


def build_chunks(doc: ProcessedDocument, max_chars: int) -> list[str]:
    """Split a document into page-aligned chunks while carrying active section headers forward."""
    raw_chunks: list[str] = []
    buf: list[str] = []
    buf_len = 0

    for page in doc.pages:
        if not page.text.strip():
            continue
        page_block = f"<!-- PAGE {page.index} ({page.route}) -->\n{page.text.strip()}"

        if len(page_block) > max_chars:
            if buf:
                raw_chunks.append("\n\n".join(buf))
                buf, buf_len = [], 0
            paras = page_block.split("\n\n")
            cur: list[str] = []
            cur_len = 0
            for para in paras:
                if cur and cur_len + len(para) + 2 > max_chars:
                    raw_chunks.append("\n\n".join(cur))
                    cur, cur_len = [para], len(para)
                else:
                    cur.append(para)
                    cur_len += len(para) + 2
            if cur:
                raw_chunks.append("\n\n".join(cur))
            continue

        if buf and buf_len + len(page_block) + 2 > max_chars:
            raw_chunks.append("\n\n".join(buf))
            buf, buf_len = [page_block], len(page_block)
        else:
            buf.append(page_block)
            buf_len += len(page_block) + 2

    if buf:
        raw_chunks.append("\n\n".join(buf))
    if not raw_chunks:
        return [""]

    annotated: list[str] = []
    in_answer_key = False
    active_section = ""
    for idx, ch in enumerate(raw_chunks):
        prefix_lines: list[str] = []
        if idx > 0:
            if in_answer_key:
                prefix_lines.append("<!-- ACTIVE MODE: ANSWER KEY / WORKED SOLUTIONS -->")
            if active_section:
                prefix_lines.append(f"<!-- ACTIVE SECTION: {active_section} -->")
        annotated.append(("\n".join(prefix_lines) + "\n\n" + ch) if prefix_lines else ch)
        in_answer_key, active_section = _track_section_context(ch, in_answer_key, active_section)

    return annotated


def _response_format_attempts(mode: str) -> list[dict[str, Any]]:
    json_object_rf = {"type": "json_object"}
    json_schema_rf = {
        "type": "json_schema",
        "json_schema": {
            "name": "moodle_extraction",
            "schema": EXTRACTION_JSON_SCHEMA,
            "strict": True,
        },
    }
    if mode == "json_schema":
        return [json_schema_rf, json_object_rf]
    if mode == "json_object":
        return [json_object_rf]
    return [json_object_rf, json_schema_rf]


async def _post_extraction_attempts(
    client: httpx.AsyncClient,
    base_url: str,
    model: str,
    api_key: str,
    timeout_s: float,
    max_tokens: int,
    response_format_mode: str,
    extra_body: dict[str, Any],
    user_prompt: str,
) -> dict[str, Any]:
    messages = [
        {"role": "system", "content": EXTRACTION_SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]

    parsed: dict[str, Any] = {"questions": [], "answer_keys": []}
    for rf in _response_format_attempts(response_format_mode):
        res = await post_chat_completion(
            client,
            base_url,
            model,
            messages,
            api_key=api_key,
            timeout_s=timeout_s,
            max_tokens=max_tokens,
            temperature=0.0,
            response_format=rf,
            extra_body=extra_body,
        )
        if res.finish_reason == "length":
            continue
        raw = (res.content or "{}").strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE).strip()
        try:
            cand = json.loads(raw)
            if isinstance(cand, dict) and ("questions" in cand or "answer_keys" in cand):
                parsed = cand
                break
        except json.JSONDecodeError:
            continue

    return parsed


async def _extract_chunk(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    settings: Settings,
    chunk_text: str,
    chunk_idx: int,
    total_chunks: int,
    valid_fig_ids: list[str],
    pool: WorkerPool | None = None,
    job_id: str = "llm",
) -> tuple[int, dict[str, Any], str]:
    fig_note = (
        f"\nAvailable embeddable figure IDs in this document: {', '.join(valid_fig_ids)}"
        if valid_fig_ids
        else ""
    )
    user_prompt = (
        f"Chunk {chunk_idx + 1} of {total_chunks}.{fig_note}\n\n"
        f"--- DOCUMENT CONTENT ---\n{chunk_text}\n--- END CONTENT ---"
    )

    try:
        async with sem:
            parsed = await _post_extraction_attempts(
                client,
                settings.llm_base_url,
                settings.llm_model,
                settings.llm_api_key,
                settings.llm_timeout_s,
                settings.llm_max_tokens,
                settings.llm_response_format,
                settings.parsed_llm_extra_body(),
                user_prompt,
            )
        return chunk_idx, parsed, settings.llm_base_url
    except httpx.HTTPError:
        if pool is None or not pool.worker_urls:
            raise

        async def _failover(w_client: httpx.AsyncClient, w_url: str, w_model: str) -> dict[str, Any]:
            return await _post_extraction_attempts(
                w_client,
                w_url,
                w_model,
                settings.effective_ocr_api_key(),
                settings.llm_timeout_s,
                settings.llm_max_tokens,
                settings.llm_response_format,
                settings.parsed_ocr_extra_body(),
                user_prompt,
            )

        outcome = await pool.submit(f"{job_id}-llm", _failover)
        return chunk_idx, outcome.value, outcome.worker_url


def normalize_section(s: str) -> str:
    s = (s or "").upper().strip()
    m = re.search(r"(?:PH[ẦA]N|PART)\s*([IVX]+|\d+)", s)
    if m:
        return f"PART_{m.group(1)}"
    return re.sub(r"\s+", " ", s)


def normalize_question_number(s: str) -> str:
    s = (s or "").strip()
    m_num = re.search(r"\d+", s)
    if m_num:
        return m_num.group(0)
    m_alpha = re.search(r"\b([A-Za-z])\b", s)
    return m_alpha.group(1).upper() if m_alpha else s.upper()


def _parse_bool_enum(val: Any) -> bool | None:
    if isinstance(val, bool):
        return val
    low = str(val or "").strip().lower()
    if low == "true":
        return True
    if low == "false":
        return False
    return None


def _convert_raw_question(raw_q: dict[str, Any], valid_figs: set[str]) -> tuple[str, ExtractedQuestion]:
    sec = normalize_section(raw_q.get("section", ""))
    opts: list[MCQOption] = []
    for o in raw_q.get("options", []):
        if not isinstance(o, dict):
            continue
        txt = (o.get("text") or "").strip()
        if not txt:
            continue
        lbl = (o.get("label") or "").strip().rstrip(".)").upper()
        if lbl and re.match(rf"^{re.escape(lbl)}[.)]\s+", txt, re.I):
            txt = re.sub(rf"^{re.escape(lbl)}[.)]\s+", "", txt, count=1, flags=re.I)
        opts.append(MCQOption(label=lbl, text=txt, is_correct=_parse_bool_enum(o.get("is_correct", "unknown"))))

    tcs = [
        CodeTestCase(stdin=str(tc.get("stdin", "")), expected=str(tc.get("expected", "")))
        for tc in raw_q.get("testcases", [])
        if isinstance(tc, dict) and (str(tc.get("stdin", "")).strip() or str(tc.get("expected", "")).strip())
    ]
    pairs = [
        MatchPair(prompt=str(p.get("prompt", "")).strip(), answer=str(p.get("answer", "")).strip())
        for p in raw_q.get("match_pairs", [])
        if isinstance(p, dict) and str(p.get("prompt", "")).strip() and str(p.get("answer", "")).strip()
    ]

    fig_ids = [fid for fid in raw_q.get("figure_ids", []) if fid in valid_figs]
    stem = (raw_q.get("stem") or "").strip()
    for m in re.finditer(r"\[\[FIG:([^\]]+)\]\]", stem):
        fid = m.group(1).strip()
        if fid in valid_figs and fid not in fig_ids:
            fig_ids.append(fid)

    def _clean_fig_tag(match: re.Match[str]) -> str:
        fid = match.group(1).strip()
        return f"[[FIG:{fid}]]" if fid in valid_figs else ""

    stem = re.sub(r"\[\[FIG:([^\]]+)\]\]", _clean_fig_tag, stem)
    for fid in fig_ids:
        if f"[[FIG:{fid}]]" not in stem:
            stem = f"{stem}\n\n[[FIG:{fid}]]"

    try:
        grade = float(raw_q.get("default_grade") or 1.0)
    except (TypeError, ValueError):
        grade = 1.0
    if grade <= 0:
        grade = 1.0

    valid_qtypes = {
        "multichoice",
        "truefalse",
        "shortanswer",
        "numerical",
        "ddwtos",
        "match",
        "coderunner",
        "essay",
        "description",
    }
    qtype = raw_q.get("qtype", "essay")
    if qtype not in valid_qtypes:
        qtype = "essay"

    q = ExtractedQuestion(
        number=str(raw_q.get("number") or "").strip(),
        title=str(raw_q.get("title") or "").strip(),
        qtype=qtype,
        stem=stem,
        default_grade=grade,
        figure_ids=fig_ids,
        single_answer=bool(raw_q.get("single_answer", True)),
        options=opts,
        truefalse_answer=_parse_bool_enum(raw_q.get("truefalse_answer", "unknown")),
        accepted_answers=[str(a).strip() for a in raw_q.get("accepted_answers", []) if str(a).strip()],
        numerical_tolerance=float(raw_q.get("numerical_tolerance") or 0.0),
        drag_choices=[str(c).strip() for c in raw_q.get("drag_choices", []) if str(c).strip()],
        match_pairs=pairs,
        coderunner_type=str(raw_q.get("coderunner_type") or "python3"),
        testcases=tcs,
        general_feedback=str(raw_q.get("general_feedback") or "").strip(),
    )
    return sec, q


def reconcile_answer_keys(
    items: list[tuple[str, ExtractedQuestion]],
    keys: list[AnswerKeyEntry],
) -> list[ExtractedQuestion]:
    if not keys:
        return [q for _, q in items]

    by_sec_num: dict[tuple[str, str], ExtractedQuestion] = {}
    by_num_list: dict[str, list[ExtractedQuestion]] = {}
    for sec, q in items:
        n = normalize_question_number(q.number)
        if n:
            by_sec_num[(sec, n)] = q
            by_num_list.setdefault(n, []).append(q)

    for k in keys:
        sec = normalize_section(k.section)
        n = normalize_question_number(k.number)
        target = by_sec_num.get((sec, n))
        if target is None and n in by_num_list and len(by_num_list[n]) == 1:
            target = by_num_list[n][0]
        if target is None:
            continue

        ans = (k.answer or "").strip()
        if target.qtype == "multichoice" and target.options and ans:
            m_explicit = re.search(r"(?:CHỌN|ĐÁP ÁN|ANSWER)\s*[:.]?\s*([A-F])\b", ans.upper())
            if m_explicit:
                letters = [m_explicit.group(1)]
            elif re.fullmatch(r"[A-F](?:\s*[,;/]\s*[A-F])*", ans.upper()):
                letters = re.findall(r"[A-F]", ans.upper())
            else:
                letters = []
            if letters and not any(o.is_correct is True for o in target.options):
                letter_set = set(letters)
                for idx, opt in enumerate(target.options):
                    lbl = opt.label or chr(ord("A") + idx)
                    opt.is_correct = lbl in letter_set
                if len(letter_set) > 1:
                    target.single_answer = False
        elif target.qtype in ("shortanswer", "numerical") and ans:
            if not target.accepted_answers:
                cleaned = ans.replace(",", ".") if target.qtype == "numerical" else ans
                target.accepted_answers.append(cleaned)
        elif target.qtype == "truefalse" and ans and target.truefalse_answer is None:
            low = ans.lower()
            if low in ("true", "đúng", "đ", "t"):
                target.truefalse_answer = True
            elif low in ("false", "sai", "s", "f"):
                target.truefalse_answer = False

        if k.explanation and not target.general_feedback:
            target.general_feedback = k.explanation.strip()

    return [q for _, q in items]


async def extract_questions(
    doc: ProcessedDocument,
    settings: Settings,
    pool: WorkerPool | None = None,
    job_id: str = "llm",
    meta_out: dict[str, Any] | None = None,
    progress: JobProgress | None = None,
) -> list[ExtractedQuestion]:
    t0 = time.monotonic()
    chunks = build_chunks(doc, settings.chunk_max_chars)
    valid_figs = {fid for fid, fig in doc.figures.items() if fig.should_embed}
    valid_fig_list = sorted(valid_figs)
    active_chunks = [(idx, ch) for idx, ch in enumerate(chunks) if ch.strip()]
    if progress is not None:
        progress.stage_start("llm", done=0, total=len(active_chunks))

    async def _tracked(coro: Awaitable[tuple[int, dict[str, Any], str]]) -> tuple[int, dict[str, Any], str]:
        result = await coro
        if progress is not None:
            progress.stage_update("llm", done=progress.stages["llm"].get("done", 0) + 1)
        return result

    sem = asyncio.Semaphore(max(1, settings.llm_concurrency))
    try:
        async with httpx.AsyncClient() as client:
            tasks = [
                _tracked(
                    _extract_chunk(
                        client, sem, settings, ch, idx, len(chunks), valid_fig_list, pool=pool, job_id=job_id
                    )
                )
                for idx, ch in active_chunks
            ]
            results = await asyncio.gather(*tasks)
    except Exception:
        if progress is not None:
            progress.stage_update("llm", state="failed")
        raise

    results.sort(key=lambda x: x[0])
    endpoints_used = sorted({ep for _, _, ep in results if ep})
    if meta_out is not None:
        meta_out["llm_endpoint_used"] = ",".join(endpoints_used)

    all_items: list[tuple[str, ExtractedQuestion]] = []
    item_chunk_idxs: list[int] = []
    all_keys: list[AnswerKeyEntry] = []
    seen_stems: set[str] = set()

    for chunk_idx, parsed, _ in results:
        for raw_q in parsed.get("questions", []):
            if not isinstance(raw_q, dict):
                continue
            sec, q = _convert_raw_question(raw_q, valid_figs)
            if not q.stem:
                continue
            dedup_key = f"{sec}|{q.number}|{q.stem[:120]}"
            if dedup_key in seen_stems:
                continue
            seen_stems.add(dedup_key)

            if (
                all_items
                and item_chunk_idxs[-1] < chunk_idx
                and q.number
                and all_items[-1][0] == sec
                and normalize_question_number(all_items[-1][1].number) == normalize_question_number(q.number)
                and all_items[-1][1].qtype == q.qtype
            ):
                prev = all_items[-1][1]
                if q.stem and q.stem not in prev.stem:
                    prev.stem = f"{prev.stem}\n\n{q.stem}"
                for fid in q.figure_ids:
                    if fid not in prev.figure_ids:
                        prev.figure_ids.append(fid)
                if q.testcases:
                    prev.testcases.extend(q.testcases)
                if not prev.options and q.options:
                    prev.options = q.options
                item_chunk_idxs[-1] = chunk_idx
                continue

            all_items.append((sec, q))
            item_chunk_idxs.append(chunk_idx)

        for raw_k in parsed.get("answer_keys", []):
            if not isinstance(raw_k, dict):
                continue
            all_keys.append(
                AnswerKeyEntry(
                    number=str(raw_k.get("number") or "").strip(),
                    section=str(raw_k.get("section") or "").strip(),
                    answer=str(raw_k.get("answer") or "").strip(),
                    explanation=str(raw_k.get("explanation") or "").strip(),
                )
            )

    questions = reconcile_answer_keys(all_items, all_keys)
    doc.timings_ms["llm_extraction"] = round((time.monotonic() - t0) * 1000.0, 1)
    if progress is not None:
        progress.stage_done("llm", done=len(active_chunks))
    return questions
