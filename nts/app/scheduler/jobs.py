"""Job rows, user controls, leases and unit checkpoints (§9.1, §9.3).

One job per scope: a *book job* for the shared source stages S0–S3 and an
*edition job* for the active result language (S4–S9). Unit-level checkpoints are
keyed by (scope_type, scope_id, stage, unit_id, input_hash, config_hash).
"""
from __future__ import annotations

import time

from app.context import Ctx
from app.domain.model import AUTO_RETRY_WAITS, BOOK_STAGES, EDITION_STAGES
from app.storage.db import jdump, jload, new_id, utcnow

GPU_STAGES = {"S6", "S8"}
ACTIVE_STATES = {"queued", "running"} | AUTO_RETRY_WAITS


def job_for(ctx: Ctx, book_id: str, edition_id: str | None = None) -> dict | None:
    if edition_id:
        return ctx.db.one("SELECT * FROM jobs WHERE book_id=? AND scope_type='edition' AND edition_id=?",
                          (book_id, edition_id))
    return ctx.db.one("SELECT * FROM jobs WHERE book_id=? AND scope_type='book'", (book_id,))


def ensure_job(ctx: Ctx, book_id: str, edition_id: str | None, stage: str, state: str = "queued",
               waiting_reason: str | None = None, *, force: bool = False) -> dict:
    """Create/re-point the scope's job to `stage`. A user pause/cancel is respected (only the stage pointer moves,
    so a later resume continues from the right place) unless `force` (explicit user activation)."""
    j = job_for(ctx, book_id, edition_id)
    now = utcnow()
    if j is not None:
        from app.processing.notify import resolve_open
        resolve_open(ctx, j["id"])  # the situation that raised an alert has moved on
    if j is not None and not force and j["state"] in ("paused", "cancelled") and state == "queued":
        with ctx.db.tx():
            ctx.db.update("jobs", {"id": j["id"]}, {"stage": stage, "updated_at": now, "next_retry_at": None,
                                                    "completed_units": None, "total_units": None,
                                                    "waiting_reason": None, "stage_started_at": now})
        ctx.log.progress("stage_waiting", book_id=book_id, edition_id=edition_id, stage_id=stage, job_id=j["id"],
                         state_from=j["state"], state_to=j["state"], message=f"{j['state']} kept; resumes at {stage}")
        return job_for(ctx, book_id, edition_id)
    with ctx.db.tx():
        if j is None:
            jid = new_id("job")
            ctx.db.insert("jobs", {"id": jid, "book_id": book_id, "edition_id": edition_id,
                                   "scope_type": "edition" if edition_id else "book", "stage": stage, "state": state,
                                   "waiting_reason": waiting_reason, "created_at": now, "updated_at": now,
                                   "stage_started_at": now})
        else:
            ctx.db.update("jobs", {"id": j["id"]}, {"stage": stage, "state": state, "waiting_reason": waiting_reason,
                                                    "updated_at": now, "next_retry_at": None, "lease_owner": None,
                                                    "lease_until": None, "stage_started_at": now,
                                                    "completed_units": None, "total_units": None})
    j2 = job_for(ctx, book_id, edition_id)
    ctx.log.progress("queued" if state == "queued" else "stage_waiting", book_id=book_id, edition_id=edition_id,
                     stage_id=stage, job_id=j2["id"], state_from=j["state"] if j else None, state_to=state,
                     waiting_reason=waiting_reason)
    return j2


def set_state(ctx: Ctx, job_id: str, state: str, *, waiting_reason: str | None = None, detail: str | None = None,
              next_retry_at: float | None = None, error_id: str | None = None, event: str | None = None,
              stage: str | None = None, wait_scope: str | None = None) -> None:
    j = ctx.db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
    now = utcnow()
    vals = {"state": state, "waiting_reason": waiting_reason, "detail": detail, "next_retry_at": next_retry_at,
            "updated_at": now, "pace_until": None}
    if state == "waiting_quota":  # a run of waits without progress starts here (cleared by progress)
        vals["wait_scope"] = wait_scope
        vals["wait_since"] = j.get("wait_since") or now
    elif state not in ("queued", "running"):  # the user / a review took over: the wait history ends
        vals["wait_scope"], vals["wait_since"] = None, None
    if error_id:
        vals["last_error_id"] = error_id
    if stage:
        vals["stage"] = stage
    with ctx.db.tx():
        ctx.db.update("jobs", {"id": job_id}, vals)
        from app.processing.notify import on_job_state
        on_job_state(ctx, j, state, waiting_reason, detail, stage or j["stage"], wait_scope=wait_scope,
                     wait_s=(next_retry_at - time.time()) if next_retry_at else None)
    ev = event or {"paused": "job_paused", "cancelled": "job_cancelled", "failed": "job_failed",
                   "completed": "job_completed", "queued": "stage_resumed"}.get(state, "stage_waiting")
    ctx.log.progress(ev, book_id=j["book_id"], edition_id=j["edition_id"], stage_id=stage or j["stage"], job_id=job_id,
                     state_from=j["state"], state_to=state, waiting_reason=waiting_reason,
                     next_retry_at=_iso(next_retry_at), error_id=error_id, message=detail)


