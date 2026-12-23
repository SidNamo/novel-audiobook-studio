"""S5 – review of translation + transferred speaker metadata (§5.3, AT-07/27/28/37).

The S5 draft is a working copy of the committed S4 snapshot. Edits never touch
the source S3 data. Manual edits from the previous committed S5 are carried over
when the underlying S4 text is unchanged. The committed S5 snapshot is the only
input of S6 VoiceDesign and S8 TTS.
"""
from __future__ import annotations

from app.context import Ctx
from app.domain.model import normalize_delivery, normalize_emotion, normalize_kind
from app.processing.snapshots import (commit_snapshot, create_snapshot, get_snapshot, review_event)
from app.scheduler import jobs as J
from app.scheduler.steps import GateError, StepResult
from app.storage.db import jdump, jload, new_id, utcnow
from app.storage.files import sha256_text

NON_ACCEPTABLE = {"multi_speaker_merge": "speaker", "translation_failed": "edit"}


def _draft(ctx: Ctx, edition_id: str) -> dict | None:
    return ctx.db.one("SELECT * FROM stage_snapshots WHERE edition_id=? AND stage='S5' AND status='draft' "
                      "ORDER BY version DESC LIMIT 1", (edition_id,))


def current_working(ctx: Ctx, edition_id: str) -> dict | None:
    d = _draft(ctx, edition_id)
    if d:
        return d
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))
    return get_snapshot(ctx, ed["s5_snapshot_id"])


