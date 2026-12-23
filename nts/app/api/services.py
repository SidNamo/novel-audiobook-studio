"""Application services used by the HTTP API (thin orchestration over processing modules)."""
from __future__ import annotations

from app.context import Ctx
from app.domain import languages
from app.domain.model import STAGE_NAMES
from app.processing import s0_import
from app.processing.snapshots import commit_snapshot, create_snapshot, review_event
from app.processing.waits import transient_failure, wait_info
from app.scheduler import jobs as J
from app.scheduler.steps import GateError
from app.storage.db import jdump, jload, utcnow


# ---------------------------------------------------------------- S0
def confirm_import(ctx: Ctx, book_id: str, *, volume_order: list[str] | None = None,
                   encodings: dict[str, str] | None = None, source_language: str | None = None,
                   actor: str = "user", queue_next: bool = True) -> dict:
    """User confirms S0: volume order, encodings (re-decode on change) and source language (manual override)."""
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    if not book:
        raise KeyError(book_id)
    if book["import_confirmed"] and (book["s1_snapshot_id"] or book["s1_draft_id"]):
        raise GateError("S0 cannot be changed after S1 started (use 'S0 다시 진행' to create a new S0 version)")
    vols = ctx.db.all("SELECT * FROM volumes WHERE book_id=? ORDER BY ordinal", (book_id,))
    if any(v["decoded_path"] is None for v in vols):
        raise GateError("S0 analysis has not finished yet")
    ids = [v["id"] for v in vols]
    if volume_order:
        if sorted(volume_order) != sorted(ids):
            raise ValueError("volume_order must list every volume exactly once")
        with ctx.db.tx():
            for i, vid in enumerate(volume_order, start=1):
                ctx.db.update("volumes", {"id": vid}, {"ordinal": i})
            review_event(ctx, book_id=book_id, stage="S0", action="reorder_volumes", item_type="volumes",
                         before=ids, after=volume_order)
    for vid, enc in (encodings or {}).items():
        v = ctx.db.one("SELECT * FROM volumes WHERE id=? AND book_id=?", (vid, book_id))
        if not v:
            raise ValueError(f"unknown volume {vid}")
        if enc and enc != v["encoding"]:
            import codecs
            codecs.lookup(enc)
            s0_import.analyze_volume(ctx, v, encoding_override=enc)
            with ctx.db.tx():
                review_event(ctx, book_id=book_id, stage="S0", action="set_encoding", item_type="volume", item_id=vid,
                             before={"encoding": v["encoding"]}, after={"encoding": enc})
    if encodings:
        agg = s0_import.aggregate_book_language(ctx.db.all("SELECT * FROM volumes WHERE book_id=?", (book_id,)))
        with ctx.db.tx():
            upd = {"source_language_detail": jdump(agg)}
            if not book["source_language_manual"]:
                upd.update({"source_language": agg["language"], "source_language_confidence": agg["confidence"]})
            ctx.db.update("books", {"id": book_id}, upd)
    if source_language:
        tag = languages.normalize_tag(source_language)
        with ctx.db.tx():
            ctx.db.update("books", {"id": book_id}, {"source_language": tag, "source_language_manual": 1})
            review_event(ctx, book_id=book_id, stage="S0", action="set_source_language", item_type="book",
                         item_id=book_id, before={"source_language": book["source_language"]}, after={"source_language": tag})
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    if not book["source_language"] or book["source_language"] == "und":
        raise ValueError("source language could not be detected – please set it manually")
    vols = ctx.db.all("SELECT * FROM volumes WHERE book_id=? ORDER BY ordinal", (book_id,))
    snap = create_snapshot(ctx, book_id=book_id, stage="S0",
                           inputs={"original_sha256": book["original_sha256"],
                                   "volumes": [[v["id"], v["sha256"], v["encoding"], v["ordinal"]] for v in vols]},
                           provider="local", config={"source_language": book["source_language"]})
    _write_s0_manifest(ctx, book, snap, vols)
    commit_snapshot(ctx, snap["id"], stats={"volumes": len(vols), "source_language": book["source_language"]})
    with ctx.db.tx():
        ctx.db.update("books", {"id": book_id}, {"import_confirmed": 1, "updated_at": utcnow()})
        review_event(ctx, book_id=book_id, stage="S0", action="confirm_import", item_type="book", item_id=book_id,
                     after={"volumes": [v["id"] for v in vols], "source_language": book["source_language"]},
                     actor=actor)
    # a confirmed import is a target-language-agnostic edition request: identity flag depends on source
    from app.processing.editions import ensure_active_edition
    ed = ensure_active_edition(ctx, book_id)
    with ctx.db.tx():
        ctx.db.update("editions", {"id": ed["id"]}, {"identity": 1 if languages.same_language(
            book["source_language"], ed["target_language"]) else 0})
    if queue_next:
        J.ensure_job(ctx, book_id, None, "S1")  # keeps a user pause/cancel, only moves the stage pointer
    return ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))


