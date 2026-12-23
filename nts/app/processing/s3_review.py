"""S3 – whole-book source speaker review & commit (§4.3, AT-09/10/17).

User decisions are stored as overrides keyed by (book, segment) together with the
segment text hash, separate from model estimates. A committed S3 snapshot is
shared by every target language; until it exists (and matches the current S1/S2)
no S4–S9 work may start for that book.
"""
from __future__ import annotations

from app.context import Ctx
from app.domain.model import (BUILTIN_SPEAKERS, NARRATOR_ID, SYSTEM_ID, UNKNOWN_ID, normalize_delivery,
                              normalize_emotion, normalize_kind, review_reason)
from app.processing.s2_analysis import add_aliases, merge_character, norm_name, registry
from app.processing.snapshots import (commit_snapshot, create_snapshot, get_snapshot, register_artifact,
                                      review_event)
from app.scheduler import jobs as J
from app.scheduler.steps import GateError
from app.storage.db import jdump, jload, new_id, utcnow

LOW_CONFIDENCE = 0.5
SPEAKER_KINDS_NEED_CHAR = {"dialogue", "unquoted_dialogue", "inner_monologue", "thought", "flashback_dialogue"}


def _overrides(ctx: Ctx, book_id: str, s2_id: str | None = None) -> dict[str, dict]:
    """User decisions, plus automatic assignments made for the *current* S2 result only (an automatic value
    never outlives the S2 snapshot it was made for; a user value is kept until its text changes)."""
    if s2_id is None:
        b = ctx.db.one("SELECT s2_snapshot_id FROM books WHERE id=?", (book_id,)) or {}
        s2_id = b.get("s2_snapshot_id") or ""
    return {o["segment_id"]: o for o in ctx.db.all("SELECT * FROM source_overrides WHERE book_id=?", (book_id,))
            if (o.get("origin") or "user") != "auto" or o.get("s2_snapshot_id") == s2_id}


def _valid_override(o: dict | None, text_hash: str) -> bool:
    return bool(o) and (o["text_hash"] in (None, text_hash))


def effective(ann: dict, o: dict | None, text_hash: str) -> dict:
    e = {"kind": ann["kind"], "speaker_id": ann["speaker_id"], "emotion": ann["emotion"], "delivery": ann["delivery"],
         "manual_override": 0}
    if _valid_override(o, text_hash):
        for k in ("kind", "speaker_id", "emotion", "delivery"):
            if o.get(k):
                e[k] = o[k]
        if (o.get("origin") or "user") == "auto":
            e["auto_assigned"] = 1  # S3 automatic assignment (accepted by the gate, still changeable by the user)
        else:
            e["manual_override"] = 1
    return e