def prepare_s5(ctx: Ctx, book_id: str, edition_id: str) -> StepResult:
    from app.processing.rerun import nonce
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))
    s4 = ed["s4_snapshot_id"]
    rr = nonce(ed, "S5")
    cur = get_snapshot(ctx, ed["s5_snapshot_id"])
    d = _draft(ctx, edition_id)
    if d and (jload(d["input_snapshot_ids"], {}).get("S4") != s4 or jload(d["input_snapshot_ids"], {}).get("rerun", 0) != rr):
        with ctx.db.tx():
            ctx.db.update("stage_snapshots", {"id": d["id"]}, {"status": "superseded"})
        d = None
    if d is None:
        if cur and cur["status"] == "committed" and jload(cur["input_snapshot_ids"], {}).get("S4") == s4 and \
                jload(cur["input_snapshot_ids"], {}).get("rerun", 0) == rr:
            return StepResult("stage_done", next_stage="S6", detail="S5 결과 재사용(입력 변경 없음)")
        d = create_snapshot(ctx, book_id=book_id, edition_id=edition_id, stage="S5",
                            inputs={"S4": s4} | ({"rerun": rr} if rr else {}), provider="user_review")
        with ctx.db.tx():
            ctx.db.conn.execute("""INSERT INTO localized_segments(snapshot_id, localized_segment_id,
                edition_id, book_id, sequence, volume_id, chapter_id, source_segment_ids, alignment, localized_text,
                preserved_spans, language, speaker_id, kind, emotion, delivery, spoken, non_spoken_reason,
                paragraph_start, risk_flags, needs_review, review_status, manual_override, text_hash)
                SELECT ?, localized_segment_id, edition_id, book_id,
                sequence, volume_id, chapter_id, source_segment_ids, alignment, localized_text, preserved_spans, language,
                speaker_id, kind, emotion, delivery, spoken, non_spoken_reason, paragraph_start, risk_flags, needs_review,
                review_status, manual_override, text_hash FROM localized_segments WHERE snapshot_id=?""", (d["id"], s4))
            carried = 0
            if cur and cur["status"] == "committed":
                prev_s4 = jload(cur["input_snapshot_ids"], {}).get("S4")
                for m in ctx.db.all("SELECT * FROM localized_segments WHERE snapshot_id=? AND manual_override=1", (cur["id"],)):
                    old4 = ctx.db.one("SELECT text_hash, source_segment_ids FROM localized_segments WHERE snapshot_id=? "
                                      "AND localized_segment_id=?", (prev_s4, m["localized_segment_id"]))
                    new4 = ctx.db.one("SELECT text_hash, source_segment_ids FROM localized_segments WHERE snapshot_id=? "
                                      "AND localized_segment_id=?", (s4, m["localized_segment_id"]))
                    if old4 and new4 and old4["text_hash"] == new4["text_hash"] and \
                            old4["source_segment_ids"] == new4["source_segment_ids"]:
                        ctx.db.update("localized_segments", {"snapshot_id": d["id"],
                                                             "localized_segment_id": m["localized_segment_id"]},
                                      {k: m[k] for k in ("localized_text", "speaker_id", "kind", "emotion", "delivery",
                                                         "manual_override", "text_hash", "review_status",
                                                         "preserved_spans")} | {"needs_review": 0, "risk_flags": "[]"})
                        carried += 1
            now = utcnow()
            # decisions the user already made on identical S4 output carry over (never re-asked, never lost)
            accepted: set = set()
            if cur and cur["status"] == "committed":
                prev_s4 = jload(cur["input_snapshot_ids"], {}).get("S4")
                for it in ctx.db.all("SELECT i.localized_segment_id, i.item_type, l.text_hash FROM localization_review_items i "
                                     "JOIN localized_segments l ON l.snapshot_id=? AND l.localized_segment_id=i.localized_segment_id "
                                     "WHERE i.s4_snapshot_id=? AND i.status='resolved' AND i.resolution='accepted'",
                                     (prev_s4, cur["id"])):
                    accepted.add((it["localized_segment_id"], it["item_type"], it["text_hash"]))
            for r in ctx.db.all("SELECT localized_segment_id, risk_flags, text_hash FROM localized_segments WHERE snapshot_id=? "
                                "AND needs_review=1", (d["id"],)):
                flags = jload(r["risk_flags"], []) or [{"type": "needs_review", "detail": ""}]
                for f in flags:
                    carried = (r["localized_segment_id"], f["type"], r["text_hash"]) in accepted
                    ctx.db.insert("localization_review_items", {
                        "id": new_id("lri"), "edition_id": edition_id, "s4_snapshot_id": d["id"],
                        "localized_segment_id": r["localized_segment_id"], "item_type": f["type"],
                        "reason": str(f.get("detail") or "")[:500], "status": "resolved" if carried else "pending",
                        "resolution": "accepted" if carried else None, "resolved_at": now if carried else None,
                        "created_at": now})
        ctx.log.app("s5_draft_created", book_id=book_id, edition_id=edition_id, stage_id="S5", checkpoint_id=d["id"],
                    carried_manual_edits=carried)
    if pending(ctx, d["id"]) == 0:
        commit_s5(ctx, edition_id, actor="auto")
        return StepResult("stage_done", next_stage="S6", detail="확인할 위험 항목이 없어 S5 자동 확정")
    return StepResult("review", next_stage="S5", waiting_reason="waiting_localization_review",
                      detail=f"번역·주석 이관 확인 항목 {pending(ctx, d['id'])}건")


def s5_step(ctx: Ctx, job: dict) -> StepResult:
    return prepare_s5(ctx, job["book_id"], job["edition_id"])


def pending(ctx: Ctx, snapshot_id: str) -> int:
    return int(ctx.db.scalar("SELECT COUNT(*) FROM localization_review_items WHERE s4_snapshot_id=? AND status='pending'",
                             (snapshot_id,)) or 0)


def _row(ctx: Ctx, sid: str, loc_id: str) -> dict:
    r = ctx.db.one("SELECT * FROM localized_segments WHERE snapshot_id=? AND localized_segment_id=?", (sid, loc_id))
    if not r:
        raise KeyError(loc_id)
    return r


def _editable(ctx: Ctx, edition_id: str) -> dict:
    d = _draft(ctx, edition_id)
    if d is None:
        ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))
        if not ed["s5_snapshot_id"]:
            raise GateError("no S5 working copy yet (S4 not finished)")
        d = reopen_s5(ctx, edition_id)
    return d


