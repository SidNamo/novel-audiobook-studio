"""S2 – whole-book source-language speaker/emotion analysis (§4.1, AT-03/04/05/09/15).

Runs only on a committed S1 snapshot, in the source language, once per book.
Target languages never trigger S2. Chunks are cached by
(scope=book, stage=S2, unit, input hash, config hash) so edits re-run only
affected chunks (plus the following chunk, conservatively).
"""
from __future__ import annotations

import re
import unicodedata

from app.context import Ctx
from app.domain.model import NARRATOR_ID, PROMPT_VERSION, SPEECH_KINDS, SYSTEM_ID, UNKNOWN_ID, review_reason
from app.processing import attribution
from app.processing import chunkplan as CP
from app.processing import traits as TR
from app.processing.snapshots import (commit_snapshot, create_snapshot, get_snapshot, register_artifact,
                                      update_stats)
from app.providers.base import OutputTruncated, RequestTooLarge, ResponseTimeout, SourceAnnotations, ValidationFailed
from app.scheduler import jobs as J
from app.scheduler.steps import GateError, StepResult
from app.storage.db import jdump, jload, new_id, utcnow
from app.storage.files import stable_hash

MAX_SEGMENTS_PER_CHUNK = 40
CONTEXT_BEFORE = 8      # previous segments (with their speakers) – crosses chunk/volume boundaries
CONTEXT_AFTER = 6       # following segments (read-only, may be cited as evidence)
RECENT_SCENES = 3
AUTO_MERGE_CONFIDENCE = 0.8
_HONORIFICS = ("씨", "님", "군", "양", "선배", "san", "sama", "kun", "chan", "mr", "mrs", "ms", "miss", "dr", "lord", "lady",
               "sir", "さん", "様", "君", "ちゃん")


