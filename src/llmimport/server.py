"""FastAPI service for exporting Moodle XML from PDF, DOCX, images, and raw text."""

from __future__ import annotations

from contextlib import asynccontextmanager
import hmac
import html
import json
from pathlib import Path
from typing import Literal

from fastapi import Body, Depends, FastAPI, File, Header, HTTPException, Query, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response
import httpx
from pydantic import BaseModel

from .backends import WorkerPool
from .config import settings
from .exporters import validate_moodle_xml
from .i18n import available_locales, get_text, load_catalog, normalize_locale
from .ingest import supported_extensions
from .jobs import FINAL_STATES, JobManager, TooManyJobs
from .pipeline import run_pipeline

_shared_pool: WorkerPool | None = None
_jobs: JobManager | None = None


def _get_shared_pool() -> WorkerPool | None:
    return _shared_pool


@asynccontextmanager
async def _lifespan(_: FastAPI):
    global _shared_pool, _jobs
    _shared_pool = WorkerPool(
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
    _jobs = JobManager(settings, _shared_pool)
    try:
        yield
    finally:
        if _jobs is not None:
            await _jobs.close()
            _jobs = None
        if _shared_pool is not None:
            await _shared_pool.close()
            _shared_pool = None


app = FastAPI(
    title="Moodle AI Import",
    version="0.2.0",
    description="Convert PDF, DOCX, images, and text exams into validated Moodle XML.",
    lifespan=_lifespan,
)


class RawTextRequest(BaseModel):
    raw_text: str
    category: str = ""
    include_ai_notice: bool | None = None
    locale: str | None = None


def _resolve_locale(query_locale: str | None, accept_language: str | None) -> str:
    return normalize_locale(query_locale or accept_language, fallback=settings.default_locale)


def _render_index_html(locale: str) -> str:
    catalog = load_catalog(locale)
    ui = catalog["ui"]
    locales = available_locales()
    locale_options = "".join(
        f'<option value="{html.escape(loc)}"{" selected" if loc == locale else ""}>{html.escape(loc.upper())}</option>'
        for loc in locales
    )
    accept_attr = ",".join(supported_extensions())
    ui_json = json.dumps(ui, ensure_ascii=False)
    return f"""<!doctype html>
<html lang="{html.escape(locale)}">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{html.escape(ui["title"])}</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 920px; margin: 32px auto; padding: 0 16px; color: #1f2937; }}
  header {{ display: flex; justify-content: space-between; align-items: baseline; gap: 12px; }}
  h1 {{ margin-bottom: 6px; }}
  .muted {{ color: #6b7280; margin-top: 0; }}
  .card {{ border: 1px solid #d1d5db; border-radius: 10px; padding: 20px; margin: 16px 0; background: #fff; }}
  .row {{ display: flex; gap: 12px; flex-wrap: wrap; align-items: center; margin-top: 12px; }}
  input[type=text], select {{ padding: 8px 10px; border: 1px solid #d1d5db; border-radius: 6px; }}
  input[type=text] {{ width: 280px; }}
  button {{ background: #2563eb; color: #fff; border: 0; padding: 10px 16px; border-radius: 6px; cursor: pointer; font-weight: 600; }}
  button:disabled {{ opacity: 0.5; cursor: not-allowed; }}
  button.secondary {{ background: #059669; }}
  .badge {{ display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 600; }}
  .ok {{ background: #dcfce7; color: #166534; }}
  .warn {{ background: #fef3c7; color: #92400e; }}
  .err {{ background: #fee2e2; color: #991b1b; }}
  pre {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; padding: 12px; overflow-x: auto; max-height: 360px; font-size: 12px; }}
  ul {{ padding-left: 20px; }}
</style>
</head>
<body>
  <header>
    <h1>{html.escape(ui["title"])}</h1>
    <label class="muted">{html.escape(ui["language_label"])}:
      <select id="lang">{locale_options}</select>
    </label>
  </header>
  <p class="muted">{html.escape(ui["subtitle"])}</p>
  <div class="card">
    <form id="f">
      <input id="file" type="file" accept="{html.escape(accept_attr)}" required />
      <div class="row">
        <input id="cat" type="text" placeholder="{html.escape(ui["category_placeholder"])}" />
        <label><input id="notice" type="checkbox" checked /> {html.escape(ui["include_notice_label"])}</label>
        <button id="go" type="submit">{html.escape(ui["convert_button"])}</button>
        <button id="dl" type="button" class="secondary" style="display:none">{html.escape(ui["download_button"])}</button>
      </div>
    </form>
    <p id="status" class="muted" style="margin-top:12px;"></p>
  </div>
  <div id="out" class="card" style="display:none">
    <div id="summary"></div>
    <h3>{html.escape(ui["validation_heading"])}</h3>
    <div id="val"></div>
    <h3>{html.escape(ui["preview_heading"])}</h3>
    <pre id="xml"></pre>
  </div>
<script>
const UI = {ui_json};
const LOCALE = {json.dumps(locale)};
let lastXml = "", lastName = "exam.xml";
document.getElementById("lang").addEventListener("change", (e) => {{
  window.location.search = "?locale=" + encodeURIComponent(e.target.value);
}});
document.getElementById("f").addEventListener("submit", async (e) => {{
  e.preventDefault();
  const file = document.getElementById("file").files[0];
  if (!file) return;
  const go = document.getElementById("go"), dl = document.getElementById("dl");
  const status = document.getElementById("status");
  go.disabled = true; dl.style.display = "none";
  status.textContent = UI.processing_status + " " + file.name + "...";
  const fd = new FormData();
  fd.append("file", file);
  const cat = encodeURIComponent(document.getElementById("cat").value.trim());
  const notice = document.getElementById("notice").checked ? "true" : "false";
  try {{
    const r = await fetch(`/api/v1/export-xml?return_format=json&category=${{cat}}&include_ai_notice=${{notice}}&locale=${{encodeURIComponent(LOCALE)}}`, {{ method: "POST", body: fd }});
    const data = await r.json();
    if (!r.ok) throw new Error(data.detail || r.statusText);
    lastXml = data.xml;
    lastName = file.name.replace(/\\.[^.]+$/, "") + ".xml";
    document.getElementById("out").style.display = "block";
    dl.style.display = "inline-block";
    const v = data.validation;
    const badge = v.valid ? `<span class="badge ok">${{UI.valid_badge}}</span>` : `<span class="badge err">${{UI.invalid_badge}}</span>`;
    document.getElementById("summary").innerHTML = `${{badge}} <strong>${{v.question_count}}</strong> ${{UI.questions_label}} ` +
      `(${{Object.entries(v.by_type).map(([k,n])=>`${{k}}: ${{n}}`).join(", ")}}) &middot; ` +
      `<strong>${{v.embedded_figures}}</strong> ${{UI.figures_label}} &middot; ` +
      `${{UI.method_label}}: <code>${{data.extraction_method}}</code> &middot; ` +
      `${{UI.routes_label}}: <code>${{data.routes_used.join(", ")}}</code> &middot; ` +
      `${{UI.total_label}}: <strong>${{(data.timings_ms.total/1000).toFixed(2)}}s</strong>`;
    let vhtml = "";
    if (v.errors.length) vhtml += `<p class="badge err">${{UI.errors_label}} (${{v.errors.length}})</p><ul>` + v.errors.map(x=>`<li>[${{x.code}}] ${{x.message}}</li>`).join("") + "</ul>";
    if (v.warnings.length) vhtml += `<p class="badge warn">${{UI.warnings_label}} (${{v.warnings.length}})</p><ul>` + v.warnings.map(x=>`<li>[${{x.code}}] ${{x.question_name ? x.question_name+": " : ""}}${{x.message}}</li>`).join("") + "</ul>";
    if (!vhtml) vhtml = `<p class="muted">${{UI.no_issues}}</p>`;
    document.getElementById("val").innerHTML = vhtml;
    document.getElementById("xml").textContent = lastXml.slice(0, 20000) + (lastXml.length > 20000 ? "\\n" + UI.truncated_preview : "");
    status.textContent = UI.done_status;
  }} catch (err) {{
    status.textContent = UI.error_prefix + ": " + err.message;
  }} finally {{
    go.disabled = false;
  }}
}});
document.getElementById("dl").addEventListener("click", () => {{
  const blob = new Blob([lastXml], {{ type: "application/xml;charset=utf-8" }});
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob); a.download = lastName; a.click();
}});
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def index(
    locale: str | None = Query(default=None),
    accept_language: str | None = Header(default=None),
) -> HTMLResponse:
    return HTMLResponse(_render_index_html(_resolve_locale(locale, accept_language)))


@app.get("/healthz")
async def healthz() -> dict:
    """Process liveness for container probes. It never calls a backend, so it answers at once."""
    return {"status": "ok"}


@app.get("/health")
async def health() -> dict:
    backend_ok = False
    backend_err = ""
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get(f"{settings.llm_base_url.rstrip('/')}/models")
            backend_ok = r.status_code == 200
            if not backend_ok:
                backend_err = f"HTTP {r.status_code}"
    except Exception as exc:
        backend_err = str(exc)
    return {
        "status": "ok" if backend_ok else "degraded",
        "llm_base_url": settings.llm_base_url,
        "llm_model": settings.llm_model,
        "ocr_worker_count": len(settings.parsed_ocr_workers()),
        "ocr_worker_model": settings.effective_ocr_worker_model(),
        "worker_probe": settings.worker_probe,
        "worker_slots_per_node": settings.worker_slots_per_node,
        "ocr_base_url": settings.effective_ocr_base_url(),
        "ocr_model": settings.effective_ocr_model(),
        "default_locale": settings.default_locale,
        "backend_reachable": backend_ok,
        "backend_error": backend_err,
    }


async def _read_upload(upload: UploadFile, locale: str) -> tuple[bytes, str]:
    filename = upload.filename or "upload.bin"
    raw = await upload.read()
    if not raw:
        raise HTTPException(status_code=400, detail=get_text("errors.empty_upload", locale))
    if settings.max_upload_bytes > 0 and len(raw) > settings.max_upload_bytes:
        raise HTTPException(
            status_code=413,
            detail=get_text("errors.file_too_large", locale, limit=settings.max_upload_bytes),
        )
    return raw, filename


@app.post("/api/v1/export-xml")
async def export_xml(
    file: UploadFile = File(...),
    category: str = Query(default="", description="Optional Moodle question bank category path"),
    include_ai_notice: bool = Query(default=True, description="Include AI review warning banner"),
    return_format: Literal["xml", "json"] = Query(default="xml", description="Return XML file or JSON"),
    locale: str | None = Query(default=None, description="Output localization code (e.g. en, vi)"),
    accept_language: str | None = Header(default=None),
):
    active_locale = _resolve_locale(locale, accept_language)
    raw, filename = await _read_upload(file, active_locale)
    try:
        result = await run_pipeline(
            raw,
            filename,
            settings,
            category=category,
            include_ai_notice=include_ai_notice,
            locale=active_locale,
            pool=_get_shared_pool(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=get_text("errors.upstream_error", active_locale, detail=str(exc)))

    if return_format == "json":
        return JSONResponse(result.model_dump())

    stem = Path(filename).stem or "exam"
    headers = {
        "Content-Disposition": f'attachment; filename="{stem}.xml"',
        "X-Questions-Count": str(result.validation.question_count),
        "X-Validation-Status": "valid" if result.validation.valid else "invalid",
        "X-Embedded-Figures": str(result.validation.embedded_figures),
        "X-Extraction-Method": result.extraction_method,
        "X-Processing-Ms": str(result.timings_ms.get("total", 0)),
    }
    return Response(content=result.xml.encode("utf-8"), media_type="application/xml; charset=utf-8", headers=headers)


@app.post("/api/v1/generate-xml-image")
async def generate_xml_image_compat(
    image: UploadFile | None = File(default=None),
    file: UploadFile | None = File(default=None),
    category: str = Query(default=""),
    locale: str | None = Query(default=None),
    accept_language: str | None = Header(default=None),
):
    """Backward-compatible upload endpoint for Moodle's qformat_aipdf plugin."""
    active_locale = _resolve_locale(locale, accept_language)
    upload = image or file
    if upload is None:
        raise HTTPException(status_code=400, detail=get_text("errors.missing_file_field", active_locale))
    raw, filename = await _read_upload(upload, active_locale)
    try:
        result = await run_pipeline(
            raw,
            filename,
            settings,
            category=category,
            locale=active_locale,
            pool=_get_shared_pool(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=get_text("errors.upstream_error", active_locale, detail=str(exc)))

    return JSONResponse(
        {
            "xml": result.xml,
            "validation": result.validation.model_dump(),
            "timings_ms": result.timings_ms,
            "routes_used": result.routes_used,
            "figures": result.figures_summary,
            "extraction_method": result.extraction_method,
            "vision_workers_used": result.vision_workers_used,
            "locale": result.locale,
        }
    )


@app.post("/api/v1/generate-xml")
async def generate_xml_from_text_compat(
    request: RawTextRequest,
    accept_language: str | None = Header(default=None),
):
    """Backward-compatible raw-text endpoint returning Moodle XML directly."""
    active_locale = _resolve_locale(request.locale, accept_language)
    if not request.raw_text.strip():
        raise HTTPException(status_code=400, detail=get_text("errors.empty_raw_text", active_locale))
    try:
        result = await run_pipeline(
            request.raw_text.encode("utf-8"),
            "input.txt",
            settings,
            category=request.category,
            include_ai_notice=request.include_ai_notice,
            locale=active_locale,
            pool=_get_shared_pool(),
        )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=get_text("errors.upstream_error", active_locale, detail=str(exc)))
    return Response(content=result.xml.encode("utf-8"), media_type="application/xml; charset=utf-8")


@app.post("/api/v1/validate-xml")
async def validate_xml_endpoint(xml: str = Body(..., media_type="text/plain")):
    report = validate_moodle_xml(xml)
    return JSONResponse(report.model_dump())


# Asynchronous import jobs ----------------------------------------------------------------


def _require_token(
    authorization: str | None = Header(default=None),
    accept_language: str | None = Header(default=None),
) -> None:
    expected = settings.api_token
    if not expected:
        return
    supplied = ""
    if authorization and authorization.lower().startswith("bearer "):
        supplied = authorization[7:].strip()
    if not hmac.compare_digest(supplied.encode(), expected.encode()):
        locale = _resolve_locale(None, accept_language)
        raise HTTPException(
            status_code=401,
            detail=get_text("errors.job_unauthorized", locale),
            headers={"WWW-Authenticate": "Bearer"},
        )


def _job_or_404(job_id: str, locale: str):
    job = _jobs.get(job_id) if _jobs is not None else None
    if job is None:
        raise HTTPException(status_code=404, detail=get_text("errors.job_not_found", locale))
    return job


@app.post("/api/v1/jobs", status_code=202, dependencies=[Depends(_require_token)])
async def create_job(
    file: UploadFile = File(...),
    category: str = Query(default="", description="Optional Moodle question bank category path"),
    include_ai_notice: bool = Query(default=True, description="Include AI review warning banner"),
    locale: str | None = Query(default=None, description="Output localization code (e.g. en, vi)"),
    accept_language: str | None = Header(default=None),
):
    """Start an import and return at once. Poll GET /api/v1/jobs/{id} for progress."""
    active_locale = _resolve_locale(locale, accept_language)
    raw, filename = await _read_upload(file, active_locale)
    extension = Path(filename).suffix.lower()
    if extension not in supported_extensions():
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type '{extension}'. Supported: {', '.join(supported_extensions())}",
        )
    assert _jobs is not None
    try:
        job = _jobs.submit(raw, filename, category, include_ai_notice, active_locale)
    except TooManyJobs:
        raise HTTPException(status_code=503, detail=get_text("errors.job_queue_full", active_locale))
    return JSONResponse({"job": job.id, "state": job.state}, status_code=202)