def build_review_items(ctx: Ctx, book_id: str) -> int:
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    s2 = book["s2_snapshot_id"]
    if not s2:
        return 0
    ov = _overrides(ctx, book_id)
    now = utcnow()
    with ctx.db.tx():
        ctx.db.execute("DELETE FROM source_review_items WHERE s2_snapshot_id=? AND status='pending'", (s2,))
        resolved = {r["segment_id"] for r in ctx.db.all(
            "SELECT segment_id FROM source_review_items WHERE s2_snapshot_id=? AND status!='pending' AND segment_id IS NOT NULL",
            (s2,))}
        n = n_auto = 0
        auto_on = auto_assign_enabled(book)
        scene_names = _scene_ordinals(ctx, s2)
        live = {c["id"]: c for c in registry(ctx, book_id)}
        for a in ctx.db.all("SELECT a.*, s.text_hash, s.spoken, s.run_kind FROM source_annotations a JOIN segments s "
                            "ON s.snapshot_id=? AND s.segment_id=a.segment_id WHERE a.snapshot_id=? ORDER BY s.sequence",
                            (book["s1_snapshot_id"], s2)):
            if not a["spoken"]:
                continue
            o = ov.get(a["segment_id"])
            if _valid_override(o, a["text_hash"]) or a["segment_id"] in resolved:
                continue
            reasons = []
            itype = None
            auto = auto_assignment(ctx, book_id, a, scene_names, live) if auto_on else None
            if auto is not None:
                _record_auto(ctx, book_id, s2, a, auto, now)
                n_auto += 1
                continue
            if a["speaker_id"] in (None, UNKNOWN_ID):
                itype, reasons = "speaker_unknown", [a["review_reason"] or "no_speaker"]
            elif a["needs_review"]:
                itype, reasons = "needs_review", [a["review_reason"] or "model_flagged"]
            elif a["confidence"] is not None and a["confidence"] < LOW_CONFIDENCE:
                itype, reasons = "low_confidence", [f"low_confidence: {a['confidence']:.2f}"]
            elif a["kind"] in SPEAKER_KINDS_NEED_CHAR and a["speaker_id"] in (NARRATOR_ID,):
                itype, reasons = "kind_conflict", ["narrator_speech"]
            elif a["run_kind"] == "quote" and a["kind"] == "narration" and (a["confidence"] or 1) < 0.8:
                itype, reasons = "kind_conflict", ["quote_as_narration"]
            if itype:
                ctx.db.insert("source_review_items", {"id": new_id("sri"), "book_id": book_id, "s2_snapshot_id": s2,
                                                      "segment_id": a["segment_id"], "item_type": itype,
                                                      "reason": "; ".join(reasons), "status": "pending",
                                                      "created_at": now})
                n += 1
        # merge proposals from S2 entity tracking / whole-book consolidation that need a product decision
        for pr in ctx.db.all("SELECT * FROM speaker_reassignments WHERE s2_snapshot_id=? AND action='merge' AND "
                             "status='proposed'", (s2,)):
            pair = f"{pr['to_id']}|{pr['from_id']}"
            if ctx.db.one("SELECT 1 FROM source_review_items WHERE s2_snapshot_id=? AND item_type='character_merge' "
                          "AND resolution LIKE ?", (s2, f'%"{pair}"%')):
                continue
            ctx.db.insert("source_review_items", {"id": new_id("sri"), "book_id": book_id, "s2_snapshot_id": s2,
                                                  "segment_id": None, "item_type": "character_merge",
                                                  "reason": f"{pr['from_id']} → {pr['to_id']} 통합 제안 "
                                                            f"({pr['origin']}, conf {pr['confidence'] or '-'}): {pr['reason']}",
                                                  "status": "pending", "resolution": jdump({"pair": pair}),
                                                  "created_at": now})
            n += 1
        # alias / duplicate conflicts between distinct characters
        chars = registry(ctx, book_id)
        keymap: dict[str, list] = {}
        for c in chars:
            keys = {norm_name(c["name"])} if c.get("provisional") else \
                {norm_name(c["name"]), *(norm_name(x) for x in c["aliases"])}
            for k in keys:
                if k:
                    keymap.setdefault(k, []).append(c["id"])
        seen_pairs = set()
        for k, ids in keymap.items():
            ids = sorted(set(ids))
            for i in range(len(ids)):
                for j in range(i + 1, len(ids)):
                    pair = (ids[i], ids[j])
                    if pair in seen_pairs:
                        continue
                    seen_pairs.add(pair)
                    if ctx.db.one("SELECT 1 FROM source_review_items WHERE s2_snapshot_id=? AND item_type='character_merge' "
                                  "AND resolution LIKE ? AND status!='pending'", (s2, f'%"{pair[0]}|{pair[1]}"%')):
                        continue
                    ctx.db.insert("source_review_items", {"id": new_id("sri"), "book_id": book_id, "s2_snapshot_id": s2,
                                                          "segment_id": None, "item_type": "character_merge",
                                                          "reason": f"alias_conflict: {pair[0]}·{pair[1]} '{k}'",
                                                          "status": "pending", "resolution": jdump({"pair": f"{pair[0]}|{pair[1]}"}),
                                                          "created_at": now})
                    n += 1
    if n_auto:
        ctx.log.app("s3_auto_assigned", book_id=book_id, stage_id="S3", checkpoint_id=s2,
                    message="speakers nobody could identify were assigned automatically (changeable in S3)",
                    counts={"auto_assigned": n_auto})
    return n


# ------------------------------------------------------- automatic assignment
AUTO_SCENE_NAME = "이름 없는 인물 – 장면 {n}"


def auto_assign_enabled(book: dict) -> bool:
    """User request (2026-11-25): S3 must not stop on lines whose speaker nobody can identify. Default on; a book
    setting `auto_assign_speakers=false` restores the strict "every speaker decided by hand" gate."""
    return (jload(book.get("settings_json"), {}) or {}).get("auto_assign_speakers", True) is not False


