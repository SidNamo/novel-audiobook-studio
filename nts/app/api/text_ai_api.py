"""Text-AI provider connections, models and per-stage routes – settings-screen API (TASK-091).

    GET    /api/text-ai/connections                     list (masked keys), kind defaults, usage, switch, checks
    POST   /api/text-ai/connections                     add {kind, name, id?, api_key, account_id?, base_url?, limits?, enabled?}
    PATCH  /api/text-ai/connections/{id}                change {name?, api_key? (new value only), account_id?, base_url?,
                                                        limits?, enabled?}
    DELETE /api/text-ai/connections/{id}                delete (its models go; routes lose its entries)
    POST   /api/text-ai/connections/{id}/check          key check: model list (GET /models) or one short call
    POST   /api/text-ai/connections/{id}/models         register {model, options}
    PATCH  /api/text-ai/connections/{id}/models         options {model, options}
    POST   /api/text-ai/connections/{id}/models/remove  {model}
    POST   /api/text-ai/connections/{id}/test           one short call {model}
    GET    /api/text-ai/routes                          per purpose: entries + status now ('연결 없음' when empty)
    PUT    /api/text-ai/routes/{purpose}                save {entries: [{conn, model}]} ([] = no connection)

There is NO endpoint that returns a key: a key is only ever written (a new value) and shown masked. TASK-092: the DB
is the only source – nothing is read from or re-imported from .env.
"""
from __future__ import annotations

import time

from fastapi import APIRouter, Body
from fastapi.responses import JSONResponse

from app.providers import connections as C
from app.providers import routes as RT
from app.storage.db import utcnow

router = APIRouter()
CHECK_PREFIX = "text_conn_check:"


def _ctx():
    from app.api.main import ctx
    return ctx()


def _transports() -> dict:
    from app.api.main import _transports as T
    return T()


def _err(msg: str, code: int = 400) -> JSONResponse:
    return JSONResponse({"error": msg}, status_code=code)


def _purposes():
    from app.config import TEXT_PURPOSES
    return TEXT_PURPOSES


def _usage(c, conn: C.Conn) -> dict:
    """Per-connection usage from the ledger (requests 24 h / last minute, ok / failed, tokens) and its limits."""
    day = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 86400))
    minute = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 60))
    r = c.db.one("SELECT COUNT(*) n, SUM(status='ok') ok, SUM(status NOT IN ('ok','started')) failed, "
                 "SUM(CASE WHEN usage_source='actual' THEN total_tokens ELSE 0 END) tok, "
                 "SUM(IFNULL(http_status,0)=429) q429, SUM(IFNULL(error_code,'')='provider_overloaded') over "
                 "FROM api_requests WHERE provider=? AND started_at>=?", (conn.id, day)) or {}
    n_min = int(c.db.scalar("SELECT COUNT(*) FROM api_requests WHERE provider=? AND started_at>=?",
                            (conn.id, minute)) or 0)
    last = c.db.one("SELECT started_at, status, http_status, error_code, model FROM api_requests WHERE provider=? "
                    "ORDER BY started_at DESC LIMIT 1", (conn.id,))
    s = c.settings
    out = {"requests_24h": int(r.get("n") or 0), "ok_24h": int(r.get("ok") or 0),
           "failed_24h": int(r.get("failed") or 0), "tokens_24h": int(r.get("tok") or 0),
           "rate_limited_24h": int(r.get("q429") or 0), "overloaded_24h": int(r.get("over") or 0),
           "requests_last_minute": n_min, "rpm_limit": conn.value("rpm_limit", s) or 0,
           "daily_request_limit": conn.value("daily_request_limit", s) if conn.kind in ("nvidia", "openai") else None,
           "last": last}
    if conn.kind == "cloudflare":
        try:
            from app.providers.text_ai import make_client
            out["neurons_today"] = make_client(conn.id, s, c.db, c.log).neurons_today()
            out["daily_neuron_budget"] = conn.value("daily_neuron_budget", s)
        except Exception:  # noqa: BLE001 – display only
            pass
    return out