@app.get("/api/v1/jobs/{job_id}", dependencies=[Depends(_require_token)])
async def job_status(job_id: str, accept_language: str | None = Header(default=None)):
    locale = _resolve_locale(None, accept_language)
    job = _job_or_404(job_id, locale)
    assert _jobs is not None
    return JSONResponse(_jobs.status(job))


@app.get("/api/v1/jobs/{job_id}/result", dependencies=[Depends(_require_token)])
async def job_result(job_id: str, accept_language: str | None = Header(default=None)):
    locale = _resolve_locale(None, accept_language)
    job = _job_or_404(job_id, locale)
    if job.state == "done" and job.payload is not None:
        return JSONResponse(job.payload)
    if job.state in ("failed", "cancelled"):
        raise HTTPException(status_code=410, detail=get_text("errors.job_not_available", locale))
    raise HTTPException(status_code=409, detail=get_text("errors.job_not_done", locale))


@app.delete("/api/v1/jobs/{job_id}", dependencies=[Depends(_require_token)])
async def cancel_job(job_id: str, accept_language: str | None = Header(default=None)):
    locale = _resolve_locale(None, accept_language)
    job = _job_or_404(job_id, locale)
    assert _jobs is not None
    if job.state not in FINAL_STATES:
        await _jobs.cancel(job)
    return JSONResponse({"job": job.id, "state": job.state})