def norm_name(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").casefold()
    s = re.sub(r"[\s\.\-_'’\"“”·・]+", "", s)
    for h in _HONORIFICS:
        if s.endswith(h) and len(s) > len(h) + 1:
            s = s[: -len(h)]
        if s.startswith(h) and len(s) > len(h) + 1:
            s = s[len(h):]
    return s


# ------------------------------------------------------------ registry
def registry(ctx: Ctx, book_id: str) -> list[dict]:
    """Live entity registry: named characters and provisional (descriptively named) individuals/groups."""
    chars = ctx.db.all("SELECT * FROM characters WHERE book_id=? AND merged_into IS NULL AND role='character' "
                       "AND archived_at IS NULL ORDER BY id", (book_id,))
    al: dict[str, list] = {}
    for a in ctx.db.all("SELECT character_id, alias FROM character_aliases WHERE book_id=?", (book_id,)):
        al.setdefault(a["character_id"], []).append(a["alias"])
    for c in chars:
        c["aliases"] = al.get(c["id"], [])
    return chars


def ensure_builtin_speakers(ctx: Ctx, book_id: str) -> None:
    now = utcnow()
    with ctx.db.tx():
        for cid, name, role in ((NARRATOR_ID, "내레이터", "narrator"), (SYSTEM_ID, "시스템", "system")):
            ctx.db.execute("INSERT OR IGNORE INTO characters(id,book_id,name,role,origin,created_at,updated_at) "
                           "VALUES(?,?,?,?,?,?,?)", (cid, book_id, name, role, "builtin", now, now))


def _next_char_id(ctx: Ctx, book_id: str) -> str:
    n = ctx.db.scalar("SELECT COUNT(*) FROM characters WHERE book_id=? AND id LIKE 'char_%'", (book_id,)) or 0
    while True:
        n += 1
        cid = f"char_{n:03d}"
        if not ctx.db.one("SELECT 1 FROM characters WHERE book_id=? AND id=?", (book_id, cid)):
            return cid


def name_in_text(ctx: Ctx, s1_id: str | None, name: str) -> bool:
    """Does the S1 text contain this spelling (case-insensitive)?"""
    if not s1_id or not (name or "").strip():
        return False
    return bool(ctx.db.one("SELECT 1 FROM segments WHERE snapshot_id=? AND instr(lower(preprocessed_text), lower(?)) > 0 "
                           "LIMIT 1", (s1_id, name.strip())))


def normalize_entity(ctx: Ctx, book_id: str, nc: dict) -> dict:
    """TASK-078 rules on a model-proposed entity: a name in another script than the source language gets a
    source-language label, and `provisional` follows the deterministic named/descriptive decision
    (entity_names.classify) instead of the model's flag when the rule is sure."""
    from app.processing import entity_names as EN
    b = ctx.db.one("SELECT source_language, s1_snapshot_id FROM books WHERE id=?", (book_id,)) or {}
    out, notes = EN.normalize_new(nc, b.get("source_language"), lambda n: name_in_text(ctx, b.get("s1_snapshot_id"), n))
    if notes:
        ctx.log.app("s2_entity_name_rule", book_id=book_id, stage_id="S2", message="; ".join(notes)[:300])
    return out


def resolve_or_create(ctx: Ctx, book_id: str, nc: dict, first_segment: str | None) -> tuple[str, bool]:
    """Match a model-proposed character to the registry. Named characters match by name/alias; a provisional
    (descriptive) entity matches only an entity with the same label, so two different "사내" never fuse. The same
    label matches whatever provisional flag either side carries (TASK-078: the flag comes from a rule now, older
    entries may still carry the model's). A hidden (archived) entry met again is revived with its old id."""
    nc = normalize_entity(ctx, book_id, nc)
    names = [nc["name"], *nc.get("aliases", [])]
    keys = {norm_name(n) for n in names if norm_name(n)}
    prov = bool(nc.get("provisional"))
    label = norm_name(nc["name"])
    for c in registry(ctx, book_id):
        if prov or c.get("provisional"):
            hit = label == norm_name(c["name"])
        else:
            hit = bool(keys & {norm_name(c["name"]), *(norm_name(a) for a in c["aliases"])})
        if hit:
            add_aliases(ctx, book_id, c["id"], [n for n in names if n != c["name"]], origin="model")
            fill_description_ko(ctx, book_id, c["id"], nc.get("description_ko"))
            return c["id"], False
    from app.processing.registry_reset import revive_match
    old = revive_match(ctx, book_id, keys, label, prov)
    if old:
        with ctx.db.tx():
            ctx.db.execute("UPDATE characters SET provisional=?, updated_at=? WHERE book_id=? AND id=? AND manual=0",
                           (1 if prov else 0, utcnow(), book_id, old))
        add_aliases(ctx, book_id, old, [n for n in names], origin="model")
        fill_description_ko(ctx, book_id, old, nc.get("description_ko"))
        fill_description_en(ctx, book_id, old, nc.get("description"))
        return old, False
    cid = _next_char_id(ctx, book_id)
    now = utcnow()
    with ctx.db.tx():
        ctx.db.insert("characters", {"id": cid, "book_id": book_id, "name": nc["name"], "description": nc.get("description"),
                                     "description_ko": nc.get("description_ko"), "gender": nc.get("gender"), "age": nc.get("age"), "role": "character",
                                     "origin": "model", "first_segment_id": nc.get("first_segment_id") or first_segment,
                                     "provisional": 1 if prov else 0, "entity_type": nc.get("entity_type") or "individual",
                                     "created_at": now, "updated_at": now})
    add_aliases(ctx, book_id, cid, nc.get("aliases", []), origin="model")
    return cid, True


def fill_description_ko(ctx: Ctx, book_id: str, cid: str, text: str | None) -> None:
    """Korean display description (UI only): set it when the character has none yet. Never overwrites an existing
    value, so a user's edit (or an earlier model text) is kept; the English `description` is not touched."""
    text = (text or "").strip()
    if text:
        with ctx.db.tx():
            ctx.db.execute("UPDATE characters SET description_ko=? WHERE book_id=? AND id=? AND "
                           "(description_ko IS NULL OR description_ko='')", (text[:500], book_id, cid))


def fill_description_en(ctx: Ctx, book_id: str, cid: str, text: str | None) -> None:
    """English profile (VoiceDesign/S4 input) only where it is still empty (e.g. a provisional entity)."""
    text = (text or "").strip()
    if text:
        with ctx.db.tx():
            ctx.db.execute("UPDATE characters SET description=? WHERE book_id=? AND id=? AND "
                           "(description IS NULL OR description='')", (text[:500], book_id, cid))


def apply_character_update(ctx: Ctx, book_id: str, u: dict) -> None:
    """Model `character_updates` item: new aliases, plus display-only descriptions for registry entries that had
    none (never overwrites an existing or user-entered value)."""
    add_aliases(ctx, book_id, u["id"], u.get("add_aliases") or [], origin="model")
    fill_description_ko(ctx, book_id, u["id"], u.get("description_ko"))
    fill_description_en(ctx, book_id, u["id"], u.get("description"))
    gi = u.get("gender_info")
    if gi:
        record_model_gender(ctx, book_id, u["id"], gi)


def record_model_gender(ctx: Ctx, book_id: str, cid: str, gi: dict) -> None:
    """Gender/age the S2 answer read in the text (with confidence and a quote). A quote that is not in the cited
    segment caps the confidence at 0.6; the user's value is never touched (gender.decide)."""
    from app.processing import gender as G
    conf = gi.get("confidence")
    q, seg = gi.get("quote"), gi.get("segment_id")
    ok = False
    if q and seg:
        b = ctx.db.one("SELECT s1_snapshot_id FROM books WHERE id=?", (book_id,))
        r = ctx.db.one("SELECT preprocessed_text FROM segments WHERE snapshot_id=? AND segment_id=?",
                       (b["s1_snapshot_id"], seg)) if b else None
        ok = bool(r and q in (r["preprocessed_text"] or ""))
    if not ok:
        seg = None
        conf = min(conf if conf is not None else G.MODEL_DEFAULT_CONF, 0.6)
    G.record_source(ctx, book_id, cid, "model", gi.get("gender"), gi.get("age"),
                    conf if conf is not None else G.MODEL_DEFAULT_CONF, q, segment_id=seg)


def add_aliases(ctx: Ctx, book_id: str, cid: str, aliases: list[str], origin: str = "user") -> None:
    with ctx.db.tx():
        for a in aliases:
            a = (a or "").strip()
            if a:
                ctx.db.execute("INSERT OR IGNORE INTO character_aliases(book_id,character_id,alias,origin) VALUES(?,?,?,?)",
                               (book_id, cid, a, origin))


# --------------------------------------------------------------- chunks
def _s2_key(rows: list[dict], prev_tail: list[dict]) -> str:
    return stable_hash({"segs": [(s["segment_id"], s["text_hash"], "meta" if s["run_kind"] == "metadata" else s["spoken"],
                                  s["possible_kind"]) for s in rows],
                        "prev": [s["text_hash"] for s in prev_tail]})


def ensure_plan(ctx: Ctx, draft: dict, s1_id: str) -> None:
    if not ctx.db.scalar("SELECT COUNT(*) FROM chunk_plans WHERE snapshot_id=?", (draft["id"],)):
        n = CP.build_plan(ctx, draft["id"], s1_id, prefix="s2_", max_segments=MAX_SEGMENTS_PER_CHUNK,
                          max_chars=ctx.settings.analysis_chunk_chars, key_fn=_s2_key)
        update_stats(ctx, draft["id"], chunks_total=n)


def _deterministic(seg: dict) -> dict | None:
    if seg["run_kind"] == "metadata":  # post information block: one unit, narrator, never split by kind
        return {"kind": "metadata", "speaker_id": NARRATOR_ID, "emotion": "neutral", "delivery": "normal",
                "confidence": 1.0, "needs_review": False, "review_reason": None, "speaker_candidates": [],
                "evidence_segment_ids": [], "source": "rule:metadata"}
    if not seg["spoken"]:
        return {"kind": "other", "speaker_id": None, "emotion": "neutral", "delivery": "normal", "confidence": 1.0,
                "needs_review": False, "review_reason": None, "speaker_candidates": [], "evidence_segment_ids": [],
                "source": "rule:non_spoken"}
    if seg["run_kind"] == "title":
        return {"kind": "title", "speaker_id": NARRATOR_ID, "emotion": "neutral", "delivery": "normal",
                "confidence": 1.0, "needs_review": False, "review_reason": None, "speaker_candidates": [],
                "evidence_segment_ids": [], "source": "rule:title"}
    return None


def rerun_nonce(book: dict, stage: str) -> int:
    return int(((jload(book.get("settings_json"), {}) or {}).get("rerun") or {}).get(stage, 0))


def s2_config_hash(provider, book: dict) -> str:
    n = rerun_nonce(book, "S2")
    return provider.config_hash() if not n else stable_hash([provider.config_hash(), "rerun", n])


def _with_rerun(h: str, book: dict) -> str:
    n = rerun_nonce(book, "S2")
    return h if not n else stable_hash([h, "rerun", n])


def pinned_config(draft: dict, book: dict) -> str | None:
    """The cache key an existing S2 draft was made with (TASK-079): kept for the whole draft, whatever provider /
    model the remaining chunks go to. Recognises drafts made before TASK-079 (provider + model in the key) so a book
    in the middle of S2 keeps every finished chunk after the update."""
    from app.providers.analysis.groq_analysis import legacy_config_hash, routed_config_hash
    lang = book["source_language"]
    st = jload(draft.get("stats_json"), {}) or {}
    cands = [st.get("s2_cfg"), _with_rerun(routed_config_hash(), book),
             _with_rerun(legacy_config_hash(draft.get("provider"), draft.get("model")), book)]
    for c in cands:
        if c and stable_hash({"config_hash": c, "language": lang}) == draft["config_hash"]:
            return c
    return None


def inherited_config(ctx: Ctx, book: dict, fresh: str) -> str:
    """Key for a NEW S2 draft: the key of the previous S2 version of this book when it has chunk results and the same
    re-run counter (so chunks whose input did not change are re-used, also across the TASK-079 key change), else
    `fresh` (provider-neutral)."""
    from app.providers.analysis.groq_analysis import legacy_config_hash
    n = rerun_nonce(book, "S2")
    for prev in ctx.db.all("SELECT * FROM stage_snapshots WHERE book_id=? AND stage='S2' ORDER BY version DESC LIMIT 3",
                           (book["id"],)):
        if int(jload(prev["input_snapshot_ids"], {}).get("rerun", 0) or 0) != n:
            continue
        for c in ((jload(prev["stats_json"], {}) or {}).get("s2_cfg"),
                  _with_rerun(legacy_config_hash(prev["provider"], prev["model"]), book)):
            if c and c != fresh and ctx.db.one("SELECT 1 FROM job_units WHERE scope_type='book' AND scope_id=? AND "
                                               "stage='S2' AND config_hash=? AND status='done' LIMIT 1", (book["id"], c)):
                return c
    return fresh


def made_by(ctx: Ctx, snapshot_id: str, unit_id: str) -> dict | None:
    """Provider/model of the last successful text-AI answer of a unit (usage ledger)."""
    r = ctx.db.one("SELECT provider, model FROM api_requests WHERE snapshot_id=? AND unit_id=? AND status='ok' "
                   "ORDER BY started_at DESC LIMIT 1", (snapshot_id, unit_id))
    return {"provider": r["provider"], "model": r["model"]} if r else None


def context_window(ctx: Ctx, s1_id: str, draft_id: str, plan: dict) -> tuple[list[dict], list[dict]]:
    """Previous segments (with the speakers already decided) and following segments around a chunk.
    Both cross chunk and volume boundaries so attribution narration on the other side is visible."""
    before = ctx.db.all(f"SELECT {CP.SEG_COLS} FROM segments WHERE snapshot_id=? AND sequence<? ORDER BY sequence DESC "
                        f"LIMIT ?", (s1_id, plan["first_seq"], CONTEXT_BEFORE))[::-1]
    after = ctx.db.all(f"SELECT {CP.SEG_COLS} FROM segments WHERE snapshot_id=? AND sequence>? ORDER BY sequence "
                       f"LIMIT ?", (s1_id, plan["last_seq"], CONTEXT_AFTER))
    prev = []
    for s in before:
        a = ctx.db.one("SELECT speaker_id, kind FROM source_annotations WHERE snapshot_id=? AND segment_id=?",
                       (draft_id, s["segment_id"]))
        prev.append({"segment_id": s["segment_id"], "text": s["preprocessed_text"][:300], "hint": s["possible_kind"],
                     "speaker_id": a["speaker_id"] if a else None, "kind": a["kind"] if a else None})
    nxt = [{"segment_id": s["segment_id"], "text": s["preprocessed_text"][:300], "hint": s["possible_kind"]}
           for s in after]
    return prev, nxt


def recent_scenes(ctx: Ctx, book: dict, draft: dict, plan: dict, cfg: str) -> list[dict]:
    out = []
    for k in range(1, RECENT_SCENES + 1):
        p = CP.neighbor(ctx, draft["id"], plan["ordinal"] - k)
        if not p:
            break
        unit = J.unit_get(ctx, "book", book["id"], "S2", p["unit_id"], p["input_hash"], cfg)
        res = J.load_unit_result(ctx, unit) if unit else None
        if res and res.get("scene_summary"):
            out.append({"scene_id": p["unit_id"], "chapter_id": p["chapter_id"], "summary": res["scene_summary"]})
    return out[::-1]


def _names(ctx: Ctx, book_id: str, extra: list[dict] | None = None) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for c in registry(ctx, book_id):
        out[c["id"]] = [c["name"], *c["aliases"]]
    for c in extra or []:
        if "temp_id" in c:
            out[c["temp_id"]] = [c["name"], *c.get("aliases", [])]
    return out


# ================================================================== step
def s2_step(ctx: Ctx, job: dict, provider) -> StepResult:
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (job["book_id"],))
    s1 = get_snapshot(ctx, book["s1_snapshot_id"])
    if not s1 or s1["status"] != "committed":
        raise GateError("S2 requires the whole-book S1 snapshot to be committed first")
    ensure_builtin_speakers(ctx, book["id"])
    cfg = s2_config_hash(provider, book)
    draft = get_snapshot(ctx, book["s2_draft_id"])
    pname = getattr(provider, "name", None) or "groq"
    pinned = None
    if draft is not None and draft["status"] == "draft" and jload(draft["input_snapshot_ids"], {}).get("S1") == s1["id"] \
            and jload(draft["input_snapshot_ids"], {}).get("rerun", 0) == rerun_nonce(book, "S2"):
        pinned = pinned_config(draft, book)
    if pinned is not None:
        # TASK-079: the draft keeps the key it started with – a provider/model switch only changes who answers the
        # remaining chunks (finished chunks stay; nothing is marked stale)
        cfg = pinned
    else:
        # new S1 / [S2 다시 진행] / source language change → a new S2 version; the old draft is kept as superseded
        cfg = inherited_config(ctx, book, cfg)
        if draft is not None and draft["status"] == "draft":
            with ctx.db.tx():
                ctx.db.update("stage_snapshots", {"id": draft["id"]}, {"status": "superseded"})
        draft = create_snapshot(ctx, book_id=book["id"], stage="S2",
                                inputs={"S1": s1["id"], "rerun": rerun_nonce(book, "S2")}, provider=pname,
                                model=getattr(provider, "model", None),
                                config={"config_hash": cfg, "language": book["source_language"]})
        update_stats(ctx, draft["id"], s2_cfg=cfg)
        draft = get_snapshot(ctx, draft["id"])
        with ctx.db.tx():
            ctx.db.update("books", {"id": book["id"]}, {"s2_draft_id": draft["id"]})
    ensure_plan(ctx, draft, s1["id"])
    stats = jload(draft["stats_json"], {}) or {}
    plan = CP.next_pending(ctx, draft["id"])
    if plan is not None:
        res = _run_chunk(ctx, book, draft, s1["id"], plan, provider, cfg, stats)
        CP.set_status(ctx, draft["id"], plan["unit_id"], "failed" if res == "failed" else "done",
                      made_by=stats.pop("_made_by", None))
        update_stats(ctx, draft["id"], scene_summary=stats.get("scene_summary"), cache_hits=stats.get("cache_hits", 0),
                     api_chunks=stats.get("api_chunks", 0), guard_downgrades=stats.get("guard_downgrades", 0),
                     rule_attributions=stats.get("rule_attributions", 0),
                     retro_reassigned=stats.get("retro_reassigned", 0),
                     omitted_filled=stats.get("omitted_filled", 0))
        c = CP.counts(ctx, draft["id"])
        return StepResult("progress", completed=c["done"] + c["failed"], total=c["total"] + 2, unit_type="chunk",
                          unit_id=plan["unit_id"], checkpoint_id=draft["id"])
    c = CP.counts(ctx, draft["id"])
    if c["failed"]:
        return StepResult("review", waiting_reason="waiting_analysis_review",
                          detail=f"분석 청크 {c['failed']}개 검증 실패 – 재시도하거나 unknown 처리",
                          completed=c["done"], total=c["total"] + 2, unit_type="chunk")
    if not stats.get("consolidated"):
        from app.processing.s2_consolidate import consolidate
        summary = consolidate(ctx, book, draft, provider, cfg)
        update_stats(ctx, draft["id"], consolidated=True, consolidation=summary)
        return StepResult("progress", completed=c["total"] + 1, total=c["total"] + 2, unit_type="unit",
                          unit_id="consolidation", checkpoint_id=draft["id"])
    return finalize_s2(ctx, book, draft)


