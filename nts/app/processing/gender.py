"""Character gender / age estimate (reported issue: "누가 봐도 남자인데 여자 목소리가 나온다").

VoiceDesign picks a random voice when the instruction names no gender, so every speaker that gets a designed voice
needs a gender. Sources, strongest first:

* user        – chosen in S3 / S6; never overwritten by any estimate
* rule        – deterministic cues (no AI call): person nouns and titles in the name, aliases, descriptions and
                description evidence ("사내", "소년", "40대 남성", "노파", "원명선사"), '그녀' / a person noun as the
                subject of the narration that attributes the character's lines, an address term used as an alias
                ("오라버니" → the character is male). An address term the character USES in its own lines says
                something about the speaker ("오라버니!" → the speaker is female), never about the addressee.
* model / ai  – S2 chunk answers (new characters / character_updates), the whole-book consolidation and the S3
                button (one small request for the characters still unknown), each with confidence and a quote.

`decide` combines them: agreeing sources raise the confidence, disagreeing ones (rule vs model/AI, both ≥ 0.5) set
`gender_review` ("확인 필요"). An estimate ≥ SET_MIN becomes `characters.gender`; a weaker one is kept as `guess`
(VoiceDesign uses it, marked "추정 성별"); with no cue at all S6 blocks the voice until the user picks one.
Every cue is also stored as a character_traits row (category age_gender, origin rule, dedupe key "gcue:…") with its
source segment when there is one – those rows are evidence for the reviewer, not VoiceDesign text (excluded from
the prompt and the voice key; the gender itself is in the key).
"""
from __future__ import annotations

import re

from app.context import Ctx
from app.domain.model import NARRATOR_ID, SPEECH_KINDS, SYSTEM_ID, UNKNOWN_ID
from app.storage.db import jdump, jload, utcnow
from app.storage.files import stable_hash

GENDERS = ["male", "female", "mixed", "unknown"]
AGES = ["child", "teen", "young_adult", "adult", "middle_aged", "elderly", "unknown"]
SET_MIN = 0.5          # an estimate at/above this becomes characters.gender
REVIEW_GAP = 0.25      # two genders closer than this → conflict
MODEL_DEFAULT_CONF = 0.7
GCUE = "gcue:"         # dedupe-key prefix of gender-cue trait rows

S, M, W = 0.9, 0.65, 0.45   # strong / medium / weak cue confidence
# Korean person nouns and titles → (gender, confidence, age)
KO_CUES: dict[str, tuple[str, float, str | None]] = {
    # male, strong
    "사내": ("male", S, "adult"), "남자": ("male", S, None), "남성": ("male", S, None), "사나이": ("male", S, "adult"),
    "소년": ("male", S, "teen"), "청년": ("male", S, "young_adult"), "공자": ("male", S, "young_adult"),
    "도령": ("male", S, "young_adult"), "아저씨": ("male", S, "middle_aged"), "할아버지": ("male", S, "elderly"),
    "장정": ("male", S, "young_adult"), "노승": ("male", S, "elderly"), "노도사": ("male", S, "elderly"),
    "총각": ("male", S, "young_adult"), "대장부": ("male", S, "adult"), "영감": ("male", 0.8, "elderly"),
    "사내놈": ("male", S, "adult"), "아버지": ("male", 0.8, "middle_aged"), "부친": ("male", 0.8, "middle_aged"),
    "노야": ("male", 0.8, "elderly"), "왕자": ("male", S, "young_adult"), "황제": ("male", 0.8, None),
    # male, medium (wuxia: an old man / a monk or Taoist master is male in almost every case)
    "노인": ("male", M, "elderly"), "노인네": ("male", M, "elderly"), "선사": ("male", M, "elderly"),
    "스님": ("male", M, None), "대사": ("male", M, "elderly"), "도사": ("male", M, None), "진인": ("male", M, "elderly"),
    "수도사": ("male", M, None), "승려": ("male", M, None), "화상": ("male", M, None), "도인": ("male", M, None),
    "장로": ("male", M, "elderly"), "노선배": ("male", M, "elderly"),
    # female, strong
    "여자": ("female", S, None), "여인": ("female", S, "adult"), "여성": ("female", S, None),
    "소녀": ("female", S, "teen"), "낭자": ("female", S, "young_adult"), "아가씨": ("female", S, "young_adult"),
    "부인": ("female", S, "adult"), "노파": ("female", S, "elderly"), "할멈": ("female", S, "elderly"),
    "할머니": ("female", S, "elderly"), "비구니": ("female", S, None), "처녀": ("female", S, "young_adult"),
    "아주머니": ("female", S, "middle_aged"), "아낙": ("female", S, "adult"), "여협": ("female", S, "young_adult"),
    "여승": ("female", S, None), "소저": ("female", S, "young_adult"), "공주": ("female", S, "young_adult"),
    "어머니": ("female", 0.8, "middle_aged"), "모친": ("female", 0.8, "middle_aged"), "계집": ("female", S, None),
    "여왕": ("female", S, None), "황후": ("female", S, None), "마님": ("female", 0.8, "adult"),
    # age only
    "아이": (None, 0, "child"), "꼬마": (None, 0, "child"), "어린아이": (None, 0, "child"),
    "중년인": (None, 0, "middle_aged"), "중년": (None, 0, "middle_aged"),
}
# titles that also count as a suffix of a name ("원명선사", "흑의노인", "무명사내")
NAME_SUFFIX_OK = {k for k, v in KO_CUES.items() if len(k) >= 2}
# address terms: as an ALIAS (how others call the character) → the character's gender;
# USED in the character's own lines → the speaker's gender (weak)
ADDRESS_OF_ADDRESSEE = {"오라버니": "male", "오빠": "male", "형님": "male", "사형": "male", "아우": "male",
                        "누님": "female", "누나": "female", "언니": "female", "사저": "female", "사매": "female"}
