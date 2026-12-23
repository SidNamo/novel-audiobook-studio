"""Transient text-AI errors – retried for ever at a fixed interval (TASK-084).

A retryable `TransientError` of a text-AI call (network error, ReadTimeout, dropped connection, HTTP 408, 5xx that is
not an overload, an unexpected status) used to count as a failed job attempt: exponential backoff and, at the 6th
(MAX_TRANSIENT_ATTEMPTS), the job went to `failed` – the real S2 run of 2026-12-10 stopped this way after six
`NVIDIA network error: ReadTimeout` in a row. User decision (2026-12-10): "6번 제한도 제거해줘. 그냥 계속" and, as for
the 503 overload (TASK-080), no growing interval:
  * the text router retries the same call IN PLACE (job stays running, pause / cancel act during the wait) without a
    limit, every `retry_after` the error gives (15 s network, 15 s 408, 30 s 5xx, 60 s unexpected status) or
    TEXT_TRANSIENT_RETRY_S when that is set > 0 – the interval never grows;
  * the same call timing out (ReadTimeout / 408 / 504 / connection dropped without an answer)
    TEXT_TIMEOUT_SPLIT_AFTER (3) times in a row is handed back to the caller as `ResponseTimeout` (a RequestTooLarge)
    so the existing split rules (TASK-061) halve the unit – a shorter answer comes back sooner. Only for calls whose
    caller has that split path and that carry more than one unit; a single unit keeps being retried;
  * a streak longer than TEXT_TRANSIENT_NOTIFY_AFTER_S (60 min) makes ONE notification per episode, then it goes on;
  * the first 200 answer of the model ends the episode.
NOT changed: 401 / missing key (waiting_credential), 404 model gone (next provider / unusable mark), format errors
(re-ask once, then split), and unexpected program exceptions (MAX_UNEXPECTED_ATTEMPTS = 3 → failed – retrying a bug
for ever would hide it). TTS (S6/S8) keeps MAX_TRANSIENT_ATTEMPTS.

State lives in the DB (app_state `text_ai_transient`, key "<provider>|<model>") like the overload state.
"""
from __future__ import annotations

import time

from app.storage.db import utcnow

STATE_KEY = "text_ai_transient"
LABEL = {"nvidia": "NVIDIA", "groq": "Groq", "cloudflare": "Cloudflare"}
KIND_KO = {"timeout": "응답 시간 초과", "network": "연결 오류", "server": "서버 오류", "other": "일시 오류"}
# (stage, purpose) whose caller halves the unit on RequestTooLarge without losing anything (S2 chunk analysis, S1
# correction, S4 translation / profile translation). Consolidation, S3 helpers and S2P have no lossless split.
SPLITTABLE = {("S2", "analysis"), ("S1", "preprocess"), ("S4", "translation"), ("S4", "profile_translation")}
_TIMEOUT_WORDS = ("readtimeout", "writetimeout", "remoteprotocolerror", "timed out", "timeout")


def kind(e) -> str:
    """timeout (no answer in time – a shorter request helps) / network / server / other."""
    code = str(getattr(e, "code", "") or "").lower()
    msg = str(e).lower()
    if code in ("timeout", "http_504", "http_408") or (any(w in msg for w in _TIMEOUT_WORDS)
                                                        and "connecttimeout" not in msg and "pooltimeout" not in msg):
        return "timeout"
    if code == "network_error" or "network error" in msg:
        return "network"
    if code.startswith("http_5"):
        return "server"
    return "other"


def is_timeout(e) -> bool:
    return kind(e) == "timeout"


def _cfg(s, name: str, default):
    v = getattr(s, name, None)
    return default if v is None else v


def retry_interval(s, e=None) -> float:
    """Fixed wait before the next try (never grows): TEXT_TRANSIENT_RETRY_S if > 0, else the error's own
    retry_after (15 s network / 408, 30 s 5xx, 60 s unexpected status), else 5 s."""
    fixed = float(_cfg(s, "text_transient_retry_s", 0.0) or 0.0)
    if fixed > 0:
        return max(0.5, fixed)
    return max(0.5, float(getattr(e, "retry_after_s", None) or 5.0))


def split_after(s) -> int:
    return int(_cfg(s, "text_timeout_split_after", 3) or 0)


def splittable(kw: dict) -> bool:
    return (kw.get("stage"), kw.get("purpose")) in SPLITTABLE and int(kw.get("n_units") or 0) > 1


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