def _scene_ordinals(ctx: Ctx, s2: str) -> dict[str, int]:
    return {p["unit_id"]: p["ordinal"] for p in ctx.db.all("SELECT unit_id, ordinal FROM chunk_plans WHERE snapshot_id=?",
                                                           (s2,))}


def auto_assignment(ctx: Ctx, book_id: str, a: dict, scenes: dict[str, int], live: dict[str, dict]) -> dict | None:
    """Decide an automatic speaker for a spoken line that has none (or only the model's provisional guess):
    (a) the provisional entity the model guessed / the only candidate the context points to,
    (b) otherwise a scene-level unnamed speaker ("이름 없는 인물 – 장면 3") with that scene's description evidence.
    Non-speech kinds without a speaker are read by the narrator. Returns None when the line needs no help.
    `live` = registry by id (updated here when a scene speaker is created)."""
    spk = a["speaker_id"]
    guess_prov = spk in live and live[spk].get("provisional") and a["needs_review"] and \
        str(a["review_reason"] or "").startswith("provisional_guess")
    if guess_prov:
        return {"speaker_id": spk, "code": "auto_provisional", "detail": live[spk]["name"]}
    if spk not in (None, UNKNOWN_ID):
        return None
    if a["kind"] not in SPEAKER_KINDS_NEED_CHAR:
        return {"speaker_id": NARRATOR_ID, "code": "auto_narrator", "detail": None}
    cands = [c for c in dict.fromkeys(jload(a["speaker_candidates"], []) or []) if c in live]
    prov = [c for c in cands if live[c].get("provisional")]
    if prov:
        return {"speaker_id": prov[0], "code": "auto_candidate", "detail": live[prov[0]]["name"]}
    if len(cands) == 1:
        return {"speaker_id": cands[0], "code": "auto_candidate", "detail": live[cands[0]]["name"]}
    scene = a["scene_id"] or "s2_unscened"
    cid = scene_speaker(ctx, book_id, scene, scenes.get(scene), a["segment_id"])
    live.setdefault(cid, {"id": cid, "provisional": 1, "name": AUTO_SCENE_NAME.format(n=scenes.get(scene, "?"))})
    return {"speaker_id": cid, "code": "auto_scene_speaker", "detail": AUTO_SCENE_NAME.format(n=scenes.get(scene, "?"))}


def scene_speaker(ctx: Ctx, book_id: str, scene_id: str, ordinal: int | None, first_segment: str) -> str:
    """One unnamed speaker per scene (S2 chunk) for every line nobody could attribute. Reused across rebuilds;
    receives the scene's unattached description evidence (character_traits)."""
    from app.processing import traits as TR
    from app.processing.s2_analysis import _next_char_id
    for c in ctx.db.all("SELECT id, merged_into, evidence FROM characters WHERE book_id=? AND origin='auto'", (book_id,)):
        if (jload(c["evidence"], {}) or {}).get("scene_id") == scene_id:
            cid = c["id"]
            while cid:
                r = ctx.db.one("SELECT merged_into FROM characters WHERE book_id=? AND id=?", (book_id, cid))
                if not r or not r["merged_into"]:
                    break
                cid = r["merged_into"]
            if ctx.db.one("SELECT 1 FROM characters WHERE book_id=? AND id=? AND archived_at IS NOT NULL",
                          (book_id, cid)):  # hidden by the S2 re-run reset (TASK-090): same id comes back
                from app.processing.registry_reset import restore
                restore(ctx, book_id, [cid], actor="auto")
            TR.attach_scene_traits(ctx, book_id, scene_id, cid)
            return cid
    cid = _next_char_id(ctx, book_id)
    n = ordinal if ordinal is not None else "?"
    now = utcnow()
    ctx.db.insert("characters", {
        "id": cid, "book_id": book_id, "name": AUTO_SCENE_NAME.format(n=n), "role": "character", "origin": "auto",
        "provisional": 1, "entity_type": "individual", "first_segment_id": first_segment, "gender": "unknown",
        "age": "unknown", "description": f"Unnamed speaker in scene {n} (speaker not identifiable from the text)",
        "description_ko": f"장면 {n}에서 화자를 특정할 수 없는 대사를 맡는 이름 없는 인물(자동 생성)",
        "evidence": jdump({"scene_id": scene_id, "auto": "scene_speaker"}), "created_at": now, "updated_at": now})
    TR.attach_scene_traits(ctx, book_id, scene_id, cid)
    return cid


