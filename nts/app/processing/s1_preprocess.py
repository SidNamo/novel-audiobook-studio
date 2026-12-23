"""S1 – whole-book preprocessing (§3, AT-02/03/21/28/33).

Volumes are streamed paragraph by paragraph; segments are inserted in batches,
so a 20 MB+ volume never sits in RAM as one object. A volume is the checkpoint
unit: after a crash its partial rows are discarded and the volume is redone.
The draft becomes an immutable committed snapshot only after full coverage
verification and after every blocking review item is decided.
"""
from __future__ import annotations

import csv
import io
import re
from collections import Counter

from app.context import Ctx
from app.processing import langdetect
from app.processing.snapshots import (commit_snapshot, create_snapshot, get_snapshot, register_artifact,
                                      review_event, update_stats)
from app.providers.preprocessing.rules import (RULES_VERSION, RuleBasedPreprocessor, analyze_layout, apply_edit,
                                               build_vocab, iter_paragraphs)
from app.providers.base import RequestTooLarge
from app.scheduler.steps import GateError, StepResult
from app.storage.db import jdump, jload, new_id, utcnow
from app.storage.files import sha256_text, stable_hash

BLOCKING_RISKS = ("risky", "low")
BATCH_PARAGRAPHS = 400
SHARD_SIZE = 5000
VIRTUAL_CHAPTER_CHARS = 30000
MARK = "§§"


def book_settings(book: dict) -> dict:
    s = jload(book.get("settings_json"), {}) or {}
    s.setdefault("preprocess_mode", "rules")
    s.setdefault("auto_assign_speakers", True)
    return s


def s1_config(ctx: Ctx, book: dict) -> dict:
    mode = book_settings(book)["preprocess_mode"]
    cfg = {"mode": mode, "rules_version": RULES_VERSION}
    if mode == "rules+groq":   # mode name kept; the AI correction uses the preprocess route
        cfg["groq_model"] = ctx.settings.text_model("preprocess")
        kind = ctx.settings.text_kind(ctx.settings.text_provider("preprocess"))   # TASK-091: kind, not connection
        if kind != "groq":
            cfg["ai_provider"] = kind
    return cfg


# ======================================================================= step
def s1_step(ctx: Ctx, job: dict, groq=None) -> StepResult:
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (job["book_id"],))
    if not book["import_confirmed"] or not book["s0_snapshot_id"]:
        raise GateError("S1 requires a confirmed S0 import")
    vols = ctx.db.all("SELECT * FROM volumes WHERE book_id=? ORDER BY ordinal", (book["id"],))
    draft = get_snapshot(ctx, book["s1_draft_id"])
    if draft is None or draft["status"] != "draft":
        draft = _new_draft(ctx, book, vols)
        book = ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],))
    stats = jload(draft["stats_json"], {}) or {}
    done = set(stats.get("volumes_done", []))
    cfg = s1_config(ctx, book)
    groq_units = stats.get("groq_units_total", 0) if cfg["mode"] == "rules+groq" else 0
    total_units = len(vols) + groq_units + 1
    for v in vols:
        if v["id"] not in done:
            _process_volume(ctx, book, draft, v)
            done.add(v["id"])
            update_stats(ctx, draft["id"], volumes_done=sorted(done))
            return StepResult("progress", completed=len(done), total=total_units, unit_type="volume",
                              unit_id=v["id"], checkpoint_id=draft["id"])
    if cfg["mode"] == "rules+groq":
        res = _groq_correction_unit(ctx, book, draft, groq)
        if res is not None:
            return res
    # finalize
    _verify_coverage(ctx, book, draft, vols)
    pending = pending_blocking(ctx, draft["id"])
    total = ctx.db.scalar("SELECT COUNT(*) FROM segments WHERE snapshot_id=?", (draft["id"],))
    update_stats(ctx, draft["id"], segments=total, pending_review=pending, finalized=True)
    if pending:
        return StepResult("review", waiting_reason="waiting_preprocess_review",
                          detail=f"전처리 확인 항목 {pending}건", completed=total_units - 1,
                          total=total_units, unit_type="unit")
    commit_s1(ctx, book["id"], actor="auto")
    return StepResult("stage_done", next_stage="S2", completed=total_units, total=total_units, unit_type="unit")


def _new_draft(ctx: Ctx, book: dict, vols: list[dict], *, base_snapshot: str | None = None) -> dict:
    inputs = {"S0": book["s0_snapshot_id"],
              "volumes": [[v["id"], v["sha256"], v["encoding"], v["ordinal"]] for v in vols]}
    if base_snapshot:
        inputs["base_S1"] = base_snapshot
    cfg = s1_config(ctx, book)
    snap = create_snapshot(ctx, book_id=book["id"], stage="S1", inputs=inputs, provider="rules",
                           model=cfg.get("groq_model"), config=cfg)
    with ctx.db.tx():
        ctx.db.update("books", {"id": book["id"]}, {"s1_draft_id": snap["id"], "updated_at": utcnow()})
    return snap


