"""Offline unit and dataset regression tests for llmimport."""

from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
from xml.etree import ElementTree as ET

from fastapi.testclient import TestClient
import httpx
from PIL import Image, ImageDraw
import pymupdf as fitz

from llmimport.backends import (
    AutoProbe,
    LlamaCppProbe,
    NoopProbe,
    OpenAIProbe,
    VLLMProbe,
    WorkerPool,
    build_probe,
    post_chat_completion,
)
from llmimport.config import Settings
from llmimport.exporters import markdown_to_moodle_html, render_moodle_xml, validate_moodle_xml
from llmimport.i18n import available_locales, get_text, normalize_locale
from llmimport.ingest import (
    PreprocessedBundle,
    preprocess_input,
    register_handler,
    supported_extensions,
)
from llmimport.models import (
    AnswerKeyEntry,
    CodeTestCase,
    ExtractedFigure,
    ExtractedQuestion,
    MCQOption,
    PipelineResult,
    ProcessedDocument,
    ProcessedPage,
)
from llmimport.pipeline import run_pipeline, sanitize_questions_for_moodle
from llmimport.server import app
from llmimport.stages import (
    build_chunks,
    normalize_ocr_text,
    normalize_question_number,
    reconcile_answer_keys,
    try_parse_rules,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def _make_sample_png(width: int = 160, height: int = 120) -> bytes:
    im = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(im)
    draw.line([(10, 100), (150, 100)], fill="black", width=2)
    draw.line([(20, 110), (20, 10)], fill="black", width=2)
    draw.line([(20, 90), (80, 30), (140, 70)], fill="blue", width=3)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_localization_catalogs():
    assert "en" in available_locales()
    assert "vi" in available_locales()
    assert normalize_locale("vi-VN,vi;q=0.9,en;q=0.8") == "vi"
    assert normalize_locale("fr-FR") == "en"
    assert "AI assistance" in get_text("ai_notice", "en")
    assert "trích xuất tự động" in get_text("ai_notice", "vi")
    assert get_text("question_prefix", "en") == "Question"
    assert get_text("question_prefix", "vi") == "Câu"


def test_openai_client_spec_compliance_and_extra_body():
    captured: list[dict] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]},
        )

    async def _run():
        transport = httpx.MockTransport(_handler)
        async with httpx.AsyncClient(transport=transport) as client:
            r1 = await post_chat_completion(
                client,
                "http://example.local/v1",
                "model-a",
                [{"role": "user", "content": "hi"}],
            )
            assert r1.content == "ok"
            r2 = await post_chat_completion(
                client,
                "http://example.local/v1",
                "model-a",
                [{"role": "user", "content": "hi"}],
                extra_body={"repetition_penalty": 1.05, "chat_template_kwargs": {"enable_thinking": False}},
            )
            assert r2.content == "ok"

    asyncio.run(_run())
    assert set(captured[0].keys()) == {"model", "messages", "temperature", "max_tokens"}
    assert captured[1]["repetition_penalty"] == 1.05
    assert captured[1]["chat_template_kwargs"] == {"enable_thinking": False}


def test_probe_factory_and_ingest_registry():
    assert isinstance(build_probe("auto"), AutoProbe)
    assert isinstance(build_probe("openai"), OpenAIProbe)
    assert isinstance(build_probe("llamacpp"), LlamaCppProbe)
    assert isinstance(build_probe("vllm"), VLLMProbe)
    assert isinstance(build_probe("none"), NoopProbe)

    def _custom_handler(raw: bytes, filename: str, _cfg: Settings) -> PreprocessedBundle:
        doc = ProcessedDocument(
            filename=filename,
            file_type="text",
            pages=[ProcessedPage(index=1, route="native_text", text=raw.decode("utf-8"))],
        )
        return PreprocessedBundle(doc=doc, ocr_queue=[])

    register_handler(".customexam", _custom_handler)
    assert ".customexam" in supported_extensions()
    bundle = preprocess_input(b"Question 1: Hi", "sample.customexam", Settings())
    assert bundle.doc.pages[0].text == "Question 1: Hi"