def _record_auto(ctx: Ctx, book_id: str, s2: str, a: dict, auto: dict, now: str) -> None:
    ctx.db.execute("INSERT INTO source_overrides(book_id,segment_id,text_hash,kind,speaker_id,emotion,delivery,decided_at,"
                   "note,origin,s2_snapshot_id) VALUES(?,?,?,?,?,?,?,?,?,'auto',?) ON CONFLICT(book_id,segment_id) DO "
                   "UPDATE SET text_hash=excluded.text_hash, kind=excluded.kind, speaker_id=excluded.speaker_id, "
                   "emotion=excluded.emotion, delivery=excluded.delivery, decided_at=excluded.decided_at, "
                   "note=excluded.note, origin='auto', s2_snapshot_id=excluded.s2_snapshot_id "
                   "WHERE source_overrides.origin='auto' OR source_overrides.text_hash IS NOT excluded.text_hash",
                   (book_id, a["segment_id"], a["text_hash"], a["kind"], auto["speaker_id"], a["emotion"], a["delivery"],
                    now, auto["code"], s2))
    if auto["speaker_id"] != NARRATOR_ID:
        from app.processing.traits import attach_adjacent_traits
        attach_adjacent_traits(ctx, book_id, a["segment_id"], auto["speaker_id"])
    ctx.db.execute("DELETE FROM source_review_items WHERE s2_snapshot_id=? AND segment_id=? AND status='auto'",
                   (s2, a["segment_id"]))
    ctx.db.insert("source_review_items", {"id": new_id("sri"), "book_id": book_id, "s2_snapshot_id": s2,
                                          "segment_id": a["segment_id"], "item_type": "speaker_auto",
                                          "reason": review_reason(auto["code"], auto.get("detail")),
                                          "status": "auto", "resolution": jdump({"speaker_id": auto["speaker_id"]}),
                                          "created_at": now})


def auto_count(ctx: Ctx, book_id: str) -> int:
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    return int(ctx.db.scalar("SELECT COUNT(*) FROM source_review_items WHERE s2_snapshot_id=? AND status='auto'",
                             (book["s2_snapshot_id"] or "",)) or 0)


def pending_count(ctx: Ctx, book_id: str) -> int:
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    if not book["s2_snapshot_id"]:
        return -1
    return int(ctx.db.scalar("SELECT COUNT(*) FROM source_review_items WHERE s2_snapshot_id=? AND status='pending'",
                             (book["s2_snapshot_id"],)) or 0)


def _validate_values(ctx: Ctx, book_id: str, values: dict) -> dict:
    out = {}
    if values.get("speaker_id") is not None:
        spk = values["speaker_id"]
        if spk == UNKNOWN_ID:
            raise ValueError("speaker must be decided (unknown is not allowed)")
        c = ctx.db.one("SELECT * FROM characters WHERE book_id=? AND id=?", (book_id, spk))
        if not c:
            raise ValueError(f"unknown character {spk}")
        if c["merged_into"]:
            spk = c["merged_into"]
        out["speaker_id"] = spk
    if values.get("kind") is not None:
        k = normalize_kind(values["kind"])
        if not k:
            raise ValueError("invalid kind")
        out["kind"] = k
    if values.get("emotion") is not None:
        e = normalize_emotion(values["emotion"])
        if not e:
            raise ValueError("invalid emotion")
        out["emotion"] = e
    if values.get("delivery") is not None:
        d = normalize_delivery(values["delivery"])
        if not d:
            raise ValueError("invalid delivery")
        out["delivery"] = d
    return out