def _write_s0_manifest(ctx: Ctx, book: dict, snap: dict, vols: list[dict]) -> None:
    from app.processing.snapshots import register_artifact
    out = f"{ctx.files.book_dir(book['id'])}/import/{snap['id']}"
    summary = s0_import.s0_summary(ctx, book["id"])
    sha, size = ctx.files.atomic_write_json(f"{out}/import_summary.json", summary)
    manifest = {"book_id": book["id"], "stage": "S0", "snapshot_id": snap["id"], "original_sha256": book["original_sha256"],
                "volumes": [{"id": v["id"], "ordinal": v["ordinal"], "name": v["original_name"], "sha256": v["sha256"],
                             "encoding": v["encoding"], "language": v["detected_language"]} for v in vols],
                "files": [{"path": "import_summary.json", "sha256": sha, "size": size}]}
    msha, msize = ctx.files.atomic_write_json(f"{out}/manifest.json", manifest)
    register_artifact(ctx, book_id=book["id"], stage="S0", rel_path=f"{out}/import_summary.json", kind="summary",
                      sha256=sha, size=size, snapshot_id=snap["id"])
    register_artifact(ctx, book_id=book["id"], stage="S0", rel_path=f"{out}/manifest.json", kind="manifest",
                      sha256=msha, size=msize, snapshot_id=snap["id"])


# ------------------------------------------------------------- job control state
_RUN_STATES = {"queued", "running", "waiting_review", "waiting_quota", "waiting_resource", "waiting_storage",
               "waiting_credential", "waiting_tts_language"}


def control_info(ctx: Ctx, job: dict | None) -> dict:
    """What the job control toggle shows: the pressed mode (run / pause / cancel, or done / failed / none), a
    pause/cancel the worker has not applied yet (`pending`: it finishes the current unit first), and the queue
    position of a queued job."""
    import time as _t
    if not job:
        return {"mode": "none", "pending": None, "lease_active": False, "queue_pos": None}
    st = job["state"]
    mode = ("run" if st in _RUN_STATES else "pause" if st == "paused" else "cancel" if st == "cancelled"
            else "done" if st == "completed" else "failed" if st == "failed" else "none")
    if mode == "run" and crash_stopped(job):  # stopped after repeated worker deaths: ▶ 진행 retries
        mode = "failed"
    live = bool(job.get("lease_owner")) and (job.get("lease_until") or 0) > _t.time()
    pending = job.get("pending_action") if live and job.get("pending_action") in ("pause", "cancel") else None
    pos = None
    if st == "queued":
        rows = ctx.db.all("SELECT j.id FROM jobs j JOIN books b ON b.id=j.book_id WHERE b.deleted=0 AND "
                          "j.state IN ('queued','running') ORDER BY CASE j.state WHEN 'running' THEN 0 ELSE 1 END, "
                          "b.priority, j.scope_type, j.created_at")
        ids = [r["id"] for r in rows]
        pos = ids.index(job["id"]) + 1 if job["id"] in ids else None
    return {"mode": mode, "pending": pending, "lease_active": live, "queue_pos": pos}


def crash_stopped(job: dict | None) -> bool:
    if not job or job.get("state") != "waiting_resource" or not job.get("crash_info"):
        return False
    from app.storage.db import jload
    return bool((jload(job["crash_info"], {}) or {}).get("stopped"))


