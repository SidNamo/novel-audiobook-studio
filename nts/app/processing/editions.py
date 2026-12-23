"""Result-language editions: one active per book, older ones preserved (§0.3 Q1=B/Q6, §5.1, AT-05/06/14/25/27)."""
from __future__ import annotations

import os

from app.context import Ctx
from app.domain import languages
from app.scheduler import jobs as J
from app.storage.db import jdump, jload, new_id, utcnow

DEFAULT_EDITION_SETTINGS = {
    "part_mode": "duration",        # duration | size
    "part_target_minutes": 30,
    "part_target_mb": 50,
    "part_grouping": "chapter",     # chapter (parts never cross chapters) | volume (pack whole chapters)
    "bitrate_kbps": 96,
    "sample_rate": 44100,
    "channels": 1,
    "normalize_loudness": True,
    "keep_intermediate_wav": True,
}


def edition_settings(ed: dict) -> dict:
    return {**DEFAULT_EDITION_SETTINGS, **(jload(ed.get("settings_json"), {}) or {})}


def ensure_active_edition(ctx: Ctx, book_id: str) -> dict:
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    if book["active_edition_id"]:
        ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (book["active_edition_id"],))
        if ed and ed["status"] == "active":
            return ed
    return _activate(ctx, book, book["requested_target_language"], book["requested_style"])


def _activate(ctx: Ctx, book: dict, target: str, style: str) -> dict:
    target = languages.normalize_tag(target)
    now = utcnow()
    ed = ctx.db.one("SELECT * FROM editions WHERE book_id=? AND target_language=? AND status!='deleted'", (book["id"], target))
    with ctx.db.tx():
        if book["active_edition_id"] and (not ed or ed["id"] != book["active_edition_id"]):
            ctx.db.execute("UPDATE editions SET status='inactive', updated_at=? WHERE id=? AND status='active'",
                           (now, book["active_edition_id"]))
        identity = 1 if languages.same_language(book["source_language"], target) else 0
        if ed is None:
            eid = new_id("ed")
            ctx.db.insert("editions", {"id": eid, "book_id": book["id"], "target_language": target, "style": style,
                                       "status": "active", "identity": identity, "settings_json": jdump({}),
                                       "created_at": now, "updated_at": now})
        else:
            eid = ed["id"]
            ctx.db.update("editions", {"id": eid}, {"status": "active", "identity": identity, "updated_at": now})
        ctx.db.update("books", {"id": book["id"]}, {"active_edition_id": eid, "updated_at": now})
    ctx.log.app("edition_activated", book_id=book["id"], edition_id=eid,
                message=f"active result language → {target} ({style}){' identity' if identity else ''}")
    return ctx.db.one("SELECT * FROM editions WHERE id=?", (eid,))


def switch_language(ctx: Ctx, book_id: str, target: str, style: str | None = None) -> dict:
    """Make `target` the single active result language. The previous edition's running work is paused
    after the current safe unit and all its outputs stay available (inactive, never auto-deleted)."""
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    target = languages.normalize_tag(target)
    cur = ctx.db.one("SELECT * FROM editions WHERE id=?", (book["active_edition_id"] or "",))
    if cur and cur["target_language"] == target:
        if style and style != cur["style"]:
            return set_style(ctx, cur["id"], style)
        return cur
    if cur:
        j = J.job_for(ctx, book_id, cur["id"])
        if j and j["state"] not in ("completed", "cancelled", "failed"):
            J.set_state(ctx, j["id"], "paused", detail="활성 언어가 바뀌어 일시정지(체크포인트 유지)",
                        waiting_reason=j["waiting_reason"])
    existing = ctx.db.one("SELECT * FROM editions WHERE book_id=? AND target_language=? AND status!='deleted'",
                          (book_id, target))
    ed = _activate(ctx, book, target, style or (existing["style"] if existing else book["requested_style"]))
    if existing and style and style != existing["style"]:
        ed = set_style(ctx, ed["id"], style)
    from app.processing.s3_review import source_ready
    ok, _ = source_ready(ctx, ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,)))
    if ok:
        # walk from S4: every stage validates its existing snapshot and skips it when still valid (reuse).
        # Explicit activation by the user resumes an edition that was paused by an earlier language switch.
        J.ensure_job(ctx, book_id, ed["id"], "S4", force=True)
    return ed


