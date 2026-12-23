"""'확인 필요' items of one review stage, gathered for the card under the stepper (TASK-086).

One list per stage screen, made only of things that still need the user, with counts per kind:

* S2 (draft or committed analysis): failed analysis chunks (chunk_plans, same source as TASK-083), spoken segments
  whose speaker is unknown, segments the model flagged (`needs_review`), characters whose gender needs a decision,
  provisional (unnamed) entities the user has not confirmed. A segment the user already decided (a valid
  `source_overrides` row – S3 save / model value confirmed / automatic assignment) is no longer listed.
* S3: pending `source_review_items` by item type, plus the same two character kinds.
* S4: failed translation chunks.
* S5: pending `localization_review_items` of the working S4/S5 snapshot by item type.
* S8: pending `tts_review_items` of the latest S8 – failed synthesis (no clip) and flagged clips.

Failed chunks are only counted here; the card shows them with the TASK-083 box (the chunks and the two buttons) and
they are not part of the paged list. Every query reads one snapshot by its primary key / index prefix and only the
columns the card shows, so an 8,000-segment book answers in a few milliseconds.
"""
from __future__ import annotations

from typing import Callable

from app.context import Ctx
from app.domain.model import UNKNOWN_ID
from app.storage.db import jload

STAGES = ("S0", "S2", "S3", "S4", "S5", "S8")
# TASK-087: order of the segment rows – model confidence high→low (default), low→high, or book order. A segment
# without a confidence sorts last both ways; ties keep book order. S4/S5/S8 rows have no confidence (book order).
SORTS = ("confidence_desc", "confidence_asc", "sequence")
TEXT_MAX = 300
CHAR_KINDS = ("gender", "provisional")


class Kind:
    def __init__(self, kind: str, count: int, fetch: Callable[[int, int], list[dict]] | None, unit: str = "item",
                 group: Callable[[list[str], int, int], list[dict]] | None = None):
        # group: fetch for several segment kinds at once (one ordering across them – the 'all' list sorted by
        # confidence); kinds that share the same group function are listed together
        self.kind, self.count, self.fetch, self.unit, self.group = kind, count, fetch, unit, group


def _order(sort: str, seq: str = "s.sequence") -> str:
    if sort == "confidence_desc":
        return f"(a.confidence IS NULL), a.confidence DESC, {seq}"
    if sort == "confidence_asc":
        return f"(a.confidence IS NULL), a.confidence ASC, {seq}"
    return seq


def _cut(t: str | None) -> str:
    t = t or ""
    return t if len(t) <= TEXT_MAX else t[:TEXT_MAX] + "…"


# ------------------------------------------------------------------ characters (S2 / S3)
def _char_kinds(ctx: Ctx, book_id: str) -> list[Kind]:
    from app.processing.gender import needs_gender_review, voice_gender
    chars = ctx.db.all("SELECT * FROM characters WHERE book_id=? AND role='character' AND merged_into IS NULL "
                       "AND archived_at IS NULL ORDER BY id", (book_id,))
    al: dict[str, list] = {}
    for a in ctx.db.all("SELECT character_id, alias FROM character_aliases WHERE book_id=?", (book_id,)):
        al.setdefault(a["character_id"], []).append(a["alias"])

    def row(kind: str, c: dict) -> dict:
        keep = ("id", "name", "description", "description_ko", "gender", "age", "provisional", "entity_type",
                "manual", "origin", "first_segment_id", "gender_source", "gender_confidence", "gender_review",
                "gender_basis", "age_source")
        return {"key": f"{kind}:{c['id']}", "kind": kind, "character": {**{k: c.get(k) for k in keep},
                                                                        "aliases": al.get(c["id"], []),
                                                                        "gender_view": voice_gender(c)}}
    g = [row("gender", c) for c in chars if needs_gender_review(c)]
    p = [row("provisional", c) for c in chars if c.get("provisional") and not c.get("manual")]
    return [Kind("gender", len(g), lambda o, n: g[o:o + n], "person"),
            Kind("provisional", len(p), lambda o, n: p[o:o + n], "person")]


