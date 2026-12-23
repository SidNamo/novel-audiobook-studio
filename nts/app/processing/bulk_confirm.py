"""'신뢰도 X 이상 일괄 저장' on the '확인 필요' card (TASK-087).

Saves the speaker the model proposed for every listed segment whose model confidence is at least the threshold, as
ordinary product decisions – the same `source_overrides` row (origin 'user') that [화자 저장] / [모델값 확정] write – in
one transaction under one batch id, so the batch can be undone as a whole.

Targets (S2 card: 미상 화자 / 화자 확인 필요; S3 card: the same two + 낮은 신뢰도 pending items), limited to the kind
filter of the card when one is chosen:

* a segment whose current speaker is decided (화자 확인 필요 / 낮은 신뢰도) → that speaker ("current"); kind, emotion and
  delivery stay the model's values (= [모델값 확정]);
* a segment with an unknown speaker (미상 화자) → its first speaker candidate that is a live registry entry ("candidate"),
  else the acting analysis' suggested speaker ("suggestion"); kind/emotion/delivery are the model's;
* nothing to propose (no usable candidate, model guess also unknown), failed chunks, gender / provisional-entity rows,
  character-merge proposals and kind conflicts are never included – each of those needs a different action.

Lock: a bulk decision is a full product decision (same lock as a single save – S2 re-runs keep it while the text is the
same and the acting analysis treats it as fixed input). It is marked in the override note (`bulk_confidence:<batch>`)
and in `bulk_decisions` with the threshold, and [되돌리기] restores the row it replaced, skipping segments the user
changed again after the batch.
"""
from __future__ import annotations

import hashlib
import math

from app.context import Ctx
from app.domain.model import UNKNOWN_ID
from app.processing.snapshots import review_event
from app.scheduler.steps import GateError
from app.storage.db import jdump, jload, new_id, utcnow

SOURCE = "bulk_confidence"
ELIGIBLE = {"S2": ("speaker_unknown", "needs_review"), "S3": ("speaker_unknown", "needs_review", "low_confidence")}
NOT_COVERED = ("failed_chunk", "gender", "provisional", "character_merge", "kind_conflict")
EXAMPLES = 5
TEXT_MAX = 120
_OV_COLS = ("book_id", "segment_id", "text_hash", "kind", "speaker_id", "emotion", "delivery", "decided_at", "note",
            "origin", "s2_snapshot_id")


def note_for(batch_id: str) -> str:
    return f"{SOURCE}:{batch_id}"


def _threshold(v) -> float:
    try:
        t = float(v)
    except (TypeError, ValueError):
        raise ValueError("threshold must be a number between 0 and 1")
    if math.isnan(t) or t < 0 or t > 1:
        raise ValueError("threshold must be a number between 0 and 1")
    return round(t, 2)


def _book(ctx: Ctx, book_id: str) -> dict:
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    if not b:
        raise KeyError(book_id)
    return b


def _kinds(stage: str, kind: str | None) -> list[str]:
    stage = (stage or "").upper()
    if stage not in ELIGIBLE:
        raise ValueError("일괄 저장은 S2·S3 '확인 필요' 칸에서만 합니다")
    if not kind:
        return list(ELIGIBLE[stage])
    return [kind] if kind in ELIGIBLE[stage] else []


def _rows(ctx: Ctx, book: dict, stage: str, kinds: list[str]) -> list[dict]:
    """Every listed segment of the given kinds (any confidence) with what is needed to propose a speaker."""
    if not kinds:
        return []
    cols = ("a.segment_id, s.sequence, s.preprocessed_text, s.text_hash, a.kind, a.speaker_id, a.speaker_candidates, "
            "a.emotion, a.delivery, a.confidence")
    if stage == "S2":
        from app.processing.review_items import _S2_COND, _S2_FROM
        sid = book["s2_draft_id"] or book["s2_snapshot_id"] or ""
        case = " ".join(f"WHEN {_S2_COND[k]} THEN '{k}'" for k in kinds)
        return ctx.db.all(f"SELECT {cols}, CASE {case} END AS _k {_S2_FROM} AND ({' OR '.join(_S2_COND[k] for k in kinds)})"
                          f" ORDER BY s.sequence", (book["s1_snapshot_id"] or "", book["id"], sid))
    rows = ctx.db.all(
        f"SELECT {cols}, i.item_type AS _k FROM source_review_items i "
        "JOIN segments s ON s.snapshot_id=? AND s.segment_id=i.segment_id "
        "JOIN source_annotations a ON a.snapshot_id=i.s2_snapshot_id AND a.segment_id=i.segment_id "
        f"WHERE i.s2_snapshot_id=? AND i.status='pending' AND i.item_type IN ({','.join('?' * len(kinds))}) "
        "ORDER BY s.sequence", (book["s1_snapshot_id"] or "", book["s2_snapshot_id"] or "", *kinds))
    seen, out = set(), []
    for r in rows:  # one row per segment
        if r["segment_id"] not in seen:
            seen.add(r["segment_id"])
            out.append(r)
    return out


