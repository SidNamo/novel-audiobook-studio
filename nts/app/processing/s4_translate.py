"""S4 – translation + annotation transfer for the requested result language (§5, AT-04..08/26/28).

Inputs are always the committed S1 text + committed S3 annotations; S1–S3 are
never re-run here. Same-language editions take the identity path (0 API calls).
Chunk results are cached per edition by source text/glossary/style/model, so a
style or glossary change re-translates only affected chunks of *this* edition.
"""
from __future__ import annotations

from app.context import Ctx
from app.domain import languages
from app.domain.model import BUILTIN_SPEAKERS, PROMPT_VERSION
from app.processing import chunkplan as CP
from app.processing.annotation_transfer import AnnotationTransfer, identity_transfer
from app.processing.rerun import nonce
from app.processing.s3_review import source_ready
from app.processing.snapshots import (commit_snapshot, create_snapshot, get_snapshot, register_artifact,
                                      update_stats)
from app.providers.base import RequestTooLarge, ResponseTimeout, ValidationFailed
from app.scheduler import jobs as J
from app.scheduler.steps import GateError, StepResult
from app.storage.db import jdump, jload, new_id, utcnow
from app.storage.files import sha256_text, stable_hash

MAX_SEGS = 30
SEQ_GAP = 100  # gaps let S5 split a segment 1:N without renumbering the whole edition
BUILTIN_LOCAL_NAMES = {"ko": ("내레이터", "시스템"), "en": ("Narrator", "System"), "ja": ("ナレーター", "システム"),
                       "zh": ("旁白", "系统"), "de": ("Erzähler", "System"), "fr": ("Narrateur", "Système"),
                       "es": ("Narrador", "Sistema"), "it": ("Narratore", "Sistema"), "pt": ("Narrador", "Sistema"),
                       "ru": ("Рассказчик", "Система")}


# ------------------------------------------------------------------ inputs
def glossary(ctx: Ctx, edition_id: str) -> list[dict]:
    return ctx.db.all("SELECT * FROM glossary_terms WHERE edition_id=? ORDER BY source_term", (edition_id,))


def protected_by_segment(ctx: Ctx, s1_id: str, edition: dict) -> dict[str, list[dict]]:
    released = set((jload(edition["settings_json"], {}) or {}).get("released_protected", []))
    out: dict[str, list] = {}
    for p in ctx.db.iter("SELECT id, segment_id, start, end, text FROM protected_spans WHERE snapshot_id=? AND status='protected'",
                         (s1_id,)):
        if p["id"] in released or p["text"] in released:
            continue
        out.setdefault(p["segment_id"], []).append({"start": p["start"], "end": p["end"], "text": p["text"], "id": p["id"]})
    return out


def s4_inputs(ctx: Ctx, book: dict, ed: dict) -> dict:
    return {"S1": book["s1_snapshot_id"], "S3": book["s3_snapshot_id"], "target": ed["target_language"],
            "style": ed["style"], "identity": bool(ed["identity"]),
            "prompt": PROMPT_VERSION["translation"],
            "glossary": stable_hash([(g["source_term"], g["target_term"]) for g in glossary(ctx, ed["id"])]),
            "released_protected": sorted((jload(ed["settings_json"], {}) or {}).get("released_protected", []))} | \
        ({"rerun": _n} if (_n := nonce(ed, "S4")) else {})


# TASK-079: the text-AI provider/model is no longer part of the S4 inputs (a provider switch or a model change on the
# settings screen does not make a new S4 version – the user re-runs S4 explicitly). Snapshots made before carry these
# keys; they are ignored when inputs are compared.
IDENTITY_KEYS = ("model", "alignment_model", "provider", "alignment_provider")


def same_inputs(a: dict | None, b: dict | None) -> bool:
    strip = lambda d: {k: v for k, v in (d or {}).items() if k not in IDENTITY_KEYS}  # noqa: E731
    return strip(a) == strip(b)


def _rerun(base: str, ed: dict) -> str:
    n = nonce(ed, "S4")
    return base if not n else stable_hash([base, "rerun", n])