def _iso(ts: float | None) -> str | None:
    if not ts:
        return None
    import datetime as dt
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat(timespec="seconds")


# ------------------------------------------------------------ user controls
def book_jobs(ctx: Ctx, book_id: str) -> list[dict]:
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    out = []
    bj = job_for(ctx, book_id)
    if bj:
        out.append(bj)
    if book and book["active_edition_id"]:
        ej = job_for(ctx, book_id, book["active_edition_id"])
        if ej:
            out.append(ej)
    return out


def _mark_pending(ctx: Ctx, job: dict, action: str | None) -> None:
    """A pause/cancel asked while a worker still holds the job takes effect when its current unit ends:
    remember the request so the screens can show "일시정지 요청됨" until the worker lets go (release())."""
    live = bool(job.get("lease_owner")) and (job.get("lease_until") or 0) > time.time()
    with ctx.db.tx():
        ctx.db.execute("UPDATE jobs SET pending_action=?, pending_at=? WHERE id=?",
                       (action if (action and live) else None, utcnow() if (action and live) else None, job["id"]))


def pause_book(ctx: Ctx, book_id: str) -> int:
    n = 0
    for j in book_jobs(ctx, book_id):
        if j["state"] in ACTIVE_STATES or j["state"] == "waiting_review":
            set_state(ctx, j["id"], "paused", detail="paused by user (current unit finishes first)",
                      waiting_reason=j["waiting_reason"] if j["state"] == "waiting_review" else None)
            _mark_pending(ctx, j, "pause")
            n += 1
    return n


def cancel_book(ctx: Ctx, book_id: str) -> int:
    n = 0
    for j in book_jobs(ctx, book_id):
        if j["state"] not in ("completed", "cancelled"):
            set_state(ctx, j["id"], "cancelled", detail="cancelled by user (files kept)")
            _mark_pending(ctx, j, "cancel")
            n += 1
    return n


def resume_book(ctx: Ctx, book_id: str) -> int:
    """Resume paused/cancelled/failed jobs from the last checkpoint. Review waits are restored, not bypassed."""
    n = 0
    for j in book_jobs(ctx, book_id):
        if j["state"] in ("paused", "cancelled", "failed") or j["state"] in AUTO_RETRY_WAITS:
            if j["waiting_reason"] and j["waiting_reason"].startswith("waiting_") and \
                    j["waiting_reason"] not in AUTO_RETRY_WAITS and j["state"] == "paused":
                set_state(ctx, j["id"], "waiting_review", waiting_reason=j["waiting_reason"],
                          detail="resumed into pending review", event="stage_resumed")
            else:
                with ctx.db.tx():  # a user retry also starts a fresh count of worker deaths (TASK-065)
                    ctx.db.update("jobs", {"id": j["id"]}, {"attempts": 0, "crash_info": None})
                set_state(ctx, j["id"], "queued", detail="resumed by user", event="stage_resumed")
            _mark_pending(ctx, j, None)
            n += 1
    return n


def start_book(ctx: Ctx, book_id: str) -> int:
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    if not book:
        return 0
    js = book_jobs(ctx, book_id)
    if not js:
        ensure_job(ctx, book_id, None, "S0", force=True)
        return 1
    return resume_book(ctx, book_id)


def move_priority(ctx: Ctx, book_id: str, direction: str) -> None:
    books = ctx.db.all("SELECT id, priority FROM books WHERE deleted=0 ORDER BY priority, created_at")
    ids = [b["id"] for b in books]
    if book_id not in ids:
        return
    i = ids.index(book_id)
    j = i - 1 if direction == "up" else i + 1
    if 0 <= j < len(ids):
        ids[i], ids[j] = ids[j], ids[i]
    with ctx.db.tx():
        for p, bid in enumerate(ids, start=1):
            ctx.db.update("books", {"id": bid}, {"priority": p})
    ctx.log.app("priority_changed", book_id=book_id, message=f"moved {direction}")


# ------------------------------------------------------------------ leases
def role_stages(role: str) -> set[str]:
    allst = set(BOOK_STAGES) | set(EDITION_STAGES)
    if role in ("gpu", "tts"):  # "tts" = same S6/S8 work on a CPU-only host
        return set(GPU_STAGES)
    if role == "text":
        return allst - GPU_STAGES
    return allst