def set_style(ctx: Ctx, edition_id: str, style: str) -> dict:
    if style not in ("faithful", "localized"):
        raise ValueError("style must be faithful or localized")
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))
    if ed["style"] == style:
        return ed
    with ctx.db.tx():
        ctx.db.update("editions", {"id": edition_id}, {"style": style, "updated_at": utcnow()})
    ctx.log.app("edition_style_changed", book_id=ed["book_id"], edition_id=edition_id,
                message=f"style {ed['style']} → {style}: S4–S9 of this edition become stale (source S1–S3 untouched)")
    if ed["status"] == "active":
        J.ensure_job(ctx, ed["book_id"], edition_id, "S4")
    return ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))


def update_settings(ctx: Ctx, edition_id: str, values: dict) -> dict:
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))
    cur = jload(ed["settings_json"], {}) or {}
    allowed = set(DEFAULT_EDITION_SETTINGS)
    for k, v in values.items():
        if k in allowed:
            cur[k] = v
    merged = {**DEFAULT_EDITION_SETTINGS, **cur}
    if merged["part_mode"] not in ("duration", "size"):
        raise ValueError("part_mode must be duration|size")
    if merged["part_grouping"] not in ("chapter", "volume"):
        raise ValueError("part_grouping must be chapter|volume")
    for k in ("part_target_minutes", "part_target_mb"):
        if float(merged[k]) <= 0:
            raise ValueError(f"{k} must be > 0")
    if int(merged["bitrate_kbps"]) not in (32, 48, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320):
        raise ValueError("unsupported MP3 bitrate")
    if int(merged["sample_rate"]) not in (16000, 22050, 24000, 32000, 44100, 48000):
        raise ValueError("unsupported sample rate")
    if int(merged["channels"]) not in (1, 2):
        raise ValueError("channels must be 1 or 2")
    with ctx.db.tx():
        ctx.db.update("editions", {"id": edition_id}, {"settings_json": jdump(cur), "updated_at": utcnow()})
    return ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))


def dir_size(path) -> int:
    total = 0
    if not os.path.exists(path):
        return 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def deletion_impact(ctx: Ctx, edition_id: str) -> dict:
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))
    d = ctx.files.abs(ctx.files.edition_dir(ed["book_id"], edition_id))
    return {"edition_id": edition_id, "target_language": ed["target_language"], "status": ed["status"],
            "bytes": dir_size(d),
            "snapshots": ctx.db.scalar("SELECT COUNT(*) FROM stage_snapshots WHERE edition_id=?", (edition_id,)),
            "mp3_parts": ctx.db.scalar("SELECT COUNT(*) FROM audio_parts WHERE edition_id=?", (edition_id,)),
            "voice_versions": ctx.db.scalar("SELECT COUNT(*) FROM voice_versions WHERE edition_id=?", (edition_id,))}


def delete_edition(ctx: Ctx, edition_id: str, confirm_language: str) -> dict:
    """Explicit user deletion only (never automatic). Requires typing the edition's language tag."""
    import shutil
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))
    if not ed:
        raise KeyError(edition_id)
    if ed["status"] == "active":
        raise ValueError("switch to another language before deleting the active edition")
    if confirm_language != ed["target_language"]:
        raise ValueError("confirmation does not match the edition language")
    impact = deletion_impact(ctx, edition_id)
    with ctx.db.tx():
        ctx.db.update("editions", {"id": edition_id}, {"status": "deleted", "updated_at": utcnow()})
        ctx.db.execute("DELETE FROM jobs WHERE edition_id=?", (edition_id,))
        ctx.db.execute("DELETE FROM search_docs WHERE edition_id=?", (edition_id,))
    shutil.rmtree(ctx.files.abs(ctx.files.edition_dir(ed["book_id"], edition_id)), ignore_errors=True)
    ctx.log.app("edition_deleted", book_id=ed["book_id"], edition_id=edition_id, level="WARNING",
                message=f"edition {ed['target_language']} deleted by explicit user request", impact=impact)
    return impact


def edition_overview(ctx: Ctx, ed: dict) -> dict:
    from app.processing.capabilities import tts_language_status
    j = J.job_for(ctx, ed["book_id"], ed["id"])
    tts = tts_language_status(ctx, ed["target_language"])
    return {**{k: ed[k] for k in ("id", "book_id", "target_language", "style", "status", "identity", "s4_snapshot_id",
                                  "s5_snapshot_id", "s6_snapshot_id", "s7_snapshot_id", "s8_snapshot_id",
                                  "s9_snapshot_id", "translation_completed", "created_at", "updated_at")},
            "language_name": languages.display_name(ed["target_language"]),
            "settings": edition_settings(ed), "job": j, "tts": tts,
            "audiobook_completed": bool(ed["s9_snapshot_id"]) and (j or {}).get("state") == "completed",
            "translation_only": bool(ed["s5_snapshot_id"]) and not ed["s9_snapshot_id"]}