SPEAKER_BY_ADDRESS = {"오라버니": "female", "누님": "male"}
EN_CUES: list[tuple[str, str, float, str | None]] = [
    ("old man", "male", S, "elderly"), ("old woman", "female", S, "elderly"), ("man", "male", S, "adult"),
    ("woman", "female", S, "adult"), ("male", "male", S, None), ("female", "female", S, None),
    ("boy", "male", S, "teen"), ("girl", "female", S, "teen"), ("gentleman", "male", S, "adult"),
    ("lady", "female", 0.8, "adult"), ("monk", "male", M, None), ("nun", "female", S, None),
    ("father", "male", 0.8, None), ("mother", "female", 0.8, None), ("wife", "female", S, None),
    ("husband", "male", S, None), ("he", "male", 0.6, None), ("his", "male", 0.6, None), ("him", "male", 0.6, None),
    ("she", "female", 0.6, None), ("her", "female", 0.6, None), ("young master", "male", S, "young_adult"),
]
_EN_RX = [(re.compile(rf"\b{re.escape(w)}\b", re.I), g, c, a) for w, g, c, a in EN_CUES]
_PARTICLES = sorted(["에게서", "에게", "한테", "께서", "으로", "이다", "이며", "이고", "였다", "이었다", "처럼", "같은", "들은",
                     "들이", "들", "은", "는", "이", "가", "을", "를", "의", "와", "과", "도", "로", "만", "님", "야", "여"],
                    key=len, reverse=True)
_DECADE_RX = re.compile(r"(\d{1,2}0|십|이십|삼십|사십|오십|육십|칠십|팔십|구십)\s?대(?:\s?(?:초반|중반|후반))?(?:의)?\s?(남성|남자|여성|여자|사내|여인)?")
_KO_DECADE = {"십": 10, "이십": 20, "삼십": 30, "사십": 40, "오십": 50, "육십": 60, "칠십": 70, "팔십": 80, "구십": 90}
_SHE = re.compile(r"그녀(?:가|는|의|도|를|에게|와|만|는|\s)")
_HE = re.compile(r"(?<![가-힣])그(?:가|는|의)\s")
_SUBJ = re.compile(r"([가-힣]+)(?:은|는|이|가|께서)\s")


def _decade_age(n: int) -> str:
    return "teen" if n <= 10 else "young_adult" if n <= 20 else "adult" if n <= 30 else "middle_aged" if n <= 50 \
        else "elderly"


def _tokens(text: str) -> list[str]:
    return [t for t in re.split(r"[^가-힣A-Za-z0-9]+", text or "") if t]


