"""Provider overload (HTTP 503 / 529 "Overloaded") handling shared by every text-AI client (TASK-080).

A free endpoint (NVIDIA build.nvidia.com, also Groq / Cloudflare at peak) answers 503 when ITS queue is full – e.g.
`router policy class "default" queue max_wait_ms limit reached (current=15001, limit=15000)` or `Service temporarily
overloaded`. The provider already waited 15 s before refusing, so a longer timeout on our side does not help. User
decision (2026-12-09): retry for ever at a FIXED short interval – "언젠간 되겠지":
  * an overload never counts as a job failure (MAX_TRANSIENT_ATTEMPTS) and the job never stops because of it;
  * the same call is sent again after TEXT_AI_OVERLOAD_RETRY_S (default 5 s) or the provider's Retry-After –
    the interval does not grow (no exponential backoff, no slowed-down rate); per-minute pacing (RPM) still applies;
  * the streak (k-th in a row, minutes since it started) is shown; after TEXT_OVERLOAD_NOTIFY_AFTER_S (60 min) one
    notification, then it keeps retrying;
  * optionally (TEXT_MODEL_FALLBACK, off by default – settings screen) the calls move to the next model of the
    purpose's model list (two models of one connection in a stage's route) for TEXT_MODEL_FALLBACK_COOLDOWN_S after
    TEXT_MODEL_FALLBACK_AFTER overloads in a row, then the first model is tried again.

State lives in the DB (app_state `text_ai_overload`, key "<provider>|<model>") so every process sees it. A model with
no entry is normal (no gate, no DB write per call); the first 200 answer removes the entry.
"""
from __future__ import annotations

import time

from app.storage.db import utcnow

STATE_KEY = "text_ai_overload"
FALLBACK_KEY = "text_ai_model_fallback"      # app_state {"enabled": bool} – settings screen (wins over .env)
LABEL = {"nvidia": "NVIDIA", "groq": "Groq", "cloudflare": "Cloudflare"}
_WORDS = ("overloaded", "overload", "max_wait_ms", "temporarily unavailable", "server is busy", "too busy",
          "capacity exceeded", "no capacity")


# ------------------------------------------------------------------ detection
def is_overload(http_status: int | None, payload, text: str | None) -> bool:
    """503 / 529, or any 5xx whose body says it is overloaded (`"type": "Overloaded"`, queue max_wait_ms …)."""
    if http_status in (503, 529):
        return True
    if not http_status or http_status < 500:
        return False
    low = (text or "").lower()
    if isinstance(payload, dict):
        for k in ("type", "code", "title"):
            if str(payload.get(k) or "").lower() in ("overloaded", "overloaded_error"):
                return True
        e = payload.get("error")
        if isinstance(e, dict) and str(e.get("type") or "").lower() in ("overloaded", "overloaded_error"):
            return True
    return any(w in low for w in _WORDS)


def message_of(payload, text: str | None) -> str:
    if isinstance(payload, dict):
        for k in ("message", "detail"):
            if isinstance(payload.get(k), str):
                return payload[k][:300]
        e = payload.get("error")
        if isinstance(e, dict) and e.get("message"):
            return str(e["message"])[:300]
        if isinstance(e, str):
            return e[:300]
    return (text or "")[:300]


# ------------------------------------------------------------------ settings
def _cfg(s, name: str, default):
    v = getattr(s, name, None)
    return default if v is None else v


def fallback_enabled(db, s) -> bool:
    try:
        st = db.get_state(FALLBACK_KEY, None)
    except Exception:  # noqa: BLE001
        st = None
    if isinstance(st, dict) and "enabled" in st:
        return bool(st["enabled"])
    return bool(_cfg(s, "text_model_fallback", False))


def set_fallback(db, enabled: bool) -> None:
    with db.tx():
        db.set_state(FALLBACK_KEY, {"enabled": bool(enabled), "at": utcnow()})


def retry_interval(s, retry_after: float | None = None) -> float:
    """Fixed wait before the next try: the provider's Retry-After when it sent one, else TEXT_AI_OVERLOAD_RETRY_S."""
    if retry_after:
        return max(0.5, float(retry_after))
    return max(0.5, float(_cfg(s, "text_overload_retry_s", 5.0)))


# ------------------------------------------------------------------ state
def all_states(db) -> dict:
    try:
        return db.get_state(STATE_KEY, {}) or {}
    except Exception:  # noqa: BLE001
        return {}


def get(db, provider: str, model: str) -> dict | None:
    v = all_states(db).get(f"{provider}|{model}")
    return v if isinstance(v, dict) else None


def clear(db, provider: str | None = None, model: str | None = None) -> None:
    with db.tx():
        cur = all_states(db)
        for k in list(cur):
            p, _, m = k.partition("|")
            if (provider is None or p == provider) and (model is None or m == model):
                cur.pop(k)
        db.set_state(STATE_KEY, cur)