def pin_cfg(ctx: Ctx, ed: dict, draft: dict, translator, *, created: bool) -> dict:
    """Pin the translation / alignment cache keys of an S4 draft (TASK-079). A new draft gets keys without provider /
    model; a draft made before TASK-079 keeps the keys it was made with (its finished chunks stay valid)."""
    st = jload(draft["stats_json"], {}) or {}
    if st.get("tcfg") and st.get("acfg"):
        return draft
    style, target = ed["style"], ed["target_language"]
    if created:
        t = _rerun(stable_hash({"text_ai": "routed", "prompt": PROMPT_VERSION["translation"], "style": style,
                                "target": target}), ed)
        a = stable_hash({"text_ai": "routed", "pv": PROMPT_VERSION["alignment"]})
        # the previous S4 version's keys when its chunk results exist (same style / target / re-run counter): chunks
        # whose input did not change are re-used, also across the TASK-079 key change
        for prev in ctx.db.all("SELECT * FROM stage_snapshots WHERE edition_id=? AND stage='S4' AND id!=? "
                               "ORDER BY version DESC LIMIT 3", (ed["id"], draft["id"])):
            pin = jload(prev["input_snapshot_ids"], {}) or {}
            if (pin.get("style"), pin.get("target"), pin.get("rerun", 0)) != (style, target, nonce(ed, "S4") or 0):
                continue
            pst = jload(prev["stats_json"], {}) or {}
            for c in (pst.get("tcfg"), _rerun(stable_hash({"provider": prev["provider"] or "groq", "model": prev["model"],
                                                           "prompt": PROMPT_VERSION["translation"], "style": style,
                                                           "target": target}), ed)):
                if c and ctx.db.one("SELECT 1 FROM job_units WHERE scope_type='edition' AND scope_id=? AND stage='S4' "
                                    "AND config_hash=? AND status='done' LIMIT 1", (ed["id"], c)):
                    t = c
                    a = pst.get("acfg") or a
                    break
            if t != _rerun(stable_hash({"text_ai": "routed", "prompt": PROMPT_VERSION["translation"], "style": style,
                                        "target": target}), ed):
                break
    else:   # legacy draft: the formula of TASK-063 with the provider/model recorded on the draft
        t = _rerun(stable_hash({"provider": draft["provider"] or "groq", "model": draft["model"],
                                "prompt": PROMPT_VERSION["translation"], "style": style, "target": target}), ed)
        aprov = ctx.settings.text_kind(ctx.settings.text_provider("alignment"))
        # TASK-092: the alignment model of the route (before: the .env variable of that kind – same value for
        # installs whose route was imported from .env)
        a = stable_hash({"m": ctx.settings.text_model("alignment"), "pv": PROMPT_VERSION["alignment"]} |
                        ({"p": aprov} if aprov != "groq" else {}))
    update_stats(ctx, draft["id"], tcfg=st.get("tcfg") or t, acfg=st.get("acfg") or a)
    return get_snapshot(ctx, draft["id"])


def tcfg(translator, ed: dict, draft: dict | None = None) -> str:
    """Translation cache config; a user re-run of S4 changes it so every chunk is translated again. Pinned on the
    draft since TASK-079 (pin_cfg); the computed value is the fallback for callers without a draft."""
    st = jload((draft or {}).get("stats_json"), {}) or {}
    if st.get("tcfg"):
        return st["tcfg"]
    return _rerun(translator.config_hash(ed["style"], ed["target_language"]), ed)


def anns_for(ctx: Ctx, s3_id: str, ids: list[str]) -> dict[str, dict]:
    if not ids:
        return {}
    out = {}
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        for a in ctx.db.all(f"SELECT segment_id, kind, speaker_id, emotion, delivery FROM source_annotations "
                            f"WHERE snapshot_id=? AND segment_id IN ({','.join('?' * len(part))})", (s3_id, *part)):
            out[a["segment_id"]] = a
    return out


def _key_fn(prot: dict, gloss: list[dict]):
    def key(rows: list[dict], prev_tail: list[dict]) -> str:
        return _chunk_key(rows, prev_tail, prot, gloss)[0]
    return key


def _chunk_key(rows: list[dict], prev_tail: list[dict], prot: dict, gloss: list[dict]) -> tuple[str, list[dict]]:
    text_all = " ".join(s["preprocessed_text"] for s in rows).casefold()
    rel = [g for g in gloss if g["source_term"].casefold() in text_all]
    ih = stable_hash({"segs": [(s["segment_id"], s["text_hash"], s["spoken"],
                                [(p["start"], p["end"]) for p in prot.get(s["segment_id"], [])]) for s in rows],
                      "prev": [s["text_hash"] for s in prev_tail],
                      "glossary": [(g["source_term"], g["target_term"]) for g in rel]})
    return ih, rel