def set_annotation(ctx: Ctx, book_id: str, segment_id: str, values: dict, note: str | None = None) -> dict:
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    seg = ctx.db.one("SELECT * FROM segments WHERE snapshot_id=? AND segment_id=?", (book["s1_snapshot_id"], segment_id))
    if not seg:
        raise KeyError(segment_id)
    vals = _validate_values(ctx, book_id, values)
    old = _overrides(ctx, book_id).get(segment_id)
    ann = ctx.db.one("SELECT * FROM source_annotations WHERE snapshot_id=? AND segment_id=?",
                     (book["s2_snapshot_id"], segment_id)) or {}
    merged = {k: (vals.get(k) or (old or {}).get(k) or ann.get(k)) for k in ("kind", "speaker_id", "emotion", "delivery")}
    if merged.get("speaker_id") in (None, UNKNOWN_ID) and seg["spoken"]:
        raise ValueError("a spoken segment needs a decided speaker")
    with ctx.db.tx():
        ctx.db.execute("INSERT INTO source_overrides(book_id,segment_id,text_hash,kind,speaker_id,emotion,delivery,decided_at,note,"
                       "origin,s2_snapshot_id) VALUES(?,?,?,?,?,?,?,?,?,'user',NULL) ON CONFLICT(book_id,segment_id) DO "
                       "UPDATE SET text_hash=excluded.text_hash,"
                       "kind=excluded.kind, speaker_id=excluded.speaker_id, emotion=excluded.emotion,"
                       "delivery=excluded.delivery, decided_at=excluded.decided_at, note=excluded.note, origin='user', "
                       "s2_snapshot_id=NULL",
                       (book_id, segment_id, seg["text_hash"], merged["kind"], merged["speaker_id"], merged["emotion"],
                        merged["delivery"], utcnow(), note))
        ctx.db.execute("UPDATE source_review_items SET status='resolved', resolved_at=?, resolution=? "
                       "WHERE s2_snapshot_id=? AND segment_id=? AND status IN ('pending','auto')",
                       (utcnow(), jdump(merged), book["s2_snapshot_id"], segment_id))
        review_event(ctx, book_id=book_id, stage="S3", action="set_annotation", item_type="segment", item_id=segment_id,
                     before=old or {k: ann.get(k) for k in ("kind", "speaker_id", "emotion", "delivery")}, after=merged)
    return merged


def accept_model(ctx: Ctx, book_id: str, item_id: str) -> None:
    """Confirm the model's own decision for an item (still a product decision; unknown cannot be accepted)."""
    it = ctx.db.one("SELECT * FROM source_review_items WHERE id=?", (item_id,))
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    ann = ctx.db.one("SELECT * FROM source_annotations WHERE snapshot_id=? AND segment_id=?",
                     (book["s2_snapshot_id"], it["segment_id"]))
    set_annotation(ctx, book_id, it["segment_id"], {k: ann[k] for k in ("kind", "speaker_id", "emotion", "delivery")},
                   note="model value confirmed")


def resolve_merge_item(ctx: Ctx, book_id: str, item_id: str, action: str) -> None:
    it = ctx.db.one("SELECT * FROM source_review_items WHERE id=?", (item_id,))
    pair = (jload(it["resolution"], {}) or {}).get("pair", "").split("|")
    if action == "merge" and len(pair) == 2:
        merge_character(ctx, book_id, pair[1], pair[0])
    with ctx.db.tx():
        ctx.db.update("source_review_items", {"id": item_id}, {
            "status": "resolved" if action == "merge" else "dismissed", "resolved_at": utcnow(),
            "resolution": jdump({"pair": "|".join(pair), "action": action})})
        review_event(ctx, book_id=book_id, stage="S3", action=f"character_{action}", item_type="character_merge",
                     item_id=item_id)


# -------------------------------------------------------------- characters
def create_character(ctx: Ctx, book_id: str, name: str, **fields) -> dict:
    from app.processing.s2_analysis import _next_char_id
    cid = _next_char_id(ctx, book_id)
    now = utcnow()
    with ctx.db.tx():
        desc = fields.get("description_ko") or fields.get("description")
        # a user-entered description is both the display text and the (only) profile text for voice design
        ctx.db.insert("characters", {"id": cid, "book_id": book_id, "name": name.strip(),
                                     "description": fields.get("description") or desc, "description_ko": desc,
                                     "gender": fields.get("gender"),
                                     "age": fields.get("age"), "role": "character", "origin": "user", "manual": 1,
                                     "created_at": now, "updated_at": now})
        review_event(ctx, book_id=book_id, stage="S3", action="create_character", item_type="character", item_id=cid,
                     after={"name": name})
    add_aliases(ctx, book_id, cid, fields.get("aliases") or [])
    return ctx.db.one("SELECT * FROM characters WHERE book_id=? AND id=?", (book_id, cid))