def _strip(tok: str) -> str:
    for p in _PARTICLES:
        if tok.endswith(p) and len(tok) > len(p):
            return tok[: -len(p)]
    return tok


def _token_cue(tok: str, *, suffix: bool) -> tuple[str, tuple] | None:
    for t in dict.fromkeys((tok, _strip(tok))):
        if t in KO_CUES:
            return t, KO_CUES[t]
    if suffix:
        for t in dict.fromkeys((tok, _strip(tok))):
            for cue in sorted(NAME_SUFFIX_OK, key=len, reverse=True):
                if len(t) > len(cue) and t.endswith(cue):
                    return cue, KO_CUES[cue]
    return None


def text_cues(text: str, *, source: str, suffix: bool = False, head: bool = True) -> list[dict]:
    """Cues in one label / description. `head`: with both genders in the text, keep the cues of the first clause
    that has any and in it the LAST one (Korean head noun: "소녀를 쫓는 사내" → 사내)."""
    if not text:
        return []
    out: list[dict] = []
    clauses = [c for c in re.split(r"[,.;·/()\[\]]|\s-\s", text) if c.strip()] if head else [text]
    for cl in clauses:
        found = []
        for m in _DECADE_RX.finditer(cl):
            n = int(m.group(1)) if m.group(1).isdigit() else _KO_DECADE.get(m.group(1), 0)
            g = {"남성": "male", "남자": "male", "사내": "male", "여성": "female", "여자": "female",
                 "여인": "female"}.get(m.group(2) or "")
            found.append({"gender": g, "confidence": S if g else 0, "age": _decade_age(n) if n else None,
                          "cue": m.group(0).strip(), "pos": m.start(), "decade": True})
        pos = 0
        for tok in _tokens(cl):
            i = cl.find(tok, pos)
            pos = max(pos, i + len(tok))
            hit = _token_cue(tok, suffix=suffix)
            if hit:
                cue, (g, c, a) = hit
                found.append({"gender": g, "confidence": c, "age": a, "cue": cue, "pos": i})
        for rx, g, c, a in _EN_RX:
            for m in rx.finditer(cl):
                found.append({"gender": g, "confidence": c, "age": a, "cue": m.group(0), "pos": m.start()})
        if not found:
            continue
        found.sort(key=lambda f: f["pos"])
        genders = {f["gender"] for f in found if f["gender"]}
        if head and len(genders) > 1:
            last = [f for f in found if f["gender"]][-1]
            found = [f for f in found if f["gender"] in (None, last["gender"])]
        for f in found:
            f.pop("pos", None)
            out.append({**f, "source": source, "quote": text[:120]})
        if head and genders:
            break
    return out


# ---------------------------------------------------------------- cue collection
def _lines(ctx: Ctx, book: dict, cid: str, limit: int = 60) -> list[dict]:
    s2 = book.get("s2_snapshot_id") or book.get("s2_draft_id")
    s1 = book.get("s1_snapshot_id")
    if not s2 or not s1:
        return []
    return ctx.db.all("SELECT s.segment_id, s.sequence, s.preprocessed_text, a.evidence_segment_ids FROM source_annotations a "
                      "JOIN segments s ON s.snapshot_id=? AND s.segment_id=a.segment_id WHERE a.snapshot_id=? AND "
                      "a.speaker_id=? AND a.kind IN ('dialogue','thought') ORDER BY s.sequence LIMIT ?",
                      (s1, s2, cid, limit))