def _live(ctx: Ctx, book_id: str) -> tuple[dict, callable]:
    chars = {c["id"]: c for c in ctx.db.all("SELECT id, name, merged_into, archived_at FROM characters WHERE book_id=?",
                                            (book_id,))}

    def resolve(cid) -> str | None:
        seen = set()
        while isinstance(cid, str) and cid in chars and chars[cid]["merged_into"] and cid not in seen:
            seen.add(cid)
            cid = chars[cid]["merged_into"]
        if not isinstance(cid, str) or cid == UNKNOWN_ID or cid not in chars or chars[cid]["archived_at"]:
            return None
        return cid
    return chars, resolve


def targets(ctx: Ctx, book_id: str, stage: str, kind: str | None, threshold) -> dict:
    """What a bulk save with this threshold would write (proposals ordered by confidence high→low, then book order)."""
    book = _book(ctx, book_id)
    stage = (stage or "").upper()
    thr = _threshold(threshold)
    kinds = _kinds(stage, kind)
    rows = _rows(ctx, book, stage, kinds)
    chars, resolve = _live(ctx, book_id)
    sugg: dict[str, str] = {}
    unknown_ids = [r["segment_id"] for r in rows if resolve(r["speaker_id"]) is None]
    for i in range(0, len(unknown_ids), 500):
        part = unknown_ids[i:i + 500]
        for p in ctx.db.all(f"SELECT segment_id, suggested_speaker FROM performance_annotations WHERE book_id=? AND "
                            f"suggested_speaker IS NOT NULL AND segment_id IN ({','.join('?' * len(part))})",
                            (book_id, *part)):
            sugg[p["segment_id"]] = p["suggested_speaker"]
    out, below, none = [], 0, 0
    for r in rows:
        conf = r["confidence"]
        if conf is None or conf + 1e-9 < thr:
            below += 1
            continue
        spk, src = resolve(r["speaker_id"]), "current"
        if spk is None:
            src = "candidate"
            spk = next((x for x in (resolve(c) for c in (jload(r["speaker_candidates"], []) or [])
                                    if isinstance(c, str)) if x), None)
        if spk is None and sugg.get(r["segment_id"]):
            spk, src = resolve(sugg[r["segment_id"]]), "suggestion"
        if spk is None:
            none += 1
            continue
        out.append({"segment_id": r["segment_id"], "kind": r["_k"], "sequence": r["sequence"],
                    "text": r["preprocessed_text"] or "", "text_hash": r["text_hash"], "confidence": conf,
                    "speaker_id": spk, "speaker_name": chars[spk]["name"], "from": src, "seg_kind": r["kind"],
                    "emotion": r["emotion"], "delivery": r["delivery"]})
    out.sort(key=lambda t: (-t["confidence"], t["sequence"] if t["sequence"] is not None else -1))
    token = hashlib.sha1("|".join(f"{t['segment_id']}={t['speaker_id']}" for t in out).encode()).hexdigest()[:16]
    return {"book": book, "stage": stage, "kind": kind or None, "kinds": kinds, "threshold": thr, "targets": out,
            "token": token, "excluded": {"below_threshold": below, "no_proposal": none}}


def _band(conf: float) -> float:
    return min(1.0, math.floor(conf * 20 + 1e-9) / 20)


