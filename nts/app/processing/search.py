"""Text search over source (S1) and confirmed translation (S5) with MP3 position lookup (§7.1-4/5/6, AT-36/38).

SQLite FTS5 with the `trigram` tokenizer gives substring search for Korean /
Japanese / Chinese; queries shorter than 3 characters fall back to a LIKE scan
restricted to the book snapshot. Results never invent MP3 positions: if there is
no verified S9 timing, the result is reported as "음성 생성 전/미매핑".
"""
from __future__ import annotations

from app.context import Ctx
from app.storage.db import jload


def _delete_snapshot_docs(ctx: Ctx, snapshot_id: str) -> None:
    ctx.db.execute("DELETE FROM search_docs WHERE snapshot_id=?", (snapshot_id,))


def index_source(ctx: Ctx, book_id: str, snapshot_id: str) -> int:
    with ctx.db.tx():
        _delete_snapshot_docs(ctx, snapshot_id)
        n = 0
        batch = []
        for r in ctx.db.iter("SELECT segment_id, volume_id, chapter_id, sequence, preprocessed_text FROM segments "
                             "WHERE snapshot_id=? ORDER BY sequence", (snapshot_id,)):
            batch.append((book_id, None, "source", snapshot_id, r["segment_id"], r["volume_id"], r["chapter_id"],
                          r["sequence"], r["preprocessed_text"]))
            if len(batch) >= 2000:
                ctx.db.conn.executemany("INSERT INTO search_docs(book_id,edition_id,layer,snapshot_id,segment_id,volume_id,"
                                        "chapter_id,sequence,text) VALUES(?,?,?,?,?,?,?,?,?)", batch)
                n += len(batch)
                batch = []
        if batch:
            ctx.db.conn.executemany("INSERT INTO search_docs(book_id,edition_id,layer,snapshot_id,segment_id,volume_id,"
                                    "chapter_id,sequence,text) VALUES(?,?,?,?,?,?,?,?,?)", batch)
            n += len(batch)
    return n


def index_localized(ctx: Ctx, book_id: str, edition_id: str, snapshot_id: str) -> int:
    with ctx.db.tx():
        _delete_snapshot_docs(ctx, snapshot_id)
        rows = [(book_id, edition_id, "localized", snapshot_id, r["localized_segment_id"], r["volume_id"],
                 r["chapter_id"], r["sequence"], r["localized_text"])
                for r in ctx.db.iter("SELECT localized_segment_id, volume_id, chapter_id, sequence, localized_text "
                                     "FROM localized_segments WHERE snapshot_id=? ORDER BY sequence", (snapshot_id,))]
        ctx.db.conn.executemany("INSERT INTO search_docs(book_id,edition_id,layer,snapshot_id,segment_id,volume_id,"
                                "chapter_id,sequence,text) VALUES(?,?,?,?,?,?,?,?,?)", rows)
    return len(rows)


def _fts_phrase(q: str) -> str:
    return '"' + q.replace('"', '""') + '"'


def _like_escape(q: str) -> str:
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _find_all(text: str, q: str) -> list[int]:
    out = []
    low_t, low_q = text.casefold(), q.casefold()
    i = low_t.find(low_q)
    while i != -1:
        out.append(i)
        i = low_t.find(low_q, i + 1)
    return out


def _mmss(ms: int) -> str:
    s = ms // 1000
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"


def audio_position(ctx: Ctx, edition: dict | None, localized_segment_id: str) -> dict:
    if not edition or not edition.get("s9_snapshot_id"):
        return {"mapped": False, "reason": "음성 생성 전/미매핑"}
    t = ctx.db.one("SELECT t.*, p.part_no, p.base_name, p.rel_path, p.status AS part_status, p.volume_id, p.chapter_id "
                   "FROM audio_timings t JOIN audio_parts p ON p.id=t.part_id "
                   "WHERE t.mp3_snapshot_id=? AND t.localized_segment_id=?",
                   (edition["s9_snapshot_id"], localized_segment_id))
    if not t or t["part_status"] != "ok":
        return {"mapped": False, "reason": "음성 생성 전/미매핑"}
    return {"mapped": True, "part_id": t["part_id"], "part_no": t["part_no"], "file": t["base_name"] + ".mp3",
            "start_ms": t["start_ms"], "end_ms": t["end_ms"], "mmss": _mmss(t["start_ms"]),
            "precision": "sentence_start", "mp3_snapshot_id": edition["s9_snapshot_id"]}