def narration_cues(ctx: Ctx, book: dict, c: dict, other_names: list[str]) -> list[dict]:
    """'그녀' / '그' / a person noun as the subject of the narration that attributes this character's lines (the
    cited evidence segment and the narration right before/after). Narration naming another character is skipped
    (it may be about them). An address term in the character's own lines is a weak cue about the speaker."""
    s1 = book.get("s1_snapshot_id")
    out: list[dict] = []
    seen: set[str] = set()
    names = [n for n in other_names if n and len(n) >= 2]
    from app.processing import attribution
    for ln in _lines(ctx, book, c["id"]):
        for term, g in SPEAKER_BY_ADDRESS.items():
            if term in (ln["preprocessed_text"] or ""):
                out.append({"gender": g, "confidence": W, "age": None, "cue": term, "source": "own_line_address",
                            "quote": ln["preprocessed_text"][:120], "segment_id": ln["segment_id"]})
        ids = [e for e in (jload(ln["evidence_segment_ids"], []) or [])[:2]]
        near = ctx.db.all("SELECT segment_id, preprocessed_text, possible_kind FROM segments WHERE snapshot_id=? AND "
                          "sequence IN (?, ?)", (s1, ln["sequence"] - 1, ln["sequence"] + 1))
        cand = {r["segment_id"]: r["preprocessed_text"] for r in near if r["possible_kind"] not in ("dialogue", "thought")}
        for e in ids:
            if e not in cand:
                r = ctx.db.one("SELECT preprocessed_text FROM segments WHERE snapshot_id=? AND segment_id=?", (s1, e))
                if r:
                    cand[e] = r["preprocessed_text"]
        for sid, tx in cand.items():
            if sid in seen or not tx or any(n in tx for n in names):
                continue
            seen.add(sid)
            if _SHE.search(tx + " "):
                out.append({"gender": "female", "confidence": 0.6, "age": None, "cue": "그녀", "source": "pronoun",
                            "quote": tx[:120], "segment_id": sid})
                continue
            m = _SUBJ.search(tx)
            if m and attribution.SPEECH_VERB.search(tx):
                hit = _token_cue(m.group(1), suffix=True)
                if hit and hit[1][0]:
                    cue, (g, conf, a) = hit
                    out.append({"gender": g, "confidence": min(conf, 0.7), "age": a, "cue": cue,
                                "source": "attribution", "quote": tx[:120], "segment_id": sid})
                    continue
            if _HE.search(tx) and attribution.SPEECH_VERB.search(tx):
                out.append({"gender": "male", "confidence": W, "age": None, "cue": "그", "source": "pronoun",
                            "quote": tx[:120], "segment_id": sid})
    return out


def rule_cues(ctx: Ctx | None, book: dict | None, c: dict, aliases: list[str], traits: list[dict],
              other_names: list[str] | None = None) -> list[dict]:
    cues = text_cues(c.get("name") or "", source="name", suffix=True)
    for a in aliases or []:
        if a in ADDRESS_OF_ADDRESSEE:
            cues.append({"gender": ADDRESS_OF_ADDRESSEE[a], "confidence": 0.6, "age": None, "cue": a,
                         "source": "alias_address", "quote": a})
        else:
            cues += text_cues(a, source="alias", suffix=True)
    for k in ("description_ko", "description"):
        cues += text_cues(c.get(k) or "", source=k)
    for t in traits or []:
        if (t.get("dedupe_key") or "").startswith(GCUE) or t.get("status", "active") != "active":
            continue
        for f in text_cues(t.get("quote") or "", source="trait"):
            f["confidence"] = min(f["confidence"], max(0.5, min(0.8, t.get("confidence") or 0.6)))
            f["segment_id"] = t.get("source_segment_id")
            cues.append(f)
    if (c.get("entity_type") or "") == "group" and not any(f["gender"] for f in cues):
        cues.append({"gender": "mixed", "confidence": 0.6, "age": None, "cue": "집단", "source": "entity_type",
                     "quote": c.get("name") or ""})
    if ctx is not None and book is not None:
        cues += narration_cues(ctx, book, c, other_names or [])
    return cues


def combine(cues: list[dict]) -> dict:
    """Per-gender score = strongest cue + 0.05 per further independent source (max 0.95). Two genders within
    REVIEW_GAP → conflict (the weaker one lowers the confidence)."""
    score: dict[str, float] = {}
    srcs: dict[str, set] = {}
    for f in cues:
        g = f.get("gender")
        if not g:
            continue
        score[g] = max(score.get(g, 0.0), f["confidence"])
        srcs.setdefault(g, set()).add((f["source"], f.get("segment_id"), f["cue"]))
    for g in score:
        score[g] = min(0.95, score[g] + 0.05 * (len(srcs[g]) - 1))
    ages = [f for f in cues if f.get("age")]
    age = None
    if ages:
        best_age = max(ages, key=lambda f: (bool(f.get("decade")), f["source"] in ("name", "alias"),
                                             f["confidence"] or 0.6))
        age = best_age["age"]
    if not score:
        return {"gender": None, "confidence": 0.0, "conflict": False, "age": age, "scores": {}}
    order = sorted(score.items(), key=lambda x: -x[1])
    g, conf = order[0]
    conflict = len(order) > 1 and order[1][1] >= SET_MIN and conf - order[1][1] < REVIEW_GAP
    if len(order) > 1:
        conf = max(0.0, conf - order[1][1] * 0.5)
    return {"gender": g, "confidence": round(conf, 3), "conflict": conflict, "age": age,
            "scores": {k: round(v, 3) for k, v in order}}