def _run_chunk(ctx: Ctx, book: dict, draft: dict, s1_id: str, plan: dict, provider, cfg: str, stats: dict) -> str:
    unit = J.unit_get(ctx, "book", book["id"], "S2", plan["unit_id"], plan["input_hash"], cfg)
    result = J.load_unit_result(ctx, unit) if unit else None
    segs = CP.segments_of(ctx, s1_id, plan)
    if result is not None:
        stats["cache_hits"] = stats.get("cache_hits", 0) + 1
        stats["_made_by"] = result.get("made_by") or {"provider": "cache", "model": None}
        for c in result.get("characters", []):
            if not ctx.db.one("SELECT 1 FROM characters WHERE book_id=? AND id=?", (book["id"], c["id"])):
                now = utcnow()
                with ctx.db.tx():
                    ctx.db.insert("characters", {"id": c["id"], "book_id": book["id"], "name": c["name"],
                                                 "description": c.get("description"),
                                                 "description_ko": c.get("description_ko"), "gender": c.get("gender"),
                                                 "age": c.get("age"), "role": "character", "origin": "model",
                                                 "provisional": 1 if c.get("provisional") else 0,
                                                 "entity_type": c.get("entity_type"), "created_at": now, "updated_at": now})
                add_aliases(ctx, book["id"], c["id"], c.get("aliases", []), origin="model")
            else:
                if ctx.db.one("SELECT 1 FROM characters WHERE book_id=? AND id=? AND archived_at IS NOT NULL",
                              (book["id"], c["id"])):
                    from app.processing.registry_reset import restore
                    restore(ctx, book["id"], [c["id"]], actor="auto")  # a stored chunk answer uses it again
                fill_description_ko(ctx, book["id"], c["id"], c.get("description_ko"))
        for u in result.get("updates", []):
            if ctx.db.one("SELECT 1 FROM characters WHERE book_id=? AND id=?", (book["id"], u.get("id") or "")):
                apply_character_update(ctx, book["id"], u)
        anns = result["annotations"]
        det = {s["segment_id"]: _deterministic(s) for s in segs}
        anns = [({"segment_id": a["segment_id"], **det[a["segment_id"]]} if det.get(a["segment_id"]) else a) for a in anns]
        _store_annotations(ctx, book, draft, anns, scene_id=plan["unit_id"])
        if "traits" in result:
            TR.replay(ctx, book["id"], result["traits"], draft["id"])
        else:  # chunk analysed before description evidence existed: deterministic rules only (no Groq call)
            win = [{"segment_id": s["segment_id"], "text": s["preprocessed_text"],
                    "is_speech": _is_speech_hint(s["possible_kind"], a.get("kind"))} for s, a in zip(segs, anns)]
            TR.collect_rules(ctx, book["id"], win, {s["segment_id"] for s in segs},
                             {a["segment_id"]: a.get("speaker_id") for a in anns}, scene_id=plan["unit_id"],
                             s2_snapshot_id=draft["id"])
        for r in result.get("resolutions", []):
            _apply_resolution(ctx, book, draft, r, stats, replay=True)
        return "ok"
    det = {}
    to_send = []
    for s in segs:
        d = _deterministic(s)
        if d is not None:
            det[s["segment_id"]] = d
        else:
            to_send.append({"segment_id": s["segment_id"], "text": s["preprocessed_text"], "hint": s["possible_kind"]})
    anns: dict[str, dict] = {k: {"segment_id": k, **v} for k, v in det.items()}
    new_chars_out = []
    updates_out = []
    resolutions_out = []
    traits_out: list[dict] = []
    scene = None
    if to_send:
        reg = registry(ctx, book["id"])
        prev_ctx, following = context_window(ctx, s1_id, draft["id"], plan)
        context = {"language": book["source_language"], "book_id": book["id"], "unit_id": plan["unit_id"],
                   "snapshot_id": draft["id"], "input_hash": plan["input_hash"],
                   "scene_summary": (stats.get("scene_summary") or {}).get(plan["chapter_id"]),
                   "recent_scenes": recent_scenes(ctx, book, draft, plan, cfg),
                   "previous": prev_ctx, "following": following}
        context["_hooks"] = _hooks(ctx, book, draft, plan, stats)
        try:
            out = _analyze_part(provider, to_send, context, reg, 0)
        except (ValidationFailed, RequestTooLarge) as e:
            # invalid twice / truncated even as a single segment / per-chunk send cap: the chunk fails and S2 moves
            # on to the next chunk (S2 review: retry or mark unknown). Nothing loops on the same request.
            J.unit_failed(ctx, "book", book["id"], "S2", plan["unit_id"], plan["input_hash"], cfg, str(e))
            ctx.log.error("analysis_validation_failed", None, f"S2 chunk {plan['unit_id']} failed: {e}",
                          error_code=getattr(e, "code", None), book_id=book["id"], stage_id="S2",
                          unit_id=plan["unit_id"], retryable=True,
                          groq_answers=_chunk_sends(ctx, draft, plan),
                          next_action="retry chunk or mark unknown in S2 review")
            return "failed"
        stats["api_chunks"] = stats.get("api_chunks", 0) + 1
        # evidence guard: names inside a quote are not speakers; evidence must support the line (§4.1)
        window = [{"segment_id": x["segment_id"], "text": x["text"], "is_speech": _is_speech_hint(x.get("hint"), x.get("kind"))}
                  for x in prev_ctx]
        window += [{"segment_id": x["segment_id"], "text": x["text"], "is_speech": _is_speech_hint(x.get("hint"))}
                   for x in to_send]
        window += [{"segment_id": x["segment_id"], "text": x["text"], "is_speech": _is_speech_hint(x.get("hint"))}
                   for x in following]
        news = [c for c in out.characters if "temp_id" in c]
        names = _names(ctx, book["id"], news)
        guarded = attribution.guard(out.annotations, window, names)
        stats["guard_downgrades"] = stats.get("guard_downgrades", 0) + sum(1 for a in guarded if a.get("guard"))
        guarded = attribution.rescue(guarded, window, names)  # unknown + clear adjacent attribution narration
        stats["rule_attributions"] = stats.get("rule_attributions", 0) + sum(1 for a in guarded if a.get("rule"))
        temp_map = {}
        first_seg = {}
        for a in guarded:
            first_seg.setdefault(a["speaker_id"], a["segment_id"])
            for c_ in a.get("speaker_candidates", []):
                first_seg.setdefault(c_, a["segment_id"])
        for c in out.characters:
            if "trait" in c:
                continue
            if "update" in c:
                apply_character_update(ctx, book["id"], c["update"])
                updates_out.append(c["update"])
                continue
            if "resolve" in c:
                continue
            cid, created = resolve_or_create(ctx, book["id"], c, first_seg.get(c["temp_id"]))
            temp_map[c["temp_id"]] = cid
            if str(c.get("gender") or "unknown") not in ("", "unknown") and \
                    (c.get("gender_confidence") is not None or c.get("gender_quote")):
                q = c.get("gender_quote")
                seg = next((x["segment_id"] for x in segs if q and q in (x.get("preprocessed_text") or "")), None)
                record_model_gender(ctx, book["id"], cid, {"gender": c["gender"], "age": c.get("age"),
                                                          "confidence": c.get("gender_confidence"), "quote": q,
                                                          "segment_id": seg})
            row = ctx.db.one("SELECT * FROM characters WHERE book_id=? AND id=?", (book["id"], cid))
            new_chars_out.append({"id": cid, "name": row["name"], "description": row["description"],
                                  "description_ko": row["description_ko"],
                                  "gender": row["gender"], "age": row["age"], "aliases": c.get("aliases", []),
                                  "provisional": bool(row["provisional"]), "entity_type": row["entity_type"]})
        for a in guarded:
            spk = a["speaker_id"]
            if spk in temp_map:
                a["speaker_id"] = spk = temp_map[spk]
            elif spk.startswith("new_") or "_new_" in spk:
                a["speaker_id"], a["needs_review"] = UNKNOWN_ID, True
                a["review_reason"] = review_reason("undefined_speaker", spk)
            a["speaker_candidates"] = [temp_map.get(x, x) for x in a.get("speaker_candidates", [])]
            if a.get("guard"):
                ms = a["guard"]["model_speaker"]
                a["guard"]["model_speaker"] = temp_map.get(ms, ms)
            if a.get("review_reason") and temp_map:  # temp ids in the detail text → registry ids
                a["review_reason"] = re.sub(r"\b(?:new|guess)_\d+\b", lambda m: temp_map.get(m.group(0), m.group(0)),
                                            a["review_reason"])
            a["source"] = a.get("rule") and "rule:adjacent_attribution" or a.get("source") or "groq"
            anns[a["segment_id"]] = a
        for c in out.characters:
            if "resolve" in c:
                r = dict(c["resolve"])
                r["resolved_to"] = temp_map.get(r.get("resolved_to"), r.get("resolved_to"))
                if _apply_resolution(ctx, book, draft, r, stats):
                    resolutions_out.append(r)
        texts = {w["segment_id"]: w["text"] for w in window}
        traits_out = TR.collect_model(ctx, book["id"], [c["trait"] for c in out.characters if "trait" in c], temp_map,
                                      texts, scene_id=plan["unit_id"], s2_snapshot_id=draft["id"])
        speakers = {p_["segment_id"]: p_.get("speaker_id") for p_ in prev_ctx}
        speakers.update({k: v.get("speaker_id") for k, v in anns.items()})
        traits_out += TR.collect_rules(ctx, book["id"], window, {x["segment_id"] for x in to_send}, speakers,
                                       scene_id=plan["unit_id"], s2_snapshot_id=draft["id"])
        scene = out.scene_summary
        if scene:
            ss = dict(stats.get("scene_summary") or {})
            ss[plan["chapter_id"]] = scene
            stats["scene_summary"] = ss
    ordered = [anns[s["segment_id"]] for s in segs]
    _store_annotations(ctx, book, draft, ordered, scene_id=plan["unit_id"])
    mb = made_by(ctx, draft["id"], plan["unit_id"]) if to_send else {"provider": "rules", "model": None}
    stats["_made_by"] = mb
    rel = f"{ctx.files.book_dir(book['id'])}/source_analysis/units/{plan['unit_id']}_{plan['input_hash'][:12]}.json"
    J.save_unit_result(ctx, "book", book["id"], "S2", plan["unit_id"], plan["input_hash"], cfg, rel,
                       {"annotations": ordered, "characters": new_chars_out, "updates": updates_out, "scene_summary": scene,
                        "resolutions": resolutions_out, "chapter_id": plan["chapter_id"], "traits": traits_out,
                        "made_by": mb})
    return "ok"