def activity_view(job: dict | None) -> dict | None:
    """The running TTS unit as the screens show it (jobs.activity, TASK-065) plus ages computed on the server
    (`*_age_s`), so a browser with a wrong clock still shows the right elapsed times / '응답 없음'."""
    if not job or not job.get("activity"):
        return None
    import datetime as _dt

    from app.storage.db import jload
    a = jload(job["activity"], {}) or {}
    if a.get("stage") != job.get("stage"):
        return None
    now = _dt.datetime.now(_dt.timezone.utc)

    def age(iso):
        try:
            return max(0.0, (now - _dt.datetime.fromisoformat(iso)).total_seconds()) if iso else None
        except (TypeError, ValueError):
            return None
    a["since_age_s"] = age(a.get("since"))
    a["alive_age_s"] = age(a.get("alive_at"))
    a["updated_age_s"] = age(a.get("updated_at"))
    if isinstance(a.get("seg"), dict):
        a["seg"]["age_s"] = age(a["seg"].get("started_at"))
    if a.get("load_started_at"):
        a["load_s"] = round((age(a["load_started_at"]) or 0) - (a["since_age_s"] or 0), 1)
    if a.get("eta_at"):
        try:
            a["eta_in_s"] = max(0.0, (_dt.datetime.fromisoformat(a["eta_at"]) - now).total_seconds())
        except (TypeError, ValueError):
            a["eta_in_s"] = None
    a["stale_after_s"] = 150  # the lease thread refreshes alive_at every LEASE_SECONDS/4 (30 s by default)
    for k in ("worker_id", "book_id", "edition_id", "job_id"):
        a.pop(k, None)
    return a


def current_view(ctx: Ctx, job: dict | None) -> dict:
    """The job fields every job-control/status display uses (book summary `current`, job list rows)."""
    keys = ("id", "edition_id", "stage", "state", "waiting_reason", "completed_units", "total_units", "unit_type", "eta_at", "detail",
            "last_error_id", "last_completed_unit_id", "updated_at")
    out = {k: (job[k] if job else None) for k in keys}
    out["wait"] = wait_info(job)
    out["control"] = control_info(ctx, job)
    out["activity"] = activity_view(job)
    out["crash_stop"] = crash_stopped(job)
    out["transient_failed"] = transient_failure(job)    # TASK-084: [▶ 진행] continues
    if job and job["stage"]:
        from app.processing.notify import stage_link
        out["link"] = stage_link(job["book_id"], job["stage"])
    return out


# ------------------------------------------------------------- overview
def stage_overview(ctx: Ctx, book: dict) -> list[dict]:
    """Per-stage status for the book (shared S0–S3) and its active edition (S4–S9)."""
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (book["active_edition_id"] or "",))
    bj = J.job_for(ctx, book["id"])
    ej = J.job_for(ctx, book["id"], ed["id"]) if ed else None
    out = []
    for st, name in STAGE_NAMES.items():
        scope = ed if st in ("S4", "S5", "S6", "S7", "S8", "S9") else book
        col = f"{st.lower()}_snapshot_id"
        sid = scope.get(col) if scope else None
        snap = ctx.db.one("SELECT id, version, status, committed_at, stats_json FROM stage_snapshots WHERE id=?",
                          (sid or "",))
        draft = ctx.db.one("SELECT id, version FROM stage_snapshots WHERE book_id=? AND IFNULL(edition_id,'')=? AND stage=? "
                           "AND status='draft' ORDER BY version DESC LIMIT 1",
                           (book["id"], ed["id"] if (ed and st >= "S4") else "", st))
        job = ej if st >= "S4" else bj
        active = job and job["stage"] == st and job["state"] not in ("completed",)
        out.append({"stage": st, "name": name, "committed": snap, "draft": draft,
                    "job_state": job["state"] if active else None,
                    "waiting_reason": job["waiting_reason"] if active else None,
                    "completed_units": job["completed_units"] if active else None,
                    "total_units": job["total_units"] if active else None,
                    "unit_type": job["unit_type"] if active else None,
                    "eta_at": job["eta_at"] if active else None, "detail": job["detail"] if active else None,
                    "wait": wait_info(job) if active else None,
                    "activity": activity_view(job) if active else None})
    return out


