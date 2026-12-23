"""Persisted chunk plans for S2/S4 (bounded memory, O(chunk) per scheduling step).

A plan is built once per draft snapshot in a single streaming pass over the S1
segments; each step then fetches only its own chunk by sequence range.
"""
from __future__ import annotations

from typing import Callable, Iterator

from app.context import Ctx
from app.storage.db import jdump, jload, utcnow

SEG_COLS = ("segment_id, chapter_id, volume_id, sequence, preprocessed_text, text_hash, spoken, non_spoken_reason, "
            "paragraph_start, source_start, source_end, possible_kind, run_kind")


def build_plan(ctx: Ctx, snapshot_id: str, s1_id: str, *, prefix: str, max_segments: int, max_chars: int,
               key_fn: Callable[[list[dict], list[dict]], str]) -> int:
    """key_fn(chunk_rows, previous_chunk_tail_rows) -> input hash."""
    with ctx.db.tx():
        ctx.db.execute("DELETE FROM chunk_plans WHERE snapshot_id=?", (snapshot_id,))
    batch: list[tuple] = []
    cur: list[dict] = []
    chars = 0
    prev_tail: list[dict] = []
    ordinal = 0

    def close():
        nonlocal cur, chars, prev_tail, ordinal
        if not cur:
            return
        ordinal += 1
        batch.append((snapshot_id, f"{prefix}{cur[0]['segment_id']}", ordinal, cur[0]["chapter_id"], cur[0]["sequence"],
                       cur[-1]["sequence"], len(cur), chars, key_fn(cur, prev_tail), "pending", utcnow()))
        prev_tail = cur[-3:]
        cur, chars = [], 0
        if len(batch) >= 500:
            flush()

    def flush():
        with ctx.db.tx():
            ctx.db.conn.executemany("INSERT INTO chunk_plans(snapshot_id,unit_id,ordinal,chapter_id,first_seq,last_seq,"
                                    "n_segments,chars,input_hash,status,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)", batch)
        batch.clear()

    for r in ctx.db.iter(f"SELECT {SEG_COLS} FROM segments WHERE snapshot_id=? ORDER BY sequence", (s1_id,)):
        n = len(r["preprocessed_text"])
        if cur and (cur[0]["chapter_id"] != r["chapter_id"] or len(cur) >= max_segments or chars + n > max_chars):
            close()
        cur.append(r)
        chars += n
    close()
    if batch:
        flush()
    return ordinal


def next_pending(ctx: Ctx, snapshot_id: str) -> dict | None:
    return ctx.db.one("SELECT * FROM chunk_plans WHERE snapshot_id=? AND status='pending' ORDER BY ordinal LIMIT 1",
                      (snapshot_id,))


def neighbor(ctx: Ctx, snapshot_id: str, ordinal: int) -> dict | None:
    return ctx.db.one("SELECT * FROM chunk_plans WHERE snapshot_id=? AND ordinal=?", (snapshot_id, ordinal))


def rows(ctx: Ctx, snapshot_id: str, status: str | None = None) -> Iterator[dict]:
    if status:
        return ctx.db.iter("SELECT * FROM chunk_plans WHERE snapshot_id=? AND status=? ORDER BY ordinal", (snapshot_id, status))
    return ctx.db.iter("SELECT * FROM chunk_plans WHERE snapshot_id=? ORDER BY ordinal", (snapshot_id,))


def segments_of(ctx: Ctx, s1_id: str, plan: dict) -> list[dict]:
    return ctx.db.all(f"SELECT {SEG_COLS} FROM segments WHERE snapshot_id=? AND sequence BETWEEN ? AND ? ORDER BY sequence",
                      (s1_id, plan["first_seq"], plan["last_seq"]))


def set_status(ctx: Ctx, snapshot_id: str, unit_id: str, status: str, made_by: dict | None = None) -> None:
    """`made_by` (TASK-079): which provider/model produced the unit ({"provider", "model"}; "cache" / "rules")."""
    with ctx.db.tx():
        if made_by:
            ctx.db.execute("UPDATE chunk_plans SET status=?, updated_at=?, made_by=? WHERE snapshot_id=? AND unit_id=?",
                           (status, utcnow(), jdump(made_by), snapshot_id, unit_id))
        else:
            ctx.db.execute("UPDATE chunk_plans SET status=?, updated_at=? WHERE snapshot_id=? AND unit_id=?",
                           (status, utcnow(), snapshot_id, unit_id))


def made_by_summary(ctx: Ctx, snapshot_id: str) -> list[dict]:
    """Chunks per producing provider/model of a draft/snapshot (TASK-079 display)."""
    out = []
    for r in ctx.db.all("SELECT made_by, COUNT(*) n FROM chunk_plans WHERE snapshot_id=? AND status='done' "
                        "GROUP BY made_by ORDER BY n DESC", (snapshot_id,)):
        mb = jload(r["made_by"], None) or {}
        out.append({"provider": mb.get("provider"), "model": mb.get("model"), "chunks": r["n"]})
    return out


def counts(ctx: Ctx, snapshot_id: str) -> dict:
    out = {"total": 0, "pending": 0, "done": 0, "failed": 0, "manual": 0}
    for r in ctx.db.all("SELECT status, COUNT(*) n FROM chunk_plans WHERE snapshot_id=? GROUP BY status", (snapshot_id,)):
        out[r["status"]] = r["n"]
        out["total"] += r["n"]
    return out


def failed_view(ctx: Ctx, snapshot_id: str | None, scope_type: str, scope_id: str, stage: str, limit: int = 50) -> dict:
    """Failed chunks of a draft for the review screen (TASK-083). The job stops on `counts()['failed']` of this same
    table, so the screen shows its buttons from here – not from the snapshot stats (which never had the key on newer
    drafts). Each item: unit id, order, segment range and the last short error (scrubbed, ≤ 200 chars)."""
    if not snapshot_id:
        return {"count": 0, "items": []}
    rows = ctx.db.all("SELECT unit_id, ordinal, first_seq, last_seq, n_segments, updated_at FROM chunk_plans "
                      "WHERE snapshot_id=? AND status='failed' ORDER BY ordinal", (snapshot_id,))
    from app.logging_jsonl import Scrubber
    scrub = Scrubber(ctx.settings.secret_values(), ctx.settings.data_dir)
    items = []
    for r in rows[:max(0, int(limit))]:
        e = ctx.db.one("SELECT last_error, attempts FROM job_units WHERE scope_type=? AND scope_id=? AND stage=? AND "
                       "unit_id=? AND status='failed' ORDER BY updated_at DESC LIMIT 1",
                       (scope_type, scope_id, stage, r["unit_id"]))
        err = scrub.text(str(e["last_error"]))[:200] if e and e["last_error"] else None
        items.append({**r, "error": err, "attempts": e["attempts"] if e else None})
    return {"count": len(rows), "items": items}