def _is_speech_hint(hint, kind=None) -> bool:
    return (kind in SPEECH_KINDS) or hint in ("dialogue", "thought")


def _apply_resolution(ctx: Ctx, book: dict, draft: dict, r: dict, stats: dict, replay: bool = False) -> bool:
    """A provisional entity was identified later in the text ("the man in black" is X): rename it, or merge it
    into the named character and re-point every earlier speaker reference (never a user-confirmed value)."""
    from app.processing.s2_consolidate import merge_entities, rename_entity
    ent = ctx.db.one("SELECT * FROM characters WHERE book_id=? AND id=?", (book["id"], r.get("entity_id") or ""))
    if not ent:
        return False
    while ent and ent["merged_into"]:
        ent = ctx.db.one("SELECT * FROM characters WHERE book_id=? AND id=?", (book["id"], ent["merged_into"]))
    if not ent:
        return False
    target = r.get("resolved_to")
    if target and target != ent["id"] and ctx.db.one("SELECT 1 FROM characters WHERE book_id=? AND id=? AND merged_into IS NULL",
                                                     (book["id"], target)):
        n = merge_entities(ctx, book, draft, ent["id"], target, reason=r.get("reason") or "identity revealed in text",
                           evidence=r.get("evidence_segment_ids", []), confidence=r.get("confidence", 0.9),
                           origin="chunk")
        stats["retro_reassigned"] = stats.get("retro_reassigned", 0) + max(0, n)
        return n >= 0
    if r.get("new_name"):
        return rename_entity(ctx, book, draft, ent["id"], r["new_name"], reason=r.get("reason") or "name revealed",
                             evidence=r.get("evidence_segment_ids", []))
    return False