def _failed(ctx: Ctx, snap: dict | None, scope_type: str, scope_id: str, stage: str) -> tuple[Kind, dict]:
    from app.processing import chunkplan as CP
    fc = CP.failed_view(ctx, snap["id"] if snap and snap["status"] == "draft" else None, scope_type, scope_id, stage)
    return Kind("failed_chunk", fc["count"], None, "chunk"), fc


# ------------------------------------------------------------------ S0 (OCR books, TASK-088)
def _s0(ctx: Ctx, book: dict) -> tuple[list[Kind], dict]:
    if book["upload_kind"] not in ("pdf", "images"):
        return [], {}
    from app.processing import ocr_import as OCR
    out = []
    for kind, rows in OCR.review_kinds(ctx, book["id"]):
        out.append(Kind(kind, len(rows), (lambda rs: lambda o, n: rs[o:o + n])(rows), "page"))
    return out, {}


# ------------------------------------------------------------------ S2
_S2_COLS = ("a.segment_id, s.sequence, s.preprocessed_text, s.volume_id, s.source_start, s.source_end, a.kind, "
            "a.speaker_id, a.speaker_candidates, a.emotion, a.delivery, a.confidence, a.review_reason, a.review_status")
_S2_FROM = ("FROM source_annotations a JOIN segments s ON s.snapshot_id=? AND s.segment_id=a.segment_id "
            "LEFT JOIN source_overrides o ON o.book_id=? AND o.segment_id=a.segment_id "
            "WHERE a.snapshot_id=? AND s.spoken=1 AND (o.segment_id IS NULL OR (o.text_hash IS NOT NULL AND "
            "o.text_hash!=IFNULL(s.text_hash,'')))")
_S2_COND = {"speaker_unknown": "(a.speaker_id IS NULL OR a.speaker_id='unknown')",
            "needs_review": "a.needs_review=1 AND a.speaker_id IS NOT NULL AND a.speaker_id!='unknown'"}


def _seg_row(kind: str, r: dict, **extra) -> dict:
    return {"key": f"{kind}:{r.get('item_id') or r['segment_id']}", "kind": kind, "segment_id": r["segment_id"],
            "sequence": r.get("sequence"), "text": _cut(r.get("preprocessed_text")), "volume_id": r.get("volume_id"),
            "source_start": r.get("source_start"), "source_end": r.get("source_end"), "seg_kind": r.get("kind"),
            "speaker_id": r.get("speaker_id"), "emotion": r.get("emotion"), "delivery": r.get("delivery"),
            "confidence": r.get("confidence"), "reason": r.get("review_reason"),
            "candidates": [x for x in (jload(r.get("speaker_candidates"), []) or []) if isinstance(x, str)],
            **extra}


def _s2(ctx: Ctx, book: dict, sort: str = "sequence") -> tuple[list[Kind], dict]:
    sid = book["s2_draft_id"] or book["s2_snapshot_id"] or ""
    snap = ctx.db.one("SELECT id, status FROM stage_snapshots WHERE id=?", (sid,))
    fk, fc = _failed(ctx, snap, "book", book["id"], "S2")
    args = (book["s1_snapshot_id"] or "", book["id"], sid)
    cnt = ctx.db.one(f"SELECT SUM(CASE WHEN {_S2_COND['speaker_unknown']} THEN 1 ELSE 0 END) AS u, "
                     f"SUM(CASE WHEN {_S2_COND['needs_review']} THEN 1 ELSE 0 END) AS r {_S2_FROM}", args) or {}

    def group(ks: list[str], o: int, n: int) -> list[dict]:
        case = " ".join(f"WHEN {_S2_COND[k]} THEN '{k}'" for k in ks)
        rows = ctx.db.all(f"SELECT {_S2_COLS}, CASE {case} END AS _k {_S2_FROM} AND "
                          f"({' OR '.join(_S2_COND[k] for k in ks)}) ORDER BY {_order(sort)} LIMIT ? OFFSET ?",
                          (*args, n, o))
        return [_seg_row(r["_k"], r) for r in rows]

    def fetch(kind: str):
        return lambda o, n: group([kind], o, n)
    kinds = [fk, Kind("speaker_unknown", int(cnt.get("u") or 0), fetch("speaker_unknown"), "segment", group),
             Kind("needs_review", int(cnt.get("r") or 0), fetch("needs_review"), "segment", group),
             *_char_kinds(ctx, book["id"])]
    return kinds, {"failed_chunks": fc, "snapshot_id": sid or None,
                   "snapshot_status": snap["status"] if snap else None,
                   "s3_ready": bool(book["s2_snapshot_id"]) and not book["s2_draft_id"]}