def preview(ctx: Ctx, book_id: str, stage: str, kind: str | None, threshold) -> dict:
    t = targets(ctx, book_id, stage, kind, threshold)
    ts = t["targets"]
    spk: dict[str, dict] = {}
    for x in ts:
        e = spk.setdefault(x["speaker_id"], {"speaker_id": x["speaker_id"], "name": x["speaker_name"], "n": 0})
        e["n"] += 1
    bands: dict[float, int] = {}
    for x in ts:
        bands[_band(x["confidence"])] = bands.get(_band(x["confidence"]), 0) + 1
    by_kind: dict[str, int] = {}
    by_from: dict[str, int] = {}
    for x in ts:
        by_kind[x["kind"]] = by_kind.get(x["kind"], 0) + 1
        by_from[x["from"]] = by_from.get(x["from"], 0) + 1
    return {"stage": t["stage"], "kind": t["kind"], "kinds": t["kinds"], "threshold": t["threshold"], "count": len(ts),
            "token": t["token"], "excluded": t["excluded"], "not_covered": list(NOT_COVERED),
            "by_speaker": sorted(spk.values(), key=lambda e: (-e["n"], e["name"] or "")),
            "by_band": [{"from": b, "to": min(1.0, round(b + 0.05, 2)), "n": n} for b, n in sorted(bands.items(), reverse=True)],
            "by_kind": by_kind, "by_from": by_from,
            "examples": [{k: x[k] for k in ("segment_id", "sequence", "kind", "confidence", "speaker_id", "speaker_name",
                                            "from")} | {"text": x["text"][:TEXT_MAX] + ("…" if len(x["text"]) > TEXT_MAX
                                                                                       else "")}
                         for x in ts[:EXAMPLES]]}


def apply(ctx: Ctx, book_id: str, stage: str, kind: str | None, threshold, token: str | None) -> dict:
    """Write the previewed decisions. `token` is the preview's: if the targets changed since, nothing is written."""
    t = targets(ctx, book_id, stage, kind, threshold)
    if not token or token != t["token"]:
        raise GateError("미리 보기 이후 목록이 바뀌었습니다 – 미리 보기를 다시 열어 확인하세요")
    ts = t["targets"]
    if not ts:
        raise ValueError("저장할 구간이 없습니다")
    book = t["book"]
    bid, now = new_id("bulk"), utcnow()
    note = note_for(bid)
    s2 = book["s2_snapshot_id"] or ""
    by_spk: dict[str, int] = {}
    with ctx.db.tx():
        for x in ts:
            old = ctx.db.one("SELECT * FROM source_overrides WHERE book_id=? AND segment_id=?", (book_id, x["segment_id"]))
            before = {k: old.get(k) for k in _OV_COLS} if old else None
            after = {"text_hash": x["text_hash"], "kind": x["seg_kind"], "speaker_id": x["speaker_id"],
                     "emotion": x["emotion"], "delivery": x["delivery"], "confidence": x["confidence"], "from": x["from"]}
            ctx.db.execute(
                "INSERT INTO source_overrides(book_id,segment_id,text_hash,kind,speaker_id,emotion,delivery,decided_at,note,"
                "origin,s2_snapshot_id) VALUES(?,?,?,?,?,?,?,?,?,'user',NULL) ON CONFLICT(book_id,segment_id) DO UPDATE "
                "SET text_hash=excluded.text_hash, kind=excluded.kind, speaker_id=excluded.speaker_id, "
                "emotion=excluded.emotion, delivery=excluded.delivery, decided_at=excluded.decided_at, "
                "note=excluded.note, origin='user', s2_snapshot_id=NULL",
                (book_id, x["segment_id"], x["text_hash"], x["seg_kind"], x["speaker_id"], x["emotion"], x["delivery"],
                 now, note))
            items = [r["id"] for r in ctx.db.all(
                "SELECT id FROM source_review_items WHERE s2_snapshot_id=? AND segment_id=? AND status IN ('pending','auto')",
                (s2, x["segment_id"]))] if s2 else []
            if items:
                ctx.db.execute(f"UPDATE source_review_items SET status='resolved', resolved_at=?, resolution=? WHERE id IN "
                               f"({','.join('?' * len(items))})",
                               (now, jdump({k: after[k] for k in ("kind", "speaker_id", "emotion", "delivery")}
                                           | {"source": SOURCE, "batch": bid}), *items))
            ctx.db.insert("bulk_decision_items", {"batch_id": bid, "segment_id": x["segment_id"],
                                                  "before": jdump(before) if before else None, "after": jdump(after),
                                                  "item_ids": jdump(items) if items else None})
            by_spk[x["speaker_id"]] = by_spk.get(x["speaker_id"], 0) + 1
        summary = {"by_speaker": by_spk, "kinds": t["kinds"], "excluded": t["excluded"]}
        ctx.db.insert("bulk_decisions", {"id": bid, "book_id": book_id, "stage": t["stage"], "kind": t["kind"],
                                         "threshold": t["threshold"], "source": SOURCE, "count": len(ts),
                                         "summary": jdump(summary), "created_at": now})
        review_event(ctx, book_id=book_id, stage=t["stage"], action="bulk_set_annotation", item_type="bulk",
                     item_id=bid, after={"source": SOURCE, "threshold": t["threshold"], "kind": t["kind"],
                                         "count": len(ts), "by_speaker": by_spk})
    ctx.log.app("bulk_confidence_saved", book_id=book_id, stage_id=t["stage"], batch_id=bid, kind=t["kind"],
                 threshold=t["threshold"], count=len(ts))
    return {"batch_id": bid, "count": len(ts), "threshold": t["threshold"], "kind": t["kind"]}