def test_fixture_docx_and_scanned_pdfs_routing():
    cfg = Settings()

    docx_path = FIXTURES_DIR / "rich_exam.docx"
    docx_bundle = preprocess_input(docx_path.read_bytes(), docx_path.name, cfg)
    assert docx_bundle.doc.file_type == "docx"
    assert len(docx_bundle.ocr_queue) == 0
    assert r"\(y = x^{2} - 2x\)" in docx_bundle.doc.full_text
    assert "[MARKED:B. (1, -1)]" in docx_bundle.doc.full_text
    assert len(docx_bundle.doc.figures) == 1

    scan1 = FIXTURES_DIR / "scanned_1page_dsa.pdf"
    b1 = preprocess_input(scan1.read_bytes(), scan1.name, cfg)
    assert b1.doc.pages[0].route == "full_ocr"
    assert len(b1.ocr_queue) == 1

    scan2 = FIXTURES_DIR / "scanned_2page_mix.pdf"
    b2 = preprocess_input(scan2.read_bytes(), scan2.name, cfg)
    assert [p.route for p in b2.doc.pages] == ["full_ocr", "full_ocr"]
    assert len(b2.ocr_queue) == 2

    pdf = fitz.open()
    page = pdf.new_page()
    page.insert_text((72, 72), "Input: 10 -2\nOutput: 8\n")
    tail = preprocess_input(pdf.tobytes(), "tail.pdf", cfg)
    pdf.close()
    assert tail.doc.pages[0].route == "native_text"
    assert len(tail.ocr_queue) == 0


def test_repository_fixtures_preprocessing_and_rule_parser_offline():
    cfg = Settings(enable_figure_vision=False, enable_rule_parser=True)

    rule_cases = [
        (FIXTURES_DIR / "rich_exam.docx", ["multichoice", "ddwtos", "coderunner"], 1),
        (FIXTURES_DIR / "ftu/de_mix_test.pdf", ["multichoice", "ddwtos", "coderunner"], 0),
        (FIXTURES_DIR / "ftu/De_Thi_Cua_Toi.pdf", ["multichoice", "ddwtos", "coderunner"], 0),
        (FIXTURES_DIR / "ftu/de_ck_tv.pdf", ["coderunner"] * 6, 0),
    ]
    for path, expected_types, expected_figs in rule_cases:
        res = asyncio.run(run_pipeline(path.read_bytes(), path.name, cfg=cfg, locale="en"))
        assert res.validation.valid is True, f"{path.name}: {res.validation.errors}"
        assert res.extraction_method == "rule_based"
        assert [q.qtype for q in res.questions] == expected_types
        assert res.validation.embedded_figures == expected_figs
        assert "AI assistance" in res.xml

    math_pdf = FIXTURES_DIR / "math_thpt/dethitoan.pdf"
    math_bundle = preprocess_input(math_pdf.read_bytes(), math_pdf.name, cfg)
    assert len(math_bundle.doc.pages) == 13
    assert len(math_bundle.ocr_queue) >= 10
    assert try_parse_rules(math_bundle.doc)[1] is False

    icpc_pdf = FIXTURES_DIR / "icpc/icpc.pdf"
    icpc_bundle = preprocess_input(icpc_pdf.read_bytes(), icpc_pdf.name, cfg)
    assert len(icpc_bundle.doc.pages) == 33
    assert len(icpc_bundle.ocr_queue) == 0
    assert 5 <= len(icpc_bundle.doc.figures) <= 20
    assert try_parse_rules(icpc_bundle.doc)[1] is False

    for img_path in sorted((FIXTURES_DIR / "scanned_photos").iterdir()):
        img_bundle = preprocess_input(img_path.read_bytes(), img_path.name, cfg)
        assert img_bundle.doc.file_type == "image"
        assert len(img_bundle.ocr_queue) == 1


