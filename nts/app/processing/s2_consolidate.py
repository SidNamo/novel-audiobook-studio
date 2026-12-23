"""S2 entity tracking across the whole book and the final consolidation pass (§4.1).

* Unnamed people/groups ("혈의를 입은 인형", "흑의 사내", "백여 명의 포위자") live in the registry as
  *provisional* entities (descriptive label + aliases + first segment) and are passed to every chunk.
* When the text later reveals who a provisional entity is, it is renamed or merged into the named character and
  every earlier speaker reference in the S2 draft is re-pointed (retroactive). User-confirmed values
  (`source_overrides`, manually edited characters) are never changed automatically: such cases become review
  proposals instead.
* After all chunks, one consolidation request reviews the registry with per-character evidence summaries
  (aliases, sample lines, attribution narration) to find duplicates/aliases and speaker conflicts.
Every merge/rename/re-point is logged in `speaker_reassignments` and shown in diagnostics and the S3 screen.
"""
from __future__ import annotations

from app.context import Ctx
from app.domain.model import NARRATOR_ID, SYSTEM_ID, UNKNOWN_ID, review_reason
from app.scheduler import jobs as J
from app.storage.db import jdump, jload, new_id, utcnow
from app.storage.files import stable_hash


def log_reassignment(ctx: Ctx, book: dict, draft: dict, *, action: str, from_id: str | None, to_id: str | None,
                     reason: str, evidence=None, confidence=None, segment_id: str | None = None,
                     status: str = "applied", origin: str = "chunk") -> None:
    with ctx.db.tx():
        ctx.db.insert("speaker_reassignments", {
            "id": new_id("rsg"), "book_id": book["id"], "s2_snapshot_id": draft["id"], "segment_id": segment_id,
            "action": action, "from_id": from_id, "to_id": to_id, "reason": (reason or "")[:500],
            "evidence": jdump(evidence or []), "confidence": confidence, "status": status, "origin": origin,
            "created_at": utcnow()})


def merge_entities(ctx: Ctx, book: dict, draft: dict, src: str, dst: str, *, reason: str, evidence=None,
                   confidence: float | None = None, origin: str = "chunk") -> int:
    """Merge `src` into `dst` and re-point earlier S2 annotations. Returns re-pointed segment count, or -1 when the
    merge needs a product decision (a manual character is involved) – then a proposal is recorded instead."""
    from app.processing.s2_analysis import merge_character
    if src == dst or src in (NARRATOR_ID, SYSTEM_ID, UNKNOWN_ID) or dst in (NARRATOR_ID, SYSTEM_ID, UNKNOWN_ID):
        return -1
    s = ctx.db.one("SELECT * FROM characters WHERE book_id=? AND id=?", (book["id"], src))
    d = ctx.db.one("SELECT * FROM characters WHERE book_id=? AND id=?", (book["id"], dst))
    if not s or not d or s["merged_into"] or d["merged_into"]:
        return -1
    if s["manual"] or s["origin"] == "user":
        if not ctx.db.one("SELECT 1 FROM speaker_reassignments WHERE s2_snapshot_id=? AND action='merge' AND "
                          "from_id=? AND to_id=? AND status='proposed'", (draft["id"], src, dst)):
            log_reassignment(ctx, book, draft, action="merge", from_id=src, to_id=dst, reason=reason, evidence=evidence,
                             confidence=confidence, status="proposed", origin=origin)
        return -1
    merge_character(ctx, book["id"], src, dst, actor="auto", update_overrides=False)
    with ctx.db.tx():
        if s["provisional"] and not d["provisional"]:
            ctx.db.execute("INSERT OR IGNORE INTO character_aliases(book_id,character_id,alias,origin) VALUES(?,?,?,?)",
                           (book["id"], dst, s["name"], "provisional"))
    n = retro_repoint(ctx, book, draft, src, dst, reason=reason, origin=origin)
    log_reassignment(ctx, book, draft, action="merge", from_id=src, to_id=dst, reason=reason, evidence=evidence,
                     confidence=confidence, origin=origin)
    ctx.log.app("s2_entity_merged", book_id=book["id"], stage_id="S2", checkpoint_id=draft["id"],
                message=f"{src} → {dst}: {reason[:120]}", counts={"repointed_segments": n})
    return n


