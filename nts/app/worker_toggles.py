"""Logical on/off switch per worker (TASK-079) – no container restart, kept across restarts.

Keys
    llm:<conn id>    text-AI provider connection (TASK-091) – in-process calls (LLM_WORKERS=off) and the worker-llm
                     service (LLM_WORKERS=on) both obey it. DB only (TASK-092): on unless switched off on a screen.
    tts:alibaba      the Alibaba cloud TTS worker (thread in `worker`)
    tts:<worker id>  one remote nts-worker (its WORKER_ID)

A switched-off worker keeps its connection / heartbeat but takes no new work; what it already holds is finished.
The queue goes to the switched-on workers; when none is left, the job waits (waiting_resource, "켜진 워커 없음").

Start value of the TTS workers: `.env` WORKERS_DISABLED (e.g. "alibaba,office-pc" – "alibaba" or nts-worker ids;
"tts:…" also accepted), default empty = all on. Text-AI names / "llm:…" items in it are ignored since TASK-092 (a
text-AI connection's switch lives in the DB only). A switch on the worker screen is stored in the DB (app_state
`worker_toggles`) and wins over the .env value until it is reset.
"""
from __future__ import annotations

from app.storage.db import utcnow

STATE_KEY = "worker_toggles"
ALIBABA = "tts:alibaba"


def llm_key(provider: str) -> str:
    return f"llm:{provider}"


def tts_key(worker_id: str) -> str:
    return f"tts:{worker_id}"


def normalize(token: str) -> str | None:
    """A WORKERS_DISABLED token / API key → canonical key."""
    from app.config import TEXT_PROVIDERS
    t = (token or "").strip()
    if not t:
        return None
    low = t.lower()
    if low.startswith(("llm:", "tts:")):
        kind, _, rest = t.partition(":")
        if not rest:
            return None
        if kind.lower() == "llm":   # TASK-091: any connection id (lower-case letters / digits / '-')
            from app.providers.connections import ID_RE
            return llm_key(rest.lower()) if ID_RE.match(rest.lower()) else None
        return ALIBABA if rest.lower() == "alibaba" else tts_key(rest)
    if low in TEXT_PROVIDERS:
        return llm_key(low)
    if low in ("alibaba", "alibaba-cloud", "cloud"):
        return ALIBABA
    return tts_key(t)


def env_disabled(settings) -> set[str]:
    """Keys switched off by .env WORKERS_DISABLED – TTS workers only (TASK-092)."""
    return {k for k in (normalize(x) for x in (getattr(settings, "workers_disabled", ()) or ()))
            if k and not k.startswith("llm:")}


def ui_state(ctx) -> dict:
    try:
        return ctx.db.get_state(STATE_KEY, {}) or {}
    except Exception:  # noqa: BLE001 – a busy DB never stops work: fall back to .env
        return {}


def enabled(ctx, key: str, ui: dict | None = None) -> bool:
    ui = ui_state(ctx) if ui is None else ui
    v = ui.get(key)
    if isinstance(v, dict) and isinstance(v.get("enabled"), bool):
        return v["enabled"]
    return key not in env_disabled(ctx.settings)


def describe(ctx, key: str, ui: dict | None = None) -> dict:
    """{key, enabled, source ui|env|default, at, by} for the worker screen."""
    ui = ui_state(ctx) if ui is None else ui
    v = ui.get(key)
    if isinstance(v, dict) and isinstance(v.get("enabled"), bool):
        return {"key": key, "enabled": v["enabled"], "source": "ui", "at": v.get("at"), "by": v.get("by")}
    off = key in env_disabled(ctx.settings)
    return {"key": key, "enabled": not off, "source": "env" if off else "default", "at": None, "by": None}


def set_enabled(ctx, key: str, on: bool, actor: str = "user") -> dict:
    with ctx.db.tx():
        cur = ctx.db.get_state(STATE_KEY, {}) or {}
        cur[key] = {"enabled": bool(on), "at": utcnow(), "by": actor}
        ctx.db.set_state(STATE_KEY, cur)
    ctx.log.app("worker_toggled", worker=key, enabled=bool(on), actor=actor,
                message=f"worker {key} {'switched on' if on else 'switched off'} by {actor}")
    return describe(ctx, key)


def reset(ctx, key: str, actor: str = "user") -> dict:
    """Forget the screen switch – the start value applies again (TTS: .env WORKERS_DISABLED; text AI: on)."""
    with ctx.db.tx():
        cur = ctx.db.get_state(STATE_KEY, {}) or {}
        cur.pop(key, None)
        ctx.db.set_state(STATE_KEY, cur)
    ctx.log.app("worker_toggle_reset", worker=key, actor=actor, message=f"worker {key} switch reset to its start value")
    return describe(ctx, key)


OFF_REASON = "사용자가 끔 – 워커 화면에서 [사용 중]으로 켜면 바로 다시 작업을 받습니다"