# ------------------------------------------------------------ per volume
def _process_volume(ctx: Ctx, book: dict, draft: dict, vol: dict) -> None:
    sid = draft["id"]
    with ctx.db.tx():  # crash recovery: discard partial rows of this volume
        ctx.db.execute("DELETE FROM segments WHERE snapshot_id=? AND volume_id=?", (sid, vol["id"]))
        ctx.db.execute("DELETE FROM preprocess_items WHERE snapshot_id=? AND segment_id LIKE ?",
                       (sid, f"prep_v{vol['ordinal']:02d}_%"))
        ctx.db.execute("DELETE FROM protected_spans WHERE snapshot_id=? AND segment_id LIKE ?",
                       (sid, f"prep_v{vol['ordinal']:02d}_%"))
        ctx.db.execute("DELETE FROM chapters WHERE snapshot_id=? AND volume_id=?", (sid, vol["id"]))
    path = ctx.files.abs(vol["decoded_path"])
    vocab = build_vocab(path)
    layout = analyze_layout(path)
    seq_base = int(ctx.db.scalar("SELECT IFNULL(MAX(sequence),0) FROM segments WHERE snapshot_id=?", (sid,)) or 0)
    seq_base = max(seq_base, (vol["ordinal"] - 1) * 10_000_000)  # stable ordering across volumes
    chapters: list[dict] = []
    vord = vol["ordinal"]
    virtual_id = f"ch_v{vord:02d}_0000"

    def on_heading(title: str, src_start: int, conf: float, evidence: str = "heading pattern") -> str:
        cid = f"ch_v{vord:02d}_{len(chapters) + 1:04d}"
        chapters.append({"id": cid, "title": title[:200], "source_start": src_start, "confidence": conf,
                         "virtual": 0, "evidence": evidence})
        return cid

    opts = {"volume_ordinal": vord, "next_index": 0, "para_index": 0, "vocab": vocab, "on_heading": on_heading,
            "current_chapter": virtual_id, "virtual_chapter": virtual_id, "body_since_heading": 0,
            "unit_id": vol["id"], "input_hash": vol["sha256"]}
    pre = RuleBasedPreprocessor()
    used_virtual = False
    seq = seq_base
    stats: Counter = Counter()
    batch: list = []

    def flush(paras):
        nonlocal seq, used_virtual
        chunk = pre.process(paras, [], opts)
        for d in chunk.meta.diagnostics:
            stats.update(d)
        rows, items, prots = [], [], []
        for s in chunk.segments:
            seq += 1
            if s["chapter_id"] == virtual_id:
                used_virtual = True
            lang, conf = None, None
            letters = sum(1 for c in s["preprocessed_text"] if c.isalpha())
            if letters >= 12:
                lang, conf, _ = langdetect.detect(s["preprocessed_text"])
            rows.append({
                "snapshot_id": sid, "segment_id": s["segment_id"], "book_id": book["id"], "volume_id": vol["id"],
                "chapter_id": s["chapter_id"], "sequence": seq, "para_index": s["para_index"],
                "run_kind": s["run_kind"], "source_start": s["source_start"], "source_end": s["source_end"],
                "base_text": s["base_text"], "preprocessed_text": s["preprocessed_text"], "spoken": s["spoken"],
                "non_spoken_reason": s["non_spoken_reason"], "possible_kind": s["possible_kind"],
                "detected_language": lang,
                "language_confidence": conf, "offset_map": jdump(s["offset_map"]),
                "paragraph_start": s["paragraph_start"], "text_hash": sha256_text(s["preprocessed_text"]),
            })
        now = utcnow()
        seg_map = {r["segment_id"]: r for r in rows}
        for it in chunk.items:
            iid = new_id("pi")
            pspan = None
            if it["item_type"] == "protect":
                pspan = new_id("ps")
                seg = seg_map[it["segment_id"]]
                om = jload(seg["offset_map"], [])
                from app.providers.preprocessing.rules import out_to_src
                prots.append({"id": pspan, "book_id": book["id"], "snapshot_id": sid, "segment_id": it["segment_id"],
                              "start": it["start"], "end": it["end"], "source_start": out_to_src(om, it["start"]),
                              "source_end": (out_to_src(om, it["end"] - 1) or 0) + 1, "text": it["original"],
                              "reason": it["reason"], "origin": "auto", "status": "suggested",
                              "score": it.get("confidence"), "reviewed_at": None})
            items.append({"id": iid, "book_id": book["id"], "snapshot_id": sid, "segment_id": it["segment_id"],
                          "item_type": it["item_type"], "risk": it["risk"], "original": it.get("original"),
                          "proposed": it.get("proposed"), "start": it.get("start"), "end": it.get("end"),
                          "reason": it.get("reason"), "provider": it.get("provider", "rules"),
                          "model": it.get("model"), "confidence": it.get("confidence"),
                          "status": "info" if it["risk"] == "info" else "pending", "final_text": None,
                          "protected_span_id": pspan, "reviewer": None, "reviewed_at": None, "created_at": now})
        with ctx.db.tx():
            ctx.db.insert_many("segments", rows)
            ctx.db.insert_many("preprocess_items", items)
            ctx.db.insert_many("protected_spans", prots)
        stats["segments"] += len(rows)

    for para in iter_paragraphs(path, layout):
        batch.append(para)
        if len(batch) >= BATCH_PARAGRAPHS:
            flush(batch)
            batch = []
    if batch:
        flush(batch)
    # chapters (virtual + detected), ends = next start
    chap_rows = []
    if used_virtual:
        chap_rows.append({"id": virtual_id, "title": None, "source_start": 0, "confidence": 1.0, "virtual": 1,
                          "evidence": "content before first heading" if chapters else "no chapter headings found"})
    chap_rows.extend(chapters)
    for i, c in enumerate(chap_rows):
        c["source_end"] = chap_rows[i + 1]["source_start"] if i + 1 < len(chap_rows) else (vol["char_count"] or 0)
    if len(chap_rows) == 1 and chap_rows[0]["virtual"] and (vol["char_count"] or 0) > 2 * VIRTUAL_CHAPTER_CHARS:
        chap_rows = _virtual_split(ctx, sid, vol, virtual_id)
    with ctx.db.tx():
        for i, c in enumerate(chap_rows):
            ctx.db.insert("chapters", {"id": c["id"], "book_id": book["id"], "snapshot_id": sid, "volume_id": vol["id"],
                                       "ordinal": i, "title": c["title"], "source_start": c["source_start"],
                                       "source_end": c["source_end"], "confidence": c["confidence"],
                                       "evidence": c["evidence"], "virtual": c["virtual"]})
    layouts = dict((jload(get_snapshot(ctx, sid)["stats_json"], {}) or {}).get("layout", {}))
    layouts[vol["id"]] = layout.as_dict()
    update_stats(ctx, sid, layout=layouts)
    ctx.log.app("volume_preprocessed", book_id=book["id"], stage_id="S1", unit_id=vol["id"],
                message=f"volume {vord} preprocessed (hard_wrap={layout.hard_wrap}, width={layout.width})",
                counts=dict(stats))