def connection_view(c, conn: C.Conn) -> dict:
    from app import worker_toggles as WT
    s = c.settings
    used = [p for p in _purposes() if conn.id in s.text_providers(p)]
    chk = c.db.get_state(CHECK_PREFIX + conn.id) or {}
    return {**C.public(conn, s), "switch": WT.describe(c, WT.llm_key(conn.id)), "used_for": used,
            "usage": _usage(c, conn),
            "check": {k: chk.get(k) for k in ("ok", "state", "error", "checked_at", "method", "model")} if chk else None,
            "listed_models": (chk.get("models") or [])[:500] if chk.get("ok") else []}


def listing(c) -> dict:
    from app import secret_store as SS
    conns = C.all_connections(c.db, c.settings, include_deleted=True)
    return {"connections": [connection_view(c, x) for x in conns if not x.deleted],
            **C.kind_defaults(c.settings), "secret_key_source": SS.key_source(c.settings),
            "llm_workers": c.settings.llm_workers,
            "cf_neuron_prices": {m: {"input_per_m": p[0], "output_per_m": p[1]}
                                 for m, p in (c.settings.cf_neuron_prices or {}).items()}}


# ------------------------------------------------------------------ connections
@router.get("/api/text-ai/connections")
def list_connections():
    return listing(_ctx())


@router.post("/api/text-ai/connections")
def add_connection(body: dict = Body(...)):
    c = _ctx()
    try:
        conn = C.create(c.db, c.settings, c.log, kind=str(body.get("kind") or ""), name=str(body.get("name") or ""),
                        conn_id=(str(body.get("id")).strip() or None) if body.get("id") else None,
                        api_key=str(body.get("api_key") or ""), account_id=str(body.get("account_id") or ""),
                        base_url=body.get("base_url"), limits=body.get("limits") or {},
                        enabled=body.get("enabled") is not False)
    except ValueError as e:
        return _err(str(e))
    _resume_credential_waits(c)
    return connection_view(c, conn)


def _resume_credential_waits(c) -> None:
    """A key was entered: jobs waiting for a key try again now instead of at their next retry."""
    with c.db.tx():
        c.db.execute("UPDATE jobs SET next_retry_at=NULL WHERE state='waiting_credential'")


@router.patch("/api/text-ai/connections/{conn_id}")
def change_connection(conn_id: str, body: dict = Body(...)):
    from app import worker_toggles as WT
    c = _ctx()
    try:
        conn = C.update(c.db, c.settings, c.log, conn_id, name=body.get("name"), api_key=body.get("api_key"),
                        account_id=body.get("account_id"), base_url=body.get("base_url"),
                        limits=body.get("limits"))
    except KeyError:
        return _err("연결이 없습니다", 404)
    except ValueError as e:
        return _err(str(e))
    if isinstance(body.get("enabled"), bool):
        WT.set_enabled(c, WT.llm_key(conn_id), body["enabled"], actor="user")
    if body.get("api_key"):     # a new key: the last check no longer says anything
        with c.db.tx():
            c.db.set_state(CHECK_PREFIX + conn_id, None)
        _resume_credential_waits(c)
    return connection_view(c, conn)


@router.delete("/api/text-ai/connections/{conn_id}")
def delete_connection(conn_id: str):
    c = _ctx()
    try:
        out = C.delete(c.db, c.settings, c.log, conn_id)
    except KeyError:
        return _err("연결이 없습니다", 404)
    return {**out, **listing(c)}


def _scrub(c, v):
    try:
        return c.log.scrub(v)
    except Exception:  # noqa: BLE001
        return v


@router.post("/api/text-ai/connections/{conn_id}/check")
def check_connection(conn_id: str, body: dict | None = Body(None)):
    """Key check: the provider's model list (no tokens used); if listing fails for a reason other than the key, one
    very short call with a registered model (counts against the free limit like any request)."""
    from app.providers.text_ai import make_client
    c = _ctx()
    conn = C.get(c.db, c.settings, conn_id)
    if conn is None:
        return _err("연결이 없습니다", 404)
    cl = make_client(conn_id, c.settings, c.db, c.log, transport=_transports())
    res = cl.list_models() if hasattr(cl, "list_models") else {"ok": False, "state": "no_listing"}
    res = {**res, "method": "models"}
    model = (body or {}).get("model") or (conn.models[0]["model"] if conn.models else None)
    if not res.get("ok") and res.get("state") not in ("waiting_credential", "credential_invalid") and model:
        t = _test(c, conn_id, model)
        res = {"ok": t.get("ok"), "state": "ok" if t.get("ok") else (t.get("code") or "error"),
               "error": t.get("error"), "method": "call", "model": model, "models": [], "list_error": res.get("error")}
    res = _scrub(c, {k: v for k, v in res.items() if k in ("ok", "state", "error", "models", "method", "model",
                                                           "list_error", "configured", "note")})
    res["checked_at"] = utcnow()
    with c.db.tx():
        c.db.set_state(CHECK_PREFIX + conn_id, {**res, "models": (res.get("models") or [])[:500]})
    c.log.app("text_connection_checked", conn=conn_id, ok=bool(res.get("ok")), state=res.get("state"),
              method=res.get("method"), message=f"connection {conn_id} check: {res.get('state')}")
    return res


