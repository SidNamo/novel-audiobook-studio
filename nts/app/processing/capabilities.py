"""Shared capability view used by both the UI and pre-run checks (§10.1 ProviderCapabilities, §8.2).

The GPU worker probes the configured Qwen checkpoints (get_supported_languages)
and stores the result; the API reads the same record so the UI shows exactly
what the worker will enforce.
"""
from __future__ import annotations

from app.context import Ctx
from app.domain import languages
from app.storage.db import utcnow

CAPS_KEY = "qwen_capabilities"


def store_qwen_caps(ctx: Ctx, kind: str, caps: dict) -> None:
    allc = ctx.db.get_state(CAPS_KEY, {}) or {}
    allc[kind] = {**caps, "checked_at": utcnow()}
    ctx.db.set_state(CAPS_KEY, allc)


def qwen_caps(ctx: Ctx) -> dict:
    return ctx.db.get_state(CAPS_KEY, {}) or {}


def tts_language_status(ctx: Ctx, tag: str) -> dict:
    caps = qwen_caps(ctx)
    extra = languages.parse_extra_tags(ctx.settings.qwen_extra_language_tags)
    out = {"language": tag, "listed_in_qwen_docs": languages.primary(tag) in languages.QWEN_LANGUAGE_NAMES and
           (tag == languages.primary(tag) or tag == "zh-Hans" or tag in extra)}
    res = {}
    for kind, model in (("voice_design", ctx.settings.qwen_voice_design_model), ("tts", ctx.settings.qwen_tts_model)):
        c = caps.get(kind)
        if not c or c.get("model") != model:
            res[kind] = {"model": model, "checked": False, "supported": None, "reason": "not probed yet (GPU worker)"}
        elif not c.get("available"):
            res[kind] = {"model": model, "checked": True, "supported": None, "reason": c.get("reason")}
        else:
            name = languages.qwen_language_name(tag, c.get("languages"), extra)
            res[kind] = {"model": model, "checked": True, "supported": name is not None,
                         "reason": None if name else "language not reported by the loaded checkpoint"}
    out.update(res)
    vals = [res["voice_design"]["supported"], res["tts"]["supported"]]
    out["supported"] = False if False in vals else (True if all(v is True for v in vals) else None)
    return out


def _conn(ctx, conn_id: str):
    """The connection `conn_id` (TASK-091 gave the imported .env providers their kind name as id) or None."""
    return ctx.settings.connection(conn_id)


def _val(ctx, conn_id: str, fld: str):
    from app.providers import connections as C
    c = _conn(ctx, conn_id)
    return c.value(fld, ctx.settings) if c is not None else C.KIND_DEFAULTS.get(conn_id, {}).get(fld)


def groq_status(ctx: Ctx) -> dict:
    """The `groq` connection for the dashboard (no secret: configured flag + fingerprint)."""
    s = ctx.settings
    limits = ctx.db.all("SELECT * FROM rate_limits WHERE provider='groq'")
    last = ctx.db.one("SELECT status, http_status, finished_at, model FROM api_requests WHERE provider='groq' "
                      "ORDER BY started_at DESC LIMIT 1")
    return {"key_configured": s.provider_key_configured("groq"), "key_fingerprint": s.key_fingerprint(),
            "connected": _conn(ctx, "groq") is not None, "used": "groq" in s.used_text_kinds(),
            "models": {k: v for k, v in s.stage_models().items() if s.text_kind(s.stage_providers().get(k)) == "groq"},
            "model_check": ctx.db.get_state("groq_models_check"), "rate_limits": limits, "last_request": last}


def cloudflare_status(ctx: Ctx) -> dict:
    """The `cloudflare` connection for the settings/dashboard screens (no secret: configured flags + fingerprint)."""
    from app.config import CF_FREE_NEURONS_PER_DAY, CF_PRICE_SOURCE, CF_USD_PER_1K_NEURONS
    from app.providers.text_ai import make_client
    s = ctx.settings
    last = ctx.db.one("SELECT status, http_status, finished_at, model, error_code FROM api_requests "
                      "WHERE provider='cloudflare' ORDER BY started_at DESC LIMIT 1")
    today = make_client("cloudflare", s, ctx.db, ctx.log).neurons_today()
    c = _conn(ctx, "cloudflare")
    return {"key_configured": s.provider_key_configured("cloudflare"), "key_fingerprint": s.cf_key_fingerprint(),
            "connected": c is not None,
            "account_id_configured": bool(c.account_id(s).strip()) if c else False,
            "api_token_configured": bool(c.api_key(s).strip()) if c else False,
            "used": "cloudflare" in s.used_text_kinds(), "api_style": _val(ctx, "cloudflare", "api_style"),
            "json_mode": _val(ctx, "cloudflare", "json_mode"),
            "models": {k: v for k, v in s.stage_models().items()
                       if s.text_kind(s.stage_providers().get(k)) == "cloudflare"},
            "model_check": ctx.db.get_state("cf_models_check"), "last_request": last,
            "neurons_today": today, "daily_neuron_budget": _val(ctx, "cloudflare", "daily_neuron_budget") or None,
            "free_neurons_per_day": CF_FREE_NEURONS_PER_DAY, "usd_per_1k_neurons": CF_USD_PER_1K_NEURONS,
            "price_source": CF_PRICE_SOURCE,
            "rate_limits": ctx.db.all("SELECT * FROM rate_limits WHERE provider='cloudflare'")}


_KIND_CHECK = {"groq": "groq_models_check", "cloudflare": "cf_models_check", "nvidia": "nvidia_models_check"}