# ---------------------------------------------------------------- decision
def _norm_gender(v) -> str | None:
    v = str(v or "").strip().lower()
    v = {"m": "male", "man": "male", "f": "female", "woman": "female", "group": "mixed", "both": "mixed",
         "남": "male", "남성": "male", "여": "female", "여성": "female"}.get(v, v)
    return v if v in GENDERS else None


def _norm_age(v) -> str | None:
    v = str(v or "").strip().lower().replace(" ", "_").replace("-", "_")
    v = {"old": "elderly", "senior": "elderly", "kid": "child", "young": "young_adult", "middle": "middle_aged",
         "teenager": "teen"}.get(v, v)
    return v if v in AGES else None


def decide(c: dict, basis: dict) -> dict:
    """Final values from the stored components (user > agreeing sources > strongest)."""
    out = {"gender": c.get("gender") or "unknown", "gender_source": c.get("gender_source"),
           "gender_confidence": c.get("gender_confidence"), "gender_review": 0, "age": c.get("age") or "unknown",
           "age_source": c.get("age_source")}
    basis = dict(basis or {})
    basis.pop("guess", None)
    if c.get("gender_source") == "user":
        out["gender_confidence"] = 1.0
        return {**out, "basis": basis}
    cands = []
    for src in ("rule", "model", "ai"):
        b = basis.get(src) or {}
        g = _norm_gender(b.get("gender"))
        if g and g != "unknown":
            cands.append((src, g, float(b.get("confidence") or 0)))
    known = [x for x in cands if x[2] >= SET_MIN]
    genders = {x[1] for x in known}
    conflict = len(genders) > 1 or bool((basis.get("rule") or {}).get("conflict"))
    if known:
        best = max(known, key=lambda x: x[2])
        agree = [x for x in known if x[1] == best[1]]
        conf = min(0.97, best[2] + 0.05 * (len(agree) - 1))
        if len(genders) > 1:
            conf = max(0.3, conf - max(x[2] for x in known if x[1] != best[1]) * 0.5)
        out.update(gender=best[1], gender_source=best[0], gender_confidence=round(conf, 3),
                   gender_review=1 if conflict else 0)
    else:
        weak = max(cands, key=lambda x: x[2]) if cands else None
        out.update(gender="unknown", gender_source=None, gender_confidence=round(weak[2], 3) if weak else 0.0,
                   gender_review=1)
        if weak:
            basis["guess"] = {"gender": weak[1], "confidence": weak[2], "source": weak[0]}
    basis["conflict"] = conflict
    if c.get("age_source") != "user":
        a = None
        for src in ("ai", "model", "rule"):
            v = _norm_age((basis.get(src) or {}).get("age"))
            if v and v != "unknown":
                a = (src, v)
                break
        if a and (out["age"] in (None, "", "unknown") or out["age_source"] in (None, "rule", "model", "ai")):
            out["age"], out["age_source"] = a[1], a[0]
    return {**out, "basis": basis}


def _basis(c: dict) -> dict:
    """Stored components; a value S2 wrote straight into the row (before v11, or a new character) is the model's."""
    b = jload(c.get("gender_basis"), {}) or {}
    if "model" not in b:
        g, a = _norm_gender(c.get("gender")), _norm_age(c.get("age"))
        mg = g if g not in (None, "unknown") and c.get("gender_source") in (None, "model") else None
        ma = a if a not in (None, "unknown") and c.get("age_source") in (None, "model") else None
        if mg or ma:
            b["model"] = {"gender": mg or "unknown", "confidence": MODEL_DEFAULT_CONF if mg else 0.0, "age": ma}
    return b