def _virtual_split(ctx: Ctx, sid: str, vol: dict, virtual_id: str) -> list[dict]:
    """No headings in a long volume: create virtual chapters at paragraph boundaries (no text change). Streaming."""
    chaps = [{"id": f"{virtual_id[:-4]}9000", "title": None, "source_start": 0, "confidence": 0.5, "virtual": 1,
              "evidence": "virtual chapter (no headings; split by size at paragraph boundary)"}]
    cur_start = 0
    n = 0
    batch: list[tuple] = []

    def flush():
        with ctx.db.tx():
            ctx.db.conn.executemany("UPDATE segments SET chapter_id=? WHERE snapshot_id=? AND segment_id=?", batch)
        batch.clear()

    for r in ctx.db.iter("SELECT segment_id, source_start, paragraph_start FROM segments WHERE snapshot_id=? AND "
                         "volume_id=? ORDER BY sequence", (sid, vol["id"])):
        if r["paragraph_start"] and r["source_start"] - cur_start >= VIRTUAL_CHAPTER_CHARS:
            n += 1
            cur_start = r["source_start"]
            chaps.append({"id": f"{virtual_id[:-4]}{9000 + n:04d}", "title": None, "source_start": cur_start,
                          "confidence": 0.5, "virtual": 1, "evidence": "virtual chapter (size split)"})
        batch.append((chaps[-1]["id"], sid, r["segment_id"]))
        if len(batch) >= 5000:
            flush()
    if batch:
        flush()
    for i, c in enumerate(chaps):
        c["source_end"] = chaps[i + 1]["source_start"] if i + 1 < len(chaps) else (vol["char_count"] or 0)
    return chaps