def update_character(ctx: Ctx, book_id: str, cid: str, **fields) -> dict:
    c = ctx.db.one("SELECT * FROM characters WHERE book_id=? AND id=?", (book_id, cid))
    if not c:
        raise KeyError(cid)
    from app.processing import gender as G
    g_old = (c.get("gender"), c.get("age"))
    if fields.get("gender") is not None or fields.get("age") is not None:
        # the user's choice (also re-picking the estimated value = confirming it): source 'user', never re-estimated
        c = G.set_user(ctx, book_id, cid, gender=fields.get("gender"), age=fields.get("age"))
    vals = {k: v for k, v in fields.items() if k in ("name", "description", "traits") and v is not None
            and v != c.get(k)}
    if vals or fields.get("aliases") is not None:
        vals["manual"] = 1  # user-confirmed profile: automatic merges/renames now become proposals
    if fields.get("description_ko") is not None:  # Korean display text only – no effect on S4/S6 inputs
        vals["description_ko"] = str(fields["description_ko"]).strip()[:500] or None
    vals["updated_at"] = utcnow()
    with ctx.db.tx():
        ctx.db.update("characters", {"book_id": book_id, "id": cid}, vals)
        if fields.get("aliases") is not None:
            ctx.db.execute("DELETE FROM character_aliases WHERE book_id=? AND character_id=?", (book_id, cid))
        review_event(ctx, book_id=book_id, stage="S3", action="update_character", item_type="character", item_id=cid,
                     before={k: c.get(k) for k in vals}, after=vals)
    if fields.get("aliases") is not None:
        add_aliases(ctx, book_id, cid, fields["aliases"])
    row = ctx.db.one("SELECT * FROM characters WHERE book_id=? AND id=?", (book_id, cid))
    if (row.get("gender"), row.get("age")) != g_old or fields.get("gender") is not None:
        requeue_voices(ctx, book_id)
    return row


def requeue_voices(ctx: Ctx, book_id: str) -> None:
    """A gender decided/changed after S6: the active edition's S6 runs again (the voice key changed → new samples
    for that speaker, old approval no longer current; a speaker that blocked S6 can now be designed)."""
    from app.scheduler import jobs as J
    for ed in ctx.db.all("SELECT * FROM editions WHERE book_id=? AND status='active' AND s5_snapshot_id IS NOT NULL",
                         (book_id,)):
        j = J.job_for(ctx, book_id, ed["id"])
        if j is not None and j["state"] in ("paused", "cancelled"):
            continue
        if j is None or j["stage"] in ("S6", "S7", "S8", "S9") or j["state"] == "completed":
            J.ensure_job(ctx, book_id, ed["id"], "S6")


def characters_with_stats(ctx: Ctx, book_id: str) -> list[dict]:
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    chars = ctx.db.all("SELECT * FROM characters WHERE book_id=? ORDER BY id", (book_id,))
    al: dict[str, list] = {}
    for a in ctx.db.all("SELECT * FROM character_aliases WHERE book_id=?", (book_id,)):
        al.setdefault(a["character_id"], []).append(a["alias"])
    counts: dict[str, int] = {}
    if book["s2_snapshot_id"]:
        ov = _overrides(ctx, book_id)
        for a in ctx.db.iter("SELECT a.segment_id, a.speaker_id, a.kind, a.emotion, a.delivery, s.text_hash, "
                             "length(s.preprocessed_text) AS n FROM source_annotations a JOIN segments s ON "
                             "s.snapshot_id=? AND s.segment_id=a.segment_id WHERE a.snapshot_id=? AND s.spoken=1",
                             (book["s1_snapshot_id"], book["s2_snapshot_id"])):
            e = effective(a, ov.get(a["segment_id"]), a["text_hash"])
            counts[e["speaker_id"]] = counts.get(e["speaker_id"], 0) + (a["n"] or 0)
    from app.processing.traits import traits_by_character
    tr = traits_by_character(ctx, book_id)
    from app.processing.gender import voice_gender
    return [{**c, "aliases": al.get(c["id"], []), "spoken_chars": counts.get(c["id"], 0),
             "gender_view": voice_gender(c),
             "traits": [{k: t[k] for k in ("id", "category", "quote", "note_en", "source_segment_id", "confidence",
                                           "origin")} for t in tr.get(c["id"], [])]} for c in chars]


# ------------------------------------------------------------------ commit
def source_ready(ctx: Ctx, book: dict) -> tuple[bool, str]:
    s3 = get_snapshot(ctx, book["s3_snapshot_id"])
    if not s3 or s3["status"] != "committed":
        return False, "S3 원문 화자 검토가 확정되지 않았습니다"
    inp = jload(s3["input_snapshot_ids"], {})
    if inp.get("S1") != book["s1_snapshot_id"] or inp.get("S2") != book["s2_snapshot_id"]:
        return False, "S3 확정본이 현재 S1/S2와 다릅니다(재검토 필요)"
    if book["s1_draft_id"] or book["s2_draft_id"]:
        return False, "원문 단계(S1/S2)에 진행 중인 새 버전이 있습니다"
    return True, ""


