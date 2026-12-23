"""Stage snapshots, artifact registry, review audit trail (§1.2, §10.2.1, §10.3)."""
from __future__ import annotations

from app.context import Ctx
from app.storage.db import jdump, jload, new_id, utcnow
from app.storage.files import stable_hash

BOOK_POINTER = {"S0": "s0_snapshot_id", "S1": "s1_snapshot_id", "S2": "s2_snapshot_id", "S3": "s3_snapshot_id"}
EDITION_POINTER = {"S4": "s4_snapshot_id", "S5": "s5_snapshot_id", "S6": "s6_snapshot_id", "S7": "s7_snapshot_id",
                   "S8": "s8_snapshot_id", "S9": "s9_snapshot_id"}


def create_snapshot(ctx: Ctx, *, book_id: str, stage: str, edition_id: str | None = None,
                    inputs: dict | None = None, provider: str | None = None, model: str | None = None,
                    config: dict | None = None, status: str = "draft") -> dict:
    scope = "edition" if edition_id else "book"
    with ctx.db.tx():
        ver = int(ctx.db.scalar(
            "SELECT IFNULL(MAX(version),0)+1 FROM stage_snapshots WHERE book_id=? AND IFNULL(edition_id,'')=? AND stage=?",
            (book_id, edition_id or "", stage)) or 1)
        sid = f"{stage.lower()}_{(edition_id or book_id)[-8:]}_v{ver}_{new_id('x')[-6:]}"
        ctx.db.insert("stage_snapshots", {
            "id": sid, "book_id": book_id, "edition_id": edition_id, "stage": stage, "scope_type": scope,
            "version": ver, "status": status, "input_snapshot_ids": jdump(inputs or {}),
            "input_hash": stable_hash(inputs or {}), "config_hash": stable_hash(config or {}),
            "provider": provider, "model": model, "created_at": utcnow(),
        })
    return ctx.db.one("SELECT * FROM stage_snapshots WHERE id=?", (sid,))


def get_snapshot(ctx: Ctx, sid: str | None) -> dict | None:
    if not sid:
        return None
    return ctx.db.one("SELECT * FROM stage_snapshots WHERE id=?", (sid,))


def commit_snapshot(ctx: Ctx, sid: str, *, stats: dict | None = None, manifest_sha: str | None = None) -> dict:
    snap = get_snapshot(ctx, sid)
    assert snap is not None
    with ctx.db.tx():
        prev = None
        if snap["edition_id"]:
            col = EDITION_POINTER[snap["stage"]]
            prev = ctx.db.scalar(f"SELECT {col} FROM editions WHERE id=?", (snap["edition_id"],))
            ctx.db.execute(f"UPDATE editions SET {col}=?, updated_at=? WHERE id=?", (sid, utcnow(), snap["edition_id"]))
        else:
            col = BOOK_POINTER[snap["stage"]]
            prev = ctx.db.scalar(f"SELECT {col} FROM books WHERE id=?", (snap["book_id"],))
            ctx.db.execute(f"UPDATE books SET {col}=?, updated_at=? WHERE id=?", (sid, utcnow(), snap["book_id"]))
        if prev and prev != sid:
            ctx.db.execute("UPDATE stage_snapshots SET status='superseded' WHERE id=? AND status='committed'", (prev,))
        merged = {**(jload(snap["stats_json"], {}) or {}), **(stats or {})}
        ctx.db.execute("UPDATE stage_snapshots SET status='committed', committed_at=?, stats_json=?, "
                       "output_manifest_sha256=COALESCE(?, output_manifest_sha256) WHERE id=?",
                       (utcnow(), jdump(merged), manifest_sha, sid))
    ctx.log.progress("snapshot_committed", book_id=snap["book_id"], edition_id=snap["edition_id"],
                     stage_id=snap["stage"], checkpoint_id=sid, message=f"{snap['stage']} snapshot v{snap['version']} committed")
    return get_snapshot(ctx, sid)


def update_stats(ctx: Ctx, sid: str, **stats) -> None:
    snap = get_snapshot(ctx, sid)
    merged = {**(jload(snap["stats_json"], {}) or {}), **stats}
    with ctx.db.tx():
        ctx.db.update("stage_snapshots", {"id": sid}, {"stats_json": jdump(merged)})


def register_artifact(ctx: Ctx, *, book_id: str, stage: str, rel_path: str, kind: str, sha256: str | None,
                      size: int | None, snapshot_id: str | None = None, edition_id: str | None = None,
                      meta: dict | None = None) -> None:
    with ctx.db.tx():
        ctx.db.execute("DELETE FROM artifacts WHERE book_id=? AND IFNULL(edition_id,'')=? AND stage=? AND rel_path=?",
                       (book_id, edition_id or "", stage, rel_path))
        ctx.db.insert("artifacts", {
            "id": new_id("art"), "book_id": book_id, "edition_id": edition_id, "stage": stage,
            "snapshot_id": snapshot_id, "rel_path": rel_path, "kind": kind, "sha256": sha256, "size": size,
            "meta": jdump(meta or {}), "created_at": utcnow(),
        })


def review_event(ctx: Ctx, *, book_id: str, stage: str, action: str, item_type: str | None = None,
                 item_id: str | None = None, before=None, after=None, edition_id: str | None = None,
                 actor: str = "user") -> None:
    ctx.db.insert("review_events", {
        "id": new_id("rev"), "book_id": book_id, "edition_id": edition_id, "stage": stage, "item_type": item_type,
        "item_id": item_id, "action": action, "before_json": jdump(before) if before is not None else None,
        "after_json": jdump(after) if after is not None else None, "actor": actor, "at": utcnow(),
    })