def reopen_s5(ctx: Ctx, edition_id: str) -> dict:
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))
    base = ed["s5_snapshot_id"]
    d = create_snapshot(ctx, book_id=ed["book_id"], edition_id=edition_id, stage="S5",
                        inputs={"S4": ed["s4_snapshot_id"], "base_S5": base}, provider="user_review")
    with ctx.db.tx():
        ctx.db.conn.execute("""INSERT INTO localized_segments(snapshot_id, localized_segment_id,
                edition_id, book_id, sequence, volume_id, chapter_id, source_segment_ids, alignment, localized_text,
                preserved_spans, language, speaker_id, kind, emotion, delivery, spoken, non_spoken_reason,
                paragraph_start, risk_flags, needs_review, review_status, manual_override, text_hash)
                SELECT ?, localized_segment_id, edition_id, book_id,
            sequence, volume_id, chapter_id, source_segment_ids, alignment, localized_text, preserved_spans, language,
            speaker_id, kind, emotion, delivery, spoken, non_spoken_reason, paragraph_start, risk_flags, needs_review,
            review_status, manual_override, text_hash FROM localized_segments WHERE snapshot_id=?""", (d["id"], base))
    return d


def _resolve(ctx: Ctx, sid: str, loc_id: str, how: str, only_types: set | None = None) -> None:
    items = ctx.db.all("SELECT * FROM localization_review_items WHERE s4_snapshot_id=? AND localized_segment_id=? "
                       "AND status='pending'", (sid, loc_id))
    for it in items:
        if only_types is not None and it["item_type"] not in only_types:
            continue
        ctx.db.update("localization_review_items", {"id": it["id"]},
                      {"status": "resolved", "resolution": how, "resolved_at": utcnow()})


def _check_preserved(row: dict, text: str) -> None:
    for p in jload(row["preserved_spans"], []) or []:
        if p not in text:
            raise ValueError(f"protected string must stay unchanged: {p!r} (release protection first)")


def edit_text(ctx: Ctx, edition_id: str, loc_id: str, text: str) -> dict:
    d = _editable(ctx, edition_id)
    r = _row(ctx, d["id"], loc_id)
    text = text.strip()
    if not text:
        raise ValueError("text cannot be empty")
    _check_preserved(r, text)
    with ctx.db.tx():
        ctx.db.update("localized_segments", {"snapshot_id": d["id"], "localized_segment_id": loc_id},
                      {"localized_text": text, "text_hash": sha256_text(text), "manual_override": 1,
                       "review_status": "edited"})
        _resolve(ctx, d["id"], loc_id, "edited", only_types={"translation_failed", "language_mismatch",
                                                             "possible_omission", "number_mismatch",
                                                             "glossary_mismatch", "needs_review", "kind_merge"})
        review_event(ctx, book_id=r["book_id"], edition_id=edition_id, stage="S5", action="edit_text",
                     item_type="localized_segment", item_id=loc_id, before={"text": r["localized_text"]}, after={"text": text})
    return _row(ctx, d["id"], loc_id)


def set_annotation(ctx: Ctx, edition_id: str, loc_id: str, values: dict) -> dict:
    d = _editable(ctx, edition_id)
    r = _row(ctx, d["id"], loc_id)
    upd = {}
    if values.get("speaker_id"):
        c = ctx.db.one("SELECT * FROM characters WHERE book_id=? AND id=?", (r["book_id"], values["speaker_id"]))
        if not c:
            raise ValueError("unknown speaker")
        upd["speaker_id"] = c["merged_into"] or c["id"]
    for k, fn in (("kind", normalize_kind), ("emotion", normalize_emotion), ("delivery", normalize_delivery)):
        if values.get(k):
            v = fn(values[k])
            if not v:
                raise ValueError(f"invalid {k}")
            upd[k] = v
    upd.update({"manual_override": 1, "review_status": "edited"})
    with ctx.db.tx():
        ctx.db.update("localized_segments", {"snapshot_id": d["id"], "localized_segment_id": loc_id}, upd)
        if "speaker_id" in upd:
            _resolve(ctx, d["id"], loc_id, "speaker_set")
        else:
            _resolve(ctx, d["id"], loc_id, "annotation_set", only_types={"kind_merge", "needs_review"})
        review_event(ctx, book_id=r["book_id"], edition_id=edition_id, stage="S5", action="set_annotation",
                     item_type="localized_segment", item_id=loc_id,
                     before={k: r[k] for k in ("speaker_id", "kind", "emotion", "delivery")}, after=upd)
    return _row(ctx, d["id"], loc_id)


