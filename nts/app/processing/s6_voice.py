"""S6 VoiceDesign and S7 bulk approval (§6.2, AT-11/27).

* language support is checked against the loaded checkpoints before any audio;
  unsupported → `waiting_tts_language` (the S5 translation stays usable);
* each character gets a reference clip whose `ref_text` is exactly the spoken
  target-language sentence, plus ≥2 test utterances; candidates are never deleted;
* approval is one global "save / approve all" action – no per-character approve.
"""
from __future__ import annotations

import hashlib
import re

from app.context import Ctx
from app.domain import languages
from app.domain.model import NARRATOR_ID, SYSTEM_ID
from app.processing.capabilities import store_qwen_caps
from app.processing.snapshots import commit_snapshot, create_snapshot, get_snapshot, review_event
from app.providers.audio.wav import analyze, wav_bytes
from app.providers.base import ResourceUnavailable
from app.providers.tts.qwen import LICENSE_NOTE
from app.scheduler import jobs as J
from app.scheduler.steps import GateError, StepResult
from app.storage.db import jdump, jload, new_id, utcnow
from app.storage.files import stable_hash


# ------------------------------------------------------------------ helpers
def required_speakers(ctx: Ctx, s5_id: str) -> list[dict]:
    """Speakers with spoken text in the confirmed S5 snapshot, ordered: narrator, then chars desc, then name."""
    rows = ctx.db.all("SELECT speaker_id, SUM(length(localized_text)) AS n, COUNT(*) AS c FROM localized_segments "
                      "WHERE snapshot_id=? AND spoken=1 AND speaker_id IS NOT NULL GROUP BY speaker_id", (s5_id,))
    return rows


def ordered_rows(ctx: Ctx, ed: dict) -> list[dict]:
    if not ed["s5_snapshot_id"]:
        return []
    req = {r["speaker_id"]: r for r in required_speakers(ctx, ed["s5_snapshot_id"])}
    prof = {p["character_id"]: p for p in ctx.db.all("SELECT * FROM localized_profiles WHERE edition_id=?", (ed["id"],))}
    chars = {c["id"]: c for c in ctx.db.all("SELECT * FROM characters WHERE book_id=?", (ed["book_id"],))}
    from app.processing.traits import traits_by_character
    traits = traits_by_character(ctx, ed["book_id"])
    styles: dict[str, dict] = {}
    for x in ctx.db.all("SELECT speaker_id, delivery, emotion, COUNT(*) AS n FROM localized_segments WHERE snapshot_id=? "
                        "AND spoken=1 AND speaker_id IS NOT NULL GROUP BY speaker_id, delivery, emotion",
                        (ed["s5_snapshot_id"],)):
        st = styles.setdefault(x["speaker_id"], {"delivery": {}, "emotion": {}})
        st["delivery"][x["delivery"]] = st["delivery"].get(x["delivery"], 0) + x["n"]
        st["emotion"][x["emotion"]] = st["emotion"].get(x["emotion"], 0) + x["n"]
    out = []
    for cid, r in req.items():
        c = chars.get(cid, {})
        p = prof.get(cid, {})
        out.append({"character_id": cid, "name": p.get("display_name") or c.get("name") or cid,
                    "source_name": c.get("name"), "role": c.get("role"), "spoken_chars": r["n"], "segments": r["c"],
                    "profile": p, "character": c, "traits": traits.get(cid, []), "style": styles.get(cid, {})})
    out.sort(key=lambda x: (0 if x["character_id"] == NARRATOR_ID else 1, -x["spoken_chars"], x["name"]))
    return out


def voice_key(ctx: Ctx, ed: dict, row: dict) -> str:
    p = row["profile"] or {}
    c = row["character"] or {}
    from app.processing.rerun import nonce
    n = nonce(ed, "S6")  # a user re-run of S6 designs new voices (old approvals stay as versions, re-approval needed)
    ev = _evidence(row.get("traits") or [])
    vg = _vg(row)
    # description evidence joins the key only when present, so voices designed before it existed stay current;
    # adding/editing/deleting evidence later means new samples and re-approval (like any profile change).
    # The gender is in the key: a changed (or newly decided) gender means new samples and re-approval.
    return stable_hash({"lang": ed["target_language"], "model": ctx.settings.qwen_voice_design_model,
                        "name": p.get("display_name"), "desc": p.get("description"), "hint": p.get("voice_hint"),
                        "src_desc": c.get("description"), "gender": c.get("gender"), "age": c.get("age")} |
                       ({"rerun": n} if n else {}) |
                       ({"gender_guess": vg["gender"]} if vg.get("estimated") and
                        (c.get("gender") or "unknown") == "unknown" else {}) |
                       ({"traits": [(t["category"], t["quote"]) for t in ev]} if ev else {}))


def _vg(row: dict) -> dict:
    from app.processing.gender import voice_gender
    c = dict(row.get("character") or {})
    c.setdefault("id", row.get("character_id"))
    return voice_gender(c)