# ------------------------------------------------------------------ S3
S3_TYPES = ("speaker_unknown", "needs_review", "low_confidence", "kind_conflict", "character_merge")


def _s3(ctx: Ctx, book: dict, sort: str = "sequence") -> tuple[list[Kind], dict]:
    s2 = book["s2_snapshot_id"] or ""
    counts = {r["item_type"]: r["n"] for r in ctx.db.all(
        "SELECT item_type, COUNT(*) AS n FROM source_review_items WHERE s2_snapshot_id=? AND status='pending' "
        "GROUP BY item_type", (s2,))}
    types = list(S3_TYPES) + sorted(t for t in counts if t not in S3_TYPES)

    def group(ts: list[str], o: int, n: int) -> list[dict]:
        rows = ctx.db.all(
            "SELECT i.id AS item_id, i.item_type, i.segment_id, i.reason AS item_reason, s.sequence, "
            "s.preprocessed_text, s.volume_id, s.source_start, s.source_end, a.kind, a.speaker_id, "
            "a.speaker_candidates, a.emotion, a.delivery, a.confidence, a.review_reason, a.review_status "
            "FROM source_review_items i LEFT JOIN segments s ON s.snapshot_id=? AND s.segment_id=i.segment_id "
            "LEFT JOIN source_annotations a ON a.snapshot_id=i.s2_snapshot_id AND a.segment_id=i.segment_id "
            f"WHERE i.s2_snapshot_id=? AND i.status='pending' AND i.item_type IN ({','.join('?' * len(ts))}) "
            f"ORDER BY {_order(sort, 'IFNULL(s.sequence, -1)')}, i.created_at LIMIT ? OFFSET ?",
            (book["s1_snapshot_id"] or "", s2, *ts, n, o))
        out = []
        for r in rows:
            t = r["item_type"]
            if r["segment_id"] is None:  # character merge proposal
                out.append({"key": f"{t}:{r['item_id']}", "kind": t, "item_id": r["item_id"],
                            "reason": r["item_reason"]})
            else:
                out.append(_seg_row(t, {**r, "review_reason": r["item_reason"] or r["review_reason"]},
                                    item_id=r["item_id"], model_reason=r["review_reason"]))
        return out

    def fetch(t: str):
        return lambda o, n: group([t], o, n)
    kinds = [Kind(t, int(counts.get(t, 0)), fetch(t), "person" if t == "character_merge" else "segment",
                  None if t == "character_merge" else group) for t in types]
    return kinds + _char_kinds(ctx, book["id"]), {"s3_ready": bool(s2)}


# ------------------------------------------------------------------ S4 / S5 / S8 (edition stages)
def _s4(ctx: Ctx, book: dict, ed: dict) -> tuple[list[Kind], dict]:
    draft = ctx.db.one("SELECT id, status FROM stage_snapshots WHERE edition_id=? AND stage='S4' ORDER BY version DESC "
                       "LIMIT 1", (ed["id"],))
    fk, fc = _failed(ctx, draft, "edition", ed["id"], "S4")
    return [fk], {"failed_chunks": fc}