def _test(c, conn_id: str, model: str) -> dict:
    from app.providers import text_router as TRT
    from app.providers.base import ProviderError
    from app.providers.text_ai import make_client
    cl = make_client(conn_id, c.settings, c.db, c.log, transport=_transports())
    try:
        data, info = cl.chat_json(stage="settings", purpose="model_test", model=model, book_id=None,
                                  messages=[{"role": "system", "content": "Return ONLY JSON."},
                                            {"role": "user", "content": 'Reply with {"ok": true}'}],
                                  max_tokens=64, temperature=0.0, reuse=False)
        res = {"ok": True, "provider": conn_id, "model": model, "usage": info.get("usage"),
               "usage_known": info.get("usage_known")}
    except ProviderError as e:
        res = {"ok": False, "provider": conn_id, "model": model, "error_type": type(e).__name__,
               "code": getattr(e, "code", None), "error": str(e)[:300]}
    if res.get("ok"):
        TRT.clear_unavailable(c.db, conn_id, model)
    elif res.get("code") == "model_not_found":
        TRT.mark_unavailable(c.db, c.log, conn_id, model, res.get("error") or "model not found")
    return _scrub(c, res)


@router.post("/api/text-ai/connections/{conn_id}/test")
def test_connection_model(conn_id: str, body: dict = Body(...)):
    c = _ctx()
    model = str(body.get("model") or "").strip()
    if C.get(c.db, c.settings, conn_id) is None or not model:
        return _err("연결 / 모델이 필요합니다")
    return _test(c, conn_id, model)


# ------------------------------------------------------------------ models
@router.post("/api/text-ai/connections/{conn_id}/models")
def add_model(conn_id: str, body: dict = Body(...)):
    c = _ctx()
    try:
        conn = C.add_model(c.db, c.settings, c.log, conn_id, str(body.get("model") or ""), body.get("options") or {})
    except KeyError:
        return _err("연결이 없습니다", 404)
    except ValueError as e:
        return _err(str(e))
    return connection_view(c, conn)


@router.patch("/api/text-ai/connections/{conn_id}/models")
def change_model(conn_id: str, body: dict = Body(...)):
    c = _ctx()
    try:
        conn = C.update_model(c.db, c.settings, c.log, conn_id, str(body.get("model") or ""),
                              body.get("options") or {})
    except KeyError:
        return _err("등록된 모델이 아닙니다", 404)
    except ValueError as e:
        return _err(str(e))
    return connection_view(c, conn)


@router.post("/api/text-ai/connections/{conn_id}/models/remove")
def remove_model(conn_id: str, body: dict = Body(...)):
    c = _ctx()
    try:
        out = C.remove_model(c.db, c.settings, c.log, conn_id, str(body.get("model") or ""))
    except KeyError:
        return _err("등록된 모델이 아닙니다", 404)
    conn = C.get(c.db, c.settings, conn_id)
    return {**out, **(connection_view(c, conn) if conn else {})}