def retro_repoint(ctx: Ctx, book: dict, draft: dict, src: str, dst: str, *, reason: str, origin: str) -> int:
    """Re-point every S2 draft annotation from src to dst (model estimates only; user overrides untouched)."""
    rows = ctx.db.all("SELECT segment_id, speaker_id, speaker_candidates FROM source_annotations WHERE snapshot_id=? AND "
                      "(speaker_id=? OR speaker_candidates LIKE ?)", (draft["id"], src, f'%"{src}"%'))
    now = utcnow()
    n = 0
    with ctx.db.tx():
        for r in rows:
            cands = list(dict.fromkeys(dst if c == src else c for c in (jload(r["speaker_candidates"], []) or [])))
            spk = dst if r["speaker_id"] == src else r["speaker_id"]
            ctx.db.execute("UPDATE source_annotations SET speaker_id=?, speaker_candidates=? WHERE snapshot_id=? AND "
                           "segment_id=?", (spk, jdump(cands), draft["id"], r["segment_id"]))
            if r["speaker_id"] == src:
                n += 1
                ctx.db.insert("speaker_reassignments", {
                    "id": new_id("rsg"), "book_id": book["id"], "s2_snapshot_id": draft["id"],
                    "segment_id": r["segment_id"], "action": "repoint", "from_id": src, "to_id": dst,
                    "reason": reason[:500], "evidence": "[]", "confidence": None, "status": "applied",
                    "origin": origin, "created_at": now})
    return n


def rename_entity(ctx: Ctx, book: dict, draft: dict, cid: str, name: str, *, reason: str, evidence=None) -> bool:
    from app.processing.s2_analysis import add_aliases, norm_name, registry
    c = ctx.db.one("SELECT * FROM characters WHERE book_id=? AND id=?", (book["id"], cid))
    name = (name or "").strip()[:100]
    if not c or not name or norm_name(name) == norm_name(c["name"]):
        return False
    # a named character with this name already exists → it is the same person: merge instead of renaming
    for other in registry(ctx, book["id"]):
        if other["id"] != cid and not other.get("provisional") and \
                norm_name(name) in {norm_name(other["name"]), *(norm_name(a) for a in other["aliases"])}:
            return merge_entities(ctx, book, draft, cid, other["id"], reason=reason, evidence=evidence) >= 0
    if c["manual"]:
        log_reassignment(ctx, book, draft, action="rename", from_id=cid, to_id=cid, reason=f"{name}: {reason}",
                         evidence=evidence, status="proposed")
        return False
    with ctx.db.tx():
        ctx.db.update("characters", {"book_id": book["id"], "id": cid},
                      {"name": name, "provisional": 0, "updated_at": utcnow()})
    add_aliases(ctx, book["id"], cid, [c["name"]], origin="provisional")
    log_reassignment(ctx, book, draft, action="rename", from_id=cid, to_id=cid, reason=f"'{c['name']}' → '{name}': {reason}",
                     evidence=evidence)
    return True


# ------------------------------------------------------------ whole book
def evidence_summaries(ctx: Ctx, book: dict, draft: dict, max_lines: int = 3) -> list[dict]:
    """Per-character evidence: aliases, line count, first segment, a few spoken lines and the narration cited."""
    from app.processing.s2_analysis import registry
    s1 = book["s1_snapshot_id"]
    out = []
    for c in registry(ctx, book["id"]):
        n = ctx.db.scalar("SELECT COUNT(*) FROM source_annotations WHERE snapshot_id=? AND speaker_id=?",
                          (draft["id"], c["id"])) or 0
        lines = ctx.db.all("SELECT s.segment_id, s.preprocessed_text, a.evidence_segment_ids FROM source_annotations a "
                           "JOIN segments s ON s.snapshot_id=? AND s.segment_id=a.segment_id WHERE a.snapshot_id=? AND "
                           "a.speaker_id=? ORDER BY s.sequence LIMIT ?", (s1, draft["id"], c["id"], max_lines))
        ev_ids = []
        for ln in lines:
            ev_ids.extend((jload(ln["evidence_segment_ids"], []) or [])[:1])
        ev = []
        for e in ev_ids[:2]:
            r = ctx.db.one("SELECT preprocessed_text FROM segments WHERE snapshot_id=? AND segment_id=?", (s1, e))
            if r:
                ev.append(r["preprocessed_text"][:120])
        out.append({"id": c["id"], "name": c["name"], "aliases": c["aliases"][:10], "provisional": bool(c.get("provisional")),
                    "entity_type": c.get("entity_type") or "individual", "description": (c.get("description") or "")[:200],
                    "first_segment_id": c.get("first_segment_id"), "lines": int(n),
                    "sample_lines": [ln["preprocessed_text"][:80] for ln in lines], "attribution_narration": ev,
                    "manual": bool(c.get("manual")),
                    **({"gender": c["gender"]} if (c.get("gender") or "unknown") != "unknown" else {}),
                    **({} if c.get("description_ko") else {"needs_description_ko": True}),
                    **({"needs_gender": True} if (c.get("gender") or "unknown") == "unknown" and
                       c.get("gender_source") != "user" else {})})
    return out