def _evidence(traits: list[dict]) -> list[dict]:
    """Description evidence in VoiceDesign priority (voice > age/gender > personality > appearance > status),
    duplicates removed, capped. Gender-cue rows (evidence for the reviewer, "gcue:") are not prompt text."""
    from app.processing.gender import GCUE
    from app.processing.traits import MAX_PER_CHARACTER_PROMPT, PROMPT_ORDER
    seen, out = set(), []
    traits = [t for t in traits if not (t.get("dedupe_key") or "").startswith(GCUE)]
    for t in sorted(traits, key=lambda t: (PROMPT_ORDER.index(t["category"]) if t["category"] in PROMPT_ORDER else 9,
                                           0 if t.get("origin") == "user" else 1, -(t.get("confidence") or 0))):
        k = (t["category"], t["quote"])
        if k not in seen:
            seen.add(k)
            out.append(t)
    return out[:MAX_PER_CHARACTER_PROMPT]


_DELIVERY_EN = {"shout": "forceful and loud", "whisper": "hushed", "murmur": "muttering", "cold": "cold",
                "mocking": "mocking", "tremble": "shaky", "fast": "quick", "slow": "slow", "cry": "tearful",
                "laugh": "laughing"}
_EMOTION_EN = {"angry": "angry", "fearful": "frightened", "happy": "cheerful", "sad": "sad", "tense": "tense",
               "sarcastic": "sarcastic", "calm": "calm", "serious": "serious", "excited": "excited", "worried": "worried"}
_AGE_EN = {"child": "child", "teen": "teenage", "young_adult": "young adult", "adult": "adult",
           "middle_aged": "middle-aged", "elderly": "elderly"}
# pitch words that contradict the gender are softened (a man described as "high-pitched" would otherwise be
# designed as a woman, and the other way round)
_SOFTEN = {"male": [("high-pitched", "slightly higher-toned male"), ("shrill", "sharp"), ("thin", "lean"),
                    ("youthful", "young-sounding male")],
           "female": [("deep", "low for a woman"), ("low-pitched", "lower-toned"), ("booming", "strong")]}


def article(word: str) -> str:
    return "an" if (word or "x")[0].lower() in "aeiou" else "a"


def voice_desc(t: dict, gender: str | None) -> str:
    """English hint of one voice quote: '높은 어조로/언성을 높여' = raised and loud (never 'high-pitched'); real pitch
    cues ('가는/앳된/굵은 목소리', '저음') stay; words contradicting the gender are softened."""
    from app.processing.traits import RX_RAISED, voice_en
    q = t.get("quote") or ""
    note = t.get("note_en") or voice_en(q) or "as written"
    if RX_RAISED.search(q):
        note = note.replace("high-pitched", "raised, loud")
        if "raised" not in note:
            note = "raised, loud; " + note
    for a, b in _SOFTEN.get(gender or "", []):
        note = re.sub(rf"\b{re.escape(a)}\b", b, note)
    return ", ".join(dict.fromkeys(x.strip() for x in note.split(",") if x.strip()))


def auto_prompt(row: dict, lang_tag: str) -> tuple[str, dict]:
    """VoiceDesign instruction from the character's description evidence (§6.2-1). The basis keeps what the TEXT
    says (`evidence`: verbatim quotes with segment ids) apart from estimates (`inferred`: gender/age with their
    source, model profile, scene role from the lines' delivery/emotion). The gender always comes first
    ("A male, elderly …"): VoiceDesign picks one at random otherwise. No gender at all → `gender_required`
    (S6 does not design the voice until the user picks one); a weak guess is used and marked `gender_estimated`."""
    from app.processing.traits import age_gender_hint
    c, p = row["character"] or {}, row["profile"] or {}
    lang = languages.english_name(lang_tag)
    ev = _evidence(row.get("traits") or [])
    profile = [x for x in [p.get("description"), c.get("description")] if x]
    vg = _vg(row)
    inferred: dict = {}
    if vg.get("gender"):
        inferred["gender"] = vg["gender"]
        inferred["gender_source"] = "guess" if vg.get("estimated") and (c.get("gender") or "unknown") == "unknown" \
            else (vg.get("source") or "model")
        if vg.get("confidence") is not None:
            inferred["gender_confidence"] = vg["confidence"]
    if c.get("age") and c.get("age") != "unknown":
        inferred["age"], inferred["age_source"] = c["age"], c.get("age_source") or "model"
    for t in ev:  # an age cue written in the text beats the model's estimate
        if t["category"] == "age_gender" and inferred.get("age_source") not in ("user", "text"):
            a = age_gender_hint(t["quote"]).get("age")
            if a:
                inferred["age"], inferred["age_source"] = a, "text"
    if "age" not in inferred and c.get("provisional"):
        a = age_gender_hint(c.get("name") or "").get("age")  # "노파", "흑의 사내" in the entity's own label
        if a:
            inferred["age"], inferred["age_source"] = a, "label"
    style = row.get("style") or {}
    top_d = max(((k, n) for k, n in (style.get("delivery") or {}).items() if k != "normal"), key=lambda x: x[1],
                default=(None, 0))[0]
    top_e = max(((k, n) for k, n in (style.get("emotion") or {}).items() if k != "neutral"), key=lambda x: x[1],
                default=(None, 0))[0]
    scene_role = ", ".join(x for x in (_DELIVERY_EN.get(top_d), _EMOTION_EN.get(top_e)) if x) or None
    basis = {"evidence": [{k: t.get(k) for k in ("category", "quote", "note_en", "source_segment_id", "origin")}
                          for t in ev],
             "inferred": inferred, "profile": profile, "scene_role": scene_role,
             "unnamed": bool(c.get("provisional")), "auto_speaker": c.get("origin") == "auto",
             "gender": {k: vg.get(k) for k in ("gender", "estimated", "blocked", "review", "source", "confidence")},
             "gender_required": bool(vg.get("blocked")), "gender_estimated": bool(vg.get("estimated"))}
    g = vg.get("gender")
    if row["character_id"] == NARRATOR_ID:
        base = (f"A calm, clear, warm and engaging professional audiobook narrator speaking {lang}, "
                "steady pace, neutral accent, excellent articulation")
        basis["evidence"] = []
    elif row["character_id"] == SYSTEM_ID:
        base = f"A crisp, slightly synthetic, neutral announcer voice for game-like system messages, speaking {lang}"
        basis["evidence"] = []
    else:
        age = _AGE_EN.get(str(inferred.get("age") or ""), None)
        who = [x for x in (g if g in ("male", "female") else None, age) if x]
        head = ", ".join(who) if who else "adult"
        kind = "unnamed minor character" if c.get("provisional") else "character"
        if (c.get("entity_type") or "") == "group" or g == "mixed":
            kind = ("voice representing a mixed group (one speaker)" if g == "mixed"
                    else "voice representing a group (one speaker)")
        parts = [f"{article(head).capitalize()} {head} {kind} voice speaking {lang}"]
        voice = [t for t in ev if t["category"] == "voice"]
        if voice:
            parts.append("Voice described in the text: " + "; ".join(
                f"{voice_desc(t, g)} (\"{t['quote']}\")" for t in voice))
        other = [t for t in ev if t["category"] in ("personality", "appearance", "status")]
        if other:
            parts.append("Described in the text as: " + "; ".join(
                (f"{t['note_en']} (\"{t['quote']}\")" if t.get("note_en") else f"\"{t['quote']}\"") for t in other))
        if profile:
            prof = "; ".join(profile)[:300]
            for a, b in _SOFTEN.get(g or "", []):
                prof = re.sub(rf"\b{re.escape(a)}\b", b, prof)
            parts.append("Personality and speech style (estimate): " + prof)
        if scene_role:
            parts.append(f"Usually speaks {scene_role}")
        if not voice and not other and not profile and not scene_role:
            parts.append("Natural, believable voice fitting the scene")
        if g in ("male", "female"):
            parts.append(f"Clearly a {g} voice")
        base = ". ".join(parts)
    if p.get("voice_hint"):
        base += f". {p['voice_hint']}"
    base += ". Single speaker, clean studio recording, no background noise or music."
    return base, basis