def accept(ctx: Ctx, edition_id: str, item_id: str) -> None:
    it = ctx.db.one("SELECT * FROM localization_review_items WHERE id=?", (item_id,))
    if not it:
        raise KeyError(item_id)
    if it["item_type"] in NON_ACCEPTABLE:
        raise ValueError(f"{it['item_type']} cannot be accepted as-is ({NON_ACCEPTABLE[it['item_type']]} required)")
    with ctx.db.tx():
        ctx.db.update("localization_review_items", {"id": item_id}, {"status": "resolved", "resolution": "accepted",
                                                                     "resolved_at": utcnow()})
        review_event(ctx, book_id=ctx.db.scalar("SELECT book_id FROM editions WHERE id=?", (edition_id,)),
                     edition_id=edition_id, stage="S5", action="accept",
                     item_type=it["item_type"], item_id=item_id)


def bulk_accept(ctx: Ctx, edition_id: str, types: list[str]) -> int:
    d = _draft(ctx, edition_id)
    if not d:
        return 0
    n = 0
    for it in ctx.db.all("SELECT id, item_type FROM localization_review_items WHERE s4_snapshot_id=? AND status='pending'",
                         (d["id"],)):
        if it["item_type"] in types and it["item_type"] not in NON_ACCEPTABLE:
            accept(ctx, edition_id, it["id"])
            n += 1
    return n


def split_segment(ctx: Ctx, edition_id: str, loc_id: str, parts: list[dict]) -> list[dict]:
    """1:N split of a target segment; each part carries its own (source-common) speaker id."""
    d = _editable(ctx, edition_id)
    r = _row(ctx, d["id"], loc_id)
    if len(parts) < 2:
        raise ValueError("need at least two parts")
    texts = [p.get("text", "").strip() for p in parts]
    if any(not t for t in texts):
        raise ValueError("empty part")
    _check_preserved(r, " ".join(texts))
    nxt = ctx.db.scalar("SELECT MIN(sequence) FROM localized_segments WHERE snapshot_id=? AND sequence>?",
                        (d["id"], r["sequence"]))
    room = (nxt - r["sequence"]) if nxt else 1000
    if room <= len(parts):
        raise ValueError("no room to split further here")
    new_rows = []
    with ctx.db.tx():
        ctx.db.execute("DELETE FROM localized_segments WHERE snapshot_id=? AND localized_segment_id=?", (d["id"], loc_id))
        for k, (p, t) in enumerate(zip(parts, texts)):
            spk = p.get("speaker_id") or r["speaker_id"]
            if not spk:
                raise ValueError("each part needs a speaker")
            row = dict(r)
            row.update({"localized_segment_id": f"{loc_id}s{k}", "sequence": r["sequence"] + k,
                        "localized_text": t, "text_hash": sha256_text(t), "speaker_id": spk,
                        "kind": normalize_kind(p.get("kind")) or r["kind"],
                        "emotion": normalize_emotion(p.get("emotion")) or r["emotion"],
                        "paragraph_start": r["paragraph_start"] if k == 0 else 0, "manual_override": 1,
                        "review_status": "edited", "needs_review": 0, "risk_flags": "[]",
                        "preserved_spans": jdump([s for s in (jload(r["preserved_spans"], []) or []) if s in t]),
                        "alignment": jdump({**(jload(r["alignment"], {}) or {}), "relation": "manual_split",
                                            "part_index": k, "part_count": len(parts)})})
            ctx.db.insert("localized_segments", row)
            new_rows.append(row)
        ctx.db.execute("UPDATE localization_review_items SET status='resolved', resolution='split', resolved_at=? "
                       "WHERE s4_snapshot_id=? AND localized_segment_id=? AND status='pending'", (utcnow(), d["id"], loc_id))
        review_event(ctx, book_id=r["book_id"], edition_id=edition_id, stage="S5", action="split",
                     item_type="localized_segment", item_id=loc_id, before={"text": r["localized_text"]},
                     after={"parts": [{"text": t, "speaker_id": n["speaker_id"]} for t, n in zip(texts, new_rows)]})
    return new_rows