# ------------------------------------------------------------------ routes
def routes_view(c) -> dict:
    from app.config import PURPOSE_STAGE
    from app.processing import usage as U
    from app.providers import overload as OV
    from app.providers import text_router as TRT
    s = c.settings
    over = {(r["provider"], r["model"]): r for r in OV.view(c.db, s)}
    out = []
    for p in _purposes():
        r = TRT.RoutedChatClient(c, p, lambda _p: None)
        toggles, unav, blk = r._state()
        meta = RT.stored_meta(c.db, p)
        chain = s.text_providers(p)
        entries = []
        multi = len(chain) > 1
        for conn_id in chain:
            conn = C.get(c.db, s, conn_id)
            for i, m in enumerate(s.text_models(p, conn_id) or [""]):
                why = r._why_not(conn_id, m, toggles=toggles, unav=unav, blk=blk, check_worker=True) if m else None
                if why is None and not s.provider_key_configured(conn_id):
                    why = {"code": "credential", "message": "API 키 없음"}
                if why is None and not m:
                    why = {"code": "no_model", "message": "모델이 설정되지 않음"}
                entries.append({"conn": conn_id, "model": m, "conn_name": conn.label() if conn else conn_id,
                                "kind": conn.kind if conn else s.text_kind(conn_id), "backup": i > 0,
                                "usable": why is None, "skip": why,
                                # TASK-080 (moved here from the removed '업체별 모델' card): recent format errors and
                                # the congestion state of this model
                                "format": U.format_stats(c.db, conn_id, m) if m else None,
                                "overload": over.get((conn_id, m))})
        out.append({"purpose": p, "stage": PURPOSE_STAGE[p], "saved_at": (meta or {}).get("at"),
                    "saved_by": (meta or {}).get("by"), "entries": entries, "multi": multi,
                    "no_connection": not chain})
    return {"purposes": out, "fallback": {"enabled": OV.fallback_enabled(c.db, s), "after": s.text_model_fallback_after,
                                          "cooldown_s": s.text_model_fallback_cooldown_s},
            "connections": [{"id": x.id, "name": x.label(), "kind": x.kind,
                             "models": [m["model"] for m in x.models]} for x in C.all_connections(c.db, s)],
            "note": "같은 연결의 두 번째 이후 모델은 그 연결의 예비 모델입니다('같은 업체 예비 모델'이 켜져 있을 때 첫 모델이 "
                    "계속 혼잡하면 씀). 저장하면 같은 연결의 항목은 처음 나온 자리로 모입니다. 바꾼 경로는 다음 호출부터 "
                    "적용되고 끝난 단계를 '다시 진행 필요'로 바꾸지 않습니다."}


@router.get("/api/text-ai/routes")
def get_routes():
    return routes_view(_ctx())


@router.put("/api/text-ai/routes/{purpose}")
def save_route(purpose: str, body: dict = Body(...)):
    from app.providers import text_router as TRT
    c = _ctx()
    if purpose not in _purposes():
        return _err("단계 값이 올바르지 않습니다")
    raw = body.get("entries")
    if not isinstance(raw, list) or len(raw) > 40:
        return _err("entries 는 [{conn, model}] 목록(40개까지, 빈 목록 = 연결 없음)")
    for e in raw:
        if not isinstance(e, dict) or C.get(c.db, c.settings, str(e.get("conn") or "")) is None:
            return _err(f"없는 연결입니다: {(e or {}).get('conn') if isinstance(e, dict) else e}")
        m = str(e.get("model") or "").strip()
        if not m or len(m) > 200 or any(ch.isspace() for ch in m):
            return _err("모델 ID 형식이 올바르지 않습니다")
    norm = RT.normalize(raw)
    grouped = [(e["conn"], e["model"]) for e in norm] != [(str(e["conn"]), str(e["model"]).strip()) for e in raw]
    try:
        ent = RT.save(c.db, purpose, norm)
    except ValueError as e:
        return _err(str(e))
    for e in ent:                                  # a newly chosen model starts as usable again
        TRT.clear_unavailable(c.db, e["conn"], e["model"])
    if ent:      # jobs waiting for a connection ('연결 없음') go on now instead of at their next retry
        with c.db.tx():
            c.db.execute("UPDATE jobs SET next_retry_at=NULL WHERE state='waiting_resource' AND "
                         "detail LIKE '텍스트 AI 연결 없음%'")
    c.log.app("text_route_saved", purpose=purpose, entries=ent,
              message=f"{purpose} route → {', '.join(e['conn'] + ':' + e['model'] for e in ent) or '(empty – no connection)'}"
                      " (next call; no stage marked stale)")
    return {**routes_view(c), "saved": purpose, "regrouped": grouped}