def pick_sample_texts(ctx: Ctx, s5_id: str, cid: str) -> list[str]:
    rows = ctx.db.all("SELECT localized_text, emotion FROM localized_segments WHERE snapshot_id=? AND spoken=1 "
                      "AND speaker_id=? ORDER BY sequence LIMIT 400", (s5_id, cid))
    texts = [(r["localized_text"].strip(), r["emotion"]) for r in rows if r["localized_text"].strip()]
    good = [t for t in texts if 25 <= len(t[0]) <= 160] or sorted(texts, key=lambda t: -len(t[0]))
    if not good:
        return []
    if len(good[0][0]) < MIN_REF_CHARS:
        sup = _supplemented(ctx, s5_id, cid, good)
        tests = list(dict.fromkeys(t for t, _ in sup[1:]))[:2]
        while len(tests) < 2:
            tests.append(sup[0][0])
        return [sup[0][0], *tests]
    ref = next((t for t in good if t[1] in ("neutral", "calm")), good[0])
    rest = [t for t in good if t is not ref]
    seen_em = {ref[1]}
    tests = []
    for t in rest:
        if t[1] not in seen_em:
            tests.append(t[0])
            seen_em.add(t[1])
        if len(tests) == 2:
            break
    for t in rest:
        if len(tests) >= 2:
            break
        if t[0] not in tests:
            tests.append(t[0])
    while len(tests) < 2:
        tests.append(ref[0])
    return [ref[0], *tests[:2]]


MIN_REF_CHARS = 16  # ≈3 s of speech; shorter own lines are padded with real sentences of the chapter