def test_renderer_otsl_tables_localization_and_validator():
    png_b64 = base64.b64encode(_make_sample_png()).decode("ascii")
    fig = ExtractedFigure(
        fig_id="fig_graph_1.png",
        b64_data=png_b64,
        width=160,
        height=120,
        kind="graph",
        description="Linear piecewise graph",
        should_embed=True,
    )
    otsl_html, _ = markdown_to_moodle_html("<fcel>ColA<fcel>ColB<nl><fcel>1<ecel>", {})
    assert "<table" in otsl_html and "ColA" in otsl_html and "&nbsp;" in otsl_html

    qs = [
        ExtractedQuestion(
            number="1",
            title="Graph MCQ",
            qtype="multichoice",
            stem="Look at the graph:\n[[FIG:fig_graph_1.png]]\nFind \\(f(1)\\).",
            figure_ids=["fig_graph_1.png"],
            options=[
                MCQOption(label="A", text="1", is_correct=False),
                MCQOption(label="B", text="2", is_correct=True),
            ],
        ),
        ExtractedQuestion(
            number="2",
            title="Drag and drop",
            qtype="ddwtos",
            stem="Sun rises in [[1]] and sets in [[2]].",
            drag_choices=["East", "West"],
        ),
        ExtractedQuestion(
            number="3",
            title="Sum A+B",
            qtype="coderunner",
            stem="Read two integers `a` and `b`, print `a + b`.",
            default_grade=2.5,
            coderunner_type="cpp_program",
            testcases=[CodeTestCase(stdin="3 5", expected="8")],
        ),
    ]
    xml_en = render_moodle_xml(qs, {"fig_graph_1.png": fig}, category="Midterm/2026", include_ai_notice=True, locale="en")
    xml_vi = render_moodle_xml(qs, {"fig_graph_1.png": fig}, category="Midterm/2026", include_ai_notice=True, locale="vi")

    assert "AI assistance" in xml_en
    assert "trích xuất tự động" in xml_vi

    report = validate_moodle_xml(xml_en)
    assert report.valid is True
    assert report.question_count == 3
    assert report.embedded_figures == 1
    root = ET.fromstring(xml_en)
    assert "@@PLUGINFILE@@/fig_graph_1.png" in xml_en
    assert root.find(".//file[@name='fig_graph_1.png']") is not None