def _consolidate_split(ctx: Ctx, provider, summ: list[dict], context: dict, depth: int = 0) -> dict:
    """One consolidation request; when it is too large or its answer is cut off (OutputTruncated), the registry is
    split in halves (duplicates across halves are then left to S3 review). A single entry that still does not fit
    is skipped (logged) instead of failing S2."""
    from app.providers.base import RequestTooLarge
    try:
        return provider.consolidate(summ, context)
    except RequestTooLarge as e:
        if len(summ) <= 2 or depth >= 5:
            ctx.log.error("consolidation_skipped", None, f"consolidation of {len(summ)} entries does not fit: {e}",
                          error_code=getattr(e, "code", None), book_id=context.get("book_id"), stage_id="S2",
                          unit_id="consolidation", retryable=False, next_action="check duplicates in S3")
            return {"merges": [], "renames": [], "speaker_conflicts": [], "descriptions": [], "genders": []}
        ctx.log.app("s2_request_split", book_id=context.get("book_id"), stage_id="S2", unit_id="consolidation",
                    reason=getattr(e, "code", "request_too_large"), counts={"entries": len(summ), "depth": depth})
        half = len(summ) // 2
        a = _consolidate_split(ctx, provider, summ[:half], context, depth + 1)
        b = _consolidate_split(ctx, provider, summ[half:], context, depth + 1)
        return {k: (a.get(k) or []) + (b.get(k) or []) for k in ("merges", "renames", "speaker_conflicts", "descriptions",
                                                                   "genders")}


def normalize_registry(ctx: Ctx, book: dict, draft: dict) -> dict:
    """TASK-078 rules on entries already in the registry (made by an earlier S2): a name written in another script
    than the source language gets a source-language label (Korean alias, word-by-word label, a short quote from the
    entity's description evidence), and `provisional` follows the named/descriptive rule. Only model-made entries
    nobody edited (registry_reset.keep_reasons: no product decision); every change is logged as a reassignment."""
    from app.processing import entity_names as EN
    from app.processing.registry_reset import keep_reasons
    from app.processing.s2_analysis import add_aliases, name_in_text, norm_name, registry
    lang = book.get("source_language")
    protected = keep_reasons(ctx, book["id"])
    res = {"renamed": 0, "provisional_fixed": 0}
    for c in registry(ctx, book["id"]):
        if c["origin"] != "model" or c["manual"] or protected.get(c["id"]):
            continue
        quotes = [t["quote"] for t in ctx.db.all(
            "SELECT quote FROM character_traits WHERE book_id=? AND character_id=? AND status='active' AND category IN "
            "('status','age_gender','appearance') ORDER BY confidence DESC", (book["id"], c["id"]))]
        name = c["name"]
        label = EN.source_language_label(name, lang, c["aliases"], quotes,
                                         lambda n: name_in_text(ctx, book.get("s1_snapshot_id"), n))
        if label and label != name:
            other = next((o for o in registry(ctx, book["id"]) if o["id"] != c["id"] and
                          norm_name(o["name"]) == norm_name(label)), None)
            if other:
                if merge_entities(ctx, book, draft, c["id"], other["id"], reason=f"원문 언어 이름 '{label}'과 같은 항목",
                                  origin="rule") >= 0:
                    res["renamed"] += 1
                continue
            with ctx.db.tx():
                ctx.db.update("characters", {"book_id": book["id"], "id": c["id"]}, {"name": label, "updated_at": utcnow()})
            add_aliases(ctx, book["id"], c["id"], [name], origin="rule")
            log_reassignment(ctx, book, draft, action="rename", from_id=c["id"], to_id=c["id"],
                             reason=f"'{name}' → '{label}': 원문 언어와 다른 이름", origin="rule")
            res["renamed"] += 1
            name = label
        flag, why = EN.decide_provisional(name, bool(c["provisional"]), lang)
        if why:
            with ctx.db.tx():
                ctx.db.update("characters", {"book_id": book["id"], "id": c["id"]},
                              {"provisional": 1 if flag else 0, "updated_at": utcnow()})
            log_reassignment(ctx, book, draft, action="provisional", from_id=c["id"], to_id=c["id"],
                             reason=f"'{name}': {why}", origin="rule")
            res["provisional_fixed"] += 1
    if res["renamed"] or res["provisional_fixed"]:
        ctx.log.app("s2_registry_normalized", book_id=book["id"], stage_id="S2", checkpoint_id=draft["id"],
                    message="registry names/provisional flags fixed by rule", counts=res)
    return res


