"""User notifications: created when a job needs the user, fails, waits on something external, or finishes.

Notifications are derived from job state transitions (`jobs.set_state`), so every path that changes a job's
state (worker, API commits, recovery) produces them consistently. When the situation passes (e.g. the user
committed the review, the quota reset), the related unread notification is resolved automatically.
"""
from __future__ import annotations

import time

from app.context import Ctx
from app.domain.model import STAGE_NAMES
from app.storage.db import utcnow

KIND_FOR_STATE = {"waiting_review": "action", "failed": "error", "waiting_credential": "warning",
                  "waiting_storage": "warning", "waiting_tts_language": "warning", "waiting_resource": "warning",
                  "waiting_quota": "info", "completed": "done"}

REASON_TEXT = {
    "waiting_import_review": "권 순서·인코딩·원문 언어를 확인하고 확정해 주세요",
    "waiting_preprocess_review": "전처리 교정 제안·보호 문자열을 확인하고 전권 확정해 주세요",
    "waiting_analysis_review": "검증에 실패한 분석 청크가 있습니다 – 재시도하거나 unknown으로 넘겨 주세요",
    "waiting_speaker_review": "미확정 화자를 지정하고 원문 화자 검토를 확정해 주세요",
    "waiting_translation_review": "번역 검증에 실패한 구간이 있습니다 – 재시도하거나 S5에서 직접 번역하도록 넘겨 주세요",
    "waiting_localization_review": "번역·화자 전이 위험 항목을 확인하고 확정해 주세요",
    "waiting_voice_approval": "캐릭터 목소리를 듣고 [저장/일괄 승인]을 눌러 주세요",
    "waiting_gender_confirmation": "성별을 알 수 없는 인물이 있습니다 – 목소리 화면에서 남/여를 골라 주세요(고르면 샘플 생성)",
    "waiting_audio_review": "자동 검사에서 표시된 음성 구간을 듣고 승인하거나 재생성해 주세요",
    "waiting_mp3_review": "MP3 검증에 문제가 있습니다 – 재패키징해 주세요",
    "waiting_upstream": "앞 단계 확정이 필요합니다",
}


def stage_link(book_id: str, stage: str | None) -> str:
    if stage in ("S6", "S7"):
        return f"#/book/{book_id}/voices"
    if stage:
        return f"#/book/{book_id}/review/{stage}"
    return f"#/book/{book_id}"


def resolve_open(ctx: Ctx, job_id: str, kinds: tuple[str, ...] | None = None, *, keep_quota: bool = False) -> None:
    sql = "UPDATE notifications SET read_at=? WHERE job_id=? AND read_at IS NULL AND kind!='done'"
    args: list = [utcnow(), job_id]
    if kinds:
        sql += f" AND kind IN ({','.join('?' * len(kinds))})"
        args += list(kinds)
    if keep_quota:  # the same quota wait goes on: its (single) notification stays as it is
        sql += " AND IFNULL(dedupe_key,'') NOT LIKE ?"
        args.append(f"{job_id}:quota:%")
    ctx.db.execute(sql, args)


def _iso_age(iso: str | None) -> float | None:
    import datetime as dt
    try:
        return time.time() - dt.datetime.fromisoformat(iso).timestamp() if iso else None
    except (TypeError, ValueError):
        return None


def quota_wait(ctx: Ctx, job_id: str, scope: str | None, wait_s: float | None) -> int | None:
    """Notification policy for quota waits. Short per-minute waits (local pacing, Groq TPM/RPM 429 – they clear by
    themselves within about a minute) never notify. A notification is made only when
    * a daily limit (TPD/RPD) is used up,
    * the wait is expected to last QUOTA_NOTIFY_MIN_WAIT_S or more, or
    * the same job has been waiting QUOTA_STALL_NOTIFY_S without progress (repeated short waits).
    One notification per job and reason (dedupe_key `<job>:quota:<reason>`): a repeat only updates its text, so it
    neither pops up again nor piles up. Returns the notification id, or None when nothing was notified."""
    from app.processing.waits import WAIT_LABEL_KO, duration_ko
    from app.providers.base import DAILY_SCOPES
    job = ctx.db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not job:
        return None
    st = ctx.settings
    since = _iso_age(job.get("wait_since"))
    daily = scope in DAILY_SCOPES
    if daily:
        reason = "daily"
    elif wait_s is not None and wait_s >= st.quota_notify_min_wait_s:
        reason = "long"
    elif since is not None and since >= st.quota_stall_notify_s:
        reason = "stalled"
    else:
        return None
    book = ctx.db.one("SELECT title FROM books WHERE id=?", (job["book_id"],)) or {"title": job["book_id"]}
    ed = ctx.db.one("SELECT target_language FROM editions WHERE id=?", (job["edition_id"] or "",))
    name = book["title"] + (f" [{ed['target_language']}]" if ed else "")
    label = WAIT_LABEL_KO.get(scope or "", "AI 사용 한도 대기")
    pname = "Cloudflare" if (scope or "").startswith("cf_") else "Groq" if (scope or "").startswith("groq_") else "AI"
    left = duration_ko(wait_s) if wait_s is not None else None
    if reason == "daily":
        title = f"{name} – {label}"
        msg = (f"{job['stage']} 진행이 하루 한도 때문에 멈췄습니다. " +
               (f"재설정까지 {left} – 그 뒤 자동으로 이어서 진행합니다. " if left else "재설정되면 자동으로 이어서 진행합니다. ") +
               ("급하면 설정 화면 '단계별 경로'에서 이 단계의 연결이나 모델을 바꿀 수 있습니다." if pname != "AI" else ""))
        kind = "warning"
    elif reason == "long":
        title = f"{name} – {pname} 한도 대기 ({left})"
        msg = f"{label} – {left} 뒤 자동으로 이어서 진행합니다. 따로 할 일은 없습니다."
        kind = "info"
    else:
        title = f"{name} – {pname} 한도 대기가 길어지고 있습니다"
        msg = (f"{label} 때문에 {duration_ko(since)}째 진행이 없습니다. 자동으로 계속 시도합니다. 오래 계속되면 "
               "설정 화면 '공급자 연결'의 연결 한도(TPM·요청당 최대 토큰)와 '단계별 경로'를 확인해 주세요.")
        kind = "info"
    key = f"{job_id}:quota:{reason}"
    now = utcnow()
    cur = ctx.db.one("SELECT id, read_at FROM notifications WHERE dedupe_key=? AND (read_at IS NULL OR created_at>=?) "
                     "ORDER BY id DESC LIMIT 1", (key, job.get("wait_since") or now))
    with ctx.db.tx():
        if cur:  # same job, same reason, same wait episode → update only (no new pop-up)
            ctx.db.update("notifications", {"id": cur["id"]}, {"title": title, "message": msg[:500], "updated_at": now,
                                                             "stage": job["stage"]})
            return cur["id"]
        ctx.db.insert("notifications", {"book_id": job["book_id"], "edition_id": job["edition_id"], "job_id": job_id,
                                        "stage": job["stage"], "kind": kind, "title": title, "message": msg[:500],
                                        "link": "#/jobs", "dedupe_key": key, "created_at": now, "updated_at": now})
    return ctx.db.scalar("SELECT MAX(id) FROM notifications WHERE dedupe_key=?", (key,))


