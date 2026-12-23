"""Re-run any stage S0–S9 as a new version (§1.2, §10.4).

A re-run never deletes anything: committed snapshots of the re-run stage and of every later stage stay as
(superseded) versions, inactive editions are untouched, product decisions (S1 review, S3 overrides, S5 edits, S7
approvals) keep applying where their inputs still match. Mechanics:

* a per-stage *re-run counter* (book settings for S0–S3, edition settings for S4–S9) is part of that stage's
  input/cache key, so the stage really runs again (Groq/Qwen are called again for S2/S4/S6/S8) instead of
  returning the cached result;
* the scope's job pointer moves back to the stage; every later stage sees a new upstream snapshot and is
  re-derived in order (stale until then). S0–S3 re-runs continue into the active edition's S4–S9; S4–S9 re-runs
  touch only that edition;
* review gates are kept (S1/S3/S5 items, S7 approval): the chain stops there as usual;
* while a worker holds the book's job lease the request is stored and applied by the worker right after the
  current unit (safe unit boundary).
* S2 only, option `reset_registry` ("인물·임시 엔티티 목록 초기화", TASK-078/089/090): every registry entry but the
  narrator/system – user-edited / user-made / voiced ones included (TASK-090) – is hidden (archived, restorable –
  registry_reset) and the user speaker saves are archived in the same batch and cleared (TASK-089) when the request
  is applied, so the new S2 does not continue the old list. The plan carries a preview (what is hidden, how many of
  those the user edited/made/voiced, what is kept); the option is stored in the request's plan and applied at the
  same safe boundary.
"""
from __future__ import annotations

import time

from app.context import Ctx
from app.domain.model import BOOK_STAGES, EDITION_STAGES, STAGE_NAMES
from app.processing.snapshots import review_event
from app.scheduler import jobs as J
from app.scheduler.steps import GateError
from app.storage.db import jdump, jload, new_id, utcnow


def nonce(scope: dict | None, stage: str) -> int:
    if not scope:
        return 0
    return int(((jload(scope.get("settings_json"), {}) or {}).get("rerun") or {}).get(stage, 0))


def _note(stage: str, origin: str, identity: bool) -> tuple[str, bool, bool]:
    """(what happens, calls Groq, uses GPU) for `stage` when the re-run starts at `origin`."""
    first = stage == origin
    if stage == "S0":
        return "가져오기 정보로 새 S0 버전 확정(모호하면 확인 요청)", False, False
    if stage == "S1":
        return "규칙 전처리를 처음부터 다시 실행(새 분할 규칙 적용) → 확인 항목이 있으면 멈춤", False, False
    if stage == "S2":
        return ("Groq 원문 화자 분석 전체 재호출 + 전권 통합 재검증" if first else
                "바뀐 청크만 Groq 재호출(같은 청크는 캐시 재사용) + 전권 통합 재검증"), True, False
    if stage == "S3":
        return "화자 검토 항목 재생성(사용자 확정값 유지) → 미확정이 있으면 멈춤", False, False
    if stage == "S4":
        if identity:
            return "같은 언어 – 번역 호출 없이 원문 전이", False, False
        return ("Groq 번역 전체 재호출" if first else "바뀐 청크만 Groq 재번역(같은 청크는 캐시 재사용)"), True, False
    if stage == "S5":
        return "번역·전이 검토 재생성(같은 문장의 수정·승인은 이어받음) → 위험 항목이 있으면 멈춤", False, False
    if stage == "S6":
        return ("모든 캐릭터 목소리 샘플 새로 생성 → S7에서 다시 승인 필요" if first else
                "프로필이 바뀐 캐릭터만 새 샘플"), False, True
    if stage == "S7":
        return "현재 승인 음성으로 새 승인 스냅샷(빠진 음성은 승인 대기)", False, False
    if stage == "S8":
        return ("전체 문장 TTS 재합성" if first else "바뀐 문장만 TTS 재합성(같은 문장·음성은 재사용)"), False, True
    return ("MP3·WebVTT 전부 다시 인코딩" if first else "바뀐 파트만 다시 인코딩"), False, False