def _still_ours(ctx: Ctx, book_id: str, batch_id: str) -> int:
    return int(ctx.db.scalar("SELECT COUNT(*) FROM bulk_decision_items i JOIN source_overrides o ON o.book_id=? AND "
                             "o.segment_id=i.segment_id AND o.note=? WHERE i.batch_id=?",
                             (book_id, note_for(batch_id), batch_id)) or 0)


def undo(ctx: Ctx, book_id: str, batch_id: str) -> dict:
    """Restore what the batch replaced. A segment whose decision is no longer this batch's (the user saved it again
    afterwards) is left as it is."""
    _book(ctx, book_id)
    b = ctx.db.one("SELECT * FROM bulk_decisions WHERE id=? AND book_id=?", (batch_id, book_id))
    if not b:
        raise KeyError(batch_id)
    if b["undone_at"]:
        raise GateError("이미 되돌린 일괄 저장입니다")
    note = note_for(batch_id)
    restored = skipped = 0
    now = utcnow()
    with ctx.db.tx():
        for it in ctx.db.all("SELECT * FROM bulk_decision_items WHERE batch_id=?", (batch_id,)):
            cur = ctx.db.one("SELECT note, origin FROM source_overrides WHERE book_id=? AND segment_id=?",
                             (book_id, it["segment_id"]))
            if not cur or cur["note"] != note:
                skipped += 1
                continue
            before = jload(it["before"], None)
            if before:
                ctx.db.execute(f"UPDATE source_overrides SET {', '.join(f'{k}=?' for k in _OV_COLS[2:])} "
                               f"WHERE book_id=? AND segment_id=?",
                               (*[before.get(k) for k in _OV_COLS[2:]], book_id, it["segment_id"]))
            else:
                ctx.db.execute("DELETE FROM source_overrides WHERE book_id=? AND segment_id=?", (book_id, it["segment_id"]))
            items = jload(it["item_ids"], []) or []
            if items:
                ctx.db.execute(f"UPDATE source_review_items SET status='pending', resolved_at=NULL, resolution=NULL "
                               f"WHERE status='resolved' AND id IN ({','.join('?' * len(items))})", tuple(items))
            restored += 1
        ctx.db.update("bulk_decisions", {"id": batch_id}, {"undone_at": now, "undo_restored": restored,
                                                           "undo_skipped": skipped})
        review_event(ctx, book_id=book_id, stage=b["stage"], action="bulk_undo", item_type="bulk", item_id=batch_id,
                     after={"restored": restored, "skipped": skipped})
    ctx.log.app("bulk_confidence_undone", book_id=book_id, batch_id=batch_id, restored=restored, skipped=skipped)
    return {"batch_id": batch_id, "restored": restored, "skipped": skipped}


def card_info(ctx: Ctx, book_id: str, stage: str) -> dict:
    """For the card: which kinds a bulk save covers, and the recent batches that can still be undone."""
    recent = []
    for b in ctx.db.all("SELECT * FROM bulk_decisions WHERE book_id=? AND undone_at IS NULL ORDER BY created_at DESC "
                        "LIMIT 3", (book_id,)):
        n = _still_ours(ctx, book_id, b["id"])
        if n:
            recent.append({"id": b["id"], "stage": b["stage"], "kind": b["kind"], "threshold": b["threshold"],
                           "count": b["count"], "still": n, "created_at": b["created_at"]})
    return {"kinds": list(ELIGIBLE.get(stage, ())), "recent": recent}