MAX_SPLIT_DEPTH = 6
MAX_CHUNK_SENDS = 12   # Groq answers bought for one chunk (per S2 draft, reset by "retry failed chunks")


class ChunkSendCapReached(ValidationFailed):
    def __init__(self, n: int):
        super().__init__(f"chunk reached the cap of {MAX_CHUNK_SENDS} Groq answers ({n} bought) – marked failed")
        self.code = "chunk_send_cap"


def _chunk_sends(ctx: Ctx, draft: dict, plan: dict) -> int:
    """Groq answers (HTTP 200) bought for this chunk since it was (re)queued. Stored answers re-used after a wait
    are not counted (they cost nothing)."""
    since = ctx.db.scalar("SELECT updated_at FROM chunk_plans WHERE snapshot_id=? AND unit_id=?",
                          (draft["id"], plan["unit_id"])) or ""
    return int(ctx.db.scalar("SELECT COUNT(*) FROM api_requests WHERE snapshot_id=? AND unit_id=? AND stage='S2' AND "
                             "purpose='analysis' AND http_status=200 AND started_at>=?",
                             (draft["id"], plan["unit_id"], since)) or 0)


def _hooks(ctx: Ctx, book: dict, draft: dict, plan: dict, stats: dict) -> dict:
    def guard():
        n = _chunk_sends(ctx, draft, plan)
        if n >= MAX_CHUNK_SENDS:
            raise ChunkSendCapReached(n)

    def split(reason: str, n: int, depth: int):
        stats["split_requests"] = stats.get("split_requests", 0) + 1
        ctx.log.app("s2_request_split", book_id=book["id"], stage_id="S2", unit_id=plan["unit_id"], reason=reason,
                    counts={"segments": n, "depth": depth},
                    message=f"S2 request split in halves ({reason}): {n} segments")
    def filled(ids: list[str], still_missing: list[str]):
        stats["omitted_filled"] = stats.get("omitted_filled", 0) + len(ids)
        ctx.log.app("s2_omitted_filled", book_id=book["id"], stage_id="S2", unit_id=plan["unit_id"],
                    counts={"filled": len(ids), "re_requested": len(still_missing)}, segment_ids=ids[:20],
                    message=f"{len(ids)} omitted segment(s) filled by rule (no Groq call); "
                            f"{len(still_missing)} re-requested")
    return {"guard": guard, "split": split, "filled": filled}


def _send(provider, segs, context, reg, depth) -> SourceAnnotations:
    hooks = context.get("_hooks") or {}
    if hooks.get("guard"):
        hooks["guard"]()
    return provider.analyze(segs, _shrink(context, depth), reg, {})


def _analyze(provider, segs: list[dict], context: dict, reg: list[dict], depth: int = 0) -> SourceAnnotations:
    """Analyze, splitting the segments in halves when
    * the expected answer (measured completion tokens per segment) would not fit max_completion_tokens – decided
      BEFORE sending, so a chunk is not bought once just to be cut off;
    * Groq cut the answer (finish_reason "length" → OutputTruncated): the same request is never re-sent as is;
    * the request is too large for the per-request budget (TPM, HTTP 413);
    * the same request got no answer in time 3 times in a row (ResponseTimeout, TASK-084).
    Temp character ids of each half are namespaced so `new_1` of two halves never collide (names still merge)."""
    hooks = context.get("_hooks") or {}
    fits = getattr(provider, "fits", None)
    if len(segs) > 1 and depth < MAX_SPLIT_DEPTH and fits is not None and not fits(segs, _shrink(context, depth), reg):
        reason = "expected_output"
    else:
        try:
            return _send(provider, segs, context, reg, depth)
        except ResponseTimeout:
            # TASK-084: no answer in time 3 times in a row – halves need shorter answers. Not bounded by
            # MAX_SPLIT_DEPTH (halving ends at one segment, which the router never splits: it keeps retrying)
            if len(segs) > 1:
                return _split_halves(provider, segs, context, reg, depth, "response_timeout")
            return _send(provider, segs, context, reg, depth)
        except OutputTruncated:
            reason = "output_truncated"
        except RequestTooLarge:
            reason = "request_too_large"
        if len(segs) <= 1 or depth >= MAX_SPLIT_DEPTH:
            # last resort: the same segment(s) with a smaller surrounding context (one step for a truncated answer)
            for d in range(depth + 1, depth + 2 if reason == "output_truncated" else 5):
                try:
                    return _send(provider, segs, context, reg, d)
                except RequestTooLarge:
                    continue
            raise ValidationFailed("a single segment exceeds the Groq per-request token budget"
                                   if reason == "request_too_large" else
                                   "the Groq answer is cut off even for a single segment") from None
    return _split_halves(provider, segs, context, reg, depth, reason)