def plan(ctx: Ctx, book_id: str, stage: str) -> dict:
    book = ctx.db.one("SELECT * FROM books WHERE id=? AND deleted=0", (book_id,))
    if not book:
        raise KeyError(book_id)
    if stage not in BOOK_STAGES + EDITION_STAGES:
        raise ValueError("unknown stage")
    ed = ctx.db.one("SELECT * FROM editions WHERE id=? AND status='active'", (book["active_edition_id"] or "",))
    warnings = []
    if stage in EDITION_STAGES:
        if not ed:
            raise GateError("활성 언어판이 없습니다 (S3 확정 후 생성됩니다)")
        from app.processing.s3_review import source_ready
        ok, why = source_ready(ctx, book)
        if not ok:
            raise GateError(f"{stage} 재실행 불가: {why}")
        stages = EDITION_STAGES[EDITION_STAGES.index(stage):]
        if stage in ("S8", "S9") and not ed["s7_snapshot_id"]:
            warnings.append("음성 승인(S7)이 아직 없어 S8은 승인 후 진행됩니다")
    else:
        if stage != "S0" and not book["import_confirmed"]:
            raise GateError("S0 가져오기 확정 전에는 재실행할 수 없습니다")
        stages = BOOK_STAGES[BOOK_STAGES.index(stage):] + (EDITION_STAGES if ed else [])
    affected = []
    for st in stages:
        note, groq, gpu = _note(st, stage, bool(ed and ed["identity"]))
        purpose = {"S2": "analysis", "S4": "translation"}.get(st)
        if purpose and ctx.settings.text_kind(ctx.settings.text_provider(purpose)) == "cloudflare":
            note = note.replace("Groq", "Cloudflare")
        affected.append({"stage": st, "name": STAGE_NAMES[st], "note": note, "groq": groq, "gpu": gpu})
    busy = _busy_jobs(ctx, book_id)
    if busy:
        warnings.append("지금 처리 중인 단위가 끝난 뒤(안전한 지점에서) 재실행됩니다")
    if stage in BOOK_STAGES and ed:
        warnings.append(f"결과 언어 {ed['target_language']}의 S4~S9는 원문 단계가 끝나면 순서대로 다시 진행됩니다")
    if stage in ("S0", "S1"):
        warnings.append("문장 분할이 바뀌면 이전 S3 화자 확정값은 같은 문장(내용 해시가 같은 구간)에만 이어서 적용됩니다")
    extra = {}
    if stage == "S2":
        from app.processing.registry_reset import preview
        extra["registry_reset"] = preview(ctx, book_id)
    return {**extra, "book_id": book_id, "edition_id": ed["id"] if (ed and (stage in EDITION_STAGES or stages[-1] == "S9")) else None,
            "stage": stage, "name": STAGE_NAMES[stage], "affected": affected,
            "groq_calls": any(a["groq"] for a in affected), "gpu": any(a["gpu"] for a in affected),
            "deferred": bool(busy), "warnings": warnings,
            "preserved": "기존 확정 스냅샷·검토 이력·다른 언어판 결과는 삭제하지 않고 이전 버전으로 보존됩니다"}


def _busy_jobs(ctx: Ctx, book_id: str) -> list[dict]:
    now = time.time()
    return [j for j in ctx.db.all("SELECT * FROM jobs WHERE book_id=? AND lease_owner IS NOT NULL", (book_id,))
            if (j["lease_until"] or 0) > now]


def request(ctx: Ctx, book_id: str, stage: str, actor: str = "user", reset_registry: bool = False) -> dict:
    if reset_registry and stage != "S2":
        raise ValueError("reset_registry is only available for an S2 re-run")
    p = plan(ctx, book_id, stage)
    p["reset_registry"] = bool(reset_registry)
    rid = new_id("rr")
    with ctx.db.tx():
        ctx.db.execute("UPDATE rerun_requests SET status='replaced', applied_at=? WHERE book_id=? AND status='pending'",
                       (utcnow(), book_id))
        ctx.db.insert("rerun_requests", {"id": rid, "book_id": book_id, "edition_id": p["edition_id"], "stage": stage,
                                         "status": "pending", "plan": jdump(p), "requested_at": utcnow(), "note": actor})
    ctx.log.app("rerun_requested", book_id=book_id, edition_id=p["edition_id"], stage_id=stage,
                message=f"{stage} 다시 진행 요청 – 영향: {', '.join(a['stage'] for a in p['affected'])}"
                        + (" · 인물 목록 초기화(예전 화자 저장 포함)" if reset_registry else ""),
                deferred=p["deferred"], groq_calls=p["groq_calls"])
    applied = False
    if not p["deferred"]:
        applied = apply(ctx, rid)
    return {"request_id": rid, "plan": p, "applied": applied}