def retranslate(ctx: Ctx, edition_id: str, loc_id: str, translator) -> dict:
    """Re-translate one segment (Groq, recorded under S5). The new text still needs the user's acceptance."""
    from app.processing.s4_translate import glossary, protected_by_segment
    d = _editable(ctx, edition_id)
    r = _row(ctx, d["id"], loc_id)
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (r["book_id"],))
    src_ids = jload(r["source_segment_ids"], [])
    prot = protected_by_segment(ctx, book["s1_snapshot_id"], ed)
    segs = [{"segment_id": s["segment_id"], "text": s["preprocessed_text"], "protected": prot.get(s["segment_id"], [])}
            for s in ctx.db.all("SELECT * FROM segments WHERE snapshot_id=? AND segment_id IN (%s) ORDER BY sequence"
                                % ",".join("?" * len(src_ids)), (book["s1_snapshot_id"], *src_ids))]
    res = translator.translate(segs, {}, book["source_language"], ed["target_language"], glossary(ctx, edition_id),
                               {"book_id": book["id"], "edition_id": edition_id, "unit_id": f"retranslate_{loc_id}"},
                               ed["style"], stage="S5", purpose="retranslate")
    text = " ".join(it["text"] for it in res.segments)
    with ctx.db.tx():
        ctx.db.update("localized_segments", {"snapshot_id": d["id"], "localized_segment_id": loc_id},
                      {"localized_text": text, "text_hash": sha256_text(text), "review_status": "retranslated",
                       "risk_flags": jdump([x for it in res.segments for x in it.get("risk", [])])})
        ctx.db.insert("localization_review_items", {"id": new_id("lri"), "edition_id": edition_id, "s4_snapshot_id": d["id"],
                                                    "localized_segment_id": loc_id, "item_type": "retranslated",
                                                    "reason": "re-translated on request – confirm", "status": "pending",
                                                    "created_at": utcnow()})
        review_event(ctx, book_id=book["id"], edition_id=edition_id, stage="S5", action="retranslate",
                     item_type="localized_segment", item_id=loc_id, before={"text": r["localized_text"]}, after={"text": text})
    return _row(ctx, d["id"], loc_id)


def bulk_replace(ctx: Ctx, edition_id: str, find: str, replace: str) -> int:
    """Honorific/name unification across the edition draft (protected strings are never touched)."""
    if not find:
        raise ValueError("find text required")
    d = _editable(ctx, edition_id)
    n = 0
    for r in ctx.db.all("SELECT * FROM localized_segments WHERE snapshot_id=? AND localized_text LIKE ?",
                        (d["id"], f"%{find}%")):
        new = r["localized_text"].replace(find, replace)
        try:
            _check_preserved(r, new)
        except ValueError:
            continue
        edit_text(ctx, edition_id, r["localized_segment_id"], new)
        n += 1
    return n