def try_auto_commit_s3(ctx: Ctx, book_id: str) -> bool:
    if pending_count(ctx, book_id) == 0:
        commit_s3(ctx, book_id, actor="auto")
        return True
    return False


def commit_s3(ctx: Ctx, book_id: str, actor: str = "user") -> dict:
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    if not book["s2_snapshot_id"] or book["s2_draft_id"]:
        raise GateError("S2 must be committed before S3")
    n = pending_count(ctx, book_id)
    if n and auto_assign_enabled(book) and ctx.db.one(
            "SELECT 1 FROM source_review_items WHERE s2_snapshot_id=? AND status='pending' AND item_type IN "
            "('speaker_unknown','needs_review')", (book["s2_snapshot_id"],)):
        build_review_items(ctx, book_id)  # items made before automatic assignment existed (older S2 results)
        n = pending_count(ctx, book_id)
    if n:
        raise GateError(f"{n} speaker review item(s) unresolved")
    s1, s2 = book["s1_snapshot_id"], book["s2_snapshot_id"]
    ov = _overrides(ctx, book_id)
    merged = {c["id"]: c["merged_into"] for c in ctx.db.all("SELECT id, merged_into FROM characters WHERE book_id=?",
                                                           (book_id,)) if c["merged_into"]}
    known = {c["id"] for c in ctx.db.all("SELECT id FROM characters WHERE book_id=?", (book_id,))}
    rows = []
    problems = []
    for a in ctx.db.iter("SELECT a.*, s.text_hash, s.spoken FROM source_annotations a JOIN segments s ON s.snapshot_id=? "
                         "AND s.segment_id=a.segment_id WHERE a.snapshot_id=? ORDER BY s.sequence", (s1, s2)):
        e = effective(a, ov.get(a["segment_id"]), a["text_hash"])
        spk = e["speaker_id"]
        while spk in merged:
            spk = merged[spk]
        if a["spoken"] and (spk in (None, UNKNOWN_ID) or spk not in known):
            problems.append(a["segment_id"])
        rows.append({"segment_id": a["segment_id"], "book_id": book_id, "kind": e["kind"], "speaker_id": spk,
                     "speaker_candidates": a["speaker_candidates"], "emotion": e["emotion"], "delivery": e["delivery"],
                     "scene_id": a["scene_id"], "evidence_segment_ids": a["evidence_segment_ids"],
                     "confidence": a["confidence"], "needs_review": 0, "review_reason": None,
                     "manual_override": e["manual_override"],
                     "review_status": "approved" if e["manual_override"] else "auto_assigned" if e.get("auto_assigned") else "auto",
                     "model_values": a["model_values"]})
    if problems:
        raise GateError(f"{len(problems)} spoken segment(s) have no decided speaker (e.g. {problems[:3]})")
    n_auto = sum(1 for r in rows if r["review_status"] == "auto_assigned")
    snap = create_snapshot(ctx, book_id=book_id, stage="S3", inputs={"S1": s1, "S2": s2}, provider="user_review",
                           config={"overrides": len(ov) - n_auto, "auto_assigned": n_auto})
    with ctx.db.tx():
        for r in rows:
            r["snapshot_id"] = snap["id"]
        ctx.db.insert_many("source_annotations", rows)
    _write_s3_artifacts(ctx, book, snap)
    commit_snapshot(ctx, snap["id"], stats={"segments": len(rows), "manual_overrides": sum(r["manual_override"] for r in rows),
                                            "auto_assigned": n_auto, "committed_by": actor})
    ctx.log.progress("stage_completed", book_id=book_id, stage_id="S3", checkpoint_id=snap["id"],
                     message="source speaker review committed (shared by all target languages)")
    after_source_commit(ctx, book_id)
    return get_snapshot(ctx, snap["id"])


def after_source_commit(ctx: Ctx, book_id: str) -> None:
    """Book job done → start/refresh the active edition at S4 (only the requested language)."""
    from app.processing.editions import ensure_active_edition
    bj = J.job_for(ctx, book_id)
    if bj:
        J.set_state(ctx, bj["id"], "completed", stage="S3", detail="원문 단계 S0–S3 확정")
    ed = ensure_active_edition(ctx, book_id)
    ej = J.job_for(ctx, book_id, ed["id"])
    if bj and bj["state"] in ("paused", "cancelled"):
        return
    if ej is None or ej["state"] not in ("paused", "cancelled"):
        J.ensure_job(ctx, book_id, ed["id"], "S4")