def record(db, log, s, provider: str, model: str, now: float, e, **fields) -> dict:
    """One more transient error of this model: streak + 1, next try after the fixed interval."""
    key = f"{provider}|{model}"
    notify_after = float(_cfg(s, "text_transient_notify_after_s", 3600.0))
    with db.tx():
        cur = all_states(db)
        st = dict(cur.get(key) or {})
        st["streak"] = int(st.get("streak") or 0) + 1
        st["total"] = int(st.get("total") or 0) + 1
        if not st.get("first_at"):
            st["first_at"] = now
        st["last_at"] = now
        wait = retry_interval(s, e)
        st["next_at"] = now + wait
        st["wait_s"] = round(wait, 1)
        st["kind"] = kind(e)
        st["code"] = str(getattr(e, "code", "") or "")[:40]
        st["detail"] = str(e)[:300]
        notify = (now - float(st["first_at"])) >= notify_after and not st.get("notified")
        if notify:
            st["notified"] = True
        cur[key] = st
        db.set_state(STATE_KEY, cur)
        if notify:
            _notify_long(db, provider, model, st, now)
    log.app("text_ai_transient_retry", provider=provider, model=model, level="WARNING", streak=st["streak"],
            kind=st["kind"], error_code=st["code"], wait_s=st["wait_s"], since_s=round(now - float(st["first_at"])),
            message=status_text(provider, model, st, now) + f" · {str(e)[:200]}", **fields)
    return st


def record_success(db, provider: str, model: str) -> None:
    """A 200 answer of this model ends its transient-error episode."""
    key = f"{provider}|{model}"
    if key not in all_states(db):
        return
    with db.tx():
        cur = all_states(db)
        if cur.pop(key, None) is not None:
            db.set_state(STATE_KEY, cur)


def _short(model: str) -> str:
    return (model or "").rsplit("/", 1)[-1]


# ------------------------------------------------------------------ display
def status_text(provider: str, model: str, st: dict, now: float | None = None) -> str:
    """'일시 오류(NVIDIA 응답 시간 초과) – 15초 뒤 다시 시도(연속 7번째, 23분째)'."""
    now = time.time() if now is None else now
    left = max(0, int(round((st.get("next_at") or now) - now)))
    k = int(st.get("streak") or 0)
    mins = int((now - float(st["first_at"])) // 60) if st.get("first_at") else 0
    extra = [f"연속 {k}번째"] if k else []
    if mins >= 1:
        extra.append(f"{mins}분째")
    return (f"일시 오류({LABEL.get(provider, provider)} {KIND_KO.get(st.get('kind') or 'other', '일시 오류')}) – "
            f"{left}초 뒤 다시 시도" + (f"({', '.join(extra)})" if extra else ""))


def view(db, now: float | None = None, provider: str | None = None) -> list[dict]:
    now = time.time() if now is None else now
    out = []
    for k, st in all_states(db).items():
        if not isinstance(st, dict) or not st.get("streak"):
            continue
        p, _, m = k.partition("|")
        if provider and p != provider:
            continue
        out.append({"provider": p, "model": m, "streak": int(st.get("streak") or 0), "kind": st.get("kind"),
                    "next_in_s": max(0, round((st.get("next_at") or 0) - now)) if st.get("next_at") else 0,
                    "since_s": round(now - st["first_at"]) if st.get("first_at") else None,
                    "retry_s": st.get("wait_s"), "detail": st.get("detail"), "notified": bool(st.get("notified")),
                    "text": status_text(p, m, st, now)})
    return out


def _notify_long(db, provider: str, model: str, st: dict, now: float) -> None:
    """One notification per episode (dedupe key carries the episode start), then the app keeps retrying."""
    mins = int((now - float(st["first_at"])) // 60)
    key = f"transient:{provider}|{model}:{int(float(st['first_at']))}"
    if db.one("SELECT 1 FROM notifications WHERE dedupe_key=?", (key,)):
        return
    t = utcnow()
    lab = LABEL.get(provider, provider)
    db.insert("notifications", {
        "kind": "warning",
        "title": f"{lab} {KIND_KO.get(st.get('kind') or 'other', '일시 오류')}가 {mins}분째 계속됩니다 (모델 {model})",
        "message": (f"{lab} 호출이 일시 오류({st.get('detail') or ''})로 계속 실패합니다. 작업은 실패로 넘어가지 않고 같은 "
                    "간격으로 계속 다시 시도합니다(응답 시간 초과가 3번 이어지면 그 청크를 반으로 나눠 보냄). 급하면 "
                    "설정 화면에서 다른 모델·업체를 고르거나 NVIDIA_TIMEOUT_S 등을 확인하세요.")[:500],
        "link": "#/jobs", "dedupe_key": key, "created_at": t, "updated_at": t})