def _s5(ctx: Ctx, book: dict, ed: dict) -> tuple[list[Kind], dict]:
    from app.processing import s5_review as S5
    work = S5.current_working(ctx, ed["id"])
    sid = work["id"] if work else ""
    counts = {r["item_type"]: r["n"] for r in ctx.db.all(
        "SELECT item_type, COUNT(*) AS n FROM localization_review_items WHERE s4_snapshot_id=? AND status='pending' "
        "GROUP BY item_type ORDER BY item_type", (sid,))}

    def fetch(t: str):
        def f(o: int, n: int) -> list[dict]:
            rows = ctx.db.all(
                "SELECT i.id AS item_id, i.item_type, i.reason, l.localized_segment_id, l.localized_text, "
                "l.source_segment_ids, l.speaker_id, l.kind, l.emotion, l.delivery, l.sequence "
                "FROM localization_review_items i LEFT JOIN localized_segments l ON l.snapshot_id=i.s4_snapshot_id "
                "AND l.localized_segment_id=i.localized_segment_id WHERE i.s4_snapshot_id=? AND i.status='pending' "
                "AND i.item_type=? ORDER BY l.sequence LIMIT ? OFFSET ?", (sid, t, n, o))
            out = []
            for r in rows:
                src = jload(r["source_segment_ids"], []) or []
                first = ctx.db.one("SELECT volume_id, source_start, source_end FROM segments WHERE snapshot_id=? AND "
                                   "segment_id=?", (book["s1_snapshot_id"] or "", src[0])) if src else None
                out.append({"key": f"{t}:{r['item_id']}", "kind": t, "item_id": r["item_id"],
                            "localized_segment_id": r["localized_segment_id"], "segment_id": src[0] if src else None,
                            "sequence": r["sequence"], "text": _cut(r["localized_text"]), "seg_kind": r["kind"],
                            "speaker_id": r["speaker_id"], "emotion": r["emotion"], "delivery": r["delivery"],
                            "reason": r["reason"], "acceptable": t not in S5.NON_ACCEPTABLE,
                            **({k: first[k] for k in ("volume_id", "source_start", "source_end")} if first else {})})
            return out
        return f
    kinds = [Kind(t, int(n), fetch(t), "segment") for t, n in counts.items()]
    return kinds, {"editable": bool(work and work["status"] == "draft")}


def _s8(ctx: Ctx, book: dict, ed: dict) -> tuple[list[Kind], dict]:
    d = ctx.db.one("SELECT id FROM stage_snapshots WHERE edition_id=? AND stage='S8' ORDER BY version DESC LIMIT 1",
                   (ed["id"],))
    sid = d["id"] if d else ""
    cond = {"tts_failed": "i.audio_segment_id IS NULL", "tts_flagged": "i.audio_segment_id IS NOT NULL"}
    cnt = ctx.db.one("SELECT SUM(CASE WHEN audio_segment_id IS NULL THEN 1 ELSE 0 END) AS f, "
                     "SUM(CASE WHEN audio_segment_id IS NOT NULL THEN 1 ELSE 0 END) AS g FROM tts_review_items "
                     "WHERE s8_snapshot_id=? AND status='pending'", (sid,)) or {}

    def fetch(t: str):
        def f(o: int, n: int) -> list[dict]:
            rows = ctx.db.all(
                f"SELECT i.id AS item_id, i.reason, i.audio_segment_id, i.localized_segment_id, l.localized_text, "
                f"l.speaker_id, l.kind, l.emotion, l.delivery, l.sequence, a.duration_ms, a.status AS audio_status "
                f"FROM tts_review_items i LEFT JOIN localized_segments l ON l.snapshot_id=? AND "
                f"l.localized_segment_id=i.localized_segment_id LEFT JOIN audio_segments a ON a.id=i.audio_segment_id "
                f"WHERE i.s8_snapshot_id=? AND i.status='pending' AND {cond[t]} ORDER BY l.sequence, i.created_at "
                f"LIMIT ? OFFSET ?", (ed["s5_snapshot_id"] or "", sid, n, o))
            return [{"key": f"{t}:{r['item_id']}", "kind": t, "item_id": r["item_id"],
                     "localized_segment_id": r["localized_segment_id"], "sequence": r["sequence"],
                     "text": _cut(r["localized_text"]), "seg_kind": r["kind"], "speaker_id": r["speaker_id"],
                     "emotion": r["emotion"], "delivery": r["delivery"], "reason": r["reason"],
                     "audio": {"id": r["audio_segment_id"], "duration_ms": r["duration_ms"],
                               "status": r["audio_status"]} if r["audio_segment_id"] else None} for r in rows]
        return f
    return [Kind("tts_failed", int(cnt.get("f") or 0), fetch("tts_failed"), "segment"),
            Kind("tts_flagged", int(cnt.get("g") or 0), fetch("tts_flagged"), "segment")], {}