def record_overload(db, log, s, provider: str, model: str, now: float, detail: str,
                    retry_after: float | None = None) -> dict:
    """One more overload answer for this model: streak + 1, next try after the fixed interval."""
    key = f"{provider}|{model}"
    after = int(_cfg(s, "text_model_fallback_after", 3))
    cool = float(_cfg(s, "text_model_fallback_cooldown_s", 900.0))
    notify_after = float(_cfg(s, "text_overload_notify_after_s", 3600.0))
    with db.tx():
        cur = all_states(db)
        st = dict(cur.get(key) or {})
        st["streak"] = int(st.get("streak") or 0) + 1
        st["total"] = int(st.get("total") or 0) + 1
        if not st.get("first_at"):
            st["first_at"] = now
        st["last_at"] = now
        wait = retry_interval(s, retry_after)
        st["next_at"] = now + wait
        st["wait_s"] = round(wait, 1)
        st["detail"] = (detail or "")[:300]
        if after > 0 and st["streak"] >= after and st["streak"] % after == 0:
            st["cool_until"] = now + cool          # model list fallback (only used when the option is on)
        notify = (now - float(st["first_at"])) >= notify_after and not st.get("notified")
        if notify:
            st["notified"] = True
        cur[key] = st
        db.set_state(STATE_KEY, cur)
        if notify:
            _notify_long(db, provider, model, st, now)
    log.app("text_ai_overloaded", provider=provider, model=model, level="WARNING", streak=st["streak"],
            wait_s=st["wait_s"], since_s=round(now - float(st["first_at"])), message=status_text(provider, model, st, now))
    return st


def record_success(db, s, provider: str, model: str, now: float | None = None) -> None:
    """A 200 answer: the overload episode of this model is over (a backup-model cool-down is kept until it ends)."""
    key = f"{provider}|{model}"
    if key not in all_states(db):
        return
    now = time.time() if now is None else now
    with db.tx():
        cur = all_states(db)
        st = cur.get(key)
        if not isinstance(st, dict):
            return
        if (st.get("cool_until") or 0) > now:
            cur[key] = {"cool_until": st["cool_until"], "total": st.get("total"), "streak": 0}
        else:
            cur.pop(key)
        db.set_state(STATE_KEY, cur)


def wait_left(db, provider: str, model: str, now: float) -> tuple[float, dict | None]:
    """Before sending: seconds until this model's next try (0 = send now) and its state."""
    st = all_states(db).get(f"{provider}|{model}")
    if not isinstance(st, dict) or not st.get("streak"):
        return 0.0, None
    return max(0.0, float(st.get("next_at") or 0) - now), st


def _short(model: str) -> str:
    return (model or "").rsplit("/", 1)[-1]


# ------------------------------------------------------------------ display
def status_text(provider: str, model: str, st: dict, now: float | None = None) -> str:
    """'NVIDIA 혼잡(kimi-k3.1-pro) – 5초 뒤 다시 시도(연속 37번째, 12분째)'."""
    now = time.time() if now is None else now
    left = max(0, int(round((st.get("next_at") or now) - now)))
    k = int(st.get("streak") or 0)
    mins = int((now - float(st["first_at"])) // 60) if st.get("first_at") else 0
    extra = [f"연속 {k}번째"] if k else []
    if mins >= 1:
        extra.append(f"{mins}분째")
    return (f"{LABEL.get(provider, provider)} 혼잡({_short(model)}) – {left}초 뒤 다시 시도"
            + (f"({', '.join(extra)})" if extra else ""))


def view(db, s, now: float | None = None, provider: str | None = None) -> list[dict]:
    """Display rows (worker / settings / usage screens): streak, minutes, seconds until the next try."""
    now = time.time() if now is None else now
    out = []
    for k, st in all_states(db).items():
        if not isinstance(st, dict):
            continue
        p, _, m = k.partition("|")
        if provider and p != provider:
            continue
        out.append({"provider": p, "model": m, "streak": int(st.get("streak") or 0), "total": int(st.get("total") or 0),
                    "next_in_s": max(0, round((st.get("next_at") or 0) - now)) if st.get("next_at") else 0,
                    "since_s": round(now - st["first_at"]) if st.get("first_at") else None,
                    "retry_s": st.get("wait_s"), "cool_left_s": max(0, round((st.get("cool_until") or 0) - now)),
                    "detail": st.get("detail"), "notified": bool(st.get("notified")),
                    "text": status_text(p, m, st, now) if st.get("streak") else
                    f"{LABEL.get(p, p)} 예비 모델 사용 중({_short(m)} 쉬는 중)"})
    return out


def _notify_long(db, provider: str, model: str, st: dict, now: float) -> None:
    """One notification per overload episode (dedupe key carries the episode start), then the app keeps waiting."""
    mins = int((now - float(st["first_at"])) // 60)
    key = f"overload:{provider}|{model}:{int(float(st['first_at']))}"
    if db.one("SELECT 1 FROM notifications WHERE dedupe_key=?", (key,)):
        return
    t = utcnow()
    db.insert("notifications", {
        "kind": "warning", "title": f"{LABEL.get(provider, provider)} 혼잡이 {mins}분째 계속됩니다 (모델 {model})",
        "message": (f"{LABEL.get(provider, provider)} 무료 엔드포인트가 과부하(503)라 요청이 계속 거절됩니다. 작업은 실패로 "
                    "넘어가지 않고 자동으로 계속 다시 시도합니다. 급하면 설정 화면에서 다른 모델을 고르거나 '같은 업체 "
                    "예비 모델'을 켜세요.")[:500],
        "link": "#/settings", "dedupe_key": key, "created_at": t, "updated_at": t})