def search(ctx: Ctx, book_id: str, q: str, *, layer: str = "both", edition_id: str | None = None,
           limit: int = 200) -> dict:
    q = (q or "").strip()
    if not q:
        return {"query": q, "results": [], "total": 0}
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    edition = ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id or book["active_edition_id"] or "",))
    snaps = []
    if layer in ("both", "source") and book["s1_snapshot_id"]:
        snaps.append(("source", book["s1_snapshot_id"]))
    if layer in ("both", "localized") and edition and edition["s5_snapshot_id"]:
        snaps.append(("localized", edition["s5_snapshot_id"]))
    vols = {v["id"]: v for v in ctx.db.all("SELECT id, ordinal, original_name FROM volumes WHERE book_id=?", (book_id,))}
    results = []
    for lay, sid in snaps:
        if len(q) >= 3:
            rows = ctx.db.all("SELECT d.* FROM search_fts f JOIN search_docs d ON d.rowid=f.rowid "
                              "WHERE search_fts MATCH ? AND d.snapshot_id=? ORDER BY d.sequence LIMIT ?",
                              (_fts_phrase(q), sid, limit * 2))
        else:
            rows = ctx.db.all("SELECT * FROM search_docs WHERE snapshot_id=? AND text LIKE ? ESCAPE '\\' "
                              "ORDER BY sequence LIMIT ?", (sid, f"%{_like_escape(q)}%", limit * 2))
        chap_snap = book["s1_snapshot_id"]
        chapters = {c["id"]: c for c in ctx.db.all("SELECT id, ordinal, title, virtual FROM chapters WHERE snapshot_id=?",
                                                    (chap_snap,))}
        for r in rows:
            offs = _find_all(r["text"], q)
            if not offs:
                continue
            prev = ctx.db.one("SELECT text FROM search_docs WHERE snapshot_id=? AND sequence<? ORDER BY sequence DESC LIMIT 1",
                              (sid, r["sequence"]))
            nxt = ctx.db.one("SELECT text FROM search_docs WHERE snapshot_id=? AND sequence>? ORDER BY sequence LIMIT 1",
                             (sid, r["sequence"]))
            if lay == "localized":
                positions = [{"localized_segment_id": r["segment_id"], **audio_position(ctx, edition, r["segment_id"])}]
            else:
                positions = []
                if edition and edition["s5_snapshot_id"]:
                    locs = ctx.db.all("SELECT localized_segment_id FROM localized_segments WHERE snapshot_id=? "
                                      "AND source_segment_ids LIKE ? ORDER BY sequence",
                                      (edition["s5_snapshot_id"], f'%"{r["segment_id"]}"%'))
                    for loc in locs:
                        positions.append({"localized_segment_id": loc["localized_segment_id"],
                                          **audio_position(ctx, edition, loc["localized_segment_id"])})
                if not positions:
                    positions.append({"mapped": False, "reason": "번역/음성 생성 전/미매핑"})
            v = vols.get(r["volume_id"], {})
            ch = chapters.get(r["chapter_id"], {})
            for off in offs:
                results.append({
                    "layer": lay, "snapshot_id": sid, "segment_id": r["segment_id"], "sequence": r["sequence"],
                    "volume_id": r["volume_id"], "volume_ordinal": v.get("ordinal"), "volume_name": v.get("original_name"),
                    "chapter_id": r["chapter_id"], "chapter_ordinal": (ch.get("ordinal") or 0) + 1 if ch else None,
                    "chapter_title": ch.get("title"), "text": r["text"], "match_offset": off, "match": r["text"][off:off + len(q)],
                    "context_before": prev["text"] if prev else None, "context_after": nxt["text"] if nxt else None,
                    "positions": positions, "edition_id": edition["id"] if edition else None,
                    "precision_note": "문장 기준 (문장 내부 단어의 정확한 발음 시각은 보장하지 않음)",
                })
            if len(results) >= limit:
                break
    return {"query": q, "total": len(results), "results": results[:limit]}