def _split_halves(provider, segs: list[dict], context: dict, reg: list[dict], depth: int,
                  reason: str) -> SourceAnnotations:
    hooks = context.get("_hooks") or {}
    if hooks.get("split"):
        hooks["split"](reason, len(segs), depth)
    mid = len(segs) // 2
    first, second = segs[:mid], segs[mid:]
    # each half sees the other half as read-only neighbour context (attribution narration across the cut)
    ctx0 = {**context, "following": ([{"segment_id": x["segment_id"], "text": x["text"][:300], "hint": x.get("hint")}
                                      for x in second] + list(context.get("following", [])))[:CONTEXT_AFTER]}
    ctx1 = {**context, "previous": (list(context.get("previous", [])) +
                                    [{"segment_id": x["segment_id"], "text": x["text"][:300], "hint": x.get("hint"),
                                      "speaker_id": None, "kind": None} for x in first])[-CONTEXT_BEFORE:]}
    parts = []
    for i, (half, hctx) in enumerate(((first, ctx0), (second, ctx1))):
        out = _analyze_part(provider, half, hctx, reg, depth + 1)
        parts.append(_namespace_temp_ids(out, f"p{depth}{i}_"))
    return SourceAnnotations(annotations=parts[0].annotations + parts[1].annotations,
                             characters=parts[0].characters + parts[1].characters,
                             scene_summary=parts[1].scene_summary or parts[0].scene_summary, meta=parts[1].meta)


def _shrink(context: dict, depth: int) -> dict:
    """Smaller requests (TPM budget) keep the context nearest to the chunk: fewer and shorter neighbours."""
    if depth <= 0:
        return context
    nb, na, cut = max(1, CONTEXT_BEFORE >> depth), max(1, CONTEXT_AFTER >> depth), max(60, 300 >> depth)
    return {**context, "previous": [{**p, "text": p["text"][:cut]} for p in context.get("previous", [])[-nb:]],
            "following": [{**f, "text": f["text"][:cut]} for f in context.get("following", [])[:na]],
            "recent_scenes": context.get("recent_scenes", [])[-max(0, 2 - depth):] if depth < 2 else []}


def _analyze_part(provider, segs, context, reg, depth) -> SourceAnnotations:
    """One unit of work with one retry: the whole request once more when the answer was invalid (the Groq client
    re-sends it at most once in total and otherwise re-uses the stored answer), or only the missing ids when the
    model omitted some (the valid partial answers are kept)."""
    try:
        return _analyze(provider, segs, context, reg, depth)
    except ChunkSendCapReached:
        raise
    except ValidationFailed as e:
        if getattr(e, "retried", False):  # a split half already used its retry: no second round for the whole
            raise
        d = e.details or {}
        missing = d.get("missing")
        partial = dict(d.get("partial") or {})
        news = list(d.get("new_characters") or [])
        if missing:
            # omissions that need no speaker judgement (title, sound effect, system window, bracket note without a
            # quote) are filled by rule – no Groq call; only speech/thought lines are asked again
            by_id = {s["segment_id"]: s for s in segs}
            filled = {m: f for m in missing if (f := omitted_fill(by_id[m])) is not None}
            if filled:
                partial.update(filled)
                missing = [m for m in missing if m not in filled]
                hooks = context.get("_hooks") or {}
                if hooks.get("filled"):
                    hooks["filled"](sorted(filled), missing)
            if not missing:
                return SourceAnnotations(annotations=[partial[s["segment_id"]] for s in segs], characters=news,
                                         scene_summary=d.get("scene_summary"), meta=d.get("meta"))
        try:
            if not missing:
                return _analyze(provider, segs, context, reg, depth)
            want = set(missing)
            retry = _namespace_temp_ids(_analyze(provider, [s for s in segs if s["segment_id"] in want],
                                                 retry_context(context, segs, want, partial), reg, depth), "r_")
        except ValidationFailed as e2:
            # TASK-080: the same request broke the JSON format twice in a row (first answer + the one re-send with
            # the format reminder) – a smaller request is the next try instead of failing the chunk (no loop: the
            # halves get the same rule, down to MAX_SPLIT_DEPTH / one segment)
            if (getattr(e, "format_error", False) and getattr(e2, "format_error", False) and not missing
                    and len(segs) > 1 and depth < MAX_SPLIT_DEPTH and not isinstance(e2, ChunkSendCapReached)):
                return _split_halves(provider, segs, context, reg, depth, "format_error")
            e2.retried = True
            raise
        got = {a["segment_id"]: a for a in retry.annotations}
        return SourceAnnotations(annotations=[partial.get(s["segment_id"]) or got[s["segment_id"]] for s in segs],
                                 characters=news + retry.characters,
                                 scene_summary=d.get("scene_summary") or retry.scene_summary, meta=retry.meta)


_QUOTE_CHARS = re.compile(r"[\"“”„「」『』«»‘’]")
RETRY_BEFORE = 3   # chunk segments kept before / after the omitted lines in the small re-request
RETRY_AFTER = 2


def omitted_fill(seg: dict) -> dict | None:
    """Deterministic annotation for a segment the model left out, when no speaker judgement is needed: a title,
    a sound effect, a system window or a bracket note without quotes. Speech/thought (or quoted text) → None (ask
    Groq again). Filled values carry `source` rule:omitted_fill and a lower confidence than a model answer."""
    hint, text = seg.get("hint"), seg.get("text") or ""
    if hint in ("dialogue", "thought") or _QUOTE_CHARS.search(text):
        return None
    kind, spk, conf = {"title": ("title", NARRATOR_ID, 0.9), "sound_effect": ("sound_effect", NARRATOR_ID, 0.8),
                       "system": ("system", SYSTEM_ID, 0.7), "bracket": ("narration", NARRATOR_ID, 0.6),
                       None: ("narration", NARRATOR_ID, 0.9)}.get(hint, (None, None, None))
    if kind is None:
        return None
    return {"segment_id": seg["segment_id"], "kind": kind, "speaker_id": spk, "speaker_candidates": [],
            "emotion": "neutral", "delivery": "normal", "confidence": conf, "needs_review": False,
            "review_reason": None, "evidence_segment_ids": [], "evidence_type": None, "source": "rule:omitted_fill"}


def retry_context(context: dict, segs: list[dict], missing: set, partial: dict) -> dict:
    """Small context for re-requesting only the omitted lines: the nearest chunk segments around them (with the
    speakers the first answer already gave) instead of the chunk's full neighbour window and recent scenes."""
    pos = [i for i, s in enumerate(segs) if s["segment_id"] in missing]
    lo, hi = max(0, pos[0] - RETRY_BEFORE), min(len(segs), pos[-1] + RETRY_AFTER + 1)

    def known(s):
        a = partial.get(s["segment_id"]) or {}
        return {"segment_id": s["segment_id"], "text": s["text"][:200], "hint": s.get("hint"),
                "speaker_id": a.get("speaker_id"), "kind": a.get("kind")}
    prev = [known(s) for s in segs[lo:pos[-1]] if s["segment_id"] not in missing]
    if lo == 0:
        prev = [{**p, "text": p["text"][:200]} for p in context.get("previous", [])[-2:]] + prev
    nxt = [{"segment_id": s["segment_id"], "text": s["text"][:200], "hint": s.get("hint")}
           for s in segs[pos[-1] + 1:hi]]
    if hi == len(segs):
        nxt += [{**f, "text": f["text"][:200]} for f in context.get("following", [])[:2]]
    return {**context, "previous": prev, "following": nxt, "recent_scenes": []}