# ------------------------------------------------------------------ entry point
def review_items(ctx: Ctx, book_id: str, stage: str, kind: str | None = None, offset: int = 0, limit: int = 50,
                 edition_id: str | None = None, sort: str | None = None) -> dict:
    stage = (stage or "").upper()
    if stage not in STAGES:
        raise ValueError(f"stage must be one of {', '.join(STAGES)}")
    sort = sort or SORTS[0]
    if sort not in SORTS:
        raise ValueError(f"sort must be one of {', '.join(SORTS)}")
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    if not book:
        raise KeyError(book_id)
    ed = None
    if stage in ("S4", "S5", "S8"):
        ed = ctx.db.one("SELECT * FROM editions WHERE id=? AND book_id=?", (edition_id or book["active_edition_id"] or "",
                                                                          book_id))
    if stage in ("S4", "S5", "S8") and not ed:
        kinds, extra = [], {}
    else:
        kinds, extra = {"S0": lambda: _s0(ctx, book), "S2": lambda: _s2(ctx, book, sort),
                        "S3": lambda: _s3(ctx, book, sort),
                        "S4": lambda: _s4(ctx, book, ed), "S5": lambda: _s5(ctx, book, ed),
                        "S8": lambda: _s8(ctx, book, ed)}[stage]()
    listed = [k for k in kinds if k.fetch is not None and (not kind or k.kind == kind)]
    if not kind:  # 'all': one ordering (confidence or book order) across the segment kinds
        merged: list[Kind] = []
        for k in listed:
            prev = next((m for m in merged if k.group is not None and m.group is k.group), None)
            if prev is None:
                merged.append(Kind(k.kind, k.count, k.fetch, k.unit, k.group))
                merged[-1].kinds = [k.kind]  # type: ignore[attr-defined]
            else:
                prev.count += k.count
                prev.kinds.append(k.kind)  # type: ignore[attr-defined]
        for m in merged:
            ks = getattr(m, "kinds", [m.kind])
            if m.group is not None and len(ks) > 1:
                m.fetch = (lambda g, ks: lambda o, n: g(ks, o, n))(m.group, ks)
        listed = merged
    offset, limit = max(0, int(offset)), max(1, min(int(limit), 500))
    total = sum(k.count for k in listed)
    items: list[dict] = []
    skip, want = offset, limit
    for k in listed:  # pages run through the kinds in their order ('all' = one kind after another)
        if want <= 0:
            break
        if skip >= k.count:
            skip -= k.count
            continue
        got = k.fetch(skip, want)
        items.extend(got)
        want -= len(got)
        skip = 0
    if stage in ("S2", "S3"):
        from app.processing import bulk_confirm as BC
        extra["bulk"] = BC.card_info(ctx, book_id, stage)
    return {"stage": stage, "edition_id": ed["id"] if ed else None, "kind": kind or None, "offset": offset,
            "sort": sort if stage in ("S2", "S3") else "sequence",
            "kinds": [{"kind": k.kind, "count": k.count, "unit": k.unit, "listed": k.fetch is not None}
                      for k in kinds if k.count],
            "total_all": sum(k.count for k in kinds), "total": total, "items": items, **extra}