def consolidate(ctx: Ctx, book: dict, draft: dict, provider, cfg: str) -> dict:
    """§4.1 whole-book re-verification of aliases, speaker conflicts and character integration (one request,
    cached by the registry evidence). Confident merges of model-made entities apply automatically (with
    retroactive speaker re-pointing); the rest become S3 review proposals."""
    norm = normalize_registry(ctx, book, draft)
    summ = evidence_summaries(ctx, book, draft)
    res = {"characters": len(summ), "merges_applied": 0, "merges_proposed": 0, "renames": 0, "repointed": 0,
           "called": False, "rule_renames": norm["renamed"], "provisional_fixed": norm["provisional_fixed"]}
    if len(summ) < 2 or not hasattr(provider, "consolidate"):
        return res
    # display-only flag is not part of the cache key (an existing consolidation result stays reusable)
    # gender fields (v11) are not part of the key either: an existing consolidation stays reusable
    ih = stable_hash([{k: v for k, v in c.items() if k not in ("needs_description_ko", "needs_gender", "gender")}
                      for c in summ])
    unit = J.unit_get(ctx, "book", book["id"], "S2", "consolidation", ih, cfg)
    data = J.load_unit_result(ctx, unit) if unit else None
    if data is None:
        data = _consolidate_split(ctx, provider, summ, {"language": book["source_language"], "book_id": book["id"],
                                                         "unit_id": "consolidation", "snapshot_id": draft["id"],
                                                         "input_hash": ih})
        rel = f"{ctx.files.book_dir(book['id'])}/source_analysis/units/consolidation_{ih[:12]}.json"
        J.save_unit_result(ctx, "book", book["id"], "S2", "consolidation", ih, cfg, rel, data)
        res["called"] = True
    ids = {c["id"] for c in summ}
    for m in data.get("merges", []):
        src, dst = m.get("from"), m.get("into")
        if src not in ids or dst not in ids or src == dst:
            continue
        conf = float(m.get("confidence") or 0)
        if conf >= AUTO_MERGE_CONFIDENCE():
            n = merge_entities(ctx, book, draft, src, dst, reason=m.get("reason") or "whole-book consolidation",
                               evidence=m.get("evidence_segment_ids", []), confidence=conf, origin="consolidation")
            if n >= 0:
                res["merges_applied"] += 1
                res["repointed"] += n
                continue
        log_reassignment(ctx, book, draft, action="merge", from_id=src, to_id=dst,
                         reason=m.get("reason") or "possible duplicate", evidence=m.get("evidence_segment_ids", []),
                         confidence=conf, status="proposed", origin="consolidation")
        res["merges_proposed"] += 1
    for rn in data.get("renames", []):
        if rn.get("id") in ids and rename_entity(ctx, book, draft, rn["id"], rn.get("name") or "",
                                                 reason=rn.get("reason") or "consolidation"):
            res["renames"] += 1
    for cf in data.get("speaker_conflicts", [])[:200]:
        seg = cf.get("segment_id")
        if seg and ctx.db.one("SELECT 1 FROM source_annotations WHERE snapshot_id=? AND segment_id=?", (draft["id"], seg)):
            with ctx.db.tx():
                ctx.db.execute("UPDATE source_annotations SET needs_review=1, review_reason=? WHERE snapshot_id=? AND "
                               "segment_id=?", (review_reason("consolidation_conflict", str(cf.get('reason') or '')[:200]), draft["id"], seg))
            log_reassignment(ctx, book, draft, action="conflict", from_id=cf.get("speaker_id"), to_id=None,
                             reason=cf.get("reason") or "speaker conflict", segment_id=seg, status="flagged",
                             origin="consolidation")
    from app.processing.s2_analysis import fill_description_en, fill_description_ko
    for dsc in data.get("descriptions", []):
        if dsc.get("id") in ids:
            fill_description_ko(ctx, book["id"], dsc["id"], dsc.get("description_ko"))
            fill_description_en(ctx, book["id"], dsc["id"], dsc.get("description"))
            res["descriptions_ko"] = res.get("descriptions_ko", 0) + (1 if dsc.get("description_ko") else 0)
    from app.processing import gender as G
    ev = {c["id"]: " ".join([c.get("name") or "", c.get("description") or "", *c.get("aliases", []),
                             *c.get("sample_lines", []), *c.get("attribution_narration", [])]) for c in summ}
    for gd in data.get("genders", []):
        cid = gd.get("id")
        if cid in ids and ctx.db.one("SELECT 1 FROM characters WHERE book_id=? AND id=? AND merged_into IS NULL",
                                     (book["id"], cid)):
            conf = gd.get("confidence") if gd.get("confidence") is not None else 0.6
            if not gd.get("quote") or gd["quote"] not in ev.get(cid, ""):
                conf = min(conf, 0.5)  # no verifiable quote → weak
            if G.record_source(ctx, book["id"], cid, "ai", gd.get("gender"), gd.get("age"), conf, gd.get("quote"),
                               reason=gd.get("reason")):
                res["genders"] = res.get("genders", 0) + 1
    ctx.log.app("s2_consolidated", book_id=book["id"], stage_id="S2", checkpoint_id=draft["id"],
                message="whole-book registry re-verification", counts=res)
    return res