def update_profile(ctx: Ctx, edition_id: str, character_id: str, **fields) -> dict:
    vals = {k: v for k, v in fields.items() if k in ("display_name", "description", "voice_hint") and v is not None}
    if fields.get("aliases") is not None:
        vals["aliases"] = jdump(fields["aliases"])
    vals.update({"manual": 1, "updated_at": utcnow()})
    with ctx.db.tx():
        if not ctx.db.one("SELECT 1 FROM localized_profiles WHERE edition_id=? AND character_id=?", (edition_id, character_id)):
            ctx.db.insert("localized_profiles", {"edition_id": edition_id, "character_id": character_id,
                                                 "display_name": vals.get("display_name") or character_id, "manual": 1,
                                                 "updated_at": utcnow()})
        ctx.db.update("localized_profiles", {"edition_id": edition_id, "character_id": character_id}, vals)
        review_event(ctx, book_id=ctx.db.scalar("SELECT book_id FROM editions WHERE id=?", (edition_id,)),
                     edition_id=edition_id, stage="S5", action="update_profile",
                     item_type="profile", item_id=character_id, after=vals)
    return ctx.db.one("SELECT * FROM localized_profiles WHERE edition_id=? AND character_id=?", (edition_id, character_id))


def set_edition_protection(ctx: Ctx, edition_id: str, protected_text: str, protect: bool) -> dict:
    """Release (or re-protect) a protected string for this edition only; S4 re-runs affected chunks."""
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))
    st = jload(ed["settings_json"], {}) or {}
    rel = set(st.get("released_protected", []))
    if protect:
        rel.discard(protected_text)
    else:
        rel.add(protected_text)
    st["released_protected"] = sorted(rel)
    with ctx.db.tx():
        ctx.db.update("editions", {"id": edition_id}, {"settings_json": jdump(st), "updated_at": utcnow()})
        review_event(ctx, book_id=ed["book_id"], edition_id=edition_id, stage="S5",
                     action="protect" if protect else "release_protection", item_type="protected", item_id=protected_text)
    J.ensure_job(ctx, ed["book_id"], edition_id, "S4")
    return ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))


def commit_s5(ctx: Ctx, edition_id: str, actor: str = "user") -> dict:
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (ed["book_id"],))
    d = _draft(ctx, edition_id)
    if not d:
        raise GateError("no S5 draft to commit")
    n = pending(ctx, d["id"])
    if n:
        raise GateError(f"{n} translation review item(s) unresolved")
    bad = ctx.db.scalar("SELECT COUNT(*) FROM localized_segments WHERE snapshot_id=? AND spoken=1 AND "
                        "(speaker_id IS NULL OR TRIM(localized_text)='')", (d["id"],))
    if bad:
        raise GateError(f"{bad} spoken segment(s) without speaker or text")
    for r in ctx.db.iter("SELECT localized_text, preserved_spans FROM localized_segments WHERE snapshot_id=?", (d["id"],)):
        for p in jload(r["preserved_spans"], []) or []:
            if p not in r["localized_text"]:
                raise GateError(f"protected string missing after edits: {p!r}")
    with ctx.db.tx():
        ctx.db.execute("UPDATE localized_segments SET needs_review=0, review_status=CASE WHEN review_status IN "
                       "('pending','retranslated') THEN 'approved' ELSE review_status END WHERE snapshot_id=?", (d["id"],))
    from app.processing.s4_translate import write_edition_text_artifacts
    msha = write_edition_text_artifacts(ctx, book, ed, d, stage="S5", full_name="full_translation_final.txt")
    commit_snapshot(ctx, d["id"], stats={"committed_by": actor}, manifest_sha=msha)
    with ctx.db.tx():
        ctx.db.update("editions", {"id": edition_id}, {"translation_completed": 1, "updated_at": utcnow()})
    from app.processing.search import index_localized
    index_localized(ctx, book["id"], edition_id, d["id"])
    ctx.log.progress("stage_completed", book_id=book["id"], edition_id=edition_id, stage_id="S5", checkpoint_id=d["id"],
                     message="translation_completed (S5 committed)")
    if actor != "auto":
        j = J.job_for(ctx, book["id"], edition_id)
        if ed["status"] == "active" and (j is None or j["state"] not in ("paused", "cancelled")):
            J.ensure_job(ctx, book["id"], edition_id, "S6")
    return get_snapshot(ctx, d["id"])