def test_validator_catches_broken_pluginfile_and_bad_ddwtos():
    bad_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <quiz>
      <question type="ddwtos">
        <name><text>Broken DD</text></name>
        <questiontext format="html"><text><![CDATA[<p>Fill [[3]] <img src="@@PLUGINFILE@@/missing.png"/></p>]]></text></questiontext>
        <dragbox><text>OnlyOne</text><group>1</group></dragbox>
      </question>
    </quiz>"""
    rep = validate_moodle_xml(bad_xml)
    assert rep.valid is False
    codes = {e.code for e in rep.errors}
    assert "MISSING_PLUGINFILE" in codes
    assert "DDWTOS_OOB_PLACEHOLDER" in codes


def test_chunk_section_context_and_answer_key_reconciliation():
    assert normalize_question_number("Câu 41") == "41"
    assert normalize_question_number("Câu 42") == "42"
    assert normalize_question_number("Problem L") == "L"
    assert normalize_question_number("Problem M") == "M"
    assert normalize_question_number("12") == "12"

    doc = ProcessedDocument(
        filename="exam.pdf",
        file_type="pdf",
        pages=[
            ProcessedPage(index=1, route="full_ocr", text="ĐÁP ÁN VÀ LỜI GIẢI\nPHẦN I\nCâu 1: Chọn A.\n" + "x " * 120),
            ProcessedPage(index=2, route="full_ocr", text="Câu 2: Chọn B.\n" + "y " * 120),
        ],
    )
    chunks = build_chunks(doc, max_chars=250)
    assert len(chunks) == 2
    assert "ACTIVE MODE: ANSWER KEY" in chunks[1]
    assert "ACTIVE SECTION: PHẦN I" in chunks[1]

    q1 = ExtractedQuestion(
        number="1",
        qtype="multichoice",
        stem="Question 1",
        options=[
            MCQOption(label="A", text="1", is_correct=None),
            MCQOption(label="B", text="2", is_correct=None),
            MCQOption(label="C", text="3", is_correct=None),
            MCQOption(label="D", text="4", is_correct=None),
        ],
    )
    q2 = ExtractedQuestion(number="1", qtype="numerical", stem="Compute value")
    merged = reconcile_answer_keys(
        [("PART_I", q1), ("PART_III", q2)],
        [
            AnswerKeyEntry(number="1", section="PHẦN I", answer="Chọn D.", explanation="Because 2+2=4"),
            AnswerKeyEntry(number="1", section="PART III", answer="3,5", explanation="3.5"),
        ],
    )
    assert [o.is_correct for o in merged[0].options] == [False, False, False, True]
    assert merged[0].general_feedback == "Because 2+2=4"
    assert merged[1].accepted_answers == ["3.5"]


def test_normalize_ocr_text_and_sanitize():
    raw = (
        "Here is the complete transcription:\n\n"
        "```markdown\n"
        '<div data-label="Page-Header">HEADER</div>\n'
        "Compute $x^2 + 1$ and $$\\int_0^1 x\\,dx$$ with <math>a/b</math>.\n"
        "```python\n"
        "price = '$50'\n"
        "```\n"
        "Page 1 of 4\n"
        "```"
    )
    norm = normalize_ocr_text(raw)
    assert "Here is the complete" not in norm
    assert "Page-Header" not in norm
    assert "Page 1 of 4" not in norm
    assert r"\(x^2 + 1\)" in norm
    assert r"\[\int_0^1 x\,dx\]" in norm
    assert r"\(a/b\)" in norm
    assert "price = '$50'" in norm

    bad_qs = [
        ExtractedQuestion(number="1", qtype="multichoice", stem="Only 1 opt", options=[MCQOption(label="A", text="x")]),
        ExtractedQuestion(number="2", qtype="numerical", stem="Non-numeric", accepted_answers=["2*sqrt(3)"]),
        ExtractedQuestion(number="3", qtype="ddwtos", stem="No blanks", drag_choices=["A"]),
    ]
    repaired = sanitize_questions_for_moodle(bad_qs)
    assert [q.qtype for q in repaired] == ["essay", "shortanswer", "essay"]
    assert validate_moodle_xml(render_moodle_xml(repaired)).valid is True


def test_worker_pool_fairness_multislot_retry_and_fallback():
    class _StaticProbe:
        def __init__(self, state: str) -> None:
            self.state = state

        async def probe(self, _client, _url, _timeout):
            return self.state

    async def _run():
        # 1. Round-robin fairness across 2 concurrent jobs on 2 single-slot workers.
        pool = WorkerPool(
            worker_urls=["http://w1:8080/v1", "http://w2:8080/v1"],
            worker_model="worker-model",
            fallback_url="http://fallback:8080/v1",
            fallback_model="fallback-model",
            max_retries=2,
            cooldown_s=30.0,
            slots_per_node=1,
            probe=_StaticProbe("idle"),
        )
        dispatch_order: list[str] = []

        async def work(tag: str, delay: float):
            async def _fn(_client, url, model):
                dispatch_order.append(tag)
                await asyncio.sleep(delay)
                return f"{tag}@{url}:{model}"

            return await pool.submit(tag.split("-")[0], _fn)

        tasks = [
            asyncio.create_task(work("jobA-1", 0.05)),
            asyncio.create_task(work("jobA-2", 0.05)),
            asyncio.create_task(work("jobA-3", 0.05)),
            asyncio.create_task(work("jobA-4", 0.05)),
            asyncio.create_task(work("jobB-1", 0.05)),
        ]
        results = await asyncio.gather(*tasks)
        assert all(not r.used_fallback for r in results)
        assert dispatch_order.index("jobB-1") <= 2
        await pool.close()

        # 2. Multi-slot worker allows concurrent in-flight requests up to slots_per_node.
        multi_pool = WorkerPool(
            worker_urls=["http://gpu1:8080/v1"],
            worker_model="gpu-model",
            fallback_url="http://fallback:8080/v1",
            fallback_model="fallback-model",
            slots_per_node=2,
            probe=_StaticProbe("idle"),
        )
        active = 0
        peak = 0

        async def _concurrent_fn(_client, _url, _model):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.05)
            active -= 1
            return "ok"

        await asyncio.gather(
            multi_pool.submit("j1", _concurrent_fn),
            multi_pool.submit("j2", _concurrent_fn),
        )
        assert peak == 2
        await multi_pool.close()

        # 3. Mid-flight failure on w1 retries cleanly on w2 without fallback.
        retry_pool = WorkerPool(
            worker_urls=["http://w1:8080/v1", "http://w2:8080/v1"],
            worker_model="worker-model",
            fallback_url="http://fallback:8080/v1",
            fallback_model="fallback-model",
            max_retries=2,
            cooldown_s=30.0,
            probe=_StaticProbe("idle"),
        )

        async def flaky_fn(_client, url, _model):
            if "w1" in url:
                raise RuntimeError("simulated worker crash")
            return f"ok@{url}"

        out = await retry_pool.submit("retry-job", flaky_fn)
        assert out.worker_url == "http://w2:8080/v1"
        assert out.attempts == 2
        assert out.used_fallback is False
        await retry_pool.close()

        # 4. Fallback only when every configured worker is unhealthy.
        fb_pool = WorkerPool(
            worker_urls=["http://dead1:8080/v1", "http://dead2:8080/v1"],
            worker_model="worker-model",
            fallback_url="http://fallback:8080/v1",
            fallback_model="fallback-model",
            max_retries=1,
            cooldown_s=30.0,
            probe=_StaticProbe("unhealthy"),
        )

        async def ok_fn(_client, url, model):
            return f"{url}|{model}"

        out3 = await fb_pool.submit("fb-job", ok_fn)
        assert out3.used_fallback is True
        assert out3.worker_url == "http://fallback:8080/v1"
        assert fb_pool.probed_unhealthy_count == 2
        await fb_pool.close()

    asyncio.run(_run())


def test_fastapi_endpoints_and_localization(monkeypatch):
    from llmimport import server as srv

    sample_q = ExtractedQuestion(
        number="1",
        title="Sample MCQ",
        qtype="multichoice",
        stem="2+2=?",
        options=[
            MCQOption(label="A", text="3", is_correct=False),
            MCQOption(label="B", text="4", is_correct=True),
        ],
    )

    async def fake_pipeline(
        raw,
        filename,
        cfg,
        category="",
        include_ai_notice=True,
        locale=None,
        pool=None,
        job_id=None,
    ):
        active_loc = normalize_locale(locale)
        xml = render_moodle_xml([sample_q], category=category, include_ai_notice=bool(include_ai_notice), locale=active_loc)
        return PipelineResult(
            filename=filename,
            file_type="docx",
            xml=xml,
            questions=[sample_q],
            validation=validate_moodle_xml(xml),
            timings_ms={"total": 12.3},
            routes_used=["docx_native"],
            extraction_method="rule_based",
            locale=active_loc,
        )

    monkeypatch.setattr(srv, "run_pipeline", fake_pipeline)
    client = TestClient(app)

    r_ui_en = client.get("/")
    assert r_ui_en.status_code == 200
    assert "Convert &amp; Validate" in r_ui_en.text

    r_ui_vi = client.get("/?locale=vi")
    assert r_ui_vi.status_code == 200
    assert "Chuyển đổi &amp; Kiểm tra" in r_ui_vi.text

    r_xml = client.post(
        "/api/v1/export-xml?return_format=xml&locale=en",
        files={"file": ("midterm.docx", b"PK...", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert r_xml.status_code == 200
    assert r_xml.headers["x-validation-status"] == "valid"
    assert r_xml.headers["x-extraction-method"] == "rule_based"
    assert "AI assistance" in r_xml.text

    r_compat_img = client.post(
        "/api/v1/generate-xml-image?locale=vi",
        files={"image": ("midterm.docx", b"PK...", "application/octet-stream")},
    )
    assert r_compat_img.status_code == 200
    assert "trích xuất tự động" in r_compat_img.json()["xml"]

    r_compat_txt = client.post("/api/v1/generate-xml", json={"raw_text": "Question 1: 2+2?\nA. 3\nB. 4\nAnswer: B"})
    assert r_compat_txt.status_code == 200
    assert '<question type="multichoice">' in r_compat_txt.text

    r_val = client.post("/api/v1/validate-xml", content="<quiz></quiz>", headers={"Content-Type": "text/plain"})
    assert r_val.status_code == 200
    assert r_val.json()["valid"] is False