def _supplemented(ctx: Ctx, s5_id: str, cid: str, own: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """An extra with only very short lines ("멈춰라!") would give a reference clip too short to clone. The reference
    is then the character's own line followed by real target-language sentences of the same chapter (narration
    first), so `ref_text` still matches the generated audio exactly; the test utterances keep the own lines."""
    first = ctx.db.one("SELECT chapter_id, sequence FROM localized_segments WHERE snapshot_id=? AND spoken=1 AND "
                       "speaker_id=? ORDER BY sequence LIMIT 1", (s5_id, cid))
    if not first:
        return own
    filler = ctx.db.all("SELECT localized_text FROM localized_segments WHERE snapshot_id=? AND spoken=1 AND "
                        "chapter_id IS ? AND length(localized_text) BETWEEN 15 AND 140 AND kind!='title' "
                        "ORDER BY (speaker_id='narrator') DESC, abs(sequence-?) LIMIT 6", (s5_id, first["chapter_id"],
                                                                                           first["sequence"]))
    ref = own[0][0]
    for f in filler:
        if len(ref) >= MIN_REF_CHARS * 2:
            break
        t = f["localized_text"].strip()
        if t and t not in ref:
            ref = f"{ref} {t}"
    return [(ref, own[0][1]), *own[1:], *[(t, e) for t, e in own[:1]]]


# ======================================================================= S6
def s6_step(ctx: Ctx, job: dict, designer, tts_caps_fn) -> StepResult:
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (job["edition_id"],))
    if not ed["s5_snapshot_id"]:
        raise GateError("S6 requires a committed S5 snapshot")
    if _draft_s5(ctx, ed["id"]):
        raise GateError("S5 has unconfirmed changes")
    vd_caps = designer.capabilities()
    store_qwen_caps(ctx, "voice_design", vd_caps.as_dict())
    tts_caps = tts_caps_fn()
    store_qwen_caps(ctx, "tts", tts_caps.as_dict())
    for caps in (vd_caps, tts_caps):
        if not caps.available:
            raise ResourceUnavailable(caps.reason or "Qwen3-TTS unavailable")
    extra = languages.parse_extra_tags(ctx.settings.qwen_extra_language_tags)
    ok_vd = languages.qwen_language_name(ed["target_language"], vd_caps.languages, extra)
    ok_tts = languages.qwen_language_name(ed["target_language"], tts_caps.languages, extra)
    if not ok_vd or not ok_tts:
        with ctx.db.tx():
            ctx.db.update("editions", {"id": ed["id"]}, {"tts_language_supported": 0})
        return StepResult("wait", waiting_reason="waiting_tts_language",
                          detail=f"설치된 Qwen3-TTS가 {ed['target_language']}를 지원하지 않음 "
                                 "(번역본은 사용 가능, MP3는 만들지 않음)")
    with ctx.db.tx():
        ctx.db.update("editions", {"id": ed["id"]}, {"tts_language_supported": 1})
    from app.processing.gender import estimate_rules
    estimate_rules(ctx, ed["book_id"], only_missing=True)  # characters never estimated (rules, no AI call)
    rows = ordered_rows(ctx, ed)
    keys = {r["character_id"]: voice_key(ctx, ed, r) for r in rows}
    blocked = [r["character_id"] for r in rows if _vg(r).get("blocked")]
    # pending regenerate requests first
    # (a speaker whose gender is still undecided keeps its request pending until the user picks one)
    req = ctx.db.one("SELECT * FROM voice_requests WHERE edition_id=? AND status='pending' AND character_id NOT IN "
                     f"({','.join('?' * len(blocked))}) ORDER BY created_at LIMIT 1", (ed["id"], *blocked))
    if req:
        row = next((r for r in rows if r["character_id"] == req["character_id"]), None)
        if row:
            _generate(ctx, ed, row, designer, prompt=req["prompt"], extra=req["extra_instruction"], key=keys[row["character_id"]])
        with ctx.db.tx():
            ctx.db.update("voice_requests", {"id": req["id"]}, {"status": "done", "done_at": utcnow()})
        return StepResult("progress", unit_type="character", unit_id=req["character_id"])
    res = _next_unblocked(ctx, ed, rows, keys, blocked, designer)
    if res is not None:
        return res
    if blocked:
        return _gender_wait(ctx, ed, blocked)
    snap = create_snapshot(ctx, book_id=ed["book_id"], edition_id=ed["id"], stage="S6",
                           inputs={"S5": ed["s5_snapshot_id"], "voice_keys": keys}, provider="qwen3-tts",
                           model=ctx.settings.qwen_voice_design_model)
    _write_voice_artifacts(ctx, ed, snap, "S6")
    commit_snapshot(ctx, snap["id"], stats={"characters": len(rows)})
    return StepResult("stage_done", next_stage="S7")


def _gender_wait(ctx: Ctx, ed: dict, blocked: list[str]) -> StepResult:
    """Speakers without any gender cue: VoiceDesign would pick one at random (the reported "a man with a woman's
    voice"), so S6 waits for the user's choice on the S6 voice screen (or S3 character table)."""
    ctx.log.app("voice_gender_required", book_id=ed["book_id"], edition_id=ed["id"], stage_id="S6",
                counts={"blocked": len(blocked)}, message=",".join(blocked[:20]))
    return StepResult("review", waiting_reason="waiting_gender_confirmation",
                      detail=f"성별 확인 필요 {len(blocked)}명 – S6 목소리 화면에서 성별을 고르면 샘플을 만듭니다")


def _next_unblocked(ctx: Ctx, ed: dict, rows: list[dict], keys: dict, blocked: list[str], designer):
    done = 0
    for r in rows:
        key = keys[r["character_id"]]
        have = ctx.db.one("SELECT 1 FROM voice_candidates WHERE edition_id=? AND character_id=? AND quality LIKE ?",
                          (ed["id"], r["character_id"], f'%"voice_key": "{key}"%'))
        approved = ctx.db.one("SELECT v.id, c.quality FROM voice_versions v JOIN voice_candidates c ON c.id=v.candidate_id "
                              "WHERE v.edition_id=? AND v.character_id=? AND v.active=1", (ed["id"], r["character_id"]))
        if approved and (jload(approved["quality"], {}) or {}).get("voice_key") != key:
            # target-language profile changed → old approval no longer current (old MP3 snapshots keep their version)
            with ctx.db.tx():
                ctx.db.update("voice_versions", {"id": approved["id"]}, {"active": 0})
            ctx.log.app("voice_approval_invalidated", book_id=ed["book_id"], edition_id=ed["id"], stage_id="S6",
                        unit_id=r["character_id"], message="profile changed – new samples and approval required")
            approved = None
        if have or approved:
            done += 1
            continue
        if r["character_id"] in blocked:
            continue
        _generate(ctx, ed, r, designer, key=keys[r["character_id"]])
        return StepResult("progress", completed=done + 1, total=len(rows), unit_type="character",
                          unit_id=r["character_id"])
    return None