def claim_next(ctx: Ctx, worker_id: str, role: str, lease_s: int) -> dict | None:
    now = time.time()
    stages = sorted(role_stages(role))
    qs = ",".join("?" for _ in stages)
    waits = sorted(AUTO_RETRY_WAITS)
    wq = ",".join("?" for _ in waits)
    candidates = ctx.db.all(
        f"""SELECT j.* FROM jobs j JOIN books b ON b.id=j.book_id
            LEFT JOIN editions e ON e.id=j.edition_id
            WHERE b.deleted=0 AND j.stage IN ({qs})
              AND (j.scope_type='book' OR (e.status='active' AND b.active_edition_id=j.edition_id))
              AND ((j.state IN ('queued','running') AND IFNULL(j.next_retry_at,0) <= ?)
                   OR (j.state IN ({wq}) AND IFNULL(j.next_retry_at,0) <= ?))
              AND (j.lease_until IS NULL OR j.lease_until < ?)
            ORDER BY b.priority ASC, j.scope_type ASC, j.created_at ASC LIMIT 20""",
        (*stages, now, *waits, now, now))
    for c in candidates:
        with ctx.db.tx():
            cur = ctx.db.execute(
                "UPDATE jobs SET lease_owner=?, lease_until=?, heartbeat_at=?, "
                "state=CASE WHEN state IN ('paused','cancelled','failed','completed','waiting_review') THEN state "
                "ELSE 'running' END "
                "WHERE id=? AND (lease_until IS NULL OR lease_until < ?)",
                (worker_id, now + lease_s, utcnow(), c["id"], now))
        if cur.rowcount == 1:
            return ctx.db.one("SELECT * FROM jobs WHERE id=?", (c["id"],))
    return None


def renew_lease(ctx: Ctx, job_id: str, worker_id: str, lease_s: int) -> None:
    with ctx.db.tx():
        ctx.db.execute("UPDATE jobs SET lease_until=?, heartbeat_at=? WHERE id=? AND lease_owner=?",
                       (time.time() + lease_s, utcnow(), job_id, worker_id))


def release(ctx: Ctx, job_id: str, worker_id: str) -> None:
    with ctx.db.tx():
        ctx.db.execute("UPDATE jobs SET lease_owner=NULL, lease_until=NULL WHERE id=? AND lease_owner=?",
                       (job_id, worker_id))
        # a pause/cancel asked during the unit has now taken effect (separate statement: the change trigger
        # fires only when there was a request to clear)
        ctx.db.execute("UPDATE jobs SET pending_action=NULL, pending_at=NULL WHERE id=? AND pending_action IS NOT NULL",
                       (job_id,))


# ------------------------------------------------------------- unit cache
def unit_get(ctx: Ctx, scope_type: str, scope_id: str, stage: str, unit_id: str, input_hash: str,
             config_hash: str) -> dict | None:
    return ctx.db.one("SELECT * FROM job_units WHERE scope_type=? AND scope_id=? AND stage=? AND unit_id=? "
                      "AND input_hash=? AND config_hash=?", (scope_type, scope_id, stage, unit_id, input_hash, config_hash))


def unit_done(ctx: Ctx, scope_type: str, scope_id: str, stage: str, unit_id: str, input_hash: str,
              config_hash: str, result_path: str | None, result_sha256: str | None) -> None:
    with ctx.db.tx():
        ctx.db.execute(
            "INSERT INTO job_units(scope_type,scope_id,stage,unit_id,input_hash,config_hash,status,result_path,"
            "result_sha256,attempts,updated_at) VALUES(?,?,?,?,?,?,'done',?,?,1,?) "
            "ON CONFLICT(scope_type,scope_id,stage,unit_id,input_hash,config_hash) DO UPDATE SET status='done', "
            "result_path=excluded.result_path, result_sha256=excluded.result_sha256, updated_at=excluded.updated_at",
            (scope_type, scope_id, stage, unit_id, input_hash, config_hash, result_path, result_sha256, utcnow()))


def unit_failed(ctx: Ctx, scope_type: str, scope_id: str, stage: str, unit_id: str, input_hash: str,
                config_hash: str, error: str) -> int:
    with ctx.db.tx():
        ctx.db.execute(
            "INSERT INTO job_units(scope_type,scope_id,stage,unit_id,input_hash,config_hash,status,attempts,last_error,"
            "updated_at) VALUES(?,?,?,?,?,?,'failed',1,?,?) "
            "ON CONFLICT(scope_type,scope_id,stage,unit_id,input_hash,config_hash) DO UPDATE SET status='failed', "
            "attempts=attempts+1, last_error=excluded.last_error, updated_at=excluded.updated_at",
            (scope_type, scope_id, stage, unit_id, input_hash, config_hash, error[:1000], utcnow()))
    return int(ctx.db.scalar("SELECT attempts FROM job_units WHERE scope_type=? AND scope_id=? AND stage=? AND unit_id=? "
                             "AND input_hash=? AND config_hash=?",
                             (scope_type, scope_id, stage, unit_id, input_hash, config_hash)) or 1)


def load_unit_result(ctx: Ctx, unit: dict):
    """Load a cached unit result, verifying the file hash (DB/file reconciliation)."""
    if not unit or unit["status"] != "done" or not unit["result_path"]:
        return None
    if not ctx.files.exists(unit["result_path"]):
        return None
    if unit["result_sha256"] and ctx.files.sha256(unit["result_path"]) != unit["result_sha256"]:
        return None
    return jload(ctx.files.read_text(unit["result_path"]))


def save_unit_result(ctx: Ctx, scope_type: str, scope_id: str, stage: str, unit_id: str, input_hash: str,
                     config_hash: str, rel_path: str, data) -> None:
    sha, _ = ctx.files.atomic_write_text(rel_path, jdump(data))
    unit_done(ctx, scope_type, scope_id, stage, unit_id, input_hash, config_hash, rel_path, sha)