def _save(ctx: Ctx, book_id: str, c: dict, d: dict) -> bool:
    vals = {"gender": d["gender"], "gender_source": d["gender_source"], "gender_confidence": d["gender_confidence"],
            "gender_review": d["gender_review"], "gender_basis": jdump(d["basis"]), "age": d["age"],
            "age_source": d["age_source"]}
    changed = {k: v for k, v in vals.items() if c.get(k) != v}
    if not changed:
        return False
    changed["updated_at"] = utcnow()
    with ctx.db.tx():
        ctx.db.update("characters", {"book_id": book_id, "id": c["id"]}, changed)
    return "gender" in changed


def _store_cue_traits(ctx: Ctx, book_id: str, cid: str, cues: list[dict]) -> None:
    from app.processing.traits import add_trait
    for f in cues:
        if not f.get("gender") or f["source"] == "trait":  # a trait cue is already stored as its own trait row
            continue
        quote = f["quote"] if f.get("segment_id") else f"{f['quote']}"
        note = f"gender cue: {f['gender']} ({f['source']}: {f['cue']})"
        add_trait(ctx, book_id, character_id=cid, category="age_gender", quote=quote, origin="rule",
                  source_segment_id=f.get("segment_id"), confidence=f["confidence"], note_en=note,
                  dedupe=GCUE + stable_hash([cid, f["source"], f["cue"], f.get("segment_id") or "", f["gender"]]))


def _chars(ctx: Ctx, book_id: str) -> list[dict]:
    return ctx.db.all("SELECT * FROM characters WHERE book_id=? AND merged_into IS NULL AND role='character' "
                      "AND archived_at IS NULL ORDER BY id",
                      (book_id,))


def estimate_rules(ctx: Ctx, book_id: str, *, only_missing: bool = False) -> dict:
    """Deterministic estimate for every character (no AI call). `only_missing`: characters never estimated."""
    from app.processing.traits import traits_by_character
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    chars = _chars(ctx, book_id)
    al: dict[str, list] = {}
    for a in ctx.db.all("SELECT character_id, alias FROM character_aliases WHERE book_id=?", (book_id,)):
        al.setdefault(a["character_id"], []).append(a["alias"])
    tr = traits_by_character(ctx, book_id)
    names = {c["id"]: [c["name"], *al.get(c["id"], [])] for c in chars}
    res = {"characters": 0, "set": 0, "changed": 0, "review": 0, "unknown": 0}
    for c in chars:
        b = _basis(c)
        if only_missing and "rule" in b:
            continue
        res["characters"] += 1
        others = [n for k, ns in names.items() if k != c["id"] for n in ns if not _is_generic(n)]
        cues = rule_cues(ctx, book, c, al.get(c["id"], []), tr.get(c["id"], []), others)
        r = combine(cues)
        b["rule"] = {"gender": r["gender"], "confidence": r["confidence"], "conflict": r["conflict"], "age": r["age"],
                     "cues": [{k: f.get(k) for k in ("gender", "confidence", "cue", "source", "quote", "segment_id")}
                              for f in cues if f.get("gender")][:8]}
        b["estimated_at"] = utcnow()
        if c.get("gender_source") != "user":
            _store_cue_traits(ctx, book_id, c["id"], cues)
        d = decide(c, b)
        if _save(ctx, book_id, c, d):
            res["changed"] += 1
        res["set"] += 1 if d["gender"] not in ("unknown", None) else 0
        res["review"] += d["gender_review"]
        res["unknown"] += 1 if d["gender"] in ("unknown", None) else 0
    if res["characters"]:
        ctx.log.app("gender_estimated", book_id=book_id, stage_id="S3", message="rule-based gender/age estimate",
                    counts=res)
    return res


def _is_generic(n: str) -> bool:
    """Descriptive labels ("사내", "노인") are not names: narration mentioning them is not about another person."""
    return not n or bool(_token_cue(n, suffix=False)) or n.startswith("이름 없는")