def _draft_s5(ctx: Ctx, edition_id: str):
    return ctx.db.one("SELECT 1 FROM stage_snapshots WHERE edition_id=? AND stage='S5' AND status='draft'", (edition_id,))


def _generate(ctx: Ctx, ed: dict, row: dict, designer, *, prompt: str | None = None, extra: str | None = None,
              key: str) -> dict:
    texts = pick_sample_texts(ctx, ed["s5_snapshot_id"], row["character_id"])
    auto, basis = auto_prompt(row, ed["target_language"])
    instruct = (prompt or auto) + (f" {extra}" if extra else "")
    n = ctx.db.scalar("SELECT COUNT(*) FROM voice_candidates WHERE edition_id=? AND character_id=?",
                      (ed["id"], row["character_id"])) or 0
    seed = int(hashlib.sha256(f"{ed['id']}:{row['character_id']}:{n}".encode()).hexdigest()[:8], 16)
    cid = new_id("vc")
    base = f"{ctx.files.edition_dir(ed['book_id'], ed['id'])}/voices/{row['character_id']}/{cid}"
    now = utcnow()
    if not texts:
        cand = {"id": cid, "edition_id": ed["id"], "book_id": ed["book_id"], "character_id": row["character_id"],
                "prompt": instruct, "extra_instruction": extra, "language": ed["target_language"], "provider": "qwen3-tts",
                "model": designer.model_id, "seed": seed, "valid": 0, "invalid_reason": "no target-language sentence",
                "status": "candidate", "quality": jdump({"voice_key": key, "prompt_basis": basis}), "created_at": now,
                "license": LICENSE_NOTE}
        with ctx.db.tx():
            ctx.db.insert("voice_candidates", cand)
        return cand
    vg = _vg(row)
    target = vg.get("gender") if vg.get("gender") in ("male", "female") else None
    age = basis.get("inferred", {}).get("age")
    attempts = 1 + (ctx.settings.voice_gender_max_retries if ctx.settings.voice_gender_check and target else 0)
    cand = None
    for attempt in range(attempts):
        if attempt:
            n += 1
            seed = int(hashlib.sha256(f"{ed['id']}:{row['character_id']}:{n}".encode()).hexdigest()[:8], 16)
            cid = new_id("vc")
            base = f"{ctx.files.edition_dir(ed['book_id'], ed['id'])}/voices/{row['character_id']}/{cid}"
        cand = _design_once(ctx, ed, row, designer, texts=texts, instruct=instruct, extra=extra, key=key,
                            basis=basis, seed=seed, cid=cid, base=base, target=target, age=age, attempt=attempt,
                            last=attempt == attempts - 1)
        if (jload(cand["quality"], {}).get("gender_check") or {}).get("verdict") != "mismatch":
            break
        ctx.log.app("voice_gender_mismatch", book_id=ed["book_id"], edition_id=ed["id"], stage_id="S6",
                    unit_id=row["character_id"], counts={"attempt": attempt + 1, "max": attempts},
                    message=f"F0 {jload(cand['quality'], {})['gender_check'].get('f0_hz')} Hz, expected {target}")
    return cand


def _engine(outs) -> dict:
    """Which TTS engine made the sample (remote queue only: nts-worker or the Alibaba cloud worker, TASK-072)."""
    for o in outs[:1]:
        for d in getattr(o.meta, "diagnostics", None) or []:
            if isinstance(d, dict) and d.get("engine"):
                return {"engine": {k: v for k, v in d.items() if v is not None}}
    return {}


