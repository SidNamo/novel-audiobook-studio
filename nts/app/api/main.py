"""Local web API + SPA (§8). Single user, no accounts; bind to localhost via Compose port publishing.

State-changing requests must carry `X-NTS-Client: 1` and a same-origin `Origin`
(if present) – a cheap guard against cross-site requests to a login-less local app.
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from app.api import live, services, worker_api
from app.context import get_ctx
from app.domain import languages
from app.domain.languages import LanguageError
from app.logging_jsonl import LOG_KINDS, Scrubber, iter_log, log_health
from app.processing import (capabilities, editions as E, exports, s0_import, s1_preprocess as S1, s2_analysis as S2,
                            s3_review as S3, s4_translate as S4, s5_review as S5, s6_voice as S6, s8_tts as S8,
                            s9_package as S9, search as SR)
from app.scheduler import jobs as J
from app.scheduler.steps import GateError
from app.storage.db import jdump, jload, online_backup, utcnow
from app.storage.files import PathEscapeError, StorageFullError

STATIC = Path(__file__).resolve().parent.parent / "web" / "static"
app = FastAPI(title="AI Novel Audiobook", docs_url="/api/docs", openapi_url="/api/openapi.json")
app.include_router(live.router)
from app.api import worker_ws  # noqa: E402,F401  (registers /api/worker/v1/ws on worker_api.router)
app.include_router(worker_api.router)
from app.api import text_ai_api  # noqa: E402  (TASK-091 connections / models / routes)
app.include_router(text_ai_api.router)


def ctx():
    return get_ctx()


def _cursor() -> int:
    """Change-feed position *before* a list query: rows changed during the query are re-sent next time."""
    return live.current_cursor(ctx().db)


def _since(rows: list[dict], since: int | None, key: str, rev=lambda r: r.get("rev") or 0):
    """Incremental list response: with `since`, only rows whose rev moved past it, plus the ordered keys of the whole
    requested window (so the client can drop rows that left the window and place new ones)."""
    if since is None:
        return rows, None
    return [r for r in rows if rev(r) > since], [r[key] for r in rows]


def live_workers(c, max_age_s: int = 300) -> tuple[list[dict], int]:
    """Workers with a heartbeat in the last 5 minutes (heartbeat every 10 s); older rows are dead containers.
    nts-worker rows that said bye or went silent are kept for the worker screen (#/workers) and not counted here."""
    import datetime as _dt
    now = _dt.datetime.now(_dt.timezone.utc)
    live, stale = [], 0
    for w in c.db.all("SELECT * FROM worker_status ORDER BY role, heartbeat_at DESC"):
        try:
            age = (now - _dt.datetime.fromisoformat(w["heartbeat_at"])).total_seconds()
        except (TypeError, ValueError):
            age = 1e9
        if w["role"] == worker_api.REMOTE_ROLE and (age > max_age_s or (jload(w["info"], {}) or {}).get("stopped_at")):
            continue
        if age <= max_age_s:
            live.append({**w, "age_s": int(age)})
        else:
            stale += 1
    return live, stale


# --------------------------------------------------------------- middleware
@app.middleware("http")
async def guard(request: Request, call_next):
    t0 = time.monotonic()
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.url.path.startswith("/api/"):
        if request.headers.get("x-nts-client") != "1":
            return JSONResponse({"error": "missing X-NTS-Client header"}, status_code=403)
        origin = request.headers.get("origin")
        if origin and origin.split("://", 1)[-1] != request.headers.get("host"):
            return JSONResponse({"error": "cross-origin request rejected"}, status_code=403)
    resp = await call_next(request)
    # nts-worker polls/heart-beats every few seconds: only its failures go to app.jsonl
    quiet = request.url.path.startswith("/api/worker/") and resp.status_code < 400
    if request.method != "GET" and request.url.path.startswith("/api/") and not quiet:
        try:
            ctx().log.app("api_request", method=request.method, path=request.url.path, status=resp.status_code,
                          latency_ms=int((time.monotonic() - t0) * 1000))
        except Exception:
            pass
    return resp


@app.exception_handler(KeyError)
async def _404(request: Request, exc: KeyError):
    return JSONResponse({"error": f"not found: {exc}"}, status_code=404)


@app.exception_handler(PathEscapeError)
async def _path(request: Request, exc: PathEscapeError):
    return JSONResponse({"error": "invalid path"}, status_code=400)


@app.exception_handler(GateError)
async def _409(request: Request, exc: GateError):
    return JSONResponse({"error": str(exc), "type": "gate"}, status_code=409)


@app.exception_handler(StorageFullError)
async def _507(request: Request, exc: StorageFullError):
    ctx().log.error("api_storage_full", exc, path=request.url.path, retryable=True, next_action="free disk space")
    return JSONResponse({"error": str(exc), "type": "waiting_storage"}, status_code=507)


@app.exception_handler(ValueError)
async def _400(request: Request, exc: ValueError):
    return JSONResponse({"error": str(exc)}, status_code=400)


@app.exception_handler(s0_import.ImportError_)
async def _import(request: Request, exc: s0_import.ImportError_):
    return JSONResponse({"error": str(exc)}, status_code=400)


@app.exception_handler(Exception)
async def _500(request: Request, exc: Exception):
    eid = ctx().log.error("api_unhandled_error", exc, path=request.url.path, method=request.method, retryable=False,
                          next_action="see errors.jsonl")
    return JSONResponse({"error": "internal error", "error_id": eid}, status_code=500)


@app.on_event("startup")
def _startup():
    c = ctx()
    c.log.app("service_started", message="api started", settings=c.settings.public_dict())
    from app.config import settings_warnings
    for w in settings_warnings(c.settings):
        c.log.app("settings_warning", level="WARNING", message=w)
    try:   # WebSocket connections of nts-worker ended with the previous API process (TASK-068)
        worker_ws.reset_connections(c)
    except Exception as e:  # noqa: BLE001
        c.log.error("remote_worker_reset_failed", e, retryable=True)


@app.on_event("shutdown")
def _shutdown():
    try:
        ctx().log.app("service_stopped", message="api stopped")
    except Exception:
        pass


# ----------------------------------------------------------------- helpers
def _book(book_id: str) -> dict:
    b = ctx().db.one("SELECT * FROM books WHERE id=? AND deleted=0", (book_id,))
    if not b:
        raise KeyError(book_id)
    return b


def _edition(eid: str) -> dict:
    e = ctx().db.one("SELECT * FROM editions WHERE id=? AND status!='deleted'", (eid,))
    if not e:
        raise KeyError(eid)
    return e


def _file(rel: str | None, media: str, name: str | None = None) -> FileResponse:
    c = ctx()
    if not rel or not c.files.exists(rel):
        raise KeyError("file")
    return FileResponse(c.files.abs(rel), media_type=media, filename=name)


# ================================================================= system
@app.get("/api/health")
def health():
    c = ctx()
    workers, stale = live_workers(c)
    return {"ok": True, "time": utcnow(), "db": "ok", "log": log_health(), "workers": workers, "stale_workers": stale,
            "disk_free_mb": c.files.free_bytes() // (1 << 20)}


@app.get("/api/settings")
def get_settings_view():
    c = ctx()
    from app.providers.audio.ffmpeg import FFmpegAudioProcessor
    ff = FFmpegAudioProcessor()
    from app.config import settings_warnings
    return {"public": c.settings.public_dict(), "groq": capabilities.groq_status(c),
            "cloudflare": capabilities.cloudflare_status(c), "text_ai": capabilities.text_ai_status(c),
            "nvidia": capabilities.nvidia_status(c), "text_routes": capabilities.text_ai_routes(c),
            "qwen": capabilities.qwen_caps(c),
            "tts_speed": S8.measured_speed(c),
            "alibaba": _alibaba_status(c),
            "warnings": settings_warnings(c.settings),
            "ffmpeg": {"available": ff.available()[0], "version": ff.version()},
            "note": "텍스트 AI는 위 '공급자 연결'·'모델 관리'·'단계별 경로'에서만 등록·변경합니다(DB에 저장, 다음 호출부터 "
                    "적용). .env의 텍스트 AI 키·모델·순서·한도 줄은 읽지 않습니다."}


def _alibaba_status(c) -> dict:
    from app.providers.tts import alibaba as AB
    return AB.status(c)


@app.post("/api/settings/check-alibaba")
def check_alibaba():
    """Alibaba Cloud key check (TASK-072): one free voice-list call – nothing is created or synthesized; the result
    carries the key fingerprint only."""
    from app.providers.tts import alibaba as AB
    return AB.check_connection(ctx(), transport=getattr(app.state, "alibaba_transport", None))


def _kind_check(c, conn_id: str, transport):
    """Key + model-list check of the connection named after a kind (`groq` / `cloudflare` / `nvidia` – the ids TASK-091
    gave the imported .env providers). Other connections: POST /api/text-ai/connections/{id}/check."""
    from app.providers.text_ai import make_client
    if c.settings.connection(conn_id) is None:
        return {"ok": False, "provider": conn_id, "state": "no_connection",
                "error": f"연결 '{conn_id}'이 없습니다 – 화면 '공급자 연결'에서 추가하세요"}
    return make_client(conn_id, c.settings, c.db, c.log, transport=transport).list_models()


@app.post("/api/settings/check-groq")
def check_groq():
    c = ctx()
    res = _kind_check(c, "groq", getattr(app.state, "groq_transport", None))
    c.db.set_state("groq_models_check", {**res, "checked_at": utcnow(), "models": (res.get("models") or [])[:200]})
    return res


@app.post("/api/settings/check-cloudflare")
def check_cloudflare():
    """Cloudflare Workers AI connection + model check (model search API); no secret in the result."""
    c = ctx()
    res = _kind_check(c, "cloudflare", getattr(app.state, "cf_transport", None))
    c.db.set_state("cf_models_check", {**res, "checked_at": utcnow(), "models": (res.get("models") or [])[:300]})
    return res


@app.post("/api/settings/check-nvidia")
def check_nvidia():
    """NVIDIA build.nvidia.com key + model list check (GET /models; free and paid models are not told apart)."""
    c = ctx()
    res = _kind_check(c, "nvidia", getattr(app.state, "nvidia_transport", None))
    c.db.set_state("nvidia_models_check", {**res, "checked_at": utcnow(), "models": (res.get("models") or [])[:500]})
    return res


# ------------------------------------------------- text-AI models per provider/purpose (TASK-079)
@app.get("/api/text-ai/models")
def text_ai_models():
    """Per purpose: the route's connections with each one's models, whether it is switched on / usable now / marked
    unusable (read-only view of the DB routes)."""
    from app.processing import capabilities
    return capabilities.text_ai_routes(ctx())


@app.post("/api/text-ai/models")
def set_text_ai_model(body: dict = Body(...)):
    """Set the model list of one connection in a stage's route (API; the screen uses PUT /api/text-ai/routes): the
    connection's entries are replaced at their place (appended when it was not in the route), the models are
    registered on the connection. Applies from the next call; finished stages are NOT marked stale. TASK-092: there
    is no '.env value' any more – an empty model is refused."""
    from app.config import TEXT_PURPOSES
    from app.providers import text_router as TR
    c = ctx()
    prov, purpose = str(body.get("provider") or ""), str(body.get("purpose") or "")
    model = str(body.get("model") or "").strip()
    if c.settings.connection(prov) is None or (purpose not in TEXT_PURPOSES and purpose != "all"):
        return JSONResponse({"error": "provider / purpose 값이 올바르지 않습니다"}, status_code=400)
    model = ",".join(x.strip() for x in model.split(",") if x.strip())   # "a, b" → "a,b" (TASK-080 model list)
    if not model or len(model) > 400 or any(ch.isspace() for ch in model):
        return JSONResponse({"error": "모델 ID 형식이 올바르지 않습니다(공백 없이, 예비 모델은 쉼표로 구분)"}, status_code=400)
    purposes = list(TEXT_PURPOSES) if purpose == "all" else [purpose]
    from app.providers import connections as CN
    from app.providers import routes as RT
    ms = model.split(",")
    for p in purposes:
        ent = RT.stored(c.db, p) or []
        if purpose == "all" and not any(e["conn"] == prov for e in ent):
            continue                       # "all": only the stages that already use this connection
        out, done = [], False
        for e in ent:
            if e["conn"] == prov:
                if not done:
                    out += [{"conn": prov, "model": m} for m in ms]
                    done = True
                continue
            out.append(e)
        if not done:
            out += [{"conn": prov, "model": m} for m in ms]
        RT.save(c.db, p, out)
    have = {x["model"] for x in c.settings.connection(prov).models}
    for m in ms:
        if m not in have:
            CN.add_model(c.db, c.settings, None, prov, m)
    for p in purposes:   # a newly chosen model starts as usable again
        TR.clear_unavailable(c.db, prov, c.settings.text_model(p, prov))
    c.log.app("text_ai_model_changed", provider=prov, purpose=purpose, model=model,
              message=f"{prov} {purpose} model → {model} (next call; no stage marked stale)")
    from app.processing import capabilities
    return capabilities.text_ai_routes(c)


@app.post("/api/text-ai/fallback")
def set_text_ai_fallback(body: dict = Body(...)):
    """Same-provider backup model on/off (TASK-080, off by default): with a model list (a,b) the calls move to the next
    model after repeated overloads for a cool-down, then go back to the first. Applies from the next call."""
    from app.providers import overload as OV
    c = ctx()
    OV.set_fallback(c.db, bool(body.get("enabled")))
    c.log.app("text_model_fallback_changed", enabled=bool(body.get("enabled")),
              message=f"same-provider backup model {'on' if body.get('enabled') else 'off'}")
    from app.processing import capabilities
    return capabilities.text_ai_routes(c)


@app.post("/api/text-ai/overload/clear")
def clear_text_ai_overload(body: dict = Body(...)):
    """Forget the congestion state of a model (back to full speed at once)."""
    from app.providers import overload as OV
    c = ctx()
    OV.clear(c.db, str(body.get("provider") or "") or None, str(body.get("model") or "") or None)
    from app.processing import capabilities
    return capabilities.text_ai_routes(c)


@app.post("/api/text-ai/models/clear-unavailable")
def clear_text_ai_unavailable(body: dict = Body(...)):
    """Forget a '사용 불가' mark (e.g. the model is back on the free list)."""
    from app.providers import text_router as TR
    c = ctx()
    TR.clear_unavailable(c.db, str(body.get("provider") or ""), (str(body.get("model") or "") or None))
    from app.processing import capabilities
    return capabilities.text_ai_routes(c)


@app.post("/api/text-ai/test-call")
def text_ai_test_call(body: dict = Body(...)):
    """One very short request to a provider/model (counts against the free limit; recorded in the usage ledger)."""
    from app.providers.base import ProviderError
    from app.providers.text_ai import make_client
    c = ctx()
    prov, model = str(body.get("provider") or ""), str(body.get("model") or "").strip()
    if c.settings.connection(prov) is None or not model:   # TASK-091: any connection id
        return JSONResponse({"error": "provider / model 이 필요합니다"}, status_code=400)
    cl = make_client(prov, c.settings, c.db, c.log, transport=_transports())
    if hasattr(cl, "test_call"):
        res = cl.test_call(model)
    else:
        try:
            data, info = cl.chat_json(stage="settings", purpose="model_test", model=model, book_id=None,
                                      messages=[{"role": "system", "content": "Return ONLY JSON."},
                                                {"role": "user", "content": 'Reply with {"ok": true}'}],
                                      max_tokens=64, temperature=0.0, reuse=False)
            res = {"ok": True, "provider": prov, "model": model, "usage": info.get("usage")}
        except ProviderError as e:
            res = {"ok": False, "provider": prov, "model": model, "error_type": type(e).__name__,
                   "code": getattr(e, "code", None), "error": str(e)[:300]}
    if res.get("ok"):
        from app.providers import text_router as TR
        TR.clear_unavailable(c.db, prov, model)
    elif res.get("code") == "model_not_found":
        from app.providers import text_router as TR
        TR.mark_unavailable(c.db, c.log, prov, model, res.get("error") or "model not found")
    return res


# ------------------------------------------------- worker on/off switches (TASK-079)
@app.get("/api/workers/toggles")
def worker_toggles_list():
    from app.api import workers_view as WV
    return WV.switches(ctx())


@app.post("/api/workers/toggle")
def worker_toggle(body: dict = Body(...)):
    """Switch a worker on/off at once (stored in the DB, kept across restarts; no container restart). A switched-off
    worker stays connected, finishes what it holds and takes nothing new. {"key", "enabled": bool} or
    {"key", "reset": true} (back to the start value: .env WORKERS_DISABLED for TTS workers, on for text AI)."""
    from app import worker_toggles as WT
    c = ctx()
    key = WT.normalize(str(body.get("key") or ""))
    if not key:
        return JSONResponse({"error": "key 가 필요합니다 (llm:<연결 ID> 예: llm:nvidia / tts:alibaba / "
                                      "tts:<워커 ID>)"}, status_code=400)
    if body.get("reset"):
        return WT.reset(c, key)
    if not isinstance(body.get("enabled"), bool):
        return JSONResponse({"error": "enabled 는 true/false"}, status_code=400)
    return WT.set_enabled(c, key, body["enabled"], actor="user")


@app.get("/api/languages")
def lang_search(q: str = ""):
    c = ctx()
    out = languages.search(q)
    for o in out:
        o["tts"] = capabilities.tts_language_status(c, o["code"])
    return out


@app.get("/api/dashboard")
def dashboard():
    c = ctx()
    books = []
    for b in c.db.all("SELECT * FROM books WHERE deleted=0 ORDER BY priority"):
        books.append({**services.book_summary(c, b), "progress": services.book_progress(c, b)})
    # a per-minute quota wait is automatic (resumes by itself within a minute) – not a to-do for the user
    todo = [{"book_id": b["id"], "book_title": b["title"], **b["progress"]["now"]} for b in books
            if b["progress"]["now"]["type"] in ("action", "failed", "blocked", "waiting", "paused")
            and not (b["progress"]["now"].get("wait") and not b["progress"]["now"]["wait"]["daily"])]
    counts: dict[str, int] = {}
    for j in c.db.all("SELECT state FROM jobs"):
        counts[j["state"]] = counts.get(j["state"], 0) + 1
    workers, stale = live_workers(c)
    return {"books": books, "todo": todo, "job_counts": counts, "workers": workers, "stale_workers": stale,
            "groq": capabilities.groq_status(c), "cloudflare": capabilities.cloudflare_status(c),
            "nvidia": capabilities.nvidia_status(c),
            "text_ai": capabilities.text_ai_status(c), "qwen": capabilities.qwen_caps(c), "log": log_health(),
            "disk_free_mb": c.files.free_bytes() // (1 << 20)}


@app.get("/api/workers")
def workers_view():
    """Worker monitor (TASK-067): connected workers, what each one is doing, the remote TTS queue. Read-only."""
    from app.api import workers_view as WV
    return WV.overview(ctx())


@app.get("/api/notifications")
def notifications(after_id: int = 0, limit: int = 50):
    from app.processing import notify
    return notify.listing(ctx(), after_id=after_id, limit=min(limit, 200))


@app.post("/api/notifications/read")
def notifications_read(body: dict = Body(default={})):
    from app.processing import notify
    return {"marked": notify.mark_read(ctx(), body.get("ids") or None)}


@app.get("/api/jobs")
def jobs_view():
    from app.processing.notify import stage_link as notify_link
    from app.processing.waits import wait_info
    c = ctx()
    rows = c.db.all("SELECT j.*, b.title, b.priority, e.target_language FROM jobs j JOIN books b ON b.id=j.book_id "
                    "LEFT JOIN editions e ON e.id=j.edition_id WHERE b.deleted=0 ORDER BY b.priority, j.scope_type")
    for r in rows:
        r["percent"] = round(100 * r["completed_units"] / r["total_units"], 1) if r["total_units"] and r["completed_units"] is not None else None
        r["wait"] = wait_info(r)
        r["control"] = services.control_info(c, r)
        r["activity"] = services.activity_view(r)
        r["crash_stop"] = services.crash_stopped(r)
        r["transient_failed"] = services.transient_failure(r)
        r.pop("crash_info", None)
        r["link"] = notify_link(r["book_id"], r["stage"])
    return rows


# ================================================================== books
@app.get("/api/books")
def list_books():
    c = ctx()
    return [services.book_summary(c, b) for b in c.db.all("SELECT * FROM books WHERE deleted=0 ORDER BY priority")]


@app.post("/api/books")
def upload_books(files: list[UploadFile] = File(...), target_language: str = Form(...), style: str = Form("faithful")):
    c = ctx()
    try:
        tag = languages.normalize_tag(target_language)
    except LanguageError as e:
        raise HTTPException(400, str(e))
    created, errors = [], []
    for f in files:
        try:
            path, sha, size = s0_import.save_upload_stream(c, f.file, c.settings.max_upload_mb * 1024 * 1024)
            b = s0_import.create_book(c, path, f.filename or "upload.txt", sha, size, tag, style)
            J.ensure_job(c, b["id"], None, "S0")
            created.append(services.book_summary(c, b))
        except s0_import.ImportError_ as e:
            errors.append({"file": f.filename, "error": str(e)})
            c.log.app("upload_rejected", level="WARNING", message=f"{f.filename}: {e}")
    return {"created": created, "errors": errors, "limits": {"max_upload_mb": c.settings.max_upload_mb}}


# ------------------------------------------------------------ OCR import: reading order (TASK-088)
@app.get("/api/books/{book_id}/ocr")
def ocr_view(book_id: str):
    from app.processing import ocr_import as OCR
    _book(book_id)
    return {"cursor": _cursor(), **OCR.summary(ctx(), book_id)}


@app.post("/api/books/{book_id}/ocr/order")
def ocr_order(book_id: str, body: dict = Body(...)):
    """sort natural|reverse|mtime|manual (+ order = every page id for manual), include {page: bool},
    folders {folder: bool}, folders_as_volumes."""
    from app.processing import ocr_import as OCR
    _book(book_id)
    return OCR.set_order(ctx(), book_id, sort=body.get("sort"), order=body.get("order"), include=body.get("include"),
                         folders=body.get("folders"), folders_as_volumes=body.get("folders_as_volumes"))


@app.post("/api/books/{book_id}/ocr/confirm")
def ocr_confirm(book_id: str):
    from app.processing import ocr_import as OCR
    _book(book_id)
    return OCR.confirm(ctx(), book_id)


@app.post("/api/books/{book_id}/ocr/language")
def ocr_language(book_id: str, body: dict = Body(...)):
    """{language} confirms the OCR language (detected or chosen) and starts reading; {redetect: true} detects again."""
    from app.processing import ocr_import as OCR
    _book(book_id)
    return OCR.set_language(ctx(), book_id, language=body.get("language"), redetect=bool(body.get("redetect")))


@app.post("/api/books/{book_id}/ocr/retry")
def ocr_retry(book_id: str, body: dict = Body(default={})):
    from app.processing import ocr_import as OCR
    _book(book_id)
    return OCR.retry_pages(ctx(), book_id, body.get("pages"))


@app.get("/api/books/{book_id}/ocr/pages/{page_id}")
def ocr_page(book_id: str, page_id: str):
    from app.processing import ocr_import as OCR
    _book(book_id)
    return OCR.page_detail(ctx(), book_id, page_id)


@app.get("/api/books/{book_id}/ocr/pages/{page_id}/image")
def ocr_page_image(book_id: str, page_id: str, w: int = 1000):
    from app.processing import ocr_import as OCR
    _book(book_id)
    return FileResponse(OCR.page_image_path(ctx(), book_id, page_id, w), media_type="image/png",
                        headers={"Cache-Control": "private, max-age=86400"})


@app.put("/api/books/{book_id}/ocr/pages/{page_id}/text")
def ocr_page_text(book_id: str, page_id: str, body: dict = Body(...)):
    """{text} = the user's corrected page text (kept over re-reads); {text: null} = back to the recognised text."""
    from app.processing import ocr_import as OCR
    _book(book_id)
    return OCR.save_page_text(ctx(), book_id, page_id, body.get("text"))


@app.post("/api/books/{book_id}/ocr/pages/{page_id}/reocr")
def ocr_page_reocr(book_id: str, page_id: str, body: dict = Body(default={})):
    """Read one page again now: {language} or {redetect: true} (the language of this page alone)."""
    from app.processing import ocr_import as OCR
    _book(book_id)
    return OCR.reocr_page(ctx(), book_id, page_id, language=body.get("language"), redetect=bool(body.get("redetect")))


@app.post("/api/books/{book_id}/ocr/layout/keep")
def ocr_keep_line(book_id: str, body: dict = Body(...)):
    """{page_id, line, keep}: bring back (or remove again) a line the layout step took for a running head / noise."""
    from app.processing import ocr_import as OCR
    _book(book_id)
    return OCR.keep_line(ctx(), book_id, body["page_id"], int(body["line"]), bool(body.get("keep", True)))


@app.post("/api/books/{book_id}/ocr/reopen")
def ocr_reopen(book_id: str):
    from app.processing import ocr_import as OCR
    _book(book_id)
    return OCR.reopen(ctx(), book_id)


@app.get("/api/books/{book_id}/ocr/pages/{page_id}/thumb")
def ocr_thumb(book_id: str, page_id: str):
    from app.processing import ocr_import as OCR
    _book(book_id)
    return FileResponse(OCR.thumb_path(ctx(), book_id, page_id), media_type="image/png",
                        headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/books/{book_id}")
def book_detail(book_id: str):
    c = ctx()
    b = _book(book_id)
    eds = c.db.all("SELECT * FROM editions WHERE book_id=? AND status!='deleted' ORDER BY created_at", (book_id,))
    return {**services.book_summary(c, b), "settings": S1.book_settings(b), "stages": services.stage_overview(c, b),
            "progress": services.book_progress(c, b),
            "editions_detail": [E.edition_overview(c, e) for e in eds],
            "volumes": c.db.all("SELECT id, ordinal, original_name, size, encoding, char_count, detected_language "
                                "FROM volumes WHERE book_id=? ORDER BY ordinal", (book_id,))}


@app.patch("/api/books/{book_id}/settings")
def book_settings(book_id: str, body: dict = Body(...)):
    c = ctx()
    b = _book(book_id)
    st = S1.book_settings(b)
    if "preprocess_mode" in body:
        if body["preprocess_mode"] not in ("rules", "rules+groq"):
            raise ValueError("preprocess_mode must be rules or rules+groq")
        st["preprocess_mode"] = body["preprocess_mode"]
    if "auto_assign_speakers" in body:  # S3: unattributable lines → automatic (scene) speaker instead of a stop
        st["auto_assign_speakers"] = bool(body["auto_assign_speakers"])
    with c.db.tx():
        c.db.update("books", {"id": book_id}, {"settings_json": jdump(st), "updated_at": utcnow()})
    return st


# ----------------------------------------------------------------- reading options (TASK-074)
def _active_ed(c, b):
    return c.db.one("SELECT * FROM editions WHERE id=? AND status='active'", (b["active_edition_id"] or "",))


@app.get("/api/books/{book_id}/reading")
def reading_view(book_id: str):
    """'제목·글 정보 읽기' card: options, detection evidence, counts/examples and the S8/S9 impact."""
    from app.processing import reading as RD
    c = ctx()
    b = _book(book_id)
    return RD.view(c, b, _active_ed(c, b))


@app.post("/api/books/{book_id}/reading/preview")
def reading_preview(book_id: str, body: dict = Body(...)):
    """The same card for options not saved yet (what would change: skipped / newly read / new synthesis)."""
    from app.processing import reading as RD
    c = ctx()
    b = _book(book_id)
    return RD.view(c, b, _active_ed(c, b), RD.clean_options(body, RD.options(b)))


@app.put("/api/books/{book_id}/reading")
def reading_save(book_id: str, body: dict = Body(...)):
    """Save the options; only S8/S9 of the active edition are re-derived (S1–S5 kept, cached clips re-used)."""
    from app.processing import reading as RD
    c = ctx()
    b = _book(book_id)
    opts = RD.clean_options(body, RD.options(b))
    RD.save_options(c, book_id, opts)
    b = _book(book_id)
    rq = RD.requeue_after_change(c, book_id)
    return {**RD.view(c, b, _active_ed(c, b)), **rq}


@app.post("/api/books/actions")
def book_actions(body: dict = Body(...)):
    c = ctx()
    act = body.get("action")
    fn = {"start": J.start_book, "pause": J.pause_book, "resume": J.resume_book, "cancel": J.cancel_book}.get(act)
    if not fn:
        raise ValueError("action must be start|pause|resume|cancel")
    return {bid: fn(c, bid) for bid in body.get("ids", []) if _book(bid)}


@app.get("/api/books/{book_id}/stages/{stage}/rerun-plan")
def rerun_plan(book_id: str, stage: str):
    from app.processing import rerun
    return rerun.plan(ctx(), book_id, stage)


@app.post("/api/books/{book_id}/stages/{stage}/rerun")
def rerun_stage(book_id: str, stage: str, body: dict | None = Body(None)):
    """Body (optional): {"reset_registry": true} – S2 only: hide every character registry entry but the
    narrator/system (user-edited ones included, TASK-090) when the re-run is applied (TASK-078; preview in rerun-plan
    `registry_reset`, with `counts` of user-edited/-made/voiced entries). The reset also archives and clears the
    book's user speaker saves, bulk and direct (TASK-089; preview `registry_reset.overrides`; restoring the batch
    brings them back)."""
    from app.processing import rerun
    _book(book_id)
    return rerun.request(ctx(), book_id, stage, reset_registry=bool((body or {}).get("reset_registry")))


@app.get("/api/books/{book_id}/characters/hidden")
def characters_hidden(book_id: str):
    """Hidden (archived) registry entries and the archive batches (what was hidden / kept and why)."""
    from app.processing import registry_reset as RR
    c = ctx()
    _book(book_id)
    batches = []
    for b in c.db.all("SELECT * FROM registry_archives WHERE book_id=? ORDER BY created_at DESC LIMIT 20", (book_id,)):
        ovs = jload(b.get("overrides"), []) or []
        batches.append({**{k: v for k, v in b.items() if k != "overrides"}, "archived": jload(b["archived"], []),
                        "kept": jload(b["kept"], []),
                        "overrides": {"count": len(ovs), "pending": sum(1 for o in ovs if not o.get("_state")),
                                      "restored": sum(1 for o in ovs if o.get("_state") == "restored"),
                                      "skipped": sum(1 for o in ovs if o.get("_state") == "skipped"),
                                      "bulk": sum(1 for o in ovs
                                                  if str(o.get("note") or "").startswith("bulk_confidence:"))}})
    return {"hidden": RR.hidden(c, book_id), "batches": batches}


@app.post("/api/books/{book_id}/characters/restore")
def characters_restore(book_id: str, body: dict = Body(...)):
    """Restore hidden registry entries: {"ids": [...]} or {"batch": "rga_…"}. Speaker saves the reset batch cleared
    come back too (TASK-089) unless the segment has a newer user save."""
    from app.processing import registry_reset as RR
    _book(book_id)
    return RR.restore(ctx(), book_id, ids=body.get("ids"), batch=body.get("batch"), detail=True)


@app.post("/api/books/{book_id}/priority")
def priority(book_id: str, body: dict = Body(...)):
    _book(book_id)
    J.move_priority(ctx(), book_id, body.get("direction", "up"))
    return {"ok": True}


@app.delete("/api/books/{book_id}")
def delete_book(book_id: str, confirm: str = Query(...)):
    import shutil
    c = ctx()
    b = _book(book_id)
    if confirm != b["title"]:
        raise ValueError("type the exact book title to confirm deletion")
    with c.db.tx():
        c.db.update("books", {"id": book_id}, {"deleted": 1, "updated_at": utcnow()})
        c.db.execute("DELETE FROM jobs WHERE book_id=?", (book_id,))
        c.db.execute("DELETE FROM search_docs WHERE book_id=?", (book_id,))
    shutil.rmtree(c.files.abs(c.files.book_dir(book_id)), ignore_errors=True)
    c.log.app("book_deleted", book_id=book_id, level="WARNING", message="book deleted by explicit user confirmation")
    return {"deleted": book_id}


# ===================================================================== S0
@app.get("/api/books/{book_id}/s0")
def s0_view(book_id: str):
    _book(book_id)
    return s0_import.s0_summary(ctx(), book_id)


@app.post("/api/books/{book_id}/s0/confirm")
def s0_confirm(book_id: str, body: dict = Body(default={})):
    _book(book_id)
    b = services.confirm_import(ctx(), book_id, volume_order=body.get("volume_order"), encodings=body.get("encodings"),
                                source_language=body.get("source_language"))
    return services.book_summary(ctx(), b)


# ================================================================ viewer
@app.get("/api/books/{book_id}/text")
def text_window(book_id: str, volume_id: str, start: int = 0, end: int | None = None, context: int = 1500):
    """Partial load of the decoded original around [start,end) – never the whole file (§8.3)."""
    c = ctx()
    b = _book(book_id)
    v = c.db.one("SELECT * FROM volumes WHERE id=? AND book_id=?", (volume_id, book_id))
    if not v or not v["decoded_path"]:
        raise KeyError(volume_id)
    end = end if end is not None else start
    a = max(0, start - context)
    z = min(v["char_count"] or 0, end + context)
    with open(c.files.abs(v["decoded_path"]), encoding="utf-8", newline="") as f:
        skip = a
        while skip > 0:
            chunk = f.read(min(skip, 1 << 20))
            if not chunk:
                break
            skip -= len(chunk)
        text = f.read(max(0, z - a))
    snap = b["s1_snapshot_id"] or b["s1_draft_id"]
    segs = c.db.all("SELECT segment_id, source_start, source_end, preprocessed_text, spoken, run_kind FROM segments "
                    "WHERE snapshot_id=? AND volume_id=? AND source_end>? AND source_start<? ORDER BY source_start",
                    (snap or "", volume_id, a, z)) if snap else []
    return {"volume_id": volume_id, "window_start": a, "window_end": z, "text": text, "highlight": [start, end],
            "segments": segs, "char_count": v["char_count"]}


@app.get("/api/books/{book_id}/segments")
def segments_page(book_id: str, offset: int = 0, limit: int = 100, volume_id: str | None = None,
                  chapter_id: str | None = None, snapshot_id: str | None = None):
    c = ctx()
    b = _book(book_id)
    sid = snapshot_id or b["s1_snapshot_id"] or b["s1_draft_id"]
    where, args = ["snapshot_id=?"], [sid or ""]
    if volume_id:
        where.append("volume_id=?")
        args.append(volume_id)
    if chapter_id:
        where.append("chapter_id=?")
        args.append(chapter_id)
    rows = c.db.all(f"SELECT * FROM segments WHERE {' AND '.join(where)} ORDER BY sequence LIMIT ? OFFSET ?",
                    (*args, min(limit, 500), offset))
    ann_snap = b["s3_snapshot_id"] or b["s2_snapshot_id"]
    anns = {}
    if ann_snap and rows:
        ids = [r["segment_id"] for r in rows]
        anns = {a["segment_id"]: a for a in c.db.all(
            f"SELECT * FROM source_annotations WHERE snapshot_id=? AND segment_id IN ({','.join('?' * len(ids))})",
            (ann_snap, *ids))}
    for r in rows:
        r["offset_map"] = jload(r["offset_map"], [])
        r["annotation"] = anns.get(r["segment_id"])
    total = c.db.scalar(f"SELECT COUNT(*) FROM segments WHERE {' AND '.join(where)}", args)
    return {"snapshot_id": sid, "total": total, "rows": rows}


@app.get("/api/books/{book_id}/chapters")
def chapters(book_id: str):
    c = ctx()
    b = _book(book_id)
    sid = b["s1_snapshot_id"] or b["s1_draft_id"]
    rows = c.db.all("SELECT c.*, v.ordinal AS volume_ordinal, v.original_name FROM chapters c JOIN volumes v ON "
                    "v.id=c.volume_id WHERE c.snapshot_id=? ORDER BY v.ordinal, c.ordinal", (sid or "",))
    for r in rows:
        r["first_sequence"] = c.db.scalar("SELECT MIN(sequence) FROM segments WHERE snapshot_id=? AND chapter_id=?",
                                          (sid, r["id"]))
    return rows


@app.get("/api/books/{book_id}/search")
def search(book_id: str, q: str, layer: str = "both", edition_id: str | None = None, limit: int = 200):
    _book(book_id)
    return SR.search(ctx(), book_id, q, layer=layer, edition_id=edition_id, limit=min(limit, 1000))


# ===================================================================== S1
@app.get("/api/books/{book_id}/s1")
def s1_view(book_id: str, status: str | None = None, item_type: str | None = None, offset: int = 0, limit: int = 100,
            since: int | None = None):
    c = ctx()
    cur = _cursor()
    b = _book(book_id)
    sid = b["s1_draft_id"] or b["s1_snapshot_id"]
    snap = c.db.one("SELECT * FROM stage_snapshots WHERE id=?", (sid or "",))
    where, args = ["i.snapshot_id=?"], [sid or ""]
    if status:
        where.append("i.status=?")
        args.append(status)
    if item_type:
        where.append("i.item_type=?")
        args.append(item_type)
    items = c.db.all(f"SELECT i.*, s.preprocessed_text, s.base_text, s.volume_id, s.source_start, s.source_end "
                     f"FROM preprocess_items i LEFT JOIN segments s ON s.snapshot_id=i.snapshot_id AND "
                     f"s.segment_id=i.segment_id WHERE {' AND '.join(where)} ORDER BY i.created_at LIMIT ? OFFSET ?",
                     (*args, min(limit, 500), offset))
    counts = c.db.all("SELECT status, risk, item_type, COUNT(*) n FROM preprocess_items WHERE snapshot_id=? "
                      "GROUP BY status, risk, item_type", (sid or "",))
    prot = c.db.all("SELECT * FROM protected_spans WHERE snapshot_id=? ORDER BY segment_id LIMIT 500", (sid or "",))
    total = c.db.scalar(f"SELECT COUNT(*) FROM preprocess_items i WHERE {' AND '.join(where)}", args)
    items, keys = _since(items, since, "id")
    return {"cursor": cur, "keys": keys, "snapshot_id": sid, "total": total, "offset": offset,
            "snapshot": snap, "stats": jload(snap["stats_json"], {}) if snap else {}, "items": items, "counts": counts,
            "protected_spans": prot, "pending_blocking": S1.pending_blocking(c, sid) if sid else 0,
            "editable": bool(snap and snap["status"] == "draft")}


@app.post("/api/books/{book_id}/s1/items/{item_id}")
def s1_item(book_id: str, item_id: str, body: dict = Body(...)):
    _book(book_id)
    return S1.decide_item(ctx(), item_id, body.get("action"), body.get("final_text"))


@app.post("/api/books/{book_id}/s1/bulk-approve")
def s1_bulk(book_id: str):
    b = _book(book_id)
    if not b["s1_draft_id"]:
        raise GateError("no S1 draft")
    return {"approved": S1.bulk_approve_safe(ctx(), b["s1_draft_id"])}


@app.post("/api/books/{book_id}/s1/segments/{segment_id}/edit")
def s1_edit(book_id: str, segment_id: str, body: dict = Body(...)):
    b = _book(book_id)
    return S1.edit_segment(ctx(), b["s1_draft_id"] or "", segment_id, body.get("text", ""))


@app.post("/api/books/{book_id}/s1/protect")
def s1_protect(book_id: str, body: dict = Body(...)):
    b = _book(book_id)
    return S1.add_protected_span(ctx(), b["s1_draft_id"] or "", body["segment_id"], body["text"],
                                 body.get("reason") or "user locked")


@app.post("/api/books/{book_id}/s1/protected/{span_id}")
def s1_protected(book_id: str, span_id: str, body: dict = Body(...)):
    _book(book_id)
    S1.set_protected_status(ctx(), span_id, bool(body.get("protect")))
    return {"ok": True}


@app.post("/api/books/{book_id}/s1/segments/{segment_id}/spoken")
def s1_spoken(book_id: str, segment_id: str, body: dict = Body(...)):
    c = ctx()
    b = _book(book_id)
    if not b["s1_draft_id"]:
        raise GateError("S1 is committed – open a new S1 version first")
    return S1.set_metadata_spoken(c, b["s1_draft_id"], segment_id, bool(body.get("spoken")))


@app.post("/api/books/{book_id}/s1/commit")
def s1_commit(book_id: str):
    c = ctx()
    _book(book_id)
    snap = S1.commit_s1(c, book_id)
    bj = J.job_for(c, book_id)
    if not bj or bj["state"] not in ("paused", "cancelled"):
        J.ensure_job(c, book_id, None, "S2")
    return snap


@app.post("/api/books/{book_id}/s1/reopen")
def s1_reopen(book_id: str):
    _book(book_id)
    return S1.reopen_s1(ctx(), book_id)


@app.post("/api/books/{book_id}/s1/rerun")
def s1_rerun(book_id: str):
    """Discard the current S1 draft (kept as superseded) and preprocess again with current settings."""
    c = ctx()
    b = _book(book_id)
    if b["s1_draft_id"]:
        with c.db.tx():
            c.db.update("stage_snapshots", {"id": b["s1_draft_id"]}, {"status": "superseded"})
            c.db.update("books", {"id": book_id}, {"s1_draft_id": None})
    J.ensure_job(c, book_id, None, "S1")
    return {"ok": True}


# ===================================================================== S2
@app.get("/api/books/{book_id}/s2")
def s2_view(book_id: str, offset: int = 0, limit: int = 100, since: int | None = None, chars: int = 1, usage: int = 1):
    """S2 result rows (by sequence) + registry + usage. Live refresh: `since` returns only rows changed after that
    cursor (plus the window's keys); `chars=0`/`usage=0` skip the registry/usage when their scope did not move."""
    c = ctx()
    cur = _cursor()
    b = _book(book_id)
    sid = b["s2_draft_id"] or b["s2_snapshot_id"]
    snap = c.db.one("SELECT * FROM stage_snapshots WHERE id=?", (sid or "",))
    rows = c.db.all("SELECT a.*, s.preprocessed_text, s.sequence, s.volume_id, s.chapter_id FROM source_annotations a "
                    "JOIN segments s ON s.snapshot_id=? AND s.segment_id=a.segment_id WHERE a.snapshot_id=? "
                    "ORDER BY s.sequence LIMIT ? OFFSET ?", (b["s1_snapshot_id"] or "", sid or "", min(limit, 500), offset))
    rows, keys = _since(rows, since, "segment_id")
    from app.processing import chunkplan as CPF
    out = {"cursor": cur, "keys": keys, "snapshot_id": sid, "offset": offset,
           "failed_chunks": CPF.failed_view(c, sid if snap and snap["status"] == "draft" else None, "book", book_id, "S2"),
           "total": c.db.scalar("SELECT COUNT(*) FROM source_annotations WHERE snapshot_id=?", (sid or "",)),
           "snapshot": snap, "stats": jload(snap["stats_json"], {}) if snap else {}, "rows": rows}
    if chars:
        out["characters"] = S3.characters_with_stats(c, book_id)
    if usage:
        out["usage"] = exports.usage_summary(exports.usage_rows(c, book_id, None, "S2"))
        from app.processing import chunkplan as CPL   # TASK-079: which provider/model made the chunks
        out["made_by"] = CPL.made_by_summary(c, sid) if sid else []
    return out


@app.post("/api/books/{book_id}/s2/retry-failed")
def s2_retry(book_id: str):
    _book(book_id)
    return {"retried": S2.retry_failed_chunks(ctx(), book_id)}


@app.post("/api/books/{book_id}/s2/mark-unknown")
def s2_unknown(book_id: str):
    _book(book_id)
    return {"segments": S2.mark_failed_unknown(ctx(), book_id)}


# ===================================================================== '확인 필요' card (TASK-086)
@app.get("/api/books/{book_id}/review-items")
def review_items_view(book_id: str, stage: str = "S2", kind: str | None = None, offset: int = 0, limit: int = 50,
                      edition_id: str | None = None, sort: str | None = None):
    """Only what still needs the user on one review screen: counts per kind + one page (all kinds or one kind),
    S2/S3 segment rows ordered by `sort` (confidence_desc – default, confidence_asc, sequence; TASK-087)."""
    from app.processing import review_items as RI
    _book(book_id)
    return {"cursor": _cursor(), **RI.review_items(ctx(), book_id, stage, kind or None, offset, limit, edition_id,
                                                   sort or None)}


@app.get("/api/books/{book_id}/review-items/bulk-preview")
def review_bulk_preview(book_id: str, stage: str = "S2", kind: str | None = None, threshold: float = 0.9):
    """TASK-087: what '신뢰도 X 이상 일괄 저장' would write – count, per speaker, per confidence band, first examples."""
    from app.processing import bulk_confirm as BC
    _book(book_id)
    return BC.preview(ctx(), book_id, stage, kind or None, threshold)


@app.post("/api/books/{book_id}/review-items/bulk-save")
def review_bulk_save(book_id: str, body: dict = Body(...)):
    """Write the previewed decisions (one transaction, one batch). 409 when the list changed since the preview."""
    from app.processing import bulk_confirm as BC
    _book(book_id)
    return BC.apply(ctx(), book_id, body.get("stage", "S2"), body.get("kind") or None, body.get("threshold"),
                    body.get("token"))


@app.post("/api/books/{book_id}/review-items/bulk/{batch_id}/undo")
def review_bulk_undo(book_id: str, batch_id: str):
    from app.processing import bulk_confirm as BC
    _book(book_id)
    return BC.undo(ctx(), book_id, batch_id)


# ===================================================================== S3
@app.get("/api/books/{book_id}/s3")
def s3_view(book_id: str, status: str = "pending", item_type: str | None = None, volume_id: str | None = None,
            chapter_id: str | None = None, speaker_id: str | None = None, offset: int = 0, limit: int = 100,
            since: int | None = None, chars: int = 1, extra: int = 1, segment_id: str | None = None):
    c = ctx()
    cur = _cursor()
    b = _book(book_id)
    where, args = ["i.s2_snapshot_id=?"], [b["s2_snapshot_id"] or ""]
    if status != "all":
        where.append("i.status=?")
        args.append(status)
    if item_type:
        where.append("i.item_type=?")
        args.append(item_type)
    if volume_id:
        where.append("s.volume_id=?")
        args.append(volume_id)
    if chapter_id:
        where.append("s.chapter_id=?")
        args.append(chapter_id)
    if speaker_id:
        where.append("a.speaker_id=?")
        args.append(speaker_id)
    if segment_id:  # TASK-086: 'S3에서 처리' link from the S2 '확인 필요' card
        where.append("i.segment_id=?")
        args.append(segment_id)
    items = c.db.all(
        f"SELECT i.*, s.preprocessed_text, s.volume_id, s.chapter_id, s.source_start, s.source_end, s.sequence, "
        f"a.kind, a.speaker_id, a.speaker_candidates, a.emotion, a.delivery, a.confidence, a.review_reason AS model_reason, "
        f"o.speaker_id AS override_speaker, o.kind AS override_kind, o.emotion AS override_emotion, "
        f"o.delivery AS override_delivery, MAX(i.rev, IFNULL(a.rev, 0), IFNULL(o.rev, 0)) AS _rev "
        f"FROM source_review_items i "
        f"LEFT JOIN segments s ON s.snapshot_id=? AND s.segment_id=i.segment_id "
        f"LEFT JOIN source_annotations a ON a.snapshot_id=i.s2_snapshot_id AND a.segment_id=i.segment_id "
        f"LEFT JOIN source_overrides o ON o.book_id=i.book_id AND o.segment_id=i.segment_id "
        f"WHERE {' AND '.join(where)} ORDER BY s.sequence LIMIT ? OFFSET ?",
        (b["s1_snapshot_id"] or "", *args, min(limit, 500), offset))
    total = c.db.scalar(
        f"SELECT COUNT(*) FROM source_review_items i LEFT JOIN segments s ON s.snapshot_id=? AND s.segment_id=i.segment_id "
        f"LEFT JOIN source_annotations a ON a.snapshot_id=i.s2_snapshot_id AND a.segment_id=i.segment_id "
        f"WHERE {' AND '.join(where)}", (b["s1_snapshot_id"] or "", *args))
    items, keys = _since(items, since, "id", lambda r: r["_rev"])
    for it in items:
        if it.get("sequence") is not None:
            it["context"] = c.db.all("SELECT segment_id, preprocessed_text FROM segments WHERE snapshot_id=? AND sequence "
                                     "BETWEEN ? AND ? ORDER BY sequence", (b["s1_snapshot_id"], it["sequence"] - 2,
                                                                          it["sequence"] + 2))
    snap = c.db.one("SELECT * FROM stage_snapshots WHERE id=?", (b["s3_snapshot_id"] or "",))
    ok, why = S3.source_ready(c, b)
    out = {"cursor": cur, "keys": keys, "items": items, "total": total, "offset": offset,
           "pending": S3.pending_count(c, book_id), "committed": snap,
           "source_ready": ok, "reason": why, "auto_assigned": S3.auto_count(c, book_id),
           "auto_assign": S3.auto_assign_enabled(b)}
    if chars:
        out["characters"] = S3.characters_with_stats(c, book_id)
    if not extra:
        return out
    from app.processing.s2_consolidate import reassignment_rows
    s2 = b["s2_snapshot_id"] or b["s2_draft_id"] or ""
    repoints = c.db.all("SELECT from_id, to_id, origin, COUNT(*) AS n FROM speaker_reassignments WHERE s2_snapshot_id=? "
                        "AND action='repoint' GROUP BY from_id, to_id, origin", (s2,))
    meta = c.db.all("SELECT segment_id, preprocessed_text, spoken, non_spoken_reason, volume_id, source_start, source_end "
                    "FROM segments WHERE snapshot_id=? AND run_kind='metadata' ORDER BY sequence LIMIT 200",
                    (b["s1_snapshot_id"] or "",))
    return {**out, "reassignments": reassignment_rows(c, s2), "repoints": repoints, "metadata_blocks": meta}


@app.post("/api/books/{book_id}/s3/metadata/{segment_id}")
def s3_metadata_spoken(book_id: str, segment_id: str, body: dict = Body(...)):
    """Read a post-metadata block aloud (or not) from the S3 screen: S1 is immutable, so this opens a new S1
    version with the switch and commits it when nothing else blocks; S2 then re-runs with cached chunks."""
    c = ctx()
    _book(book_id)
    draft = S1.reopen_s1(c, book_id)
    res = S1.set_metadata_spoken(c, draft["id"], segment_id, bool(body.get("spoken")))
    committed = False
    if S1.pending_blocking(c, draft["id"]) == 0:
        S1.commit_s1(c, book_id)
        committed = True
        bj = J.job_for(c, book_id)
        if not bj or bj["state"] not in ("paused", "cancelled"):
            J.ensure_job(c, book_id, None, "S2")
    return {**res, "s1_committed": committed}


@app.post("/api/books/{book_id}/s3/annotations/{segment_id}")
def s3_set(book_id: str, segment_id: str, body: dict = Body(...)):
    _book(book_id)
    return S3.set_annotation(ctx(), book_id, segment_id, body, body.get("note"))


@app.post("/api/books/{book_id}/s3/items/{item_id}/accept-model")
def s3_accept(book_id: str, item_id: str):
    _book(book_id)
    S3.accept_model(ctx(), book_id, item_id)
    return {"ok": True}


@app.post("/api/books/{book_id}/s3/items/{item_id}/merge")
def s3_merge(book_id: str, item_id: str, body: dict = Body(...)):
    _book(book_id)
    S3.resolve_merge_item(ctx(), book_id, item_id, body.get("action", "dismiss"))
    return {"ok": True}


# ------------------------------------------------------------ S2P acting analysis (TASK-077)
@app.get("/api/books/{book_id}/performance")
def perf_list(book_id: str, filter: str = "all", offset: int = 0, limit: int = 50):
    from app.processing import performance as PF
    _book(book_id)
    return PF.listing(ctx(), book_id, filter, offset, limit)


@app.get("/api/books/{book_id}/performance/estimate")
def perf_estimate(book_id: str):
    from app.processing import performance as PF
    _book(book_id)
    return PF.estimate(ctx(), book_id)


@app.post("/api/books/{book_id}/performance/run")
def perf_run(book_id: str):
    """[대화 구역·화자·감정 다시 분석]: whole book, user locks kept; resumable, waits for the daily quota."""
    from app.processing import performance as PF
    _book(book_id)
    return PF.start_run(ctx(), book_id, actor="user")


@app.post("/api/books/{book_id}/performance/control")
def perf_control(book_id: str, body: dict = Body(...)):
    from app.processing import performance as PF
    _book(book_id)
    if body.get("action") not in ("pause", "resume", "cancel"):
        raise ValueError("action must be pause | resume | cancel")
    return PF.control(ctx(), book_id, body["action"]) or {"status": "none"}


@app.post("/api/books/{book_id}/performance/segments/{segment_id}")
def perf_edit(book_id: str, segment_id: str, body: dict = Body(...)):
    from app.processing import performance as PF
    _book(book_id)
    return PF.edit(ctx(), book_id, segment_id, body)


@app.post("/api/books/{book_id}/performance/segments/{segment_id}/accept-speaker")
def perf_accept_speaker(book_id: str, segment_id: str):
    from app.processing import performance as PF
    _book(book_id)
    return PF.accept_speaker(ctx(), book_id, segment_id)


@app.post("/api/books/{book_id}/performance/segments/{segment_id}/preview")
def perf_preview(book_id: str, segment_id: str):
    """[연기 미리 듣기]: the line with and without the acting instruction on the Alibaba cloud."""
    from app.processing import expression as EX
    _book(book_id)
    return EX.preview(ctx(), book_id, segment_id)


@app.get("/api/tts-preview/{task_id}")
def perf_preview_audio(task_id: str):
    from app.processing import expression as EX
    state, data, err = EX.preview_audio(ctx(), task_id)
    if data is None:
        return {"state": state, "error": err}
    return Response(content=data, media_type="audio/wav", headers={"X-Preview-State": state})


@app.post("/api/books/{book_id}/performance/segments/{segment_id}/unlock")
def perf_unlock(book_id: str, segment_id: str):
    from app.processing import performance as PF
    _book(book_id)
    PF.unlock(ctx(), book_id, segment_id)
    return {"ok": True}


@app.post("/api/books/{book_id}/s3/commit")
def s3_commit(book_id: str):
    _book(book_id)
    return S3.commit_s3(ctx(), book_id)


@app.get("/api/books/{book_id}/characters")
def characters(book_id: str):
    _book(book_id)
    return S3.characters_with_stats(ctx(), book_id)


@app.post("/api/books/{book_id}/characters")
def create_char(book_id: str, body: dict = Body(...)):
    _book(book_id)
    return S3.create_character(ctx(), book_id, body["name"], **{k: body.get(k) for k in ("description", "description_ko", "gender", "age", "aliases")})


@app.patch("/api/books/{book_id}/characters/{cid}")
def update_char(book_id: str, cid: str, body: dict = Body(...)):
    _book(book_id)
    return S3.update_character(ctx(), book_id, cid, **body)


@app.post("/api/books/{book_id}/characters/fill-description-ko")
def fill_description_ko(book_id: str):
    """Korean display descriptions for characters that have none (one small Groq request; no S2 re-run)."""
    from app.processing.s2_consolidate import fill_korean_descriptions
    from app.providers.analysis.groq_analysis import GroqAnalysisProvider
    from app.providers.base import CredentialMissing
    c = ctx()
    _book(book_id)
    keys = _key_names(c, "analysis")   # S2/S3 helpers follow the analysis route (its connection list)
    if not _any_key(c, "analysis"):
        return JSONResponse({"error": f"{keys}가 없어 한글 설명을 만들 수 없습니다 (waiting_credential) – 설정 화면 "
                                      "'공급자 연결'에서 키를 넣고 다시 누르세요", "type": "waiting_credential"}, status_code=409)
    try:
        client = _text_client(c, "analysis")
        return fill_korean_descriptions(c, book_id, GroqAnalysisProvider(client, c.settings.text_model("analysis")))
    except CredentialMissing:
        return JSONResponse({"error": f"{keys} 없음 (waiting_credential)", "type": "waiting_credential"},
                            status_code=409)


@app.post("/api/books/{book_id}/characters/estimate-gender")
def estimate_gender(book_id: str):
    """S3 [성별·연령 다시 추정]: deterministic rules first (no call); the characters still unknown go to the
    analysis route's connection in one small request. A user-chosen gender is never changed."""
    from app.processing import gender as G
    from app.processing.s3_review import requeue_voices
    from app.providers.analysis.groq_analysis import GroqAnalysisProvider
    from app.providers.base import CredentialMissing
    c = ctx()
    _book(book_id)
    before = {r["id"]: (r["gender"], r["age"]) for r in c.db.all("SELECT id, gender, age FROM characters WHERE book_id=?",
                                                               (book_id,))}
    keys = _key_names(c, "analysis")

    def finish(res: dict, status: int = 200, **extra):
        after = {r["id"]: (r["gender"], r["age"]) for r in c.db.all("SELECT id, gender, age FROM characters WHERE "
                                                                  "book_id=?", (book_id,))}
        res["changed"] = sorted(k for k, v in after.items() if before.get(k) != v)
        if res["changed"]:
            requeue_voices(c, book_id)
        return JSONResponse({**res, **extra}, status_code=status) if status != 200 else {**res, **extra}
    if not _any_key(c, "analysis"):
        res = G.estimate_book(c, book_id, None)
        if res["ai_requested"]:
            return finish(res, 409, type="waiting_credential",
                          error=f"규칙으로 {res['rules']['set']}명 추정 · 남은 {res['ai_requested']}명은 {keys}가 없어 AI로 "
                                "추정하지 못했습니다 (waiting_credential) – 직접 고르거나 키를 넣은 뒤 다시 누르세요")
        return finish(res)
    try:
        client = _text_client(c, "analysis")
        return finish(G.estimate_book(c, book_id, GroqAnalysisProvider(client, c.settings.text_model("analysis"))))
    except CredentialMissing:
        return finish(G.estimate_book(c, book_id, None), 409, type="waiting_credential", error=f"{keys} 없음 (waiting_credential)")


def _key_names(c, purpose: str) -> str:
    """Which keys a purpose needs, for messages: its connections' names (TASK-092 – no .env variable names)."""
    ids = c.settings.text_providers(purpose)
    if not ids:
        return "텍스트 AI 연결(단계별 경로가 비어 있음)"
    from app.providers import connections as CN
    return " / ".join(f"연결 '{CN.label_of(c.db, p)}'의 API 키" for p in ids)


def _any_key(c, purpose: str) -> bool:
    return any(c.settings.provider_key_configured(p) for p in c.settings.text_providers(purpose))


def _transports() -> dict:
    return {"groq": getattr(app.state, "groq_transport", None), "cloudflare": getattr(app.state, "cf_transport", None),
            "nvidia": getattr(app.state, "nvidia_transport", None)}


def _text_client(c, purpose: str):
    """Router over the purpose's provider list with in-process clients (TASK-079; tests inject fake transports on
    app.state). Screen requests (S3/S5) are short – the api container calls the provider itself."""
    from app.providers.text_ai import client_for
    return client_for(c.settings, c.db, c.log, purpose, transport=_transports(), ctx=c)


# ------------------------------------------------- character description evidence (traits)
@app.get("/api/books/{book_id}/traits")
def traits_list(book_id: str, character_id: str | None = None, include_deleted: int = 0):
    _book(book_id)
    from app.processing import traits as TR
    return TR.traits_of(ctx(), book_id, character_id, include_deleted=bool(include_deleted))


@app.post("/api/books/{book_id}/characters/{cid}/traits")
def trait_add(book_id: str, cid: str, body: dict = Body(...)):
    _book(book_id)
    from app.processing import traits as TR
    return TR.user_add(ctx(), book_id, cid, body.get("category"), body.get("quote"), body.get("source_segment_id"))


@app.patch("/api/books/{book_id}/traits/{tid}")
def trait_update(book_id: str, tid: str, body: dict = Body(...)):
    _book(book_id)
    from app.processing import traits as TR
    return TR.user_update(ctx(), book_id, tid, **{k: body.get(k) for k in ("category", "quote", "character_id")})


@app.delete("/api/books/{book_id}/traits/{tid}")
def trait_delete(book_id: str, tid: str):
    _book(book_id)
    from app.processing import traits as TR
    TR.user_delete(ctx(), book_id, tid)
    return {"ok": True}


@app.post("/api/books/{book_id}/traits/collect")
def traits_collect(book_id: str):
    """Rule-based collection over the current S2 result (no Groq call) – for books analysed earlier."""
    _book(book_id)
    from app.processing import traits as TR
    return TR.recollect(ctx(), book_id)


@app.post("/api/books/{book_id}/characters/{cid}/merge")
def merge_char(book_id: str, cid: str, body: dict = Body(...)):
    _book(book_id)
    S2.merge_character(ctx(), book_id, cid, body["into"])
    return {"ok": True}


# =============================================================== editions
@app.get("/api/books/{book_id}/editions")
def editions_list(book_id: str):
    c = ctx()
    _book(book_id)
    return [E.edition_overview(c, e) for e in c.db.all("SELECT * FROM editions WHERE book_id=? AND status!='deleted'",
                                                        (book_id,))]


@app.post("/api/books/{book_id}/editions")
def edition_switch(book_id: str, body: dict = Body(...)):
    c = ctx()
    _book(book_id)
    ed = E.switch_language(c, book_id, body["target_language"], body.get("style"))
    return E.edition_overview(c, ed)


@app.patch("/api/editions/{eid}/settings")
def edition_settings(eid: str, body: dict = Body(...)):
    c = ctx()
    ed = _edition(eid)
    if "style" in body:
        ed = E.set_style(c, eid, body.pop("style"))
    if body:
        before = E.edition_settings(ed)
        ed = E.update_settings(c, eid, body)
        after = E.edition_settings(ed)
        part_keys = ("part_mode", "part_target_minutes", "part_target_mb", "part_grouping", "bitrate_kbps",
                     "sample_rate", "channels", "normalize_loudness")
        if ed["s8_snapshot_id"] and any(before[k] != after[k] for k in part_keys) and ed["status"] == "active":
            S9.repackage(c, eid)  # S9 only; TTS is reused (AT-17/37)
    return E.edition_overview(c, ed)


@app.get("/api/editions/{eid}/delete-impact")
def edition_impact(eid: str):
    _edition(eid)
    return E.deletion_impact(ctx(), eid)


@app.delete("/api/editions/{eid}")
def edition_delete(eid: str, confirm: str = Query(...)):
    _edition(eid)
    return E.delete_edition(ctx(), eid, confirm)


# ================================================================= S4/S5
@app.get("/api/editions/{eid}/s4")
def s4_view(eid: str):
    from app.processing import chunkplan as CP_
    c = ctx()
    ed = _edition(eid)
    draft = c.db.one("SELECT * FROM stage_snapshots WHERE edition_id=? AND stage='S4' ORDER BY version DESC LIMIT 1", (eid,))
    return {"edition": E.edition_overview(c, ed), "latest": draft, "stats": jload(draft["stats_json"], {}) if draft else {},
            "usage": exports.usage_summary(exports.usage_rows(c, ed["book_id"], eid, "S4")),
            "made_by": CP_.made_by_summary(c, draft["id"]) if draft else [],
            "failed_chunks": CP_.failed_view(c, draft["id"] if draft and draft["status"] == "draft" else None, "edition",
                                             eid, "S4"),
            "glossary": S4.glossary(c, eid),
            "profiles": c.db.all("SELECT * FROM localized_profiles WHERE edition_id=?", (eid,))}


@app.post("/api/editions/{eid}/s4/retry-failed")
def s4_retry(eid: str):
    _edition(eid)
    return {"retried": S4.retry_failed(ctx(), eid)}


@app.post("/api/editions/{eid}/s4/keep-manual")
def s4_manual(eid: str):
    _edition(eid)
    return {"chunks": S4.keep_failed_for_manual(ctx(), eid)}


@app.get("/api/editions/{eid}/glossary")
def glossary_list(eid: str):
    _edition(eid)
    return S4.glossary(ctx(), eid)


@app.post("/api/editions/{eid}/glossary")
def glossary_add(eid: str, body: dict = Body(...)):
    from app.storage.db import new_id
    c = ctx()
    ed = _edition(eid)
    if not body.get("source_term") or not body.get("target_term"):
        raise ValueError("source_term and target_term required")
    gid = new_id("gl")
    with c.db.tx():
        c.db.insert("glossary_terms", {"id": gid, "book_id": ed["book_id"], "edition_id": eid,
                                       "source_term": body["source_term"], "target_term": body["target_term"],
                                       "term_type": body.get("term_type"), "character_id": body.get("character_id"),
                                       "origin": "user", "updated_at": utcnow()})
    _glossary_changed(ed)
    return c.db.one("SELECT * FROM glossary_terms WHERE id=?", (gid,))


@app.patch("/api/editions/{eid}/glossary/{gid}")
def glossary_update(eid: str, gid: str, body: dict = Body(...)):
    c = ctx()
    ed = _edition(eid)
    vals = {k: body[k] for k in ("source_term", "target_term", "term_type") if k in body}
    vals.update({"origin": "user", "updated_at": utcnow()})
    with c.db.tx():
        c.db.update("glossary_terms", {"id": gid, "edition_id": eid}, vals)
    _glossary_changed(ed)
    return c.db.one("SELECT * FROM glossary_terms WHERE id=?", (gid,))


@app.delete("/api/editions/{eid}/glossary/{gid}")
def glossary_delete(eid: str, gid: str):
    c = ctx()
    ed = _edition(eid)
    with c.db.tx():
        c.db.execute("DELETE FROM glossary_terms WHERE id=? AND edition_id=?", (gid, eid))
    _glossary_changed(ed)
    return {"ok": True}


def _glossary_changed(ed: dict) -> None:
    """Glossary edits affect only this edition's S4–S9 (only chunks containing the term re-translate)."""
    if ed["status"] == "active" and ed["s4_snapshot_id"]:
        J.ensure_job(ctx(), ed["book_id"], ed["id"], "S4")


@app.get("/api/editions/{eid}/s5")
def s5_view(eid: str, status: str = "pending", item_type: str | None = None, offset: int = 0, limit: int = 100,
            since: int | None = None):
    c = ctx()
    cur = _cursor()
    ed = _edition(eid)
    work = S5.current_working(c, eid)
    sid = work["id"] if work else ""
    where, args = ["i.s4_snapshot_id=?"], [sid]
    if status != "all":
        where.append("i.status=?")
        args.append(status)
    if item_type:
        where.append("i.item_type=?")
        args.append(item_type)
    items = c.db.all(f"SELECT i.*, l.localized_text, l.source_segment_ids, l.speaker_id, l.kind, l.emotion, l.delivery, "
                     f"l.preserved_spans, l.sequence, l.alignment, MAX(i.rev, IFNULL(l.rev, 0)) AS _rev "
                     f"FROM localization_review_items i LEFT JOIN "
                     f"localized_segments l ON l.snapshot_id=i.s4_snapshot_id AND l.localized_segment_id=i.localized_segment_id "
                     f"WHERE {' AND '.join(where)} ORDER BY l.sequence LIMIT ? OFFSET ?", (*args, min(limit, 500), offset))
    b = _book(ed["book_id"])
    total = c.db.scalar(f"SELECT COUNT(*) FROM localization_review_items i WHERE {' AND '.join(where)}", args)
    items, keys = _since(items, since, "id", lambda r: r["_rev"])
    for it in items:
        it["sources"] = _sources(c, b, jload(it.get("source_segment_ids"), []))
    return {"cursor": cur, "keys": keys, "total": total, "offset": offset, "working": work, "editable": bool(work and work["status"] == "draft"), "items": items,
            "pending": S5.pending(c, sid) if sid else 0,
            "profiles": c.db.all("SELECT * FROM localized_profiles WHERE edition_id=?", (eid,)),
            "edition": E.edition_overview(c, ed)}


def _sources(c, b: dict, ids: list[str]) -> list[dict]:
    if not ids:
        return []
    q = ",".join("?" * len(ids))
    segs = c.db.all(f"SELECT segment_id, volume_id, source_start, source_end, base_text, preprocessed_text FROM segments "
                    f"WHERE snapshot_id=? AND segment_id IN ({q}) ORDER BY sequence", (b["s1_snapshot_id"] or "", *ids))
    anns = {a["segment_id"]: a for a in c.db.all(
        f"SELECT segment_id, kind, speaker_id, emotion, delivery FROM source_annotations WHERE snapshot_id=? AND "
        f"segment_id IN ({q})", (b["s3_snapshot_id"] or "", *ids))}
    for s in segs:
        s["annotation"] = anns.get(s["segment_id"])
    return segs


@app.get("/api/editions/{eid}/segments")
def loc_segments(eid: str, offset: int = 0, limit: int = 100, snapshot_id: str | None = None, q: str | None = None,
                 since: int | None = None):
    c = ctx()
    cur = _cursor()
    ed = _edition(eid)
    work = S5.current_working(c, eid)
    sid = snapshot_id or (work["id"] if work else ed["s4_snapshot_id"])
    where, args = ["snapshot_id=?"], [sid or ""]
    if q:
        where.append("localized_text LIKE ?")
        args.append(f"%{q}%")
    rows = c.db.all(f"SELECT * FROM localized_segments WHERE {' AND '.join(where)} ORDER BY sequence LIMIT ? OFFSET ?",
                    (*args, min(limit, 500), offset))
    b = _book(ed["book_id"])
    rows, keys = _since(rows, since, "localized_segment_id")
    for r in rows:
        r["sources"] = _sources(c, b, jload(r["source_segment_ids"], []))
    total = c.db.scalar(f"SELECT COUNT(*) FROM localized_segments WHERE {' AND '.join(where)}", args)
    return {"cursor": cur, "keys": keys, "snapshot_id": sid, "total": total, "rows": rows}


@app.post("/api/editions/{eid}/s5/segments/{loc}/text")
def s5_text(eid: str, loc: str, body: dict = Body(...)):
    _edition(eid)
    return S5.edit_text(ctx(), eid, loc, body.get("text", ""))


@app.post("/api/editions/{eid}/s5/segments/{loc}/annotation")
def s5_ann(eid: str, loc: str, body: dict = Body(...)):
    _edition(eid)
    return S5.set_annotation(ctx(), eid, loc, body)


@app.post("/api/editions/{eid}/s5/segments/{loc}/split")
def s5_split(eid: str, loc: str, body: dict = Body(...)):
    _edition(eid)
    return S5.split_segment(ctx(), eid, loc, body.get("parts", []))


@app.post("/api/editions/{eid}/s5/segments/{loc}/retranslate")
def s5_retranslate(eid: str, loc: str):
    from app.providers.translation.groq_translation import GroqTranslationProvider
    c = ctx()
    _edition(eid)
    tr = GroqTranslationProvider(_text_client(c, "translation"), c.settings.text_model("translation"))
    return S5.retranslate(c, eid, loc, tr)


@app.post("/api/editions/{eid}/s5/items/{item_id}/accept")
def s5_accept(eid: str, item_id: str):
    _edition(eid)
    S5.accept(ctx(), eid, item_id)
    return {"ok": True}


@app.post("/api/editions/{eid}/s5/bulk-accept")
def s5_bulk(eid: str, body: dict = Body(...)):
    _edition(eid)
    return {"accepted": S5.bulk_accept(ctx(), eid, body.get("types", []))}


@app.post("/api/editions/{eid}/s5/replace")
def s5_replace(eid: str, body: dict = Body(...)):
    _edition(eid)
    return {"changed": S5.bulk_replace(ctx(), eid, body.get("find", ""), body.get("replace", ""))}


@app.post("/api/editions/{eid}/s5/protection")
def s5_protection(eid: str, body: dict = Body(...)):
    _edition(eid)
    S5.set_edition_protection(ctx(), eid, body["text"], bool(body.get("protect")))
    return {"ok": True}


@app.patch("/api/editions/{eid}/profiles/{cid}")
def s5_profile(eid: str, cid: str, body: dict = Body(...)):
    _edition(eid)
    return S5.update_profile(ctx(), eid, cid, **body)


@app.post("/api/editions/{eid}/s5/commit")
def s5_commit(eid: str):
    _edition(eid)
    return S5.commit_s5(ctx(), eid)


@app.post("/api/editions/{eid}/s5/reopen")
def s5_reopen(eid: str):
    _edition(eid)
    if S5._draft(ctx(), eid):
        return S5._draft(ctx(), eid)
    return S5.reopen_s5(ctx(), eid)


# ================================================================= S6–S9
@app.get("/api/editions/{eid}/voices")
def voices(eid: str):
    c = ctx()
    ed = _edition(eid)
    from app.processing.gender import estimate_rules
    estimate_rules(c, ed["book_id"], only_missing=True)  # characters never estimated (rules only, no AI call)
    v = S6.approval_view(c, eid)
    v["tts"] = capabilities.tts_language_status(c, ed["target_language"])
    v["job"] = J.job_for(c, ed["book_id"], eid)
    return v


@app.post("/api/editions/{eid}/voices/{cid}/regenerate")
def voices_regen(eid: str, cid: str, body: dict = Body(default={})):
    _edition(eid)
    return S6.request_regenerate(ctx(), eid, cid, body.get("prompt") or None, body.get("extra_instruction") or None)


@app.post("/api/editions/{eid}/voices/select")
def voices_select(eid: str, body: dict = Body(...)):
    _edition(eid)
    S6.select_candidate(ctx(), eid, body["candidate_id"])
    return {"ok": True}


@app.post("/api/editions/{eid}/voices/approve-all")
def voices_approve(eid: str):
    _edition(eid)
    return S6.approve_all(ctx(), eid)


@app.post("/api/editions/{eid}/tts-language/recheck")
def tts_recheck(eid: str):
    c = ctx()
    ed = _edition(eid)
    J.ensure_job(c, ed["book_id"], eid, "S6")
    return {"ok": True}


@app.get("/api/editions/{eid}/s8")
def s8_view(eid: str, offset: int = 0, limit: int = 100, since: int | None = None, item_offset: int = 0,
            item_limit: int | None = None):
    """`item_offset`/`item_limit` page the flagged-segment list (TASK-082); without a limit every item (old clients)."""
    c = ctx()
    cur = _cursor()
    ed = _edition(eid)
    items = [it for it in S8.review_items(c, eid) if it["status"] in ("pending", "regenerating")]  # accepted: gone
    items_total = len(items)
    if item_limit is not None:
        items = items[max(0, item_offset):max(0, item_offset) + max(1, min(int(item_limit), 500))]
    item_keys = [it["id"] for it in items] if since is not None else None
    if since is not None:  # an item changes when it or its audio row changes
        changed_audio = {r["id"] for r in c.db.all("SELECT id FROM audio_segments WHERE edition_id=? AND rev>?", (eid, since))}
        items = [it for it in items if (it.get("rev") or 0) > since or it["audio_segment_id"] in changed_audio]
    for it in items:
        it["segment"] = c.db.one("SELECT localized_text, speaker_id, emotion FROM localized_segments WHERE snapshot_id=? "
                                 "AND localized_segment_id=?", (ed["s5_snapshot_id"] or "", it["localized_segment_id"]))
        it["audio"] = c.db.one("SELECT id, duration_ms, status, diagnostics FROM audio_segments WHERE id=?",
                               (it["audio_segment_id"],))
    rows, keys = [], None
    from app.processing import reading as RD
    rp = RD.plan_for(c, ed) if ed["s5_snapshot_id"] else RD.EMPTY
    if ed["s5_snapshot_id"]:
        vm = S6.current_voice_map(c, eid)
        b = _book(ed["book_id"])
        page = c.db.all("SELECT * FROM localized_segments WHERE snapshot_id=? AND spoken=1 ORDER BY sequence LIMIT ? OFFSET ?",
                        (ed["s5_snapshot_id"], min(limit, 500), offset))
        keys = [r["localized_segment_id"] for r in page] if since is not None else None
        for r in page:
            a = S8.segment_audio(c, ed, r, vm)
            if since is not None and (r.get("rev") or 0) <= since and (not a or (a.get("rev") or 0) <= since):
                continue  # unchanged row (a voice change that picks another cached clip moves the audio rev)
            rows.append({"localized_segment_id": r["localized_segment_id"], "text": r["localized_text"],
                         "speaker_id": r["speaker_id"], "sources": _sources(c, b, jload(r["source_segment_ids"], [])),
                         "audio": {k: a[k] for k in ("id", "duration_ms", "status")} if a else None,
                         "reading_excluded": rp.skip.get(r["localized_segment_id"])})
    job = J.job_for(c, ed["book_id"], eid)
    return {"cursor": cur, "keys": keys, "item_keys": item_keys, "offset": offset, "items_total": items_total,
            "item_offset": item_offset,
            "items": items, "rows": rows, "job": job and services.current_view(c, job),
            "tts": S8.tts_overview(c, ed), "flags": S8.flag_summary(c, eid),
            "reading": {"skip": len(rp.skip), "add": len(rp.add), "need_translation": len(rp.need_translation),
                        "default": rp.empty},
            "total_spoken": c.db.scalar("SELECT COUNT(*) FROM localized_segments WHERE snapshot_id=? AND spoken=1",
                                        (ed["s5_snapshot_id"] or "",))}


@app.post("/api/editions/{eid}/s8/items/{item_id}/accept")
def s8_accept(eid: str, item_id: str):
    _edition(eid)
    S8.accept_audio(ctx(), eid, item_id)
    return {"ok": True}


@app.post("/api/editions/{eid}/s8/items/accept-all")
def s8_accept_all(eid: str):
    _edition(eid)
    return S8.accept_all_flagged(ctx(), eid)


@app.post("/api/editions/{eid}/s8/segments/{loc}/regenerate")
def s8_regen(eid: str, loc: str):
    _edition(eid)
    S8.regenerate_audio(ctx(), eid, loc)
    return {"ok": True}


@app.get("/api/editions/{eid}/audio")
def audio_parts(eid: str, snapshot_id: str | None = None):
    c = ctx()
    ed = _edition(eid)
    sid = snapshot_id or ed["s9_snapshot_id"]
    parts = c.db.all("SELECT p.*, v.ordinal AS volume_ordinal, v.original_name FROM audio_parts p LEFT JOIN volumes v "
                     "ON v.id=p.volume_id WHERE p.snapshot_id=? ORDER BY p.part_no", (sid or "",))
    b = _book(ed["book_id"])
    chaps = {ch["id"]: ch for ch in c.db.all("SELECT id, ordinal, title, virtual FROM chapters WHERE snapshot_id=?",
                                             (b["s1_snapshot_id"] or "",))}
    for p in parts:
        ch = chaps.get(p["chapter_id"]) or {}
        p["chapter_ordinal"] = (ch.get("ordinal") or 0) + 1 if ch else None
        p["chapter_title"] = ch.get("title")
        p["verification"] = jload(p["verification"], {})
    versions = c.db.all("SELECT id, version, status, committed_at FROM stage_snapshots WHERE edition_id=? AND stage='S9' "
                        "ORDER BY version DESC", (eid,))
    return {"snapshot_id": sid, "parts": parts, "versions": versions, "edition": E.edition_overview(c, ed)}


@app.post("/api/editions/{eid}/s9/repackage")
def s9_repackage(eid: str):
    _edition(eid)
    S9.repackage(ctx(), eid)
    return {"ok": True}


@app.get("/api/parts/{part_id}/timings")
def part_timings(part_id: str):
    c = ctx()
    p = c.db.one("SELECT * FROM audio_parts WHERE id=?", (part_id,))
    if not p:
        raise KeyError(part_id)
    rows = c.db.all("SELECT t.*, l.localized_text, l.speaker_id FROM audio_timings t LEFT JOIN localized_segments l ON "
                    "l.snapshot_id=(SELECT json_extract(input_snapshot_ids,'$.S5') FROM stage_snapshots WHERE id="
                    "(SELECT json_extract(input_snapshot_ids,'$.S8') FROM stage_snapshots WHERE id=t.mp3_snapshot_id)) "
                    "AND l.localized_segment_id=t.localized_segment_id WHERE t.part_id=? ORDER BY t.start_ms", (part_id,))
    return {"part": p, "cues": rows}


# ================================================================== media
@app.get("/api/media/part/{part_id}.mp3")
def media_part(part_id: str):
    p = ctx().db.one("SELECT * FROM audio_parts WHERE id=?", (part_id,))
    if not p:
        raise KeyError(part_id)
    return _file(p["rel_path"], "audio/mpeg", f"{p['base_name']}.mp3")


@app.get("/api/media/part/{part_id}.vtt")
def media_vtt(part_id: str):
    p = ctx().db.one("SELECT * FROM audio_parts WHERE id=?", (part_id,))
    if not p:
        raise KeyError(part_id)
    return _file(p["vtt_path"], "text/vtt; charset=utf-8", f"{p['base_name']}.vtt")


@app.get("/api/media/sample/{sample_id}.wav")
def media_sample(sample_id: str):
    s = ctx().db.one("SELECT * FROM voice_samples WHERE id=?", (sample_id,))
    if not s:
        raise KeyError(sample_id)
    return _file(s["audio_path"], "audio/wav")


@app.get("/api/media/segment/{audio_id}.wav")
def media_segment(audio_id: str):
    a = ctx().db.one("SELECT * FROM audio_segments WHERE id=?", (audio_id,))
    if not a:
        raise KeyError(audio_id)
    return _file(a["rel_path"], "audio/wav")


# ============================================================== downloads
@app.get("/api/books/{book_id}/stages/{stage}/files")
def stage_files(book_id: str, stage: str, edition_id: str | None = None, snapshot_id: str | None = None):
    _book(book_id)
    return exports.listing(ctx(), book_id, stage, edition_id, snapshot_id)


@app.get("/api/books/{book_id}/stages/{stage}/file")
def stage_file(book_id: str, stage: str, name: str, edition_id: str | None = None, snapshot_id: str | None = None):
    c = ctx()
    _book(book_id)
    e = exports.find_entry(c, book_id, stage, name, edition_id, snapshot_id)
    fname = os.path.basename(name)
    media = "application/octet-stream"
    for ext, mt in ((".txt", "text/plain; charset=utf-8"), (".json", "application/json"), (".jsonl", "application/x-ndjson"),
                    (".csv", "text/csv; charset=utf-8"), (".mp3", "audio/mpeg"), (".wav", "audio/wav"),
                    (".vtt", "text/vtt; charset=utf-8"), (".m3u", "audio/x-mpegurl")):
        if fname.endswith(ext):
            media = mt
    if e.rel_path:
        return FileResponse(c.files.abs(e.rel_path), media_type=media, filename=fname)
    return StreamingResponse(e.chunks(c), media_type=media,
                             headers={"Content-Disposition": f"attachment; filename*=UTF-8''{_q(fname)}"})


@app.get("/api/books/{book_id}/stages/{stage}/zip")
def stage_zip(book_id: str, stage: str, edition_id: str | None = None, snapshot_id: str | None = None):
    c = ctx()
    b = _book(book_id)
    path, info = exports.build_zip(c, book_id, stage, edition_id, snapshot_id)
    name = f"{_safe(b['title'])}_{stage}_{info['label']}" + (f"_{info['target_language']}" if info.get("target_language") else "") + ".zip"
    return FileResponse(path, media_type="application/zip", filename=name,
                        background=BackgroundTask(lambda: path.unlink(missing_ok=True)))


def _safe(s: str) -> str:
    import re
    return re.sub(r"[^0-9A-Za-z가-힣ぁ-んァ-ン一-龥._-]+", "_", s)[:60]


def _q(s: str) -> str:
    from urllib.parse import quote
    return quote(s)


# ================================================================== usage
@app.get("/api/usage")
def usage_overview(period: str = "today", group: str = "provider", book_id: str | None = None):
    """Dashboard usage (TASK-077): text-AI and TTS by period and by worker / provider / model / purpose / stage, plus
    the free-limit status (provider-reported vs app-estimated vs unknown)."""
    from app.processing import usage as U
    return U.overview(ctx(), period, group, book_id)


@app.get("/api/books/{book_id}/usage")
def usage(book_id: str, edition_id: str | None = None):
    c = ctx()
    _book(book_id)
    rows = exports.usage_rows(c, book_id, edition_id, None)
    return {"summary": exports.usage_summary(rows), "rows": rows[-500:]}


# =================================================================== logs
LOGS_ONE_PASS_MAX = 5000  # /api/logs pages within the newest 5000 events are read in one pass (TASK-082)


@app.get("/api/logs")
def logs(kind: str = "app", book_id: str | None = None, edition_id: str | None = None, stage_id: str | None = None,
         job_id: str | None = None, error_id: str | None = None, date_from: str | None = None, date_to: str | None = None,
         q: str | None = None, limit: int = 300, offset: int = 0):
    """Newest first. `offset`/`limit` page through every matching event (TASK-082); `total` = all matches. Pages near
    the newest end keep only offset+limit events in memory; deep pages count first, then collect just their range."""
    if kind not in LOG_KINDS:
        raise ValueError("kind must be app|progress|errors")
    c = ctx()
    filt = {"book_id": book_id, "edition_id": edition_id, "stage_id": stage_id, "job_id": job_id, "error_id": error_id,
            "date_from": date_from, "date_to": date_to, "q": q}
    from collections import deque
    limit, offset = max(1, min(int(limit), 5000)), max(0, int(offset))
    tail = live.tail_log(c.settings.logs_dir, kind, None, {})["cursor"]  # end position before reading
    if offset + limit <= LOGS_ONE_PASS_MAX:
        dq: deque = deque(maxlen=offset + limit)
        total = 0
        for rec in iter_log(c.settings.logs_dir, kind, filt):
            dq.append(rec)
            total += 1
        events = list(reversed(dq))[offset:offset + limit]
    else:
        total = sum(1 for _ in iter_log(c.settings.logs_dir, kind, filt))
        lo, hi = max(0, total - offset - limit), max(0, total - offset)   # oldest-first index range of the page
        events = []
        for i, rec in enumerate(iter_log(c.settings.logs_dir, kind, filt)):
            if i >= hi:
                break
            if i >= lo:
                events.append(rec)
        events.reverse()
    return {"kind": kind, "events": events, "count": len(events), "total": total, "offset": offset,
            "log_health": log_health(), "cursor": tail}


@app.get("/api/logs/download")
def logs_download(kind: str = "app", book_id: str | None = None, stage_id: str | None = None,
                  error_id: str | None = None, job_id: str | None = None):
    if kind not in LOG_KINDS:
        raise ValueError("kind must be app|progress|errors")
    c = ctx()
    scrub = Scrubber(c.settings.secret_values(), c.settings.data_dir)
    filt = {"book_id": book_id, "stage_id": stage_id, "error_id": error_id, "job_id": job_id}

    def gen():
        for rec in iter_log(c.settings.logs_dir, kind, filt):
            yield (jdump(scrub(rec)) + "\n").encode("utf-8")
    return StreamingResponse(gen(), media_type="application/x-ndjson",
                             headers={"Content-Disposition": f"attachment; filename={kind}.jsonl"})


# ================================================================= admin
@app.post("/api/admin/backup")
def backup():
    c = ctx()
    dest = c.settings.backups_dir / f"app_{time.strftime('%Y%m%d_%H%M%S')}.db"
    online_backup(c.db, dest)
    c.log.app("backup_created", message=f"online SQLite backup {dest.name}", size=dest.stat().st_size)
    return {"backup": dest.name, "size": dest.stat().st_size}


@app.get("/api/admin/backups")
def backups():
    c = ctx()
    return [{"name": p.name, "size": p.stat().st_size} for p in sorted(c.settings.backups_dir.glob("*.db"), reverse=True)]


# =================================================================== SPA
if STATIC.is_dir():
    app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", media_type="text/html")