def record_source(ctx: Ctx, book_id: str, cid: str, src: str, gender, age=None, confidence=None, quote=None,
                  segment_id=None, reason=None) -> bool:
    """Store a model/AI estimate (S2 chunk answer, consolidation, S3 button) and re-decide."""
    c = ctx.db.one("SELECT * FROM characters WHERE book_id=? AND id=?", (book_id, cid))
    g = _norm_gender(gender)
    if not c or (g is None and _norm_age(age) is None):
        return False
    try:
        conf = max(0.0, min(1.0, float(confidence))) if confidence is not None else MODEL_DEFAULT_CONF
    except (TypeError, ValueError):
        conf = MODEL_DEFAULT_CONF
    b = _basis(c)
    b[src] = {"gender": g or "unknown", "confidence": conf if g not in (None, "unknown") else 0.0,
              "age": _norm_age(age), "quote": (str(quote)[:160] if quote else None), "segment_id": segment_id,
              "reason": (str(reason)[:200] if reason else None)}
    if quote and segment_id and c.get("gender_source") != "user" and g not in (None, "unknown"):
        from app.processing.traits import add_trait
        add_trait(ctx, book_id, character_id=cid, category="age_gender", quote=str(quote)[:120], origin="model",
                  source_segment_id=segment_id, confidence=conf, note_en=f"gender cue: {g} ({src})",
                  dedupe=GCUE + stable_hash([cid, src, quote, segment_id]))
    d = decide(c, b)
    return _save(ctx, book_id, c, d)


def set_user(ctx: Ctx, book_id: str, cid: str, *, gender=None, age=None) -> dict:
    """The user's choice: source 'user', confidence 1, review cleared. Never overwritten afterwards."""
    from app.processing.snapshots import review_event
    c = ctx.db.one("SELECT * FROM characters WHERE book_id=? AND id=?", (book_id, cid))
    if not c:
        raise KeyError(cid)
    vals: dict = {}
    if gender is not None:
        g = _norm_gender(gender)
        if not g:
            raise ValueError("invalid gender")
        vals |= {"gender": g, "gender_source": "user", "gender_confidence": 1.0, "gender_review": 0}
    if age is not None:
        a = _norm_age(age)
        if not a:
            raise ValueError("invalid age")
        vals |= {"age": a, "age_source": "user"}
    if not vals:
        return c
    vals["manual"] = 1
    vals["updated_at"] = utcnow()
    with ctx.db.tx():
        ctx.db.update("characters", {"book_id": book_id, "id": cid}, vals)
        review_event(ctx, book_id=book_id, stage="S3", action="set_gender", item_type="character", item_id=cid,
                     before={k: c.get(k) for k in ("gender", "age", "gender_source")},
                     after={k: vals[k] for k in ("gender", "age", "gender_source") if k in vals})
    return ctx.db.one("SELECT * FROM characters WHERE book_id=? AND id=?", (book_id, cid))


# ---------------------------------------------------------------- AI (S3 button)
def ai_entries(ctx: Ctx, book_id: str) -> list[dict]:
    """Characters still without a gender (not user-decided) with their evidence, for one small AI request."""
    from app.processing.s2_consolidate import evidence_summaries
    from app.processing.traits import traits_by_character
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    sid = book["s2_snapshot_id"] or book["s2_draft_id"]
    todo = {c["id"]: c for c in _chars(ctx, book_id)
            if c.get("gender_source") != "user" and (c.get("gender") or "unknown") == "unknown"}
    if not todo:
        return []
    summ = {s["id"]: s for s in evidence_summaries(ctx, book, {"id": sid})} if sid else {}
    tr = traits_by_character(ctx, book_id)
    out = []
    for cid, c in todo.items():
        s = summ.get(cid, {})
        out.append({"id": cid, "name": c["name"], "aliases": s.get("aliases", [])[:8],
                    "description": (c.get("description") or "")[:200],
                    "description_ko": (c.get("description_ko") or "")[:200],
                    "sample_lines": s.get("sample_lines", []), "attribution_narration": s.get("attribution_narration", []),
                    "traits": [t["quote"] for t in tr.get(cid, []) if not (t.get("dedupe_key") or "").startswith(GCUE)][:6]})
    return out