def _design_once(ctx: Ctx, ed: dict, row: dict, designer, *, texts, instruct, extra, key, basis, seed, cid, base,
                 target, age, attempt, last) -> dict:
    now = utcnow()
    outs = designer.design(row["profile"], texts, ed["target_language"], {"instruct": instruct, "seed": seed,
                                                                           "unit_id": row["character_id"]})
    samples = []
    issues_all = []
    for k, (o, t) in enumerate(zip(outs, texts)):
        kind = "reference" if k == 0 else "test"
        q = analyze(o.audio, o.sample_rate, t)
        data = wav_bytes(o.audio, o.sample_rate)
        rel = f"{base}/{'reference' if k == 0 else f'test_{k}'}.wav"
        sha, _ = ctx.files.atomic_write_bytes(rel, data)
        samples.append({"id": new_id("vs"), "candidate_id": cid, "sample_kind": kind, "text": t, "audio_path": rel,
                        "sha256": sha, "duration_ms": q["duration_ms"], "sample_rate": o.sample_rate, "quality": jdump(q)})
        if q["issues"]:
            issues_all.append({"sample": kind, "issues": q["issues"]})
    ref = samples[0]
    refq = jload(ref["quality"], {})
    valid = not refq["issues"] and len(samples) >= 3
    reason = None
    if refq["issues"]:
        reason = f"reference audio failed checks: {refq['issues']}"
    elif len(samples) < 3:
        reason = "fewer than 2 test utterances"
    if valid and not (3000 <= refq["duration_ms"] <= 20000):
        reason = f"reference length {refq['duration_ms']} ms outside recommended 3–20 s"
        valid = False
    gcheck = None
    if ctx.settings.voice_gender_check:
        from app.providers.audio.pitch import check as f0_check
        gcheck = {**f0_check(outs[0].audio, outs[0].sample_rate, target, age), "attempt": attempt + 1}
        if gcheck["verdict"] == "mismatch":
            gcheck["suspected"] = True
    cand = {"id": cid, "edition_id": ed["id"], "book_id": ed["book_id"], "character_id": row["character_id"],
            "prompt": instruct, "extra_instruction": extra, "language": ed["target_language"], "provider": "qwen3-tts",
            "model": designer.model_id, "seed": seed, "ref_text": ref["text"], "ref_audio_path": ref["audio_path"],
            "ref_sha256": ref["sha256"], "duration_ms": ref["duration_ms"], "sample_rate": ref["sample_rate"],
            "quality": jdump({"voice_key": key, "prompt_basis": basis, "issues": issues_all, "reference": refq,
                              **({"gender_check": gcheck} if gcheck else {}), **_engine(outs)}),
            "valid": 1 if valid else 0, "invalid_reason": reason, "status": "candidate", "license": LICENSE_NOTE,
            "created_at": now}
    with ctx.db.tx():
        ctx.db.insert("voice_candidates", cand)
        ctx.db.insert_many("voice_samples", samples)
        sel = ctx.db.one("SELECT id, quality FROM voice_candidates WHERE edition_id=? AND character_id=? AND selected=1 "
                         "AND id!=?", (ed["id"], row["character_id"], cid))
        # a selection made for an older voice key (profile / gender changed since) gives way to the new sample
        stale_sel = sel is not None and (jload(sel["quality"], {}) or {}).get("voice_key") != key
        mismatch = bool(gcheck and gcheck["verdict"] == "mismatch")
        if valid and not mismatch and (sel is None or stale_sel):
            ctx.db.execute("UPDATE voice_candidates SET selected=0 WHERE edition_id=? AND character_id=?",
                           (ed["id"], row["character_id"]))
            ctx.db.update("voice_candidates", {"id": cid}, {"selected": 1})
    ctx.log.app("voice_candidate_generated", book_id=ed["book_id"], edition_id=ed["id"], stage_id="S6",
                unit_id=row["character_id"], provider="qwen3-tts", model=designer.model_id, valid=valid,
                duration_ms=ref["duration_ms"], issues=issues_all or None,
                f0_hz=(gcheck or {}).get("f0_hz"), gender_verdict=(gcheck or {}).get("verdict"))
    return cand


def request_regenerate(ctx: Ctx, edition_id: str, character_id: str, prompt: str | None, extra: str | None) -> dict:
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))
    rid = new_id("vr")
    with ctx.db.tx():
        ctx.db.insert("voice_requests", {"id": rid, "edition_id": edition_id, "character_id": character_id,
                                         "prompt": prompt, "extra_instruction": extra, "status": "pending",
                                         "created_at": utcnow()})
        review_event(ctx, book_id=ed["book_id"], edition_id=edition_id, stage="S6", action="regenerate_requested",
                     item_type="character", item_id=character_id, after={"prompt": prompt, "extra": extra})
    j = J.job_for(ctx, ed["book_id"], edition_id)
    if ed["status"] == "active" and (j is None or j["state"] not in ("paused", "cancelled")):
        if j is None or j["stage"] in ("S6", "S7", "S8", "S9") or j["state"] == "completed":
            J.ensure_job(ctx, ed["book_id"], edition_id, "S6")
    return ctx.db.one("SELECT * FROM voice_requests WHERE id=?", (rid,))


def select_candidate(ctx: Ctx, edition_id: str, candidate_id: str) -> None:
    c = ctx.db.one("SELECT * FROM voice_candidates WHERE id=? AND edition_id=?", (candidate_id, edition_id))
    if not c:
        raise KeyError(candidate_id)
    q = jload(c["quality"], {}) or {}
    q["user_selected"] = True  # explicit choice: a suspected gender mismatch may then be approved
    with ctx.db.tx():
        ctx.db.execute("UPDATE voice_candidates SET selected=0 WHERE edition_id=? AND character_id=?",
                       (edition_id, c["character_id"]))
        ctx.db.update("voice_candidates", {"id": candidate_id}, {"selected": 1, "quality": jdump(q)})