def ensure_plan(ctx: Ctx, book: dict, ed: dict, draft: dict) -> None:
    if not ctx.db.scalar("SELECT COUNT(*) FROM chunk_plans WHERE snapshot_id=?", (draft["id"],)):
        prot = protected_by_segment(ctx, book["s1_snapshot_id"], ed)
        n = CP.build_plan(ctx, draft["id"], book["s1_snapshot_id"], prefix="s4_", max_segments=MAX_SEGS,
                          max_chars=ctx.settings.translation_chunk_chars, key_fn=_key_fn(prot, glossary(ctx, ed["id"])))
        update_stats(ctx, draft["id"], chunks_total=n)


# =================================================================== step
def s4_step(ctx: Ctx, job: dict, translator) -> StepResult:
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (job["book_id"],))
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (job["edition_id"],))
    ok, why = source_ready(ctx, book)
    if not ok:
        raise GateError(f"S4 blocked: {why}")
    inputs = s4_inputs(ctx, book, ed)
    cur = get_snapshot(ctx, ed["s4_snapshot_id"])
    if cur and cur["status"] == "committed" and same_inputs(jload(cur["input_snapshot_ids"], {}), inputs):
        return StepResult("stage_done", next_stage="S5", detail="S4 결과 재사용(입력 변경 없음)")
    draft = ctx.db.one("SELECT * FROM stage_snapshots WHERE edition_id=? AND stage='S4' AND status='draft' "
                       "ORDER BY version DESC LIMIT 1", (ed["id"],))
    created = False
    if draft is None or not same_inputs(jload(draft["input_snapshot_ids"], {}), inputs):
        if draft is not None:
            with ctx.db.tx():
                ctx.db.update("stage_snapshots", {"id": draft["id"]}, {"status": "superseded"})
        draft = create_snapshot(ctx, book_id=book["id"], edition_id=ed["id"], stage="S4", inputs=inputs,
                                provider="identity" if ed["identity"] else ctx.settings.text_provider("translation"),
                                model=None if ed["identity"] else ctx.settings.text_model("translation"),
                                config={"style": ed["style"], "target": ed["target_language"]})
        created = True
    if not ed["identity"]:
        draft = pin_cfg(ctx, ed, draft, translator, created=created)
    if ed["identity"]:
        return _finalize(ctx, book, ed, draft, None, identity=True)
    stats = jload(draft["stats_json"], {}) or {}
    if not stats.get("profiles_done"):
        _translate_profiles(ctx, book, ed, translator)
        update_stats(ctx, draft["id"], profiles_done=True)
        return StepResult("progress", completed=0, total=None, unit_type="chunk", unit_id="profiles")
    ensure_plan(ctx, book, ed, draft)
    plan = CP.next_pending(ctx, draft["id"])
    if plan is not None:
        prev = CP.neighbor(ctx, draft["id"], plan["ordinal"] - 1)
        status = _translate_chunk(ctx, book, ed, draft, plan, prev, translator, stats)
        mb = None
        if status != "failed":
            from app.processing.s2_analysis import made_by
            mb = made_by(ctx, draft["id"], plan["unit_id"]) or {"provider": "cache", "model": None}
        CP.set_status(ctx, draft["id"], plan["unit_id"], "failed" if status == "failed" else "done", made_by=mb)
        update_stats(ctx, draft["id"], cache_hits=stats.get("cache_hits", 0), api_chunks=stats.get("api_chunks", 0))
        c = CP.counts(ctx, draft["id"])
        return StepResult("progress", completed=c["done"] + c["failed"] + c["manual"] + 1, total=c["total"] + 2,
                          unit_type="chunk", unit_id=plan["unit_id"], checkpoint_id=draft["id"])
    c = CP.counts(ctx, draft["id"])
    if c["failed"]:
        return StepResult("review", waiting_reason="waiting_translation_review",
                          detail=f"번역 청크 {c['failed']}개 검증 실패 – 재시도하거나 S5에서 직접 번역", completed=c["done"] + 1, total=c["total"] + 2, unit_type="chunk")
    return _finalize(ctx, book, ed, draft, translator, identity=False)


