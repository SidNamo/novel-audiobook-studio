"""Quota waits as the user sees them (TASK-062).

Two kinds of waits exist:
* **pacing** – a per-minute limit (local GROQ_RPM/TPM_LIMIT, Groq TPM/RPM 429, a short Retry-After) waited out in
  place by the Groq client: the job stays `running`, `jobs.pace_until` holds the resume time;
* **waiting_quota** – a longer or daily wait handed to the scheduler: `jobs.next_retry_at` is the resume time.

`jobs.wait_scope` tells which limit it is (WAIT_SCOPES), so the screen can separate "분당 한도 조절" (clears by itself
within a minute) from "일일 한도 소진" (needs the daily reset). Text here is Korean display text only.
"""
from __future__ import annotations

import re
import time

from app.providers.base import DAILY_SCOPES, quota_scope

WAIT_LABEL_KO = {
    "local_tpm": "분당 토큰 한도 조절 중",
    "local_rpm": "분당 요청 한도 조절 중",
    "groq_tpm": "Groq 분당 토큰 한도 대기",
    "groq_rpm": "Groq 분당 요청 한도 대기",
    "groq_429": "Groq 요청 한도 대기",
    "groq_tpd": "Groq 일일 토큰 한도 소진",
    "groq_rpd": "Groq 일일 요청 한도 소진",
    "cf_rpm": "Cloudflare 분당 요청 한도 대기",
    "cf_capacity": "Cloudflare 처리 용량 부족 – 잠시 대기",
    "cf_daily": "Cloudflare 일일 무료 할당(neurons) 소진",
    "cf_budget": "CF_DAILY_NEURON_BUDGET(하루 neurons 예산) 소진",
    "overloaded": "AI 업체 혼잡(503) – 잠시 뒤 다시 시도",
    "transient": "AI 일시 오류 – 잠시 뒤 다시 시도",
}
INPLACE_TEXT_SCOPES = ("overloaded", "transient")   # waits whose job detail carries the full status text


def duration_ko(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    if s < 90:
        return f"약 {max(1, s)}초"
    if s < 3600:
        return f"약 {round(s / 60)}분"
    h, m = divmod(round(s / 60), 60)
    return f"약 {h}시간 {m}분" if m else f"약 {h}시간"


def scope_of(job: dict) -> str | None:
    sc = job.get("wait_scope")
    if sc:
        return sc
    if job.get("state") == "waiting_quota":
        return quota_scope(job.get("detail") or "", None)
    return None


def wait_info(job: dict | None, now: float | None = None) -> dict | None:
    """Display data of the job's current quota wait, or None. `until` is an epoch (the UI counts down to it)."""
    if not job:
        return None
    now = time.time() if now is None else now
    state = job.get("state")
    if state in ("running", "queued") and job.get("pace_until") and job["pace_until"] > now:
        sc = job.get("wait_scope") or "local_tpm"
        until, mode = float(job["pace_until"]), "pacing"
    elif state == "queued" and job.get("wait_scope") in INPLACE_TEXT_SCOPES and (job.get("next_retry_at") or 0) > now:
        sc, until, mode = job["wait_scope"], float(job["next_retry_at"]), "waiting"   # TASK-080/084: handed to the job
    elif state == "waiting_quota":
        sc = scope_of(job) or "groq_429"
        until, mode = (float(job["next_retry_at"]) if job.get("next_retry_at") else None), "waiting"
    else:
        return None
    daily = sc in DAILY_SCOPES
    left = max(0.0, until - now) if until else None
    label = WAIT_LABEL_KO.get(sc, "AI 공급자 한도 대기")
    if sc in INPLACE_TEXT_SCOPES and job.get("detail"):
        # "NVIDIA 혼잡(모델 X) – 40초 뒤 다시 시도(연속 2번째) · …" / "일시 오류(NVIDIA 응답 시간 초과) – 15초 뒤 다시
        # 시도(연속 7번째, 23분째)" → label without the fixed seconds (the screen counts down)
        d = str(job["detail"]).split(" · ")[0]
        label = re.sub(r" – \d+초 뒤 다시 시도", " – 다시 시도", d) if ("혼잡" in d or "일시 오류" in d) else label
    if daily:
        text = f"{label} – 재설정까지 {duration_ko(left)}, 이후 자동으로 이어서 진행" if left is not None else \
            f"{label} – 재설정되면 자동으로 이어서 진행"
    else:
        text = f"{label} – {duration_ko(left)} 후 자동 진행" if left is not None else f"{label} – 곧 자동 진행"
    return {"mode": mode, "scope": sc, "daily": daily, "until": until, "seconds": left, "label": label, "text": text,
            "since": job.get("wait_since")}


# TASK-084: a job that FAILED on a transient text-AI error before the limit was removed (or a TTS transient error
# after 6 tries) continues from its checkpoint with [▶ 진행] – the screen says so.
_TRANSIENT_DETAIL = re.compile(r"network error|timeout|timed out|server error|unexpected status|일시 오류|"
                               r"text-AI worker:|ReadTimeout|RemoteProtocolError|ConnectError", re.I)


def transient_failure(job: dict | None) -> bool:
    return bool(job and job.get("state") == "failed" and _TRANSIENT_DETAIL.search(str(job.get("detail") or "")))