def _groq_correction_unit(ctx: Ctx, book: dict, draft: dict, groq) -> StepResult | None:
    from app.providers.preprocessing.groq_correct import GroqPreprocessor
    from app.scheduler import jobs as J
    sid = draft["id"]
    rows = ctx.db.all("SELECT segment_id, preprocessed_text FROM segments WHERE snapshot_id=? AND spoken=1 "
                      "ORDER BY sequence", (sid,))
    chunks, cur, size = [], [], 0
    for r in rows:
        cur.append(r)
        size += len(r["preprocessed_text"])
        if size >= min(3000, ctx.settings.analysis_chunk_chars):
            chunks.append(cur)
            cur, size = [], 0
    if cur:
        chunks.append(cur)
    update_stats(ctx, sid, groq_units_total=len(chunks))
    model = ctx.settings.text_model("preprocess")
    prov = ctx.settings.text_kind(ctx.settings.text_provider("preprocess"))   # TASK-091: kind (cache key)
    # TASK-079: the key is pinned on the draft at its first correction unit – a provider/model switch afterwards
    # keeps the finished units (the router sends the remaining ones to whichever provider is usable)
    st = jload(get_snapshot(ctx, sid)["stats_json"], {}) or {}
    cfg_hash = st.get("ai_cfg") or stable_hash({"m": model, "pv": 1} | ({"p": prov} if prov != "groq" else {}))
    if not st.get("ai_cfg"):
        update_stats(ctx, sid, ai_cfg=cfg_hash)
    for i, ch in enumerate(chunks):
        uid = f"s1groq_{i:05d}"
        ih = stable_hash([(r["segment_id"], r["preprocessed_text"]) for r in ch])
        if J.unit_get(ctx, "book", book["id"], "S1", uid, ih, cfg_hash):
            continue
        prot: dict[str, list] = {}
        for p in ctx.db.all("SELECT segment_id,start,end FROM protected_spans WHERE snapshot_id=? AND segment_id IN (%s)"
                            % ",".join("?" * len(ch)), (sid, *[r["segment_id"] for r in ch])):
            prot.setdefault(p["segment_id"], []).append((p["start"], p["end"]))
        opts = {"book_id": book["id"], "unit_id": uid, "snapshot_id": sid, "language": book["source_language"],
                "protected": prot, "input_hash": ih}
        items, todo = [], [ch]
        while todo:  # halve on Groq per-request budget overflow (TPM)
            part = todo.pop(0)
            try:
                items.extend(GroqPreprocessor(groq, model).process(part, [], opts).items)
            except RequestTooLarge as e:  # also OutputTruncated (answer cut off): split, never re-send as is
                if len(part) <= 1:
                    if getattr(e, "code", "") == "output_truncated":  # optional proposals: skip this segment
                        ctx.log.app("s1_groq_segment_skipped", book_id=book["id"], stage_id="S1", unit_id=uid,
                                    level="WARNING", message="Groq correction answer cut off for one segment")
                        continue
                    raise
                todo[:0] = [part[:len(part) // 2], part[len(part) // 2:]]
        now = utcnow()
        with ctx.db.tx():
            for it in items:
                ctx.db.insert("preprocess_items", {"id": new_id("pi"), "book_id": book["id"], "snapshot_id": sid,
                                                   "status": "pending", "created_at": now, **it})
        J.unit_done(ctx, "book", book["id"], "S1", uid, ih, cfg_hash, None, None)
        vols = ctx.db.scalar("SELECT COUNT(*) FROM volumes WHERE book_id=?", (book["id"],))
        return StepResult("progress", completed=vols + i + 1, total=vols + len(chunks) + 1, unit_type="chunk", unit_id=uid)
    return None


# ------------------------------------------------------------ verification
def _verify_coverage(ctx: Ctx, book: dict, draft: dict, vols: list[dict]) -> None:
    """Every non-whitespace character of every volume must be inside some segment span (no silent loss)."""
    problems = []
    for v in vols:
        spans = ctx.db.iter("SELECT segment_id, source_start, source_end FROM segments WHERE snapshot_id=? AND volume_id=? "
                            "ORDER BY source_start", (draft["id"], v["id"]))
        pos = 0
        with open(ctx.files.abs(v["decoded_path"]), encoding="utf-8", newline="") as f:
            buf = ""
            buf_start = 0

            def read_until(end: int) -> str:
                nonlocal buf, buf_start
                while buf_start + len(buf) < end:
                    chunk = f.read(1 << 20)
                    if not chunk:
                        break
                    buf += chunk
                return buf

            for sp in spans:
                if sp["source_start"] < pos:
                    problems.append({"volume_id": v["id"], "segment_id": sp["segment_id"], "issue": "overlap"})
                if sp["source_start"] > pos:
                    read_until(sp["source_start"])
                    gap = buf[pos - buf_start: sp["source_start"] - buf_start]
                    if gap.strip(" \t\r\n　 ﻿​‌‍⁠\f\v"):
                        problems.append({"volume_id": v["id"], "at": pos, "issue": "uncovered text",
                                         "length": len(gap)})
                pos = max(pos, sp["source_end"])
                read_until(pos)
                # drop consumed prefix to keep memory bounded
                if pos - buf_start > (1 << 20):
                    cut = pos - buf_start
                    buf = buf[cut:]
                    buf_start = pos
            rest = buf[pos - buf_start:] + f.read()
            if rest.strip(" \t\r\n　 ﻿​‌‍⁠\f\v"):
                problems.append({"volume_id": v["id"], "at": pos, "issue": "uncovered trailing text"})
    update_stats(ctx, draft["id"], coverage={"ok": not problems, "problems": problems[:50]})
    if problems:
        now = utcnow()
        with ctx.db.tx():
            ctx.db.execute("DELETE FROM preprocess_items WHERE snapshot_id=? AND item_type='coverage'", (draft["id"],))
            for p in problems[:200]:
                ctx.db.insert("preprocess_items", {"id": new_id("pi"), "book_id": book["id"], "snapshot_id": draft["id"],
                                                   "segment_id": p.get("segment_id"), "item_type": "coverage",
                                                   "risk": "risky", "reason": f"coverage check failed: {p}",
                                                   "status": "pending", "created_at": now})


def pending_blocking(ctx: Ctx, snapshot_id: str) -> int:
    return int(ctx.db.scalar("SELECT COUNT(*) FROM preprocess_items WHERE snapshot_id=? AND status='pending' "
                             "AND risk IN ('risky','low')", (snapshot_id,)) or 0)


# ================================================================ review API
def decide_item(ctx: Ctx, item_id: str, action: str, final_text: str | None = None) -> dict:
    it = ctx.db.one("SELECT * FROM preprocess_items WHERE id=?", (item_id,))
    if not it:
        raise KeyError(item_id)
    snap = get_snapshot(ctx, it["snapshot_id"])
    if snap["status"] != "draft":
        raise GateError("snapshot is not editable (reopen S1 to create a new version)")
    if it["item_type"] == "coverage":
        raise GateError("coverage failures cannot be approved away; re-run preprocessing")
    now = utcnow()
    before = dict(it)
    if action not in ("approve", "reject", "edit"):
        raise ValueError("action must be approve|reject|edit")
    status = {"approve": "approved", "reject": "rejected", "edit": "edited"}[action]
    with ctx.db.tx():
        if action == "edit":
            if final_text is None:
                raise ValueError("final_text required")
            ctx.db.update("preprocess_items", {"id": item_id}, {"status": status, "final_text": final_text,
                                                                "reviewer": "user", "reviewed_at": now})
        else:
            ctx.db.update("preprocess_items", {"id": item_id}, {"status": status, "reviewer": "user", "reviewed_at": now})
        if it["item_type"] == "protect" and it["protected_span_id"]:
            ctx.db.update("protected_spans", {"id": it["protected_span_id"]},
                          {"status": "protected" if action in ("approve", "edit") else "released", "reviewed_at": now})
        review_event(ctx, book_id=it["book_id"], stage="S1", action=action, item_type=it["item_type"], item_id=item_id,
                     before={"status": before["status"]}, after={"status": status, "final_text": final_text})
    return ctx.db.one("SELECT * FROM preprocess_items WHERE id=?", (item_id,))


def bulk_approve_safe(ctx: Ctx, snapshot_id: str) -> int:
    """Bulk-approve only verified-safe kinds: low-risk spacing fixes and protection suggestions (preservation)."""
    ids = [r["id"] for r in ctx.db.all(
        "SELECT id FROM preprocess_items WHERE snapshot_id=? AND status='pending' AND (risk='low' OR item_type='protect')",
        (snapshot_id,))]
    for i in ids:
        decide_item(ctx, i, "approve")
    return len(ids)


def edit_segment(ctx: Ctx, snapshot_id: str, segment_id: str, new_text: str) -> dict:
    """User direct edit of a whole segment text (recorded as an 'edit' item)."""
    seg = ctx.db.one("SELECT * FROM segments WHERE snapshot_id=? AND segment_id=?", (snapshot_id, segment_id))
    if not seg:
        raise KeyError(segment_id)
    if get_snapshot(ctx, snapshot_id)["status"] != "draft":
        raise GateError("snapshot is not editable")
    if not new_text.strip():
        raise ValueError("segment text cannot be empty (use non_spoken marking instead)")
    iid = new_id("pi")
    with ctx.db.tx():
        ctx.db.insert("preprocess_items", {"id": iid, "book_id": seg["book_id"], "snapshot_id": snapshot_id,
                                           "segment_id": segment_id, "item_type": "edit", "risk": "risky",
                                           "original": seg["preprocessed_text"], "proposed": new_text, "start": 0,
                                           "end": len(seg["preprocessed_text"]), "reason": "user direct edit",
                                           "provider": "user", "status": "edited", "final_text": new_text,
                                           "reviewer": "user", "reviewed_at": utcnow(), "created_at": utcnow()})
        review_event(ctx, book_id=seg["book_id"], stage="S1", action="edit", item_type="segment", item_id=segment_id,
                     before={"text": seg["preprocessed_text"]}, after={"text": new_text})
    return ctx.db.one("SELECT * FROM preprocess_items WHERE id=?", (iid,))


def set_metadata_spoken(ctx: Ctx, snapshot_id: str, segment_id: str, spoken: bool) -> dict:
    """Decide whether a post-metadata block (글 정보) is read aloud. Default is not read (`post_metadata`);
    the decision is a review item, applied when the S1 draft is committed."""
    seg = ctx.db.one("SELECT * FROM segments WHERE snapshot_id=? AND segment_id=?", (snapshot_id, segment_id))
    if not seg:
        raise KeyError(segment_id)
    if seg["run_kind"] != "metadata":
        raise ValueError("only post-metadata blocks can be switched here")
    if get_snapshot(ctx, snapshot_id)["status"] != "draft":
        raise GateError("snapshot is not editable (open a new S1 version first)")
    it = ctx.db.one("SELECT * FROM preprocess_items WHERE snapshot_id=? AND segment_id=? AND item_type='metadata'",
                    (snapshot_id, segment_id))
    now = utcnow()
    status = "approved" if spoken else "rejected"
    with ctx.db.tx():
        if it:
            ctx.db.update("preprocess_items", {"id": it["id"]}, {"status": status, "reviewer": "user", "reviewed_at": now})
        else:
            ctx.db.insert("preprocess_items", {"id": new_id("pi"), "book_id": seg["book_id"], "snapshot_id": snapshot_id,
                                               "segment_id": segment_id, "item_type": "metadata", "risk": "info",
                                               "original": seg["preprocessed_text"][:200], "proposed": None, "start": 0,
                                               "end": len(seg["preprocessed_text"]), "reason": "게시글 정보 낭독 여부",
                                               "provider": "user", "status": status, "reviewer": "user",
                                               "reviewed_at": now, "created_at": now})
        review_event(ctx, book_id=seg["book_id"], stage="S1", action="metadata_spoken" if spoken else "metadata_silent",
                     item_type="segment", item_id=segment_id, before={"spoken": seg["spoken"]}, after={"spoken": int(spoken)})
    return {"segment_id": segment_id, "spoken": bool(spoken)}


def add_protected_span(ctx: Ctx, snapshot_id: str, segment_id: str, text: str, reason: str = "user locked") -> dict:
    seg = ctx.db.one("SELECT * FROM segments WHERE snapshot_id=? AND segment_id=?", (snapshot_id, segment_id))
    if not seg:
        raise KeyError(segment_id)
    if get_snapshot(ctx, snapshot_id)["status"] != "draft":
        raise GateError("snapshot is not editable")
    pos = seg["preprocessed_text"].find(text)
    if pos < 0 or not text:
        raise ValueError("text not found in segment")
    pid = new_id("ps")
    with ctx.db.tx():
        ctx.db.insert("protected_spans", {"id": pid, "book_id": seg["book_id"], "snapshot_id": snapshot_id,
                                          "segment_id": segment_id, "start": pos, "end": pos + len(text), "text": text,
                                          "reason": reason, "origin": "user", "status": "protected", "score": None,
                                          "reviewed_at": utcnow()})
        review_event(ctx, book_id=seg["book_id"], stage="S1", action="protect", item_type="protected_span",
                     item_id=pid, after={"text": text})
    return ctx.db.one("SELECT * FROM protected_spans WHERE id=?", (pid,))


def set_protected_status(ctx: Ctx, span_id: str, protect: bool) -> None:
    sp = ctx.db.one("SELECT * FROM protected_spans WHERE id=?", (span_id,))
    if get_snapshot(ctx, sp["snapshot_id"])["status"] != "draft":
        raise GateError("snapshot is not editable")
    with ctx.db.tx():
        ctx.db.update("protected_spans", {"id": span_id}, {"status": "protected" if protect else "released",
                                                           "reviewed_at": utcnow()})
        ctx.db.execute("UPDATE preprocess_items SET status=?, reviewer='user', reviewed_at=? WHERE protected_span_id=?",
                       ("approved" if protect else "rejected", utcnow(), span_id))
        review_event(ctx, book_id=sp["book_id"], stage="S1", action="protect" if protect else "unprotect",
                     item_type="protected_span", item_id=span_id)


def reopen_s1(ctx: Ctx, book_id: str) -> dict:
    """Create a new editable S1 draft from the committed snapshot (previous version stays immutable)."""
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    base = book["s1_snapshot_id"]
    if not base:
        raise GateError("no committed S1 snapshot to reopen")
    cur = get_snapshot(ctx, book["s1_draft_id"])
    if cur and cur["status"] == "draft":
        return cur
    vols = ctx.db.all("SELECT * FROM volumes WHERE book_id=? ORDER BY ordinal", (book_id,))
    draft = _new_draft(ctx, book, vols, base_snapshot=base)
    with ctx.db.tx():
        c = ctx.db.conn
        c.execute("""INSERT INTO segments SELECT ?, segment_id, book_id, volume_id, chapter_id, sequence, para_index,
                     run_kind, source_start, source_end, preprocessed_text, preprocessed_text, spoken, non_spoken_reason,
                     possible_kind, detected_language, language_confidence, offset_map, paragraph_start, text_hash
                     FROM segments WHERE snapshot_id=?""", (draft["id"], base))
        c.execute("""INSERT INTO chapters SELECT id, book_id, ?, volume_id, ordinal, title, source_start,
                     source_end, confidence, evidence, virtual FROM chapters WHERE snapshot_id=?""",
                  (draft["id"], base))
        c.execute("""INSERT INTO protected_spans SELECT 'ps_' || lower(hex(randomblob(6))), book_id, ?, segment_id, start,
                     end, source_start, source_end, text, reason, origin, status, score, reviewed_at
                     FROM protected_spans WHERE snapshot_id=? AND status='protected'""", (draft["id"], base))
    update_stats(ctx, draft["id"], volumes_done=[v["id"] for v in vols], finalized=True, reopened_from=base)
    ctx.log.app("s1_reopened", book_id=book_id, stage_id="S1", checkpoint_id=draft["id"])
    return draft


# ================================================================== commit
def commit_s1(ctx: Ctx, book_id: str, actor: str = "user") -> dict:
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    draft = get_snapshot(ctx, book["s1_draft_id"])
    if not draft or draft["status"] != "draft":
        raise GateError("no S1 draft to commit")
    stats = jload(draft["stats_json"], {}) or {}
    if not stats.get("finalized"):
        raise GateError("S1 processing has not finished all volumes")
    if not (stats.get("coverage") or {}).get("ok", True):
        raise GateError("S1 coverage verification failed")
    n = pending_blocking(ctx, draft["id"])
    if n:
        raise GateError(f"{n} preprocessing review item(s) still pending")
    sid = draft["id"]
    # 1) apply approved / edited changes (descending offsets per segment)
    changes = ctx.db.all("SELECT * FROM preprocess_items WHERE snapshot_id=? AND status IN ('approved','edited') "
                         "AND item_type IN ('correction','encoding','edit','line_join') ORDER BY segment_id, start DESC",
                         (sid,))
    by_seg: dict[str, list] = {}
    for it in changes:
        by_seg.setdefault(it["segment_id"], []).append(it)
    with ctx.db.tx():
        for seg_id, its in by_seg.items():
            seg = ctx.db.one("SELECT * FROM segments WHERE snapshot_id=? AND segment_id=?", (sid, seg_id))
            text, om = seg["preprocessed_text"], jload(seg["offset_map"], [])
            edits = [i for i in its if i["item_type"] == "edit"]
            if edits:
                last = sorted(edits, key=lambda i: i["reviewed_at"] or "")[-1]
                text, om = apply_edit(text, om, 0, len(text), last["final_text"])
            else:
                applied_upto = None
                for it in sorted(its, key=lambda i: i["start"] or 0, reverse=True):
                    s, e = it["start"], it["end"]
                    if applied_upto is not None and e > applied_upto:
                        continue  # overlapping proposals: keep the later-positioned one
                    new = it["final_text"] if it["status"] == "edited" else it["proposed"]
                    if text[s:e] != it["original"]:
                        continue
                    text, om = apply_edit(text, om, s, e, new)
                    applied_upto = s
            spoken = 1 if any(c.isalnum() for c in text) and seg["run_kind"] != "separator" else 0
            ctx.db.update("segments", {"snapshot_id": sid, "segment_id": seg_id},
                          {"preprocessed_text": text, "offset_map": jdump(om), "text_hash": sha256_text(text),
                           "spoken": spoken, "non_spoken_reason": None if spoken else (seg["non_spoken_reason"] or "no_pronounceable_content")})
        # 1b) post-metadata blocks the user chose to have read aloud (default: not read, `post_metadata`)
        for it in ctx.db.all("SELECT segment_id, status FROM preprocess_items WHERE snapshot_id=? AND item_type='metadata'",
                             (sid,)):
            on = it["status"] in ("approved", "edited")
            ctx.db.update("segments", {"snapshot_id": sid, "segment_id": it["segment_id"]},
                          {"spoken": 1 if on else 0, "non_spoken_reason": None if on else "post_metadata"})
        # 2) relocate protected spans in final text
        for p in ctx.db.all("SELECT p.*, s.preprocessed_text FROM protected_spans p JOIN segments s "
                            "ON s.snapshot_id=p.snapshot_id AND s.segment_id=p.segment_id WHERE p.snapshot_id=?", (sid,)):
            t = p["preprocessed_text"]
            if t[p["start"]:p["end"]] != p["text"]:
                pos = t.find(p["text"])
                if pos < 0:
                    ctx.db.update("protected_spans", {"id": p["id"]}, {"status": "released"})
                    continue
                ctx.db.update("protected_spans", {"id": p["id"]}, {"start": pos, "end": pos + len(p["text"])})
        ctx.db.execute("UPDATE protected_spans SET status='released' WHERE snapshot_id=? AND status='suggested'", (sid,))
    # 3) artifacts + manifest
    manifest = write_s1_artifacts(ctx, book, draft)
    seg_n = ctx.db.scalar("SELECT COUNT(*) FROM segments WHERE snapshot_id=?", (sid,))
    spoken_n = ctx.db.scalar("SELECT COUNT(*) FROM segments WHERE snapshot_id=? AND spoken=1", (sid,))
    prev = book["s1_snapshot_id"]
    commit_snapshot(ctx, sid, stats={"segments": seg_n, "spoken": spoken_n, "committed_by": actor},
                    manifest_sha=manifest["sha256"])
    with ctx.db.tx():
        ctx.db.update("books", {"id": book_id}, {"s1_draft_id": None, "updated_at": utcnow()})
    from app.processing.search import index_source
    index_source(ctx, book_id, sid)
    if prev:
        ctx.log.app("s1_new_version", book_id=book_id, stage_id="S1", checkpoint_id=sid,
                    message="S1 changed: dependent S2/S3 and edition S4–S9 become stale and will be re-validated")
    return get_snapshot(ctx, sid)


# ================================================================ artifacts
def _csv_safe(v) -> str:
    s = "" if v is None else str(v)
    if s[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def write_csv(rows: list[dict], cols: list[str]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    for r in rows:
        w.writerow([_csv_safe(r.get(c)) for c in cols])
    return buf.getvalue()


def volume_label(v: dict) -> str:
    return f"{v['ordinal']:02d}_{re.sub(r'[^0-9A-Za-z가-힣ぁ-んァ-ン一-龥._-]+', '_', v['original_name'].rsplit('/', 1)[-1])}"


def write_text_bundle(ctx: Ctx, *, rows_for_volume, vols: list[dict], chapters: dict, out_dir: str, full_name: str,
                      title: str) -> list[dict]:
    """Write per-volume TXT + one combined TXT (streaming) and verify they match (AT-33)."""
    files = []
    import hashlib
    for v in vols:
        rel = f"{out_dir}/volumes/{volume_label(v)}.txt"
        with ctx.files.atomic_writer(rel) as w:
            cur_ch = None
            para: list[str] = []
            first = True

            def flush_para():
                nonlocal para, first
                if para:
                    line = " ".join(para) + "\n"
                    if not first:
                        w.write("\n")
                    w.write(line)
                    first = False
                    para = []

            for r in rows_for_volume(v):
                if r["chapter_id"] != cur_ch:
                    flush_para()
                    cur_ch = r["chapter_id"]
                    ch = chapters.get(cur_ch) or {}
                    label = f"{MARK} 화 {ch.get('ordinal', 0) + 1}{' (가상)' if ch.get('virtual') else ''} {MARK}\n"
                    if not first:
                        w.write("\n")
                    w.write(label)
                    first = False
                if r["paragraph_start"]:
                    flush_para()
                para.append(r["text"])
            flush_para()
        files.append({"path": rel, "sha256": w.sha256, "size": w.size, "kind": "volume_txt", "volume_id": v["id"]})
    full_rel = f"{out_dir}/{full_name}"
    body_hash_full = hashlib.sha256()
    with ctx.files.atomic_writer(full_rel) as w:
        w.write(f"{MARK} {title} {MARK}\n")
        for v, f in zip(vols, files):
            w.write(f"\n{MARK} 권 {v['ordinal']} — {v['original_name']} {MARK}\n")
            with open(ctx.files.abs(f["path"]), encoding="utf-8") as src:
                for line in src:
                    w.write(line)
                    if line.strip() and not line.startswith(MARK):
                        body_hash_full.update(line.encode())
    files.append({"path": full_rel, "sha256": w.sha256, "size": w.size, "kind": "full_txt"})
    # verification: body lines (markers stripped) identical & same order
    check = hashlib.sha256()
    for f in files[:-1]:
        with open(ctx.files.abs(f["path"]), encoding="utf-8") as src:
            for line in src:
                if line.strip() and not line.startswith(MARK):
                    check.update(line.encode())
    if check.hexdigest() != body_hash_full.hexdigest():
        raise RuntimeError("combined TXT does not match per-volume TXT content/order")
    files[-1]["verified_against_volumes"] = True
    return files


def write_s1_artifacts(ctx: Ctx, book: dict, snap: dict) -> dict:
    sid = snap["id"]
    out = f"{ctx.files.book_dir(book['id'])}/preprocessed/{sid}"
    vols = ctx.db.all("SELECT * FROM volumes WHERE book_id=? ORDER BY ordinal", (book["id"],))
    chapters = {c["id"]: c for c in ctx.db.all("SELECT * FROM chapters WHERE snapshot_id=?", (sid,))}

    def rows_for_volume(v):
        for r in ctx.db.iter("SELECT chapter_id, paragraph_start, preprocessed_text AS text FROM segments "
                             "WHERE snapshot_id=? AND volume_id=? ORDER BY sequence", (sid, v["id"])):
            yield r

    files = write_text_bundle(ctx, rows_for_volume=rows_for_volume, vols=vols, chapters=chapters, out_dir=out,
                              full_name="full_preprocessed.txt", title=book["title"])
    # JSONL shards
    prot: dict[str, list] = {}
    for p in ctx.db.iter("SELECT * FROM protected_spans WHERE snapshot_id=? AND status='protected'", (sid,)):
        prot.setdefault(p["segment_id"], []).append({"start": p["start"], "end": p["end"], "text": p["text"],
                                                     "reason": p["reason"], "origin": p["origin"]})
    shard, n, w = 0, 0, None
    omw = ctx.files.atomic_writer(f"{out}/offset_map.jsonl")
    for r in ctx.db.iter("SELECT * FROM segments WHERE snapshot_id=? ORDER BY sequence", (sid,)):
        if w is None or n >= SHARD_SIZE:
            if w is not None:
                w.__exit__(None, None, None)
                files.append({"path": w_rel, "sha256": w.sha256, "size": w.size, "kind": "segments_jsonl", "count": n})
            shard += 1
            n = 0
            w_rel = f"{out}/segments_{shard:04d}.jsonl"
            w = ctx.files.atomic_writer(w_rel)
        rec = {"source_segment_id": r["segment_id"], "book_id": r["book_id"], "volume_id": r["volume_id"],
               "chapter_id": r["chapter_id"], "sequence": r["sequence"],
               "source_spans": [{"volume_id": r["volume_id"], "start": r["source_start"], "end": r["source_end"]}],
               "preprocessed_text": r["preprocessed_text"], "protected_spans": prot.get(r["segment_id"], []),
               "spoken": bool(r["spoken"]), "non_spoken_reason": r["non_spoken_reason"],
               "possible_kind": r["possible_kind"], "detected_language": r["detected_language"],
               "paragraph_start": bool(r["paragraph_start"]), "version": snap["version"], "snapshot_id": sid}
        w.write(jdump(rec) + "\n")
        omw.write(jdump({"source_segment_id": r["segment_id"], "volume_id": r["volume_id"],
                         "map": jload(r["offset_map"], [])}) + "\n")
        n += 1
    if w is not None:
        w.__exit__(None, None, None)
        files.append({"path": w_rel, "sha256": w.sha256, "size": w.size, "kind": "segments_jsonl", "count": n})
    omw.__exit__(None, None, None)
    files.append({"path": f"{out}/offset_map.jsonl", "sha256": omw.sha256, "size": omw.size, "kind": "offset_map"})
    # diff (only changed segments) – compare with original decoded source slices
    dw = ctx.files.atomic_writer(f"{out}/diff.jsonl")
    tw = ctx.files.atomic_writer(f"{out}/diff.txt")
    for v in vols:
        with open(ctx.files.abs(v["decoded_path"]), encoding="utf-8", newline="") as f:
            src = _SlidingReader(f)
            for r in ctx.db.iter("SELECT segment_id, source_start, source_end, preprocessed_text FROM segments "
                                 "WHERE snapshot_id=? AND volume_id=? ORDER BY source_start", (sid, v["id"])):
                orig = src.slice(r["source_start"], r["source_end"])
                if orig != r["preprocessed_text"]:
                    dw.write(jdump({"source_segment_id": r["segment_id"], "volume_id": v["id"],
                                    "source_start": r["source_start"], "source_end": r["source_end"],
                                    "original": orig, "preprocessed": r["preprocessed_text"]}) + "\n")
                    tw.write(f"@@ {r['segment_id']} [{v['id']} {r['source_start']}:{r['source_end']}]\n- {orig!r}\n+ {r['preprocessed_text']!r}\n")
    dw.__exit__(None, None, None)
    tw.__exit__(None, None, None)
    files.append({"path": f"{out}/diff.jsonl", "sha256": dw.sha256, "size": dw.size, "kind": "diff"})
    files.append({"path": f"{out}/diff.txt", "sha256": tw.sha256, "size": tw.size, "kind": "diff_txt"})
    pw = ctx.files.atomic_writer(f"{out}/protected_spans.jsonl")
    for p in ctx.db.iter("SELECT * FROM protected_spans WHERE snapshot_id=? ORDER BY segment_id, start", (sid,)):
        pw.write(jdump({k: p[k] for k in ("id", "segment_id", "start", "end", "source_start", "source_end", "text",
                                          "reason", "origin", "status")}) + "\n")
    pw.__exit__(None, None, None)
    files.append({"path": f"{out}/protected_spans.jsonl", "sha256": pw.sha256, "size": pw.size, "kind": "protected"})
    items = ctx.db.all("SELECT * FROM preprocess_items WHERE snapshot_id=? ORDER BY created_at", (sid,))
    cols = ["id", "segment_id", "item_type", "risk", "status", "original", "proposed", "final_text", "reason",
            "provider", "model", "confidence", "reviewer", "reviewed_at"]
    for name, content, kind in (("review_items.jsonl", "".join(jdump({c: i[c] for c in cols}) + "\n" for i in items), "review_jsonl"),
                                ("review_items.csv", write_csv(items, cols), "review_csv"),
                                ("chapters.json", jdump(sorted(chapters.values(), key=lambda c: (c["volume_id"], c["ordinal"]))), "chapters")):
        sha, size = ctx.files.atomic_write_text(f"{out}/{name}", content)
        files.append({"path": f"{out}/{name}", "sha256": sha, "size": size, "kind": kind})
    manifest = {"book_id": book["id"], "stage": "S1", "snapshot_id": sid, "version": snap["version"],
                "input_snapshot_ids": jload(snap["input_snapshot_ids"], {}), "config_hash": snap["config_hash"],
                "provider": snap["provider"], "model": snap["model"], "created_at": utcnow(),
                "files": [{**f, "path": f["path"][len(out) + 1:]} for f in files]}
    msha, msize = ctx.files.atomic_write_json(f"{out}/manifest.json", manifest)
    for f in files + [{"path": f"{out}/manifest.json", "sha256": msha, "size": msize, "kind": "manifest"}]:
        register_artifact(ctx, book_id=book["id"], stage="S1", rel_path=f["path"], kind=f["kind"], sha256=f["sha256"],
                          size=f["size"], snapshot_id=sid)
    return {"sha256": msha, "manifest": manifest}


class _SlidingReader:
    """Random-ish access to a text file in increasing offset order with bounded memory."""

    def __init__(self, f):
        self.f = f
        self.buf = ""
        self.start = 0

    def slice(self, a: int, b: int) -> str:
        while self.start + len(self.buf) < b:
            chunk = self.f.read(1 << 20)
            if not chunk:
                break
            self.buf += chunk
        if a - self.start > (1 << 20):
            cut = a - self.start
            self.buf = self.buf[cut:]
            self.start = a
        return self.buf[a - self.start:b - self.start]