def _translate_profiles(ctx: Ctx, book: dict, ed: dict, translator) -> None:
    # hidden (archived, TASK-078) registry entries have no line → no target-language profile needed
    chars = ctx.db.all("SELECT * FROM characters WHERE book_id=? AND merged_into IS NULL AND archived_at IS NULL",
                       (book["id"],))
    existing = {p["character_id"]: p for p in ctx.db.all("SELECT * FROM localized_profiles WHERE edition_id=?", (ed["id"],))}
    base = languages.primary(ed["target_language"])
    names = BUILTIN_LOCAL_NAMES.get(base)
    todo = []
    for c in chars:
        if c["id"] in existing and existing[c["id"]]["manual"]:
            continue
        if c["role"] in ("narrator", "system"):
            name = (names[0] if c["role"] == "narrator" else names[1]) if names else c["name"]
            _upsert_profile(ctx, ed["id"], c["id"], name, [], c["description"] or "", manual=False)
            continue
        al = [a["alias"] for a in ctx.db.all("SELECT alias FROM character_aliases WHERE book_id=? AND character_id=?",
                                            (book["id"], c["id"]))]
        todo.append({"id": c["id"], "name": c["name"], "aliases": al, "description": c["description"] or "",
                     "gender": c["gender"], "age": c["age"]})
    cfg = stable_hash({"m": translator.model, "t": ed["target_language"], "pv": PROMPT_VERSION["profile"]} |
                      ({"rerun": nonce(ed, "S4")} if nonce(ed, "S4") else {}) |
                      ({"p": _kind(ctx, translator.name)} if _kind(ctx, getattr(translator, "name", "groq")) != "groq"
                       else {}))
    ih = stable_hash(todo)
    unit = J.unit_get(ctx, "edition", ed["id"], "S4", "profiles", ih, cfg)
    res = J.load_unit_result(ctx, unit) if unit else None
    if res is None:
        res = []
        batches = [todo[i:i + 20] for i in range(0, len(todo), 20)]
        while batches:
            batch = batches.pop(0)
            try:
                res.extend(translator.translate_profiles(batch, book["source_language"], ed["target_language"],
                                                         {"book_id": book["id"], "edition_id": ed["id"]}))
            except RequestTooLarge:
                if len(batch) <= 1:
                    raise
                batches[:0] = [batch[:len(batch) // 2], batch[len(batch) // 2:]]
        rel = f"{ctx.files.edition_dir(book['id'], ed['id'])}/translation/units/profiles_{ih[:12]}.json"
        J.save_unit_result(ctx, "edition", ed["id"], "S4", "profiles", ih, cfg, rel, res)
    src_names = {c["id"]: c["name"] for c in todo}
    for p in res:
        _upsert_profile(ctx, ed["id"], p["id"], p["display_name"], p["aliases"], p["description"], manual=False)
        if not ctx.db.one("SELECT 1 FROM glossary_terms WHERE edition_id=? AND source_term=?", (ed["id"], src_names[p["id"]])):
            with ctx.db.tx():
                ctx.db.insert("glossary_terms", {"id": new_id("gl"), "book_id": book["id"], "edition_id": ed["id"],
                                                 "source_term": src_names[p["id"]], "target_term": p["display_name"],
                                                 "term_type": "character_name", "character_id": p["id"], "origin": "auto",
                                                 "updated_at": utcnow()})


def _upsert_profile(ctx: Ctx, edition_id: str, cid: str, name: str, aliases: list, desc: str, manual: bool) -> None:
    with ctx.db.tx():
        ctx.db.execute("INSERT INTO localized_profiles(edition_id,character_id,display_name,aliases,description,manual,updated_at) "
                       "VALUES(?,?,?,?,?,?,?) ON CONFLICT(edition_id,character_id) DO UPDATE SET "
                       "display_name=excluded.display_name, aliases=excluded.aliases, description=excluded.description, "
                       "manual=excluded.manual, updated_at=excluded.updated_at",
                       (edition_id, cid, name, jdump(aliases), desc, 1 if manual else 0, utcnow()))


def _translate_chunk(ctx: Ctx, book: dict, ed: dict, draft: dict, plan: dict, prev: dict | None, translator,
                     stats: dict) -> str:
    s1 = book["s1_snapshot_id"]
    prot = protected_by_segment(ctx, s1, ed)
    gloss = glossary(ctx, ed["id"])
    rows = CP.segments_of(ctx, s1, plan)
    ih = plan["input_hash"]
    _, rel_gloss = _chunk_key(rows, [], prot, gloss)
    cfg = tcfg(translator, ed, draft)
    unit = J.unit_get(ctx, "edition", ed["id"], "S4", plan["unit_id"], ih, cfg)
    if unit and J.load_unit_result(ctx, unit) is not None:
        stats["cache_hits"] = stats.get("cache_hits", 0) + 1
        return "ok"
    profiles = {p["character_id"]: p for p in ctx.db.all("SELECT * FROM localized_profiles WHERE edition_id=?", (ed["id"],))}
    segs = [{"segment_id": s["segment_id"], "text": s["preprocessed_text"], "protected": prot.get(s["segment_id"], [])}
            for s in rows if s["spoken"]]
    items: list[dict] = []
    if segs:
        anns = anns_for(ctx, book["s3_snapshot_id"], [s["segment_id"] for s in segs])
        src_ann = {}
        for s in segs:
            a = anns.get(s["segment_id"], {})
            p = profiles.get(a.get("speaker_id") or "")
            src_ann[s["segment_id"]] = {"speaker_id": a.get("speaker_id"), "kind": a.get("kind"),
                                        "speaker_name": p["display_name"] if p else BUILTIN_SPEAKERS.get(a.get("speaker_id") or "")}
        speakers = {a["speaker_id"] for a in src_ann.values() if a["speaker_id"]}
        context = {"book_id": book["id"], "edition_id": ed["id"], "unit_id": plan["unit_id"], "snapshot_id": draft["id"],
                   "input_hash": ih,
                   "characters": [{"id": cid, "name": profiles[cid]["display_name"],
                                   "description": (profiles[cid]["description"] or "")[:160]}
                                  for cid in speakers if cid in profiles],
                   "previous": _previous_translation(ctx, ed, prev, cfg)}
        try:
            items = _with_fallback(translator, segs, src_ann, book, ed, rel_gloss, context, depth=0)
        except ValidationFailed as e:
            J.unit_failed(ctx, "edition", ed["id"], "S4", plan["unit_id"], ih, cfg, str(e))
            ctx.log.error("translation_validation_failed", None, f"S4 chunk {plan['unit_id']} failed validation: {e}",
                          book_id=book["id"], edition_id=ed["id"], stage_id="S4", unit_id=plan["unit_id"], retryable=True,
                          next_action="retry in S4 review or translate manually in S5")
            return "failed"
        stats["api_chunks"] = stats.get("api_chunks", 0) + 1
    rel = f"{ctx.files.edition_dir(book['id'], ed['id'])}/translation/units/{plan['unit_id']}_{ih[:12]}.json"
    J.save_unit_result(ctx, "edition", ed["id"], "S4", plan["unit_id"], ih, cfg, rel, {"items": items})
    return "ok"


def _previous_translation(ctx, ed, prev: dict | None, cfg) -> list[dict]:
    if not prev:
        return []
    unit = J.unit_get(ctx, "edition", ed["id"], "S4", prev["unit_id"], prev["input_hash"], cfg)
    res = J.load_unit_result(ctx, unit) if unit else None
    if not res:
        return []
    return [{"source_ids": it["source_ids"], "text": it["text"][:300]} for it in res["items"][-3:]]


def _with_fallback(translator, segs, src_ann, book, ed, gloss, context, depth: int) -> list[dict]:
    try:
        return translator.translate(segs, src_ann, book["source_language"], ed["target_language"], gloss, context,
                                    ed["style"]).segments
    except RequestTooLarge as e:
        # over the Groq per-request token budget (TPM): halve without a same-size retry; no answer in time 3 times
        # in a row (ResponseTimeout, TASK-084): halve too, down to one segment (the router never splits one)
        if len(segs) <= 1 or (depth >= 6 and not isinstance(e, ResponseTimeout)):
            raise ValidationFailed("a single segment exceeds the Groq per-request token budget") from None
        mid = len(segs) // 2
        return (_with_fallback(translator, segs[:mid], src_ann, book, ed, gloss, context, depth + 1) +
                _with_fallback(translator, segs[mid:], src_ann, book, ed, gloss, context, depth + 1))
    except ValidationFailed:
        if depth == 0:
            try:
                return translator.translate(segs, src_ann, book["source_language"], ed["target_language"], gloss,
                                            context, ed["style"]).segments
            except ValidationFailed:
                pass
        if len(segs) <= 1 or depth >= 4:
            raise
        mid = len(segs) // 2
        return (_with_fallback(translator, segs[:mid], src_ann, book, ed, gloss, context, depth + 1) +
                _with_fallback(translator, segs[mid:], src_ann, book, ed, gloss, context, depth + 1))


def _s4_draft(ctx: Ctx, edition_id: str) -> dict | None:
    return ctx.db.one("SELECT * FROM stage_snapshots WHERE edition_id=? AND stage='S4' AND status='draft' "
                      "ORDER BY version DESC LIMIT 1", (edition_id,))


def retry_failed(ctx: Ctx, edition_id: str) -> int:
    draft = _s4_draft(ctx, edition_id)
    if not draft:
        return 0
    with ctx.db.tx():
        n = ctx.db.execute("UPDATE chunk_plans SET status='pending', updated_at=? WHERE snapshot_id=? AND status='failed'",
                           (utcnow(), draft["id"])).rowcount
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))
    J.ensure_job(ctx, ed["book_id"], edition_id, "S4")
    return n