def _write_s3_artifacts(ctx: Ctx, book: dict, snap: dict) -> None:
    from app.processing.s1_preprocess import write_csv
    out = f"{ctx.files.book_dir(book['id'])}/source_reviewed/{snap['id']}"
    files = []
    w = ctx.files.atomic_writer(f"{out}/source_reviewed_annotations.jsonl")
    for a in ctx.db.iter("SELECT a.*, s.sequence, s.volume_id, s.chapter_id FROM source_annotations a JOIN segments s ON "
                         "s.snapshot_id=? AND s.segment_id=a.segment_id WHERE a.snapshot_id=? ORDER BY s.sequence",
                         (book["s1_snapshot_id"], snap["id"])):
        w.write(jdump({"source_segment_id": a["segment_id"], "volume_id": a["volume_id"], "chapter_id": a["chapter_id"],
                       "sequence": a["sequence"], "kind": a["kind"], "speaker_id": a["speaker_id"],
                       "emotion": a["emotion"], "delivery": a["delivery"], "manual_override": bool(a["manual_override"]),
                       "review_status": a["review_status"], "model_values": jload(a["model_values"], {})}) + "\n")
    w.__exit__(None, None, None)
    files.append((f"{out}/source_reviewed_annotations.jsonl", w.sha256, w.size, "annotations"))
    items = ctx.db.all("SELECT * FROM source_review_items WHERE s2_snapshot_id=? ORDER BY created_at",
                       (book["s2_snapshot_id"],))
    cols = ["id", "segment_id", "item_type", "reason", "status", "resolution", "created_at", "resolved_at"]
    sha, size = ctx.files.atomic_write_text(f"{out}/speaker_review_items.csv", write_csv(items, cols))
    files.append((f"{out}/speaker_review_items.csv", sha, size, "review_csv"))
    sha, size = ctx.files.atomic_write_text(f"{out}/speaker_review_items.jsonl",
                                            "".join(jdump({c: i[c] for c in cols}) + "\n" for i in items))
    files.append((f"{out}/speaker_review_items.jsonl", sha, size, "review_jsonl"))
    evs = ctx.db.all("SELECT * FROM review_events WHERE book_id=? AND stage='S3' ORDER BY at", (book["id"],))
    sha, size = ctx.files.atomic_write_text(f"{out}/review_history.jsonl", "".join(jdump(e) + "\n" for e in evs))
    files.append((f"{out}/review_history.jsonl", sha, size, "history"))
    chars = characters_with_stats(ctx, book["id"])
    sha, size = ctx.files.atomic_write_json(f"{out}/characters.json", chars)
    files.append((f"{out}/characters.json", sha, size, "characters"))
    from app.processing import traits as TR
    trows = TR.export_rows(ctx, book["id"])
    sha, size = ctx.files.atomic_write_text(f"{out}/character_traits.jsonl", "".join(jdump(r) + "\n" for r in trows))
    files.append((f"{out}/character_traits.jsonl", sha, size, "character_traits"))
    sha, size = ctx.files.atomic_write_text(f"{out}/character_traits.csv", write_csv(trows, TR.EXPORT_COLS))
    files.append((f"{out}/character_traits.csv", sha, size, "character_traits_csv"))
    manifest = {"book_id": book["id"], "stage": "S3", "snapshot_id": snap["id"], "version": snap["version"],
                "input_snapshot_ids": jload(snap["input_snapshot_ids"], {}),
                "files": [{"path": p[len(out) + 1:], "sha256": s, "size": z, "kind": k} for p, s, z, k in files]}
    msha, msize = ctx.files.atomic_write_json(f"{out}/manifest.json", manifest)
    for p, s, z, k in files + [(f"{out}/manifest.json", msha, msize, "manifest")]:
        register_artifact(ctx, book_id=book["id"], stage="S3", rel_path=p, kind=k, sha256=s, size=z, snapshot_id=snap["id"])
    with ctx.db.tx():
        ctx.db.update("stage_snapshots", {"id": snap["id"]}, {"output_manifest_sha256": msha})


def builtin_name(cid: str) -> str | None:
    return BUILTIN_SPEAKERS.get(cid)