# ======================================================================= S7
def approval_view(ctx: Ctx, edition_id: str) -> dict:
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))
    rows = ordered_rows(ctx, ed)
    out = []
    for r in rows:
        cands = ctx.db.all("SELECT * FROM voice_candidates WHERE edition_id=? AND character_id=? ORDER BY created_at",
                           (edition_id, r["character_id"]))
        for c in cands:
            c["samples"] = ctx.db.all("SELECT * FROM voice_samples WHERE candidate_id=? ORDER BY sample_kind DESC, id",
                                      (c["id"],))
            c["quality"] = jload(c["quality"], {})
        active = ctx.db.one("SELECT * FROM voice_versions WHERE edition_id=? AND character_id=? AND active=1",
                            (edition_id, r["character_id"]))
        ap, basis = auto_prompt(r, ed["target_language"])
        key = voice_key(ctx, ed, r)
        for c in cands:
            c["current"] = c["quality"].get("voice_key") == key
            gc = c["quality"].get("gender_check") or {}
            c["gender_mismatch"] = gc.get("verdict") == "mismatch"
            c["f0_hz"] = gc.get("f0_hz")
        vg = _vg(r)
        ch = r["character"] or {}
        if active:
            ac = next((c for c in cands if c["id"] == active["candidate_id"]), None)
            active = {**active, "stale": bool(ac) and not ac["current"]}
        out.append({**{k: r[k] for k in ("character_id", "name", "source_name", "role", "spoken_chars", "segments")},
                    "profile": r["profile"], "auto_prompt": ap, "prompt_basis": basis,
                    "gender": {**vg, "value": ch.get("gender") or "unknown", "age_value": ch.get("age") or "unknown",
                               "age_source": ch.get("age_source"),
                               "needs_review": not vg.get("builtin") and bool(vg.get("blocked") or vg.get("review")
                                                                               or vg.get("estimated"))},
                    "needs_new_sample": bool(cands) and not any(c["current"] for c in cands),
                    "provisional": bool((r["character"] or {}).get("provisional")),
                    "auto_speaker": (r["character"] or {}).get("origin") == "auto",
                    "traits": [{k: t.get(k) for k in ("id", "category", "quote", "source_segment_id", "origin")}
                               for t in r.get("traits") or []],
                    "candidates": cands, "approved": active,
                    "pending_request": ctx.db.one("SELECT * FROM voice_requests WHERE edition_id=? AND character_id=? "
                                                  "AND status='pending'", (edition_id, r["character_id"]))})
    missing = [r["character_id"] for r in out if not r["approved"] or r["approved"].get("stale")]
    review = [r["character_id"] for r in out if r["gender"]["needs_review"]]
    return {"edition_id": edition_id, "rows": out, "missing_approvals": missing,
            "gender_review": review, "gender_blocked": [r["character_id"] for r in out if r["gender"].get("blocked")],
            "gender_mismatch": [r["character_id"] for r in out if any(c["gender_mismatch"] and c["selected"]
                                                                       for c in r["candidates"])
                                or (r["candidates"] and all(c["gender_mismatch"] for c in r["candidates"]
                                                            if c["current"]) and any(c["current"]
                                                                                    for c in r["candidates"]))],
            "emotion_note": "Qwen3-TTS Base 목소리 복제 합성은 감정/발화방식 지시를 지원하지 않습니다. 감정은 참조 음색 기준으로 "
                            "중립 처리되며, 이는 모델 한계입니다."}


def approve_all(ctx: Ctx, edition_id: str) -> dict:
    """Single global 'save / bulk approve' (§6.2-5). Approves every valid selected candidate."""
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))
    rows = ordered_rows(ctx, ed)
    batch = new_id("ab")
    approved, excluded = [], []
    now = utcnow()
    with ctx.db.tx():
        for r in rows:
            sel = ctx.db.one("SELECT * FROM voice_candidates WHERE edition_id=? AND character_id=? AND selected=1",
                             (edition_id, r["character_id"]))
            active = ctx.db.one("SELECT * FROM voice_versions WHERE edition_id=? AND character_id=? AND active=1",
                                (edition_id, r["character_id"]))
            if not sel:
                if not active:
                    excluded.append({"character_id": r["character_id"], "reason": "no candidate selected"})
                continue
            if not sel["valid"]:
                excluded.append({"character_id": r["character_id"], "reason": sel["invalid_reason"] or "invalid"})
                continue
            sq = jload(sel["quality"], {}) or {}
            if sq.get("voice_key") != voice_key(ctx, ed, r) and not (active and active["candidate_id"] == sel["id"]):
                excluded.append({"character_id": r["character_id"], "reason": "voice_key_stale"})
                continue
            if (sq.get("gender_check") or {}).get("verdict") == "mismatch" and not sq.get("user_selected"):
                excluded.append({"character_id": r["character_id"], "reason": "gender_mismatch_suspected"})
                continue
            if not ctx.files.exists(sel["ref_audio_path"]) or ctx.files.sha256(sel["ref_audio_path"]) != sel["ref_sha256"]:
                excluded.append({"character_id": r["character_id"], "reason": "reference audio missing/changed"})
                continue
            if active and active["candidate_id"] == sel["id"]:
                continue
            ver = int(ctx.db.scalar("SELECT IFNULL(MAX(version),0)+1 FROM voice_versions WHERE edition_id=? AND character_id=?",
                                    (edition_id, r["character_id"])) or 1)
            ctx.db.execute("UPDATE voice_versions SET active=0 WHERE edition_id=? AND character_id=?",
                           (edition_id, r["character_id"]))
            vid = new_id("vv")
            ctx.db.insert("voice_versions", {"id": vid, "edition_id": edition_id, "book_id": ed["book_id"],
                                             "character_id": r["character_id"], "candidate_id": sel["id"], "version": ver,
                                             "ref_audio_path": sel["ref_audio_path"], "ref_text": sel["ref_text"],
                                             "ref_sha256": sel["ref_sha256"], "model": ctx.settings.qwen_tts_model,
                                             "approved_at": now, "active": 1, "approval_batch": batch})
            ctx.db.update("voice_candidates", {"id": sel["id"]}, {"status": "approved"})
            approved.append({"character_id": r["character_id"], "voice_version_id": vid, "version": ver})
        review_event(ctx, book_id=ed["book_id"], edition_id=edition_id, stage="S7", action="bulk_approve",
                     item_type="approval_batch", item_id=batch, after={"approved": approved, "excluded": excluded})
    missing = [r["character_id"] for r in rows if not ctx.db.one(
        "SELECT 1 FROM voice_versions WHERE edition_id=? AND character_id=? AND active=1", (edition_id, r["character_id"]))]
    result = {"batch": batch, "approved": approved, "excluded": excluded, "missing": missing}
    if not missing:
        commit_s7(ctx, edition_id)
        j = J.job_for(ctx, ed["book_id"], edition_id)
        if ed["status"] == "active" and (j is None or j["state"] not in ("paused", "cancelled")):
            J.ensure_job(ctx, ed["book_id"], edition_id, "S8")
        result["s8_queued"] = True
    return result