def book_summary(ctx: Ctx, book: dict) -> dict:
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (book["active_edition_id"] or "",))
    bj = J.job_for(ctx, book["id"])
    ej = J.job_for(ctx, book["id"], ed["id"]) if ed else None
    current = ej if (ej and bj and bj["state"] == "completed") else (bj or ej)
    vols = ctx.db.scalar("SELECT COUNT(*) FROM volumes WHERE book_id=?", (book["id"],))
    return {
        "id": book["id"], "title": book["title"], "priority": book["priority"], "upload_kind": book["upload_kind"],
        "volumes": vols, "source_language": book["source_language"],
        "source_language_name": languages.display_name(book["source_language"]),
        "source_language_confidence": book["source_language_confidence"],
        "target_language": ed["target_language"] if ed else book["requested_target_language"],
        "target_language_name": languages.display_name(ed["target_language"] if ed else book["requested_target_language"]),
        "style": ed["style"] if ed else book["requested_style"], "active_edition_id": book["active_edition_id"],
        "uploaded_at": book["uploaded_at"], "original_sha256": book["original_sha256"],
        "book_job": bj, "edition_job": ej,
        "current": current_view(ctx, current),
        "translation_completed": bool(ed and ed["translation_completed"]),
        "audiobook_completed": bool(ed and ed["s9_snapshot_id"] and ej and ej["state"] == "completed"),
        "editions": ctx.db.all("SELECT id, target_language, style, status, translation_completed, s5_snapshot_id, "
                               "s9_snapshot_id FROM editions WHERE book_id=? AND status!='deleted'", (book["id"],)),
    }


# ------------------------------------------------------- progress / to-do
USER_STEP = {
    "S0": "권 순서·인코딩·원문 언어 확인 (모호할 때만, 아니면 자동)",
    "S1": "교정 제안·보호 문자열 확인 → [S1 전권 확정] (확인할 항목이 없으면 자동)",
    "S2": "자동 – AI(Groq/Cloudflare) 원문 화자 분석",
    "S3": "미확정 화자 지정 → [원문 화자 검토 전권 확정] (항목이 없으면 자동)",
    "S4": "자동 – AI(Groq/Cloudflare) 번역·화자 정보 전이 (같은 언어면 번역 생략)",
    "S5": "번역 위험 항목 확인 → [번역·전이 전권 확정] (항목이 없으면 자동)",
    "S6": "자동 – 캐릭터 목소리 샘플 생성",
    "S7": "목소리 듣고 [저장/일괄 승인] (항상 사용자 승인 필요)",
    "S8": "자동 – 본편 음성 생성 (문제 구간이 있을 때만 확인)",
    "S9": "자동 – MP3·WebVTT 생성",
}
STATUS_LABEL = {"done": "완료", "running": "진행 중", "action": "내 확인 필요", "waiting": "대기", "blocked": "중단(제약)",
                "paused": "일시정지", "cancelled": "취소됨", "failed": "오류", "todo": "아직", "stale": "다시 진행 예정"}
_WAIT_STATES = {"waiting_quota", "waiting_credential", "waiting_resource", "waiting_storage", "waiting_upstream"}


def _state_to_status(state: str | None) -> str:
    if state in ("queued", "running"):
        return "running"
    if state == "waiting_review":
        return "action"
    if state == "waiting_tts_language":
        return "blocked"
    if state in _WAIT_STATES:
        return "waiting"
    return {"paused": "paused", "cancelled": "cancelled", "failed": "failed", "completed": "done"}.get(state or "", "todo")


def _pending_count(ctx: Ctx, book: dict, ed: dict | None, stage: str) -> int | None:
    from app.processing import s1_preprocess, s3_review, s5_review
    try:
        if stage == "S1" and book["s1_draft_id"]:
            return s1_preprocess.pending_blocking(ctx, book["s1_draft_id"])
        if stage == "S2" and book["s2_draft_id"]:
            return ctx.db.scalar("SELECT COUNT(*) FROM chunk_plans WHERE snapshot_id=? AND status='failed'",
                                 (book["s2_draft_id"],))
        if stage == "S3":
            n = s3_review.pending_count(ctx, book["id"])
            return n if n >= 0 else None
        if ed is None:
            return None
        if stage == "S4":
            d = ctx.db.one("SELECT id FROM stage_snapshots WHERE edition_id=? AND stage='S4' AND status='draft' "
                           "ORDER BY version DESC LIMIT 1", (ed["id"],))
            return ctx.db.scalar("SELECT COUNT(*) FROM chunk_plans WHERE snapshot_id=? AND status='failed'",
                                 (d["id"],)) if d else None
        if stage == "S5":
            w = s5_review.current_working(ctx, ed["id"])
            return s5_review.pending(ctx, w["id"]) if w else None
        if stage == "S7":
            from app.processing.s6_voice import approval_view
            return len(approval_view(ctx, ed["id"])["missing_approvals"])
        if stage == "S8":
            return ctx.db.scalar("SELECT COUNT(*) FROM tts_review_items WHERE edition_id=? AND status='pending'", (ed["id"],))
    except Exception:  # progress view must never break the page
        return None
    return None