def _namespace_temp_ids(out: SourceAnnotations, prefix: str) -> SourceAnnotations:
    temp = {c["temp_id"] for c in out.characters if "temp_id" in c}
    ren = {t: prefix + t for t in temp}
    chars = []
    for c in out.characters:
        if "temp_id" in c:
            c = {**c, "temp_id": ren[c["temp_id"]]}
        elif "resolve" in c and c["resolve"].get("resolved_to") in ren:
            c = {"resolve": {**c["resolve"], "resolved_to": ren[c["resolve"]["resolved_to"]]}}
        elif "trait" in c and c["trait"].get("entity") in ren:
            c = {"trait": {**c["trait"], "entity": ren[c["trait"]["entity"]]}}
        chars.append(c)
    anns = []
    for a in out.annotations:
        a = dict(a)
        a["speaker_id"] = ren.get(a["speaker_id"], a["speaker_id"])
        a["speaker_candidates"] = [ren.get(x, x) for x in a.get("speaker_candidates", [])]
        anns.append(a)
    return SourceAnnotations(annotations=anns, characters=chars, scene_summary=out.scene_summary, meta=out.meta)


def _store_annotations(ctx: Ctx, book: dict, draft: dict, anns: list[dict], scene_id: str | None = None) -> None:
    merged = {c["id"]: c["merged_into"] for c in ctx.db.all(
        "SELECT id, merged_into FROM characters WHERE book_id=? AND merged_into IS NOT NULL", (book["id"],))}

    def live(x):
        seen = 0
        while x in merged and seen < 50:
            x, seen = merged[x], seen + 1
        return x

    with ctx.db.tx():
        for a in anns:
            ctx.db.execute("DELETE FROM source_annotations WHERE snapshot_id=? AND segment_id=?", (draft["id"], a["segment_id"]))
            ctx.db.insert("source_annotations", {
                "snapshot_id": draft["id"], "segment_id": a["segment_id"], "book_id": book["id"], "kind": a["kind"],
                "speaker_id": live(a["speaker_id"]),
                "speaker_candidates": jdump(list(dict.fromkeys(live(x) for x in a.get("speaker_candidates", [])))),
                "emotion": a["emotion"], "delivery": a["delivery"], "scene_id": scene_id,
                "evidence_segment_ids": jdump(a.get("evidence_segment_ids", [])), "confidence": a.get("confidence"),
                "needs_review": 1 if a.get("needs_review") else 0, "review_reason": a.get("review_reason"),
                "manual_override": 0, "review_status": "model", "model_values": jdump(a),
            })


def retry_failed_chunks(ctx: Ctx, book_id: str) -> int:
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    draft = get_snapshot(ctx, book["s2_draft_id"])
    if not draft:
        return 0
    with ctx.db.tx():
        # the user's retry asks Groq again: invalid stored answers of these chunks are dropped (valid, partial and
        # truncated ones stay – they are re-used / split, never bought twice); the per-chunk send cap restarts
        ctx.db.execute("DELETE FROM groq_responses WHERE snapshot_id=? AND status='invalid' AND unit_id IN "
                       "(SELECT unit_id FROM chunk_plans WHERE snapshot_id=? AND status='failed')", (draft["id"], draft["id"]))
        n = ctx.db.execute("UPDATE chunk_plans SET status='pending', updated_at=? WHERE snapshot_id=? AND status='failed'",
                           (utcnow(), draft["id"])).rowcount
    J.ensure_job(ctx, book_id, None, "S2")
    return n


def mark_failed_unknown(ctx: Ctx, book_id: str) -> int:
    """User decision: keep failed chunks as `unknown` speakers to be resolved in S3 (nothing is guessed)."""
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    draft = get_snapshot(ctx, book["s2_draft_id"])
    n = 0
    marked = []
    for plan in list(CP.rows(ctx, draft["id"], "failed")):
        anns = []
        for s in CP.segments_of(ctx, book["s1_snapshot_id"], plan):
            d = _deterministic(s) or {"kind": "other", "speaker_id": UNKNOWN_ID, "emotion": "neutral",
                                      "delivery": "normal", "confidence": 0.0, "needs_review": True,
                                      "review_reason": "analysis failed for this chunk – decide manually",
                                      "speaker_candidates": [], "evidence_segment_ids": []}
            anns.append({"segment_id": s["segment_id"], **d})
            n += 1
        _store_annotations(ctx, book, draft, anns)
        CP.set_status(ctx, draft["id"], plan["unit_id"], "done")
        marked.append(plan["unit_id"])
    stats = jload(draft["stats_json"], {}) or {}
    update_stats(ctx, draft["id"], chunks_marked_unknown=sorted(set(stats.get("chunks_marked_unknown", [])) | set(marked)))
    J.ensure_job(ctx, book_id, None, "S2")
    return n


# ================================================================ finalize
def finalize_s2(ctx: Ctx, book: dict, draft: dict) -> StepResult:
    s1_id = book["s1_snapshot_id"]
    missing = ctx.db.scalar("SELECT COUNT(*) FROM segments s LEFT JOIN source_annotations a ON a.snapshot_id=? "
                            "AND a.segment_id=s.segment_id WHERE s.snapshot_id=? AND a.segment_id IS NULL",
                            (draft["id"], s1_id))
    if missing:
        raise RuntimeError(f"S2 coverage error: {missing} segment(s) without annotation")
    # auto-merge exact duplicate *named* model characters (provisional labels like "사내" may be different people)
    from app.processing.s2_consolidate import merge_entities
    chars = registry(ctx, book["id"])
    by_key: dict[str, list] = {}
    for c in chars:
        if not c.get("provisional"):
            by_key.setdefault(norm_name(c["name"]), []).append(c)
    merges = 0
    for key, group in by_key.items():
        if len(group) > 1:
            keep = group[0]
            for dup in group[1:]:
                if dup["origin"] == "model" and not dup["manual"]:
                    if merge_entities(ctx, book, draft, dup["id"], keep["id"], reason=f"same name '{key}'",
                                      origin="finalize") >= 0:
                        merges += 1
    from app.processing.registry_reset import cleanup_no_lines
    hidden = cleanup_no_lines(ctx, book, draft)  # TASK-078: untouched model entries without a line → hidden
    _write_s2_artifacts(ctx, book, draft)
    c = CP.counts(ctx, draft["id"])
    commit_snapshot(ctx, draft["id"], stats={"segments": ctx.db.scalar(
        "SELECT COUNT(*) FROM source_annotations WHERE snapshot_id=?", (draft["id"],)), "auto_merges": merges,
        "registry_hidden": hidden["archived"], "registry_hidden_batch": hidden["batch"]})
    with ctx.db.tx():
        ctx.db.update("books", {"id": book["id"]}, {"s2_draft_id": None})
    from app.processing.gender import estimate_rules
    estimate_rules(ctx, book["id"])  # rules (+ the S2/consolidation estimates already stored) → gender, review flag
    from app.processing.s3_review import build_review_items, try_auto_commit_s3
    build_review_items(ctx, book["id"])
    from app.processing.performance import auto_start
    auto_start(ctx, book["id"])  # S2P acting analysis (TASK-077) in the worker's idle time
    if try_auto_commit_s3(ctx, book["id"]):
        return StepResult("job_done", detail="S2 확정, 확인할 항목이 없어 S3 자동 확정")
    return StepResult("review", next_stage="S3", waiting_reason="waiting_speaker_review",
                      detail="S2 확정 – 화자 확인 필요")