def keep_failed_for_manual(ctx: Ctx, edition_id: str) -> int:
    """Failed chunks become source-text placeholders flagged `translation_failed` (must be edited in S5)."""
    draft = _s4_draft(ctx, edition_id)
    if not draft:
        return 0
    with ctx.db.tx():
        n = ctx.db.execute("UPDATE chunk_plans SET status='manual', updated_at=? WHERE snapshot_id=? AND status='failed'",
                           (utcnow(), draft["id"])).rowcount
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))
    J.ensure_job(ctx, ed["book_id"], edition_id, "S4")
    return n


# ================================================================ finalize
def _finalize(ctx: Ctx, book: dict, ed: dict, draft: dict, translator, identity: bool) -> StepResult:
    s1 = book["s1_snapshot_id"]
    s3 = book["s3_snapshot_id"]
    prot = protected_by_segment(ctx, s1, ed)
    rows: list[dict] = []
    seq = 0
    target = ed["target_language"]
    with ctx.db.tx():
        ctx.db.execute("DELETE FROM localized_segments WHERE snapshot_id=?", (draft["id"],))

    def emit(locs: list[dict], src_rows: dict):
        nonlocal seq
        for k, l in enumerate(locs):
            first = src_rows[l["source_segment_ids"][0]]
            seq += SEQ_GAP
            part = l["alignment"].get("part_index", 0)
            lid = f"loc_{l['source_segment_ids'][0][5:]}_{part}"
            spoken = 1
            reason = None
            if not first["spoken"]:
                spoken, reason = 0, first["non_spoken_reason"]
            rows.append({
                "snapshot_id": draft["id"], "localized_segment_id": lid, "edition_id": ed["id"], "book_id": book["id"],
                "sequence": seq, "volume_id": first["volume_id"], "chapter_id": first["chapter_id"],
                "source_segment_ids": jdump(l["source_segment_ids"]),
                "alignment": jdump({**l["alignment"], "source_spans": [
                    {"segment_id": s, "volume_id": src_rows[s]["volume_id"], "start": src_rows[s]["source_start"],
                     "end": src_rows[s]["source_end"]} for s in l["source_segment_ids"]]}),
                "localized_text": l["localized_text"], "preserved_spans": jdump(l.get("preserved_spans", [])),
                "language": target, "speaker_id": l["speaker_id"] if spoken else None, "kind": l["kind"],
                "emotion": l["emotion"], "delivery": l["delivery"], "spoken": spoken, "non_spoken_reason": reason,
                "paragraph_start": first["paragraph_start"] if part == 0 else 0, "risk_flags": jdump(l["risk"]),
                "needs_review": 1 if l["needs_review"] else 0, "review_status": "pending" if l["needs_review"] else "auto",
                "manual_override": 0, "text_hash": sha256_text(l["localized_text"]),
            })
        if len(rows) >= 2000:
            flush()

    def flush():
        with ctx.db.tx():
            ctx.db.insert_many("localized_segments", rows)
        rows.clear()

    if identity:
        batch: list[dict] = []
        src_rows: dict = {}
        for r in ctx.db.iter("SELECT * FROM segments WHERE snapshot_id=? ORDER BY sequence", (s1,)):
            r["protected"] = prot.get(r["segment_id"], [])
            batch.append(r)
            src_rows[r["segment_id"]] = r
            if len(batch) >= 1000:
                emit(identity_transfer(anns_for(ctx, s3, list(src_rows)), batch), src_rows)
                batch, src_rows = [], {}
        if batch:
            emit(identity_transfer(anns_for(ctx, s3, list(src_rows)), batch), src_rows)
    else:
        split_fn = None
        amodel = ctx.settings.text_model("alignment")
        aligner = (getattr(translator, "aligner", None) or translator) if translator is not None else None
        if amodel and aligner is not None:
            def split_fn(text, sources, _ed=ed, _book=book):
                uid = "align_" + sources[0]["segment_id"]
                ih = stable_hash([text, [(s["segment_id"], s["text"]) for s in sources]])
                aname = _kind(ctx, getattr(aligner, "name", "groq"))   # TASK-091: kind, not connection id
                cfg = (jload(draft["stats_json"], {}) or {}).get("acfg") or \
                    stable_hash({"m": amodel, "pv": PROMPT_VERSION["alignment"]} | ({"p": aname} if aname != "groq" else {}))
                unit = J.unit_get(ctx, "edition", _ed["id"], "S4", uid, ih, cfg)
                cached = J.load_unit_result(ctx, unit) if unit else None
                if cached is not None:
                    return cached
                pieces = aligner.split_by_source(text, sources, _ed["target_language"],
                                                 {"book_id": _book["id"], "edition_id": _ed["id"], "unit_id": uid},
                                                 amodel)
                rel = f"{ctx.files.edition_dir(_book['id'], _ed['id'])}/translation/units/{uid}_{ih[:12]}.json"
                J.save_unit_result(ctx, "edition", _ed["id"], "S4", uid, ih, cfg, rel, pieces)
                return pieces
        transfer = AnnotationTransfer(split_fn)
        cfg = tcfg(translator, ed, draft)
        for plan in CP.rows(ctx, draft["id"]):
            segs_ = CP.segments_of(ctx, s1, plan)
            ch = {"segments": segs_}
            src_rows = {s["segment_id"]: dict(s) for s in segs_}
            anns = anns_for(ctx, s3, list(src_rows))
            if plan["status"] == "manual":
                items = [{"source_ids": [s["segment_id"]], "text": s["preprocessed_text"], "part_index": 0, "part_count": 1,
                          "preserved": [p["text"] for p in prot.get(s["segment_id"], [])],
                          "risk": [{"type": "translation_failed", "detail": "machine translation failed – translate manually"}]}
                         for s in segs_ if s["spoken"]]
            else:
                unit = J.unit_get(ctx, "edition", ed["id"], "S4", plan["unit_id"], plan["input_hash"], cfg)
                res = J.load_unit_result(ctx, unit) if unit else None
                if res is None:
                    CP.set_status(ctx, draft["id"], plan["unit_id"], "pending")
                    raise RuntimeError(f"S4 finalize: missing verified result for {plan['unit_id']} (re-queued)")
                items = res["items"]
            spoken_locs = transfer.apply(anns, items, {k: v["preprocessed_text"] for k, v in src_rows.items()}, target)
            # interleave non-spoken source segments (kept untranslated as pauses) in source order
            by_first: dict[str, list] = {}
            for l in spoken_locs:
                by_first.setdefault(l["source_segment_ids"][0], []).append(l)
            ordered = []
            for s in ch["segments"]:
                if not s["spoken"]:
                    ordered.append({"source_segment_ids": [s["segment_id"]], "localized_text": s["preprocessed_text"],
                                    "speaker_id": None, "kind": "other", "emotion": "neutral", "delivery": "normal",
                                    "preserved_spans": [], "alignment": {"relation": "non_spoken", "part_index": 0,
                                                                         "part_count": 1}, "risk": [], "needs_review": False})
                ordered.extend(by_first.pop(s["segment_id"], []))
            covered = {sid for l in ordered for sid in l["source_segment_ids"]}
            if covered != set(src_rows) or by_first:
                raise RuntimeError(f"S4 coverage error in {plan['unit_id']}: alignment does not cover the chunk exactly")
            emit(ordered, src_rows)
    if rows:
        flush()
    # coverage was verified per chunk (identity: 1:1); a final count check guards against lost batches
    n_src = ctx.db.scalar("SELECT COUNT(*) FROM segments WHERE snapshot_id=?", (s1,))
    n_first = ctx.db.scalar("SELECT COUNT(DISTINCT json_extract(source_segment_ids,'$[0]')) FROM localized_segments "
                            "WHERE snapshot_id=?", (draft["id"],))
    if n_first > n_src or n_first == 0:
        raise RuntimeError("S4 coverage error: localized segments do not match the source")
    risky = ctx.db.scalar("SELECT COUNT(*) FROM localized_segments WHERE snapshot_id=? AND needs_review=1", (draft["id"],))
    manifest = write_edition_text_artifacts(ctx, book, ed, draft, stage="S4", full_name="full_translation_draft.txt")
    commit_snapshot(ctx, draft["id"], stats={"segments": seq // SEQ_GAP, "needs_review": risky, "identity": identity},
                    manifest_sha=manifest)
    from app.processing.s5_review import prepare_s5
    return prepare_s5(ctx, book["id"], ed["id"])


# ================================================================ artifacts
def write_edition_text_artifacts(ctx: Ctx, book: dict, ed: dict, snap: dict, *, stage: str, full_name: str) -> str:
    from app.processing.s1_preprocess import write_csv, write_text_bundle
    sub = "translation" if stage == "S4" else "localized_reviewed"
    out = f"{ctx.files.edition_dir(book['id'], ed['id'])}/{sub}/{snap['id']}"
    vols = ctx.db.all("SELECT * FROM volumes WHERE book_id=? ORDER BY ordinal", (book["id"],))
    chapters = {c["id"]: c for c in ctx.db.all("SELECT * FROM chapters WHERE snapshot_id=?", (book["s1_snapshot_id"],))}
    sid = snap["id"]

    def rows_for_volume(v):
        for r in ctx.db.iter("SELECT chapter_id, paragraph_start, localized_text AS text FROM localized_segments "
                             "WHERE snapshot_id=? AND volume_id=? ORDER BY sequence", (sid, v["id"])):
            yield r

    files = write_text_bundle(ctx, rows_for_volume=rows_for_volume, vols=vols, chapters=chapters, out_dir=out,
                              full_name=full_name, title=f"{book['title']} [{ed['target_language']}]")
    w = ctx.files.atomic_writer(f"{out}/localized_segments.jsonl")
    pv = ctx.files.atomic_writer(f"{out}/protected_verification.jsonl")
    risks = []
    for r in ctx.db.iter("SELECT * FROM localized_segments WHERE snapshot_id=? ORDER BY sequence", (sid,)):
        rec = {"edition_id": ed["id"], "localized_segment_id": r["localized_segment_id"],
               "source_segment_ids": jload(r["source_segment_ids"], []), "alignment": jload(r["alignment"], {}),
               "sequence": r["sequence"], "language": r["language"], "localized_text": r["localized_text"],
               "speaker_id": r["speaker_id"], "kind": r["kind"], "emotion": r["emotion"], "delivery": r["delivery"],
               "spoken": bool(r["spoken"]), "non_spoken_reason": r["non_spoken_reason"],
               "preserved_spans": jload(r["preserved_spans"], []), "risk_flags": jload(r["risk_flags"], []),
               "review_status": r["review_status"], "manual_override": bool(r["manual_override"])}
        w.write(jdump(rec) + "\n")
        for p in rec["preserved_spans"]:
            pv.write(jdump({"localized_segment_id": r["localized_segment_id"], "protected": p,
                            "present_exactly": p in r["localized_text"]}) + "\n")
        if rec["risk_flags"]:
            risks.append({"localized_segment_id": r["localized_segment_id"], "risks": jdump(rec["risk_flags"]),
                          "review_status": r["review_status"]})
    w.__exit__(None, None, None)
    pv.__exit__(None, None, None)
    files.append({"path": f"{out}/localized_segments.jsonl", "sha256": w.sha256, "size": w.size, "kind": "alignment_jsonl"})
    files.append({"path": f"{out}/protected_verification.jsonl", "sha256": pv.sha256, "size": pv.size, "kind": "protected"})
    for name, content, kind in (
            ("glossary.json", jdump(glossary(ctx, ed["id"])), "glossary"),
            ("profiles.json", jdump(ctx.db.all("SELECT * FROM localized_profiles WHERE edition_id=?", (ed["id"],))), "profiles"),
            ("risk_report.csv", write_csv(risks, ["localized_segment_id", "risks", "review_status"]), "risk_csv")):
        sha, size = ctx.files.atomic_write_text(f"{out}/{name}", content)
        files.append({"path": f"{out}/{name}", "sha256": sha, "size": size, "kind": kind})
    manifest = {"book_id": book["id"], "edition_id": ed["id"], "stage": stage, "snapshot_id": sid,
                "version": snap["version"], "target_language": ed["target_language"], "style": ed["style"],
                "input_snapshot_ids": jload(snap["input_snapshot_ids"], {}), "provider": snap["provider"],
                "model": snap["model"], "files": [{**f, "path": f["path"][len(out) + 1:]} for f in files]}
    msha, msize = ctx.files.atomic_write_json(f"{out}/manifest.json", manifest)
    for f in files + [{"path": f"{out}/manifest.json", "sha256": msha, "size": msize, "kind": "manifest"}]:
        register_artifact(ctx, book_id=book["id"], edition_id=ed["id"], stage=stage, rel_path=f["path"], kind=f["kind"],
                          sha256=f["sha256"], size=f["size"], snapshot_id=sid)
    return msha


def _kind(ctx, provider: str | None) -> str:
    """Provider kind for cache keys (TASK-091): another account of the same kind keeps the key; .env connections
    have id = kind, so keys made before TASK-091 are unchanged."""
    return ctx.settings.text_kind(provider or "groq") or "groq"