def provider_drift(ctx: Ctx, book: dict, ed: dict | None) -> list[dict]:
    """Committed text-AI results made with another provider/model than the purpose's primary one now (S2, S4).
    Information only since TASK-079 (product decision): with the provider router and models chosen on the settings
    screen, a different provider/model no longer marks a finished stage stale – the user re-runs a stage explicitly
    with [다시 진행] when wanted. (Before: TASK-063 marked the stage and later ones 'stale'.)"""
    from app.processing.snapshots import get_snapshot
    s = ctx.settings
    out = []

    def check(stage, snap, purpose, prov, model):
        want_p, want_m = s.text_provider(purpose), s.text_model(purpose)
        if (prov or "groq") != want_p or (model or "") != (want_m or ""):
            out.append({"stage": stage, "purpose": purpose, "from_provider": prov or "groq", "from_model": model,
                        "to_provider": want_p, "to_model": want_m})

    s2 = get_snapshot(ctx, book.get("s2_snapshot_id"))
    if s2 and s2["status"] == "committed":
        check("S2", s2, "analysis", s2["provider"], s2["model"])
    if ed and not ed.get("identity"):
        s4 = get_snapshot(ctx, ed.get("s4_snapshot_id"))
        if s4 and s4["status"] == "committed":
            check("S4", s4, "translation", s4["provider"], s4["model"])
    return out