def current_voice_map(ctx: Ctx, edition_id: str) -> dict[str, dict]:
    return {v["character_id"]: v for v in ctx.db.all("SELECT * FROM voice_versions WHERE edition_id=? AND active=1",
                                                     (edition_id,))}


def _nonce(ed: dict, stage: str) -> int:
    from app.processing.rerun import nonce
    return nonce(ed, stage)


def commit_s7(ctx: Ctx, edition_id: str) -> dict:
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))
    vm = current_voice_map(ctx, edition_id)
    need = {r["character_id"] for r in ordered_rows(ctx, ed)}
    if not need <= set(vm):
        raise GateError(f"voices not approved for {sorted(need - set(vm))}")
    snap = create_snapshot(ctx, book_id=ed["book_id"], edition_id=edition_id, stage="S7",
                           inputs={"S5": ed["s5_snapshot_id"], "voices": {k: v["id"] for k, v in sorted(vm.items()) if k in need}}
                           | ({"rerun": _n} if (_n := _nonce(ed, "S7")) else {}),
                           provider="user_approval")
    _write_voice_artifacts(ctx, ed, snap, "S7")
    return commit_snapshot(ctx, snap["id"], stats={"voices": len(need)})


def s7_step(ctx: Ctx, job: dict) -> StepResult:
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (job["edition_id"],))
    vm = current_voice_map(ctx, ed["id"])
    need = {r["character_id"] for r in ordered_rows(ctx, ed)}
    if need and need <= set(vm):
        cur = get_snapshot(ctx, ed["s7_snapshot_id"])
        want = {k: vm[k]["id"] for k in sorted(need)}
        from app.processing.rerun import nonce
        if not cur or jload(cur["input_snapshot_ids"], {}).get("voices") != want or \
                jload(cur["input_snapshot_ids"], {}).get("S5") != ed["s5_snapshot_id"] or \
                jload(cur["input_snapshot_ids"], {}).get("rerun", 0) != nonce(ed, "S7"):
            commit_s7(ctx, ed["id"])
        return StepResult("stage_done", next_stage="S8", detail="필요한 음성 모두 승인됨")
    return StepResult("review", waiting_reason="waiting_voice_approval",
                      detail=f"캐릭터 음성 {len(need - set(vm))}개 승인 대기 (일괄 승인 버튼 한 번)")


def _write_voice_artifacts(ctx: Ctx, ed: dict, snap: dict, stage: str) -> None:
    from app.processing.s1_preprocess import write_csv
    from app.processing.snapshots import register_artifact
    out = f"{ctx.files.edition_dir(ed['book_id'], ed['id'])}/manifests/{snap['id']}"
    if stage == "S6":
        cands = ctx.db.all("SELECT * FROM voice_candidates WHERE edition_id=? ORDER BY character_id, created_at", (ed["id"],))
        for c in cands:
            c["samples"] = ctx.db.all("SELECT * FROM voice_samples WHERE candidate_id=?", (c["id"],))
        data = {"candidates": cands}
        rows = [{k: c[k] for k in ("id", "character_id", "valid", "invalid_reason", "ref_text", "prompt", "model",
                                   "seed", "duration_ms", "sample_rate", "status")} for c in cands]
        cols = ["id", "character_id", "valid", "invalid_reason", "ref_text", "prompt", "model", "seed", "duration_ms",
                "sample_rate", "status"]
    else:
        vs = ctx.db.all("SELECT * FROM voice_versions WHERE edition_id=? ORDER BY character_id, version", (ed["id"],))
        data = {"voice_versions": vs}
        rows = vs
        cols = ["id", "character_id", "version", "candidate_id", "ref_text", "ref_sha256", "approved_at", "active",
                "approval_batch"]
    sha, size = ctx.files.atomic_write_json(f"{out}/{stage.lower()}_voices.json", data)
    sha2, size2 = ctx.files.atomic_write_text(f"{out}/{stage.lower()}_voices.csv", write_csv(rows, cols))
    manifest = {"book_id": ed["book_id"], "edition_id": ed["id"], "stage": stage, "snapshot_id": snap["id"],
                "input_snapshot_ids": jload(snap["input_snapshot_ids"], {}),
                "files": [{"path": f"{stage.lower()}_voices.json", "sha256": sha, "size": size},
                          {"path": f"{stage.lower()}_voices.csv", "sha256": sha2, "size": size2}]}
    msha, msize = ctx.files.atomic_write_json(f"{out}/manifest.json", manifest)
    for p, s, z, k in ((f"{out}/{stage.lower()}_voices.json", sha, size, "voices_json"),
                       (f"{out}/{stage.lower()}_voices.csv", sha2, size2, "voices_csv"),
                       (f"{out}/manifest.json", msha, msize, "manifest")):
        register_artifact(ctx, book_id=ed["book_id"], edition_id=ed["id"], stage=stage, rel_path=p, kind=k,
                          sha256=s, size=z, snapshot_id=snap["id"])