def AUTO_MERGE_CONFIDENCE() -> float:
    from app.processing.s2_analysis import AUTO_MERGE_CONFIDENCE as v
    return v


def reassignment_rows(ctx: Ctx, s2_id: str, limit: int = 500) -> list[dict]:
    return ctx.db.all("SELECT * FROM speaker_reassignments WHERE s2_snapshot_id=? AND action!='repoint' ORDER BY created_at "
                      "LIMIT ?", (s2_id, limit))


# ------------------------------------------------------- Korean descriptions
def fill_korean_descriptions(ctx: Ctx, book_id: str, provider, batch: int = 40) -> dict:
    """S3 "한글 설명 채우기": characters without `description_ko` (e.g. made by an S2 run before description_ko
    existed) get a Korean display profile from one small Groq request per `batch` characters (name, aliases, English
    profile, sample lines and attribution narration as evidence). Only empty values are filled: a user's text and
    the English `description` stay as they are; no S2 re-run, no cache invalidation."""
    from app.processing.s2_analysis import fill_description_en, fill_description_ko
    from app.providers.base import RequestTooLarge
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    sid = book["s2_snapshot_id"] or book["s2_draft_id"]
    if sid:
        summ = evidence_summaries(ctx, book, {"id": sid})
    else:
        from app.processing.s2_analysis import registry
        summ = [{"id": c["id"], "name": c["name"], "aliases": c["aliases"][:10],
                 "description": (c.get("description") or "")[:200], "sample_lines": [], "attribution_narration": [],
                 **({} if c.get("description_ko") else {"needs_description_ko": True})}
                for c in registry(ctx, book_id)]
    todo = [{k: c[k] for k in ("id", "name", "aliases", "description", "sample_lines", "attribution_narration")
             if k in c} for c in summ if c.get("needs_description_ko")]
    res = {"requested": len(todo), "filled": 0, "requests": 0}
    context = {"language": book["source_language"], "book_id": book_id, "snapshot_id": sid}

    def ask(entries: list[dict]) -> list[dict]:
        res["requests"] += 1
        try:
            return provider.describe_ko(entries, context)
        except RequestTooLarge:  # also OutputTruncated: never the same request again, split instead
            if len(entries) == 1:
                try:
                    return provider.describe_ko([{**entries[0], "sample_lines": [], "attribution_narration": []}],
                                                context)
                except RequestTooLarge:
                    return []
            half = len(entries) // 2
            return ask(entries[:half]) + ask(entries[half:])
    for i in range(0, len(todo), batch):
        for d in ask(todo[i:i + batch]):
            before = ctx.db.one("SELECT description_ko FROM characters WHERE book_id=? AND id=?", (book_id, d["id"]))
            fill_description_ko(ctx, book_id, d["id"], d.get("description_ko"))
            fill_description_en(ctx, book_id, d["id"], d.get("description"))
            if before is not None and not before["description_ko"] and d.get("description_ko"):
                res["filled"] += 1
    res["remaining"] = ctx.db.scalar("SELECT COUNT(*) FROM characters WHERE book_id=? AND role='character' AND "
                                     "merged_into IS NULL AND (description_ko IS NULL OR description_ko='')", (book_id,))
    ctx.log.app("character_descriptions_ko", book_id=book_id, stage_id="S3", message="Korean display descriptions",
                counts=res)
    return res