def book_progress(ctx: Ctx, book: dict) -> dict:
    """Stepper data for one book: per-stage status in pipeline order + the single 'what now' answer."""
    from app.processing.notify import stage_link
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (book["active_edition_id"] or "",))
    bj = J.job_for(ctx, book["id"])
    ej = J.job_for(ctx, book["id"], ed["id"]) if ed else None
    stages = []
    order = list(STAGE_NAMES)
    drift = provider_drift(ctx, book, ed)
    for st in order:
        job = bj if st in ("S0", "S1", "S2", "S3") else ej
        scope = ["S0", "S1", "S2", "S3"] if job is bj else ["S4", "S5", "S6", "S7", "S8", "S9"]
        status = "todo"
        if job is not None:
            idx = scope.index(job["stage"]) if job["stage"] in scope else -1
            mine = scope.index(st)
            if job["state"] == "completed" or mine < idx:
                status = "done"
            elif mine == idx:
                status = _state_to_status(job["state"])
                if job["state"] == "waiting_review" and job["waiting_reason"] == "waiting_upstream":
                    status = "waiting"
        if job is ej and ej is not None and bj is not None and bj["state"] != "completed" and status == "done":
            status = "todo"  # source stages are being redone → this edition's results are re-derived afterwards
        if status == "todo":
            scope_row = ed if st in ("S4", "S5", "S6", "S7", "S8", "S9") else book
            if scope_row and scope_row.get(f"{st.lower()}_snapshot_id"):
                status = "stale"  # an older committed version exists; it will be redone in order
        drift_at = next((dd for dd in drift if dd["stage"] == st), None)
        # TASK-079: a provider/model change never marks a finished stage stale (provider_drift is shown as info)
        if st == "S1" and book["s1_draft_id"] and status == "done":
            status = "action"  # a new S1 version is being edited
        if st == "S5" and ed and status == "done":
            from app.processing.s5_review import _draft
            if _draft(ctx, ed["id"]):
                status = "action"
        if ej and ej["state"] == "waiting_tts_language" and st in ("S7", "S8", "S9"):
            status = "blocked"
        item = {"stage": st, "name": STAGE_NAMES[st], "status": status, "label": STATUS_LABEL[status],
                "user_step": USER_STEP[st], "link": stage_link(book["id"], st), "count": None, "detail": None,
                "completed_units": None, "total_units": None, "eta_at": None}
        if job is not None and job["stage"] == st and status not in ("done", "todo"):
            item.update({"detail": job["detail"], "completed_units": job["completed_units"],
                         "total_units": job["total_units"], "eta_at": job["eta_at"], "error_id": job["last_error_id"],
                         "waiting_reason": job["waiting_reason"], "wait": wait_info(job)})
        if drift_at and status == "done":
            item["provider_change"] = drift_at   # info only: made with another provider/model (no stale, TASK-079)
        if status == "action":
            item["count"] = _pending_count(ctx, book, ed, st)
        stages.append(item)
    rank = {"failed": 0, "action": 1, "blocked": 2, "waiting": 3, "paused": 4, "cancelled": 5, "running": 6}
    cur = sorted([s for s in stages if s["status"] in rank], key=lambda s: (rank[s["status"]], order.index(s["stage"])))
    if cur:
        s = cur[0]
        kind = {"failed": "failed", "action": "action", "blocked": "blocked", "waiting": "waiting", "paused": "paused",
                "cancelled": "paused", "running": "running"}[s["status"]]
        title = {"failed": f"{s['stage']} {s['name']} – 오류가 났습니다",
                 "action": f"지금 할 일: {s['stage']} {s['name']}",
                 "blocked": f"{s['stage']} {s['name']} – 진행 불가(언어 제약)",
                 "waiting": f"{s['stage']} {s['name']} – 자동 대기 중",
                 "paused": f"{s['stage']} {s['name']} – 일시정지됨",
                 "running": f"진행 중: {s['stage']} {s['name']}"}[kind]
        job = bj if s["stage"] in ("S0", "S1", "S2", "S3") else ej
        pend = control_info(ctx, job)["pending"] if job else None
        if pend:  # the worker is finishing its current unit; the pause/cancel is not applied yet
            kind = "waiting"
            title = (f"{s['stage']} {s['name']} – " +
                     ("일시정지 요청됨" if pend == "pause" else "취소 요청됨") + " (처리 중인 단위가 끝나면 멈춤)")
        w = s.get("wait")
        if w and not w["daily"]:  # per-minute pacing / short quota wait: automatic, clears by itself
            title = f"진행 중: {s['stage']} {s['name']} – {w['label']}"
        elif w:
            title = f"{s['stage']} {s['name']} – {w['label']}"
        from app.processing.notify import REASON_TEXT
        if kind == "action" and s.get("waiting_reason") in ("waiting_analysis_review", "waiting_translation_review"):
            # an automatic stage stopped for the user (TASK-083): say what to do, not "자동 – AI …"
            msg = REASON_TEXT[s["waiting_reason"]] + (f" ({s['detail']})" if s.get("detail") else "")
        elif kind == "action":
            msg = s["user_step"] + (f" · 남은 항목 {s['count']}개" if s.get("count") else "")
        elif w:
            msg = w["text"]
        elif kind == "running":
            msg = USER_STEP[s["stage"]]
        else:
            msg = s.get("detail") or USER_STEP[s["stage"]]
        now = {"type": kind, "stage": s["stage"], "title": title, "message": msg,
               "link": "#/jobs" if kind in ("failed", "waiting", "paused") else s["link"], "wait": w}
    elif stages[-1]["status"] == "done":
        now = {"type": "done", "stage": "S9", "title": "오디오북 완성", "message": "MP3와 본문(WebVTT)을 들을 수 있습니다.",
               "link": f"#/book/{book['id']}/audio"}
    else:
        now = {"type": "idle", "stage": None, "title": "시작 대기", "message": "작업 현황에서 시작을 눌러 주세요.",
               "link": "#/jobs"}
    done = sum(1 for s in stages if s["status"] == "done")
    from app.processing.rerun import pending_for
    return {"stages": stages, "now": now, "done_count": done, "total": len(stages),
            "rerun_pending": pending_for(ctx, book["id"]), "provider_drift": drift}