def merge_character(ctx: Ctx, book_id: str, src: str, dst: str, actor: str = "user", update_overrides: bool = True) -> None:
    if src == dst or src in (NARRATOR_ID, SYSTEM_ID):
        raise ValueError("invalid merge")
    s = ctx.db.one("SELECT * FROM characters WHERE book_id=? AND id=?", (book_id, src))
    d = ctx.db.one("SELECT * FROM characters WHERE book_id=? AND id=?", (book_id, dst))
    if not s or not d:
        raise KeyError("character not found")
    if s.get("description_ko") and not d.get("description_ko"):  # keep the Korean display text through merges
        fill_description_ko(ctx, book_id, dst, s["description_ko"])
    TR.move_traits(ctx, book_id, src, dst)  # the description evidence follows the entity
    with ctx.db.tx():
        ctx.db.update("characters", {"book_id": book_id, "id": src}, {"merged_into": dst, "updated_at": utcnow()})
        ctx.db.execute("INSERT OR IGNORE INTO character_aliases(book_id,character_id,alias,origin) VALUES(?,?,?,?)",
                       (book_id, dst, s["name"], "merge"))
        ctx.db.execute("UPDATE OR IGNORE character_aliases SET character_id=? WHERE book_id=? AND character_id=?",
                       (dst, book_id, src))
        if update_overrides:  # an explicit user merge re-points the user's own decisions; automatic merges never do
            ctx.db.execute("UPDATE source_overrides SET speaker_id=? WHERE book_id=? AND speaker_id=?", (dst, book_id, src))
        from app.processing.snapshots import review_event
        review_event(ctx, book_id=book_id, stage="S3", action="merge_character", item_type="character", item_id=src,
                     before={"id": src}, after={"merged_into": dst}, actor=actor)


def _write_s2_artifacts(ctx: Ctx, book: dict, snap: dict) -> None:
    out = f"{ctx.files.book_dir(book['id'])}/source_analysis/{snap['id']}"
    files = []
    w = ctx.files.atomic_writer(f"{out}/source_annotations.jsonl")
    for a in ctx.db.iter("SELECT a.*, s.sequence, s.volume_id, s.chapter_id FROM source_annotations a JOIN segments s "
                         "ON s.snapshot_id=? AND s.segment_id=a.segment_id WHERE a.snapshot_id=? ORDER BY s.sequence",
                         (book["s1_snapshot_id"], snap["id"])):
        w.write(jdump({"source_segment_id": a["segment_id"], "volume_id": a["volume_id"], "chapter_id": a["chapter_id"],
                       "sequence": a["sequence"], "kind": a["kind"], "speaker_id": a["speaker_id"],
                       "speaker_candidates": jload(a["speaker_candidates"], []), "emotion": a["emotion"],
                       "delivery": a["delivery"], "confidence": a["confidence"], "needs_review": bool(a["needs_review"]),
                       "review_reason": a["review_reason"], "evidence_segment_ids": jload(a["evidence_segment_ids"], [])})
                + "\n")
    w.__exit__(None, None, None)
    files.append((f"{out}/source_annotations.jsonl", w.sha256, w.size, "annotations"))
    chars = ctx.db.all("SELECT * FROM characters WHERE book_id=? ORDER BY id", (book["id"],))
    al = {}
    for a in ctx.db.all("SELECT * FROM character_aliases WHERE book_id=?", (book["id"],)):
        al.setdefault(a["character_id"], []).append(a["alias"])
    sha, size = ctx.files.atomic_write_json(f"{out}/characters.json", [{**c, "aliases": al.get(c["id"], [])} for c in chars])
    files.append((f"{out}/characters.json", sha, size, "characters"))
    from app.processing.s1_preprocess import write_csv
    rows = TR.export_rows(ctx, book["id"])
    sha, size = ctx.files.atomic_write_text(f"{out}/character_traits.jsonl", "".join(jdump(r) + "\n" for r in rows))
    files.append((f"{out}/character_traits.jsonl", sha, size, "character_traits"))
    sha, size = ctx.files.atomic_write_text(f"{out}/character_traits.csv", write_csv(rows, TR.EXPORT_COLS))
    files.append((f"{out}/character_traits.csv", sha, size, "character_traits_csv"))
    stats = jload(snap["stats_json"], {}) or {}
    from app.processing.s2_consolidate import evidence_summaries
    sha, size = ctx.files.atomic_write_json(f"{out}/entity_registry.json", evidence_summaries(ctx, book, snap))
    files.append((f"{out}/entity_registry.json", sha, size, "entity_registry"))
    w = ctx.files.atomic_writer(f"{out}/speaker_reassignments.jsonl")
    counts: dict[str, int] = {}
    for r in ctx.db.iter("SELECT * FROM speaker_reassignments WHERE s2_snapshot_id=? ORDER BY created_at", (snap["id"],)):
        counts[f"{r['action']}:{r['status']}"] = counts.get(f"{r['action']}:{r['status']}", 0) + 1
        w.write(jdump({k: r[k] for k in ("action", "status", "origin", "segment_id", "from_id", "to_id", "reason",
                                         "confidence", "created_at")} | {"evidence": jload(r["evidence"], [])}) + "\n")
    w.__exit__(None, None, None)
    files.append((f"{out}/speaker_reassignments.jsonl", w.sha256, w.size, "reassignments"))
    w = ctx.files.atomic_writer(f"{out}/scenes.jsonl")
    for p in CP.rows(ctx, snap["id"]):
        units = ctx.db.all("SELECT * FROM job_units WHERE scope_type='book' AND scope_id=? AND stage='S2' AND unit_id=? "
                           "AND input_hash=? AND status='done' ORDER BY updated_at DESC LIMIT 1",
                           (book["id"], p["unit_id"], p["input_hash"]))
        res = J.load_unit_result(ctx, units[0]) if units else None
        w.write(jdump({"scene_id": p["unit_id"], "chapter_id": p["chapter_id"], "first_seq": p["first_seq"],
                       "last_seq": p["last_seq"], "summary": (res or {}).get("scene_summary")}) + "\n")
    w.__exit__(None, None, None)
    files.append((f"{out}/scenes.jsonl", w.sha256, w.size, "scenes"))
    sha, size = ctx.files.atomic_write_json(f"{out}/diagnostics.json", {
        "chunks": CP.counts(ctx, snap["id"]), "cache_hits": stats.get("cache_hits", 0),
        "api_chunks": stats.get("api_chunks", 0), "marked_unknown": stats.get("chunks_marked_unknown", []),
        "scene_summaries": stats.get("scene_summary", {}), "model": snap["model"],
        "evidence_guard_downgrades": stats.get("guard_downgrades", 0),
        "omitted_filled_by_rule": stats.get("omitted_filled", 0),
        "rule_attributions": stats.get("rule_attributions", 0),
        "retro_reassigned_segments": stats.get("retro_reassigned", 0),
        "consolidation": stats.get("consolidation"), "reassignments": counts, "rerun": stats.get("rerun")})
    files.append((f"{out}/diagnostics.json", sha, size, "diagnostics"))
    manifest = {"book_id": book["id"], "stage": "S2", "snapshot_id": snap["id"], "version": snap["version"],
                "input_snapshot_ids": jload(snap["input_snapshot_ids"], {}), "provider": snap["provider"] or "groq",
                "model": snap["model"],
                "files": [{"path": p[len(out) + 1:], "sha256": s, "size": z, "kind": k} for p, s, z, k in files]}
    msha, msize = ctx.files.atomic_write_json(f"{out}/manifest.json", manifest)
    for p, s, z, k in files + [(f"{out}/manifest.json", msha, msize, "manifest")]:
        register_artifact(ctx, book_id=book["id"], stage="S2", rel_path=p, kind=k, sha256=s, size=z, snapshot_id=snap["id"])
    with ctx.db.tx():
        ctx.db.update("stage_snapshots", {"id": snap["id"]}, {"output_manifest_sha256": msha})