def on_job_state(ctx: Ctx, job: dict, state: str, waiting_reason: str | None, detail: str | None,
                 stage: str | None, *, wait_scope: str | None = None, wait_s: float | None = None) -> None:
    kind = KIND_FOR_STATE.get(state)
    resolve_open(ctx, job["id"], keep_quota=state == "waiting_quota")
    if state == "waiting_quota":  # per-minute waits are silent; see quota_wait for when the user is told
        quota_wait(ctx, job["id"], wait_scope, wait_s)
        return
    if kind is None:
        return  # queued / running / paused / cancelled: user-driven or ordinary, no alert
    stage = stage or job["stage"]
    if state == "completed" and job["scope_type"] == "book":
        return  # shared source stages done; the result-language edition continues automatically
    book = ctx.db.one("SELECT title FROM books WHERE id=?", (job["book_id"],)) or {"title": job["book_id"]}
    ed = ctx.db.one("SELECT target_language FROM editions WHERE id=?", (job["edition_id"] or "",))
    lang = f" [{ed['target_language']}]" if ed else ""
    sname = f"{stage} {STAGE_NAMES.get(stage, '')}" if stage else ""
    if state == "completed":
        title, msg, link = f"{book['title']}{lang} 오디오북 완성", "MP3·WebVTT 생성이 끝났습니다.", f"#/book/{job['book_id']}/audio"
    elif state == "waiting_review":
        title = f"{book['title']}{lang} – {sname} 확인 필요"
        msg = detail or REASON_TEXT.get(waiting_reason or "", "사용자 확인이 필요합니다")
        if waiting_reason in REASON_TEXT and detail and REASON_TEXT[waiting_reason] not in detail:
            msg = f"{REASON_TEXT[waiting_reason]} ({detail})"
        link = stage_link(job["book_id"], stage)
    elif state == "failed":
        title, msg, link = f"{book['title']}{lang} – {sname} 오류", detail or "작업이 실패했습니다", "#/jobs"
    elif state == "waiting_tts_language":
        title, msg, link = (f"{book['title']}{lang} – 음성 미지원 언어",
                            "번역(S5)까지 완료되었습니다. 이 언어는 설치된 음성 모델이 지원하지 않아 MP3는 만들지 않습니다.",
                            f"#/book/{job['book_id']}/editions")
    else:
        title = f"{book['title']}{lang} – {sname} 대기"
        msg, link = detail or state, "#/jobs"
    now = utcnow()
    key = f"{job['id']}:{state}:{waiting_reason}:{stage}"
    ctx.db.insert("notifications", {"book_id": job["book_id"], "edition_id": job["edition_id"], "job_id": job["id"],
                                    "stage": stage, "kind": kind, "title": title, "message": (msg or "")[:500],
                                    "link": link, "dedupe_key": key, "created_at": now, "updated_at": now})


def listing(ctx: Ctx, after_id: int = 0, limit: int = 50) -> dict:
    items = ctx.db.all("SELECT * FROM notifications WHERE id>? ORDER BY id DESC LIMIT ?", (after_id, limit))
    unread = ctx.db.scalar("SELECT COUNT(*) FROM notifications WHERE read_at IS NULL") or 0
    last = ctx.db.scalar("SELECT IFNULL(MAX(id),0) FROM notifications") or 0
    return {"items": items, "unread": unread, "last_id": last}


def mark_read(ctx: Ctx, ids: list[int] | None = None) -> int:
    with ctx.db.tx():
        if ids:
            q = ",".join("?" * len(ids))
            return ctx.db.execute(f"UPDATE notifications SET read_at=? WHERE read_at IS NULL AND id IN ({q})",
                                  (utcnow(), *ids)).rowcount
        return ctx.db.execute("UPDATE notifications SET read_at=? WHERE read_at IS NULL", (utcnow(),)).rowcount