def text_ai_status(ctx: Ctx) -> list[dict]:
    """Per text stage: first connection, model, credential state (dashboard table); `providers` = the ordered
    connection list of the stage's route (TASK-079/091). An empty route = '연결 없음' (TASK-092)."""
    from app.config import PURPOSE_STAGE, TEXT_PURPOSES
    from app.api.text_ai_api import CHECK_PREFIX
    s = ctx.settings
    out = []
    for p in TEXT_PURPOSES:
        prov, model = s.text_provider(p), s.text_model(p)
        c = s.connection(prov) if prov else None
        chk = (ctx.db.get_state(CHECK_PREFIX + prov) or ctx.db.get_state(_KIND_CHECK.get(prov, "-")) or {}) \
            if prov else {}
        listed = chk.get("models") if chk.get("ok") else None
        out.append({"stage": PURPOSE_STAGE[p], "purpose": p, "provider": prov, "providers": list(s.text_providers(p)),
                    "conn_name": c.label() if c is not None else None, "kind": s.text_kind(prov) if prov else None,
                    "no_connection": not prov, "model": model,
                    "key_configured": s.provider_key_configured(prov),
                    "model_available": (model in listed) if (listed and model) else None,
                    "checked_at": chk.get("checked_at")})
    return out


def text_ai_routes(ctx: Ctx) -> dict:
    """Per purpose the route's connections with each one's models, switch state and why it would be skipped now,
    congestion / recent format errors per model (TASK-079/080 view of the DB routes; read-only API)."""
    from app import worker_toggles as WT
    from app.config import PURPOSE_STAGE, TEXT_PURPOSES
    from app.providers import connections as C
    from app.providers import text_router as TR
    from app.processing import usage as U
    from app.providers import overload as OV
    s = ctx.settings
    over = {(r["provider"], r["model"]): r for r in OV.view(ctx.db, s)}
    purposes = []
    for p in TEXT_PURPOSES:
        r = TR.RoutedChatClient(ctx, p, lambda _p: None)
        rows = []
        for c in r.candidates():
            prov = c["provider"]
            models = s.text_models(p, prov)
            rows.append({**c, "key_configured": s.provider_key_configured(prov),
                         # TASK-080: model list (backup models), congestion and recent format errors per model
                         "models": models, "list_value": ",".join(models),
                         "model_states": [{"model": m, "format": U.format_stats(ctx.db, prov, m),
                                           "overload": over.get((prov, m))} for m in models]})
        purposes.append({"purpose": p, "stage": PURPOSE_STAGE[p], "providers": rows, "no_connection": not rows})
    conns = C.all_connections(ctx.db, s)
    return {"purposes": purposes, "unavailable": TR.unavailable(ctx.db),
            "blocks": {k: v for k, v in TR.blocks(ctx.db).items() if isinstance(v, dict)},
            "switches": {c.id: WT.describe(ctx, WT.llm_key(c.id)) for c in conns},
            "fallback": {"enabled": OV.fallback_enabled(ctx.db, s), "env": bool(s.text_model_fallback),
                         "after": s.text_model_fallback_after, "cooldown_s": s.text_model_fallback_cooldown_s},
            "overload": list(over.values()),
            "note": "모델을 바꾸면 다음 호출부터 적용됩니다. 이미 끝난 단계는 '다시 진행 필요'로 바뀌지 않습니다 – 새 모델로 다시 "
                    "만들려면 그 단계에서 [다시 진행]을 누르세요."}


def nvidia_status(ctx: Ctx) -> dict:
    """The `nvidia` connection for the settings / dashboard screens (no secret: configured flag + fingerprint)."""
    import time as _t

    from app.config import NVIDIA_FREE_RPD, NVIDIA_FREE_RPM
    from app.providers.text_ai import make_client
    s = ctx.settings
    last = ctx.db.one("SELECT status, http_status, finished_at, model, error_code FROM api_requests "
                      "WHERE provider='nvidia' ORDER BY started_at DESC LIMIT 1")
    minute_ago = _t.strftime("%Y-%m-%dT%H:%M:%S", _t.gmtime(_t.time() - 60))
    rpm_now = int(ctx.db.scalar("SELECT COUNT(*) FROM api_requests WHERE provider='nvidia' AND started_at>=?",
                                (minute_ago,)) or 0)
    return {"key_configured": s.provider_key_configured("nvidia"), "key_fingerprint": s.nvidia_key_fingerprint(),
            "connected": _conn(ctx, "nvidia") is not None, "used": "nvidia" in s.used_text_kinds(),
            "base_url": _val(ctx, "nvidia", "base_url"), "json_mode": _val(ctx, "nvidia", "json_mode"),
            "models": {p: s.text_model(p, "nvidia") for p in ("preprocess", "analysis", "translation", "alignment")},
            "model_check": ctx.db.get_state("nvidia_models_check"), "last_request": last,
            "requests_last_day": make_client("nvidia", s, ctx.db, ctx.log).requests_last_day(),
            "requests_last_minute": rpm_now,
            "rpm_limit": _val(ctx, "nvidia", "rpm_limit"), "daily_request_limit": _val(ctx, "nvidia", "daily_request_limit"),
            "free_rpm": NVIDIA_FREE_RPM, "free_rpd": NVIDIA_FREE_RPD,
            "note": "NVIDIA는 남은 무료량을 알려 주지 않습니다 – 앱이 센 요청 수 기준 추정. 무료(체험) 등급은 개발·시험용이며 "
                    "입력·출력이 기록돼 NVIDIA 모델 개선에 쓰일 수 있습니다."}