def apply_ai(ctx: Ctx, book_id: str, answers: list[dict], entries: list[dict]) -> int:
    """AI answers → `ai` component; a quote not found in the evidence that was sent caps the confidence at 0.5."""
    ev = {e["id"]: " ".join([e.get("name") or "", e.get("description") or "", e.get("description_ko") or "",
                             *e.get("aliases", []), *e.get("sample_lines", []), *e.get("attribution_narration", []),
                             *e.get("traits", [])]) for e in entries}
    n = 0
    for a in answers:
        cid = a.get("id")
        if cid not in ev:
            continue
        q = str(a.get("quote") or "").strip()
        conf = a.get("confidence")
        try:
            conf = float(conf) if conf is not None else 0.6
        except (TypeError, ValueError):
            conf = 0.6
        if not q or q not in ev[cid]:
            conf = min(conf, 0.5)
        if record_source(ctx, book_id, cid, "ai", a.get("gender"), a.get("age"), conf, q or None,
                         reason=a.get("reason")):
            n += 1
    return n


def estimate_book(ctx: Ctx, book_id: str, provider=None, *, batch: int = 40) -> dict:
    """S3 [성별·연령 다시 추정]: rules first (no call), then one small AI request for those still unknown."""
    from app.providers.base import RequestTooLarge
    res = {"rules": estimate_rules(ctx, book_id), "ai_requested": 0, "ai_set": 0, "requests": 0}
    entries = ai_entries(ctx, book_id)
    res["ai_requested"] = len(entries)
    if entries and provider is not None:
        book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
        context = {"language": book["source_language"], "book_id": book_id,
                   "snapshot_id": book["s2_snapshot_id"] or book["s2_draft_id"]}

        def ask(es: list[dict]) -> list[dict]:
            res["requests"] += 1
            try:
                return provider.estimate_gender(es, context)
            except RequestTooLarge:
                if len(es) == 1:
                    return []
                h = len(es) // 2
                return ask(es[:h]) + ask(es[h:])
        for i in range(0, len(entries), batch):
            part = entries[i:i + batch]
            res["ai_set"] += apply_ai(ctx, book_id, ask(part), part)
    res.update(summary(ctx, book_id))
    ctx.log.app("gender_estimate_button", book_id=book_id, stage_id="S3", message="gender/age re-estimate",
                counts={k: v for k, v in res.items() if k != "rules"})
    return res


def summary(ctx: Ctx, book_id: str) -> dict:
    rows = _chars(ctx, book_id)
    unknown = [c["id"] for c in rows if (c.get("gender") or "unknown") == "unknown"]
    review = [c["id"] for c in rows if c.get("gender_review")]
    return {"unknown": len(unknown), "needs_review": len(set(review) | set(unknown)), "unknown_ids": unknown}


# ---------------------------------------------------------------- S6 view
def voice_gender(c: dict) -> dict:
    """What VoiceDesign uses: a decided gender, else a weak guess ('추정 성별'), else blocked ('성별 확인 필요')."""
    cid = c.get("id")
    if cid in (NARRATOR_ID, SYSTEM_ID, UNKNOWN_ID) or (c.get("role") or "character") != "character":
        return {"gender": None, "blocked": False, "estimated": False, "review": False, "builtin": True}
    b = jload(c.get("gender_basis"), {}) or {}
    g = _norm_gender(c.get("gender"))
    age = _norm_age(c.get("age"))
    out = {"gender": None, "age": age if age != "unknown" else None, "source": c.get("gender_source"),
           "confidence": c.get("gender_confidence"), "review": bool(c.get("gender_review")), "estimated": False,
           "blocked": False, "builtin": False,
           "cues": ((b.get("rule") or {}).get("cues") or [])[:6], "conflict": bool(b.get("conflict")),
           "model": b.get("model"), "ai": b.get("ai"), "rule": {k: v for k, v in (b.get("rule") or {}).items()
                                                                if k != "cues"} or None}
    if g and g != "unknown":
        out["gender"] = g
        out["estimated"] = c.get("gender_source") != "user" and (c.get("gender_confidence") or MODEL_DEFAULT_CONF) < 0.6
        return out
    guess = b.get("guess") or {}
    if _norm_gender(guess.get("gender")) not in (None, "unknown"):
        out.update(gender=guess["gender"], estimated=True, review=True, confidence=guess.get("confidence"),
                   source=guess.get("source"))
        return out
    out.update(blocked=True, review=True)
    return out


def needs_gender_review(c: dict) -> bool:
    v = voice_gender(c)
    return not v["builtin"] and (v["blocked"] or v["review"] or v["estimated"])


SPEECH = SPEECH_KINDS