def apply_pending(ctx: Ctx, book_id: str | None = None) -> int:
    """Apply stored requests whose book has no running unit (called by workers after each unit)."""
    q = "SELECT * FROM rerun_requests WHERE status='pending'" + (" AND book_id=?" if book_id else "") + \
        " ORDER BY requested_at"
    n = 0
    for r in ctx.db.all(q, (book_id,) if book_id else ()):
        if not _busy_jobs(ctx, r["book_id"]):
            n += 1 if apply(ctx, r["id"]) else 0
    return n


def _bump(ctx: Ctx, table: str, row_id: str, stage: str) -> int:
    row = ctx.db.one(f"SELECT settings_json FROM {table} WHERE id=?", (row_id,))
    st = jload(row["settings_json"], {}) or {}
    rr = dict(st.get("rerun") or {})
    rr[stage] = int(rr.get(stage, 0)) + 1
    st["rerun"] = rr
    ctx.db.update(table, {"id": row_id}, {"settings_json": jdump(st), "updated_at": utcnow()})
    return rr[stage]


def apply(ctx: Ctx, request_id: str) -> bool:
    req = ctx.db.one("SELECT * FROM rerun_requests WHERE id=?", (request_id,))
    if not req or req["status"] != "pending":
        return False
    stage = req["stage"]
    opts = jload(req["plan"], {}) or {}
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (req["book_id"],))
    ed = ctx.db.one("SELECT * FROM editions WHERE id=? AND status='active'", (book["active_edition_id"] or "",))
    with ctx.db.tx():
        if stage in BOOK_STAGES:
            n = _bump(ctx, "books", book["id"], stage)
            for col in ("s1_draft_id", "s2_draft_id"):
                if book[col] and BOOK_STAGES.index(stage) <= BOOK_STAGES.index("S1" if col == "s1_draft_id" else "S2"):
                    ctx.db.execute("UPDATE stage_snapshots SET status='superseded' WHERE id=? AND status='draft'",
                                   (book[col],))
                    ctx.db.update("books", {"id": book["id"]}, {col: None})
            if stage == "S0":
                ctx.db.update("books", {"id": book["id"]}, {"import_confirmed": 0})
        else:
            n = _bump(ctx, "editions", ed["id"], stage)
        ctx.db.update("rerun_requests", {"id": request_id}, {"status": "applied", "applied_at": utcnow()})
        review_event(ctx, book_id=book["id"], edition_id=ed["id"] if (ed and stage in EDITION_STAGES) else None,
                     stage=stage, action="rerun", item_type="stage", item_id=stage,
                     after={"rerun": n, **({"reset_registry": True} if opts.get("reset_registry") else {})}, actor="user")
    reset = None
    if stage == "S2" and opts.get("reset_registry"):
        from app.processing.registry_reset import reset_for_rerun
        # re-evaluated now (state may have changed since); TASK-089: the user speaker saves are archived + cleared too
        reset = reset_for_rerun(ctx, book["id"], request_id)
    if stage in BOOK_STAGES:
        if stage == "S3":
            from app.processing.s3_review import build_review_items
            if book["s2_snapshot_id"]:
                build_review_items(ctx, book["id"])
        J.ensure_job(ctx, book["id"], None, stage, force=True)
        if ed:
            ej = J.job_for(ctx, book["id"], ed["id"])
            if ej and ej["state"] not in ("paused", "cancelled"):
                J.set_state(ctx, ej["id"], "waiting_review", waiting_reason="waiting_upstream", stage="S4",
                            detail=f"원문 {stage} 다시 진행 중 – 원문 단계가 확정되면 S4부터 순서대로 다시 진행")
    else:
        J.ensure_job(ctx, book["id"], ed["id"], stage, force=True)
    ctx.log.progress("stage_rerun", book_id=book["id"], edition_id=ed["id"] if ed else None, stage_id=stage,
                     message=f"{stage} 새 버전으로 다시 진행 (rerun #{n}); 이후 단계는 stale → 순서대로 재진행")
    ctx.log.app("rerun_applied", book_id=book["id"], edition_id=ed["id"] if ed else None, stage_id=stage,
                message=f"{stage} rerun #{n} applied" + (f" – registry reset: {reset['archived']} hidden, "
                                                           f"{reset['kept']} kept, {reset['overrides_cleared']} speaker saves archived+cleared"
                                                           if reset else ""))
    return True


def pending_for(ctx: Ctx, book_id: str) -> dict | None:
    r = ctx.db.one("SELECT * FROM rerun_requests WHERE book_id=? AND status='pending' ORDER BY requested_at DESC LIMIT 1",
                   (book_id,))
    return {**r, "plan": jload(r["plan"], {})} if r else None
