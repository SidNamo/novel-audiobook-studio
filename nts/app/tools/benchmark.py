"""Benchmark report from recorded data (§14): `python -m app.tools.benchmark [--book BOOK_ID]`.

Reads only the DB and progress log (no API calls): tokens per stage/model, cache hit
rates, stage durations, synthesized audio length vs. processing time, storage use,
and the number of *source-analysis* calls made after each additional edition was
requested (must be 0, AT-05/§14 note).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json

from app.config import get_settings
from app.context import build_ctx
from app.logging_jsonl import iter_log
from app.processing.editions import dir_size
from app.storage.db import jload


def _ts(s: str | None) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(s) if s else None
    except ValueError:
        return None


def report(ctx, book_id: str) -> dict:
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    tokens = ctx.db.all("SELECT stage, purpose, model, COUNT(*) AS requests, SUM(usage_known) AS with_usage, "
                        "SUM(CASE WHEN usage_known=1 THEN prompt_tokens END) AS prompt_tokens, "
                        "SUM(CASE WHEN usage_known=1 THEN completion_tokens END) AS completion_tokens, "
                        "AVG(latency_ms) AS avg_latency_ms FROM api_requests WHERE book_id=? "
                        "GROUP BY stage, purpose, model ORDER BY stage", (book_id,))
    cache = []
    for s in ctx.db.all("SELECT id, stage, edition_id, version, status, stats_json FROM stage_snapshots WHERE book_id=? "
                        "AND stage IN ('S2','S4','S8') ORDER BY created_at", (book_id,)):
        st = jload(s["stats_json"], {}) or {}
        cache.append({"snapshot": s["id"], "stage": s["stage"], "edition_id": s["edition_id"], "status": s["status"],
                      "api_units": st.get("api_chunks", st.get("synthesized")), "cache_hits": st.get("cache_hits", st.get("reused"))})
    stages: dict = {}
    for e in iter_log(ctx.settings.logs_dir, "progress", {"book_id": book_id}):
        key = (e.get("edition_id") or "-", e.get("stage_id"))
        if e["event_type"] == "stage_started":
            stages.setdefault(key, {})["started"] = e["timestamp"]
        elif e["event_type"] == "stage_completed":
            stages.setdefault(key, {})["completed"] = e["timestamp"]
    durations = []
    for (ed, st), v in sorted(stages.items(), key=lambda x: (x[0][0], x[0][1] or "")):
        a, b = _ts(v.get("started")), _ts(v.get("completed"))
        durations.append({"edition_id": ed, "stage": st, "seconds": round((b - a).total_seconds(), 1) if a and b else None})
    eds = []
    for ed in ctx.db.all("SELECT * FROM editions WHERE book_id=? ORDER BY created_at", (book_id,)):
        audio_ms = ctx.db.scalar("SELECT SUM(duration_ms) FROM audio_parts WHERE snapshot_id=?", (ed["s9_snapshot_id"] or "",))
        src_calls_after = ctx.db.scalar("SELECT COUNT(*) FROM api_requests WHERE book_id=? AND stage='S2' AND started_at>?",
                                        (book_id, ed["created_at"]))
        eds.append({"edition_id": ed["id"], "target_language": ed["target_language"], "audio_minutes":
                    round((audio_ms or 0) / 60000, 2), "storage_mb": round(dir_size(ctx.files.abs(
                        ctx.files.edition_dir(book_id, ed["id"]))) / 2**20, 1),
                    "source_analysis_calls_after_edition_created": src_calls_after})
    return {"book_id": book_id, "title": book["title"], "tokens": tokens, "cache": cache, "stage_durations": durations,
            "editions": eds, "note": "only recorded data; unknown usage is not counted as 0 tokens"}


def main(argv=None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--book")
    a = ap.parse_args(argv)
    ctx = build_ctx(get_settings(), service="benchmark", echo=False)
    ids = [a.book] if a.book else [b["id"] for b in ctx.db.all("SELECT id FROM books WHERE deleted=0")]
    print(json.dumps([report(ctx, i) for i in ids], ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
