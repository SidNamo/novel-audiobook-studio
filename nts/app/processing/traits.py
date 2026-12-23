"""Character description evidence ("traits") – what the text says about a character, named or not (§4.1, §6.2).

An unnamed extra ("흑의를 입은 사내", "포위한 백여 명") still needs its own voice. S2 therefore keeps the passages
that describe each entity, structured as

    category ∈ CATEGORIES      appearance/clothing, voice/manner of speech, age/gender cue, personality, status
    quote                      a short verbatim excerpt of the source text (never paraphrased)
    source_segment_id          where it is (S1 segment)
    confidence, origin         model (same S2 request, no extra call) | rule (deterministic) | user

Model items are only kept when the quote really occurs in the cited segment. Rules add voice descriptions
("걸걸한 목소리로", "나직이 중얼거렸다"), clothing ("흑의를 입은 사내"), decade/age nouns ("30대 사내", "노인이 말했다").
A rule item is attached to the grammatical subject of its narration, to the speaker of the quote the narration
attributes, or to the entity whose name/alias it contains; otherwise it stays unattached with its scene id and is
given to a scene-level unnamed speaker created in S3 (see s3_review.auto_assign).

User items are never overwritten or recreated by a later collection: edits switch origin to 'user', deletions are
soft (status 'deleted') and every automatic insert is INSERT OR IGNORE on a stable dedupe key. Merging entities
moves their traits. S6 builds the VoiceDesign prompt from these items (voice > age/gender > personality/looks).
"""
from __future__ import annotations

import re

from app.context import Ctx
from app.domain.model import NARRATOR_ID, SPEECH_KINDS, SYSTEM_ID, UNKNOWN_ID
from app.processing import attribution
from app.storage.db import jload, new_id, utcnow
from app.storage.files import stable_hash

CATEGORIES = ["voice", "age_gender", "personality", "appearance", "status"]
PROMPT_ORDER = ["voice", "age_gender", "personality", "appearance", "status"]  # §6.2 priority for VoiceDesign
ORIGINS = ["model", "rule", "user"]
MAX_QUOTE = 120
MAX_PER_CHARACTER_PROMPT = 8

_CAT_ALIASES = {"clothing": "appearance", "looks": "appearance", "outfit": "appearance", "physical": "appearance",
                "speech": "voice", "speech_style": "voice", "tone": "voice", "manner_of_speech": "voice",
                "age": "age_gender", "gender": "age_gender", "sex": "age_gender", "personality_attitude": "personality",
                "attitude": "personality", "behavior": "personality", "role": "status", "affiliation": "status",
                "title": "status", "rank": "status", "occupation": "status"}


def normalize_category(v) -> str | None:
    v = str(v or "").strip().lower().replace(" ", "_").replace("-", "_").replace("/", "_")
    v = _CAT_ALIASES.get(v, v)
    return v if v in CATEGORIES else None


# ----------------------------------------------------------------- cue words
# person nouns → (gender, age); used for age/gender traits and for the VoiceDesign estimate
PERSON_NOUNS: dict[str, tuple[str | None, str | None]] = {
    "사내": ("male", "adult"), "남자": ("male", None), "사나이": ("male", "adult"), "장정": ("male", "young_adult"),
    "청년": ("male", "young_adult"), "소년": ("male", "teen"), "아저씨": ("male", "middle_aged"),
    "할아버지": ("male", "elderly"), "노인": (None, "elderly"), "노인네": (None, "elderly"), "노승": ("male", "elderly"),
    "노파": ("female", "elderly"), "할머니": ("female", "elderly"), "여인": ("female", "adult"), "여자": ("female", None),
    "여성": ("female", None), "아가씨": ("female", "young_adult"), "소녀": ("female", "teen"),
    "아주머니": ("female", "middle_aged"), "처녀": ("female", "young_adult"), "부인": ("female", "adult"),
    "아이": (None, "child"), "꼬마": (None, "child"), "어린아이": (None, "child"), "중년인": (None, "middle_aged"),
    "중년": (None, "middle_aged"), "노도사": ("male", "elderly"), "승려": ("male", None), "비구니": ("female", None),
    "man": ("male", "adult"), "woman": ("female", "adult"), "boy": ("male", "teen"), "girl": ("female", "teen"),
    "old man": ("male", "elderly"), "old woman": ("female", "elderly"), "child": (None, "child"),
}
_KO_DECADE = {"십": 10, "이십": 20, "삼십": 30, "사십": 40, "오십": 50, "육십": 60, "칠십": 70, "팔십": 80, "구십": 90}

# voice adjective stems (Korean) → English words for the VoiceDesign instruction
VOICE_WORDS: list[tuple[str, str]] = [
    ("걸걸", "gravelly"), ("쉰", "hoarse"), ("허스키", "husky"), ("탁", "husky"), ("나직", "low and quiet"),
    ("낮", "low-pitched"), ("굵", "deep"), ("묵직", "heavy, deep"), ("가늘", "thin"), ("가는", "thin"),
    ("날카", "sharp"), ("카랑", "ringing, sharp"), ("차갑", "cold"), ("차가", "cold"), ("싸늘", "chilly"),
    ("냉랭", "cold"), ("부드럽", "soft"), ("부드러", "soft"), ("떨리", "trembling"), ("떨며", "trembling"),
    ("우렁", "booming"), ("쩌렁", "booming"), ("앳", "youthful"), ("늙", "aged"), ("맑", "clear"), ("고음", "high-pitched"), ("하이톤", "high-pitched"),
    ("저음", "low-pitched"),
    ("크게", "loud"), ("작게", "quiet"), ("속삭", "whispering"), ("중얼", "muttering"), ("비웃", "mocking"),
    ("비릿", "sneering"), ("거친", "rough"), ("거칠", "rough"), ("힘없", "weak"), ("담담", "calm, even"),
    ("침착", "calm"), ("다급", "urgent"), ("쇳소리", "metallic, grating"), ("째지", "shrill"), ("앙칼", "shrill"),
    ("음산", "eerie"), ("오만", "arrogant"), ("거만", "arrogant"), ("공손", "polite"), ("느릿", "slow"),
    ("빠르", "fast"), ("또박또박", "articulate"), ("퉁명", "curt"), ("사근사근", "gentle"), ("melodious", "melodious"),
]

_VOICE_NOUN = r"(?:목소리|음성|목청|어조|말투|음색|어투|말씨|저음|고음|쇳소리|웃음소리)"
_SPEECH_VERB = (r"(?:말[했하]\S*|외쳤\S*|외치\S*|중얼거[렸리]\S*|속삭[였이]\S*|읊조[렸리]\S*|내뱉\S*|소리[쳤치]\S*|대답[했하]\S*|"
                r"답[했하]\S*|물었\S*|되물\S*|웃었\S*|으르렁\S*|뇌까[렸리]\S*|일갈\S*|호통\S*|투덜\S*|덧붙[였이]\S*|"
                r"말을\s*(?:이었|꺼냈|건넸)\S*)")
_NOT_DESCRIPTIVE = {"그런", "이런", "저런", "어떤", "다른", "그렇게", "이렇게", "저렇게", "어떻게", "다시", "같이", "많이",
                    "그의", "그녀의", "자신의", "또", "곧", "다만", "이윽고", "마침내", "문득", "그러자", "그러나", "하지만",
                    "결국"}
# adverbs in -이 (a subject particle looks the same: "강도현이 외쳤다" is not a manner of speech)
_I_ADVERBS = {"나직이", "깊이", "높이", "가벼이", "무거이", "날카로이", "부드러이", "괴로이", "외로이", "서글피", "슬피",
              "가늘이", "느직이", "은근히", "넌지시"}

RX_VOICE_NOUN = re.compile(r"((?:[가-힣]+고\s)?[가-힣A-Za-z]+)\s+" + _VOICE_NOUN + r"(?:로|으로|가|를|는|이|을|에)?")
RX_ADVERB_SPEECH = re.compile(r"(?<![가-힣])([가-힣]+(?:게|히|이|피|시))\s+" + _SPEECH_VERB)
RX_WEAR = re.compile(r"((?:[가-힣]+(?:으로|로)\s[가-힣]+(?:된|한|진|은)\s|[가-힣]+(?:된|한|진|은|빛|색)\s)?[가-힣]+[을를]\s(?:입은|입고|걸친|걸치고|두른|"
                     r"두르고|쓴|쓰고|차고|찬|걸머진|든)(?:\s?채)?)(?:\s([가-힣]+))?")
RX_LOOKS = re.compile(r"([가-힣]+[한진은운던]\s(?:얼굴|눈빛|눈매|외모|체구|몸집|수염|백발|흉터|인상|얼굴빛|미소|눈동자|머리카락|피부))")
RX_DECADE = re.compile(r"((?:\d{1,2}0|십|이십|삼십|사십|오십|육십|칠십|팔십|구십)\s?대(?:\s?(?:초반|중반|후반))?(?:의)?\s?([가-힣]+)?)")
RX_EN_VOICE = re.compile(r"\b(in a ([a-z]+(?:,? [a-z]+){0,2}) voice)\b", re.I)
RX_EN_ADVERB = re.compile(r"\b(([a-z]+ly) (?:said|whispered|muttered|replied|asked|shouted|growled|snapped))\b", re.I)


def _has_nieun(word: str) -> bool:
    """Korean adnominal ending: last syllable with final ㄴ (걸걸한, 쉰, 낮은, 가는)."""
    ch = word[-1:] if word else ""
    return bool(ch) and "가" <= ch <= "힣" and (ord(ch) - 0xAC00) % 28 == 4


def _person_noun(tok: str | None) -> str | None:
    if not tok:
        return None
    t = re.sub(r"(?:은|는|이|가|을|를|의|에게|에|와|과|도|로|으로)$", "", tok)
    return t if t in PERSON_NOUNS else None


def extract(text: str) -> list[dict]:
    """Deterministic description cues in one narration segment → [{category, quote, note_en}]."""
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()

    def add(cat, quote, en=None):
        quote = quote.strip(" ,.")[:MAX_QUOTE]
        if quote and (cat, quote) not in seen:
            seen.add((cat, quote))
            out.append({"category": cat, "quote": quote, "note_en": en})
    for m in RX_VOICE_NOUN.finditer(text):
        mod = m.group(1).split()[-1]
        if mod in _NOT_DESCRIPTIVE or mod.endswith("의"):
            continue
        if _has_nieun(mod) or mod.endswith("고") or re.search(r"[A-Za-z]", mod) or mod in ("쇳", "허스키"):
            add("voice", m.group(0), voice_en(m.group(0)))
    for m in RX_ADVERB_SPEECH.finditer(text):
        adv = m.group(1)
        if adv in _NOT_DESCRIPTIVE or len(adv) < 2 or adv.endswith(("에게", "한테", "께")):
            continue
        if adv[-1] in "이피시" and adv not in _I_ADVERBS:
            continue
        if adv[-1] in "이피시" or adv.endswith(("게", "히")):
            add("voice", m.group(0), voice_en(m.group(0)))
    for m in RX_WEAR.finditer(text):
        head = _person_noun(m.group(2))
        add("appearance", m.group(1) + (f" {head}" if head else ""))
    for m in RX_LOOKS.finditer(text):
        add("appearance", m.group(1))
    for m in RX_DECADE.finditer(text):
        q = m.group(1)
        if m.group(2):
            noun = _person_noun(m.group(2))
            q = q[: m.start(2) - m.start(1)] + (noun or "")
        add("age_gender", q)
    for m in RX_EN_VOICE.finditer(text):
        add("voice", m.group(1), m.group(2))
    for m in RX_EN_ADVERB.finditer(text):
        add("voice", m.group(1), m.group(2))
    return out


# "높은 어조로", "언성을 높여", "목소리를 높였다" = speaking up (loud, agitated) – NOT a high-pitched voice
RX_RAISED = re.compile(r"높(?:은|여|이|였|인|아)?\s?(?:어조|언성|목소리|음성|톤|소리)|(?:어조|언성|목소리|음성|톤|소리)[를을]?\s?높")


def voice_en(quote: str) -> str | None:
    words = ["raised, loud"] if RX_RAISED.search(quote or "") else []
    words += [en for k, en in VOICE_WORDS if k in quote]
    return ", ".join(dict.fromkeys(words)) or None


def age_gender_hint(quote: str) -> dict:
    """(gender, age) suggested by a person noun / decade in a quote – an estimate from text, used by S6."""
    g = a = None
    m = re.search(r"(\d{1,2}0|십|이십|삼십|사십|오십|육십|칠십|팔십|구십)\s?대", quote)
    if m:
        n = int(m.group(1)) if m.group(1).isdigit() else _KO_DECADE.get(m.group(1), 0)
        a = "teen" if n <= 10 else "young_adult" if n <= 20 else "adult" if n <= 30 else "middle_aged" if n <= 50 \
            else "elderly"
    for noun, (gg, aa) in sorted(PERSON_NOUNS.items(), key=lambda x: -len(x[0])):
        if noun in quote:
            g = g or gg
            a = a or aa
            break
    return {k: v for k, v in (("gender", g), ("age", a)) if v}


# ------------------------------------------------------------------ storage
def _live_id(ctx: Ctx, book_id: str, cid: str | None) -> str | None:
    seen = 0
    while cid and seen < 50:
        r = ctx.db.one("SELECT merged_into FROM characters WHERE book_id=? AND id=?", (book_id, cid))
        if not r:
            return None
        if not r["merged_into"]:
            return cid
        cid, seen = r["merged_into"], seen + 1
    return None


def add_trait(ctx: Ctx, book_id: str, *, character_id: str | None, category: str, quote: str, origin: str,
              source_segment_id: str | None = None, confidence: float | None = None, scene_id: str | None = None,
              s2_snapshot_id: str | None = None, note_en: str | None = None, dedupe: str | None = None) -> bool:
    """Insert an automatic (model/rule) or user trait. Automatic inserts never replace an existing row."""
    cat = normalize_category(category)
    quote = (quote or "").strip()[:MAX_QUOTE]
    if not cat or not quote:
        return False
    cid = _live_id(ctx, book_id, character_id) if character_id else None
    if character_id and cid is None:
        return False
    if cid in (NARRATOR_ID, SYSTEM_ID, UNKNOWN_ID):
        return False
    key = dedupe or (new_id("ut") if origin == "user" else stable_hash([cat, quote, source_segment_id or ""]))
    now = utcnow()
    with ctx.db.tx():
        cur = ctx.db.execute(
            "INSERT OR IGNORE INTO character_traits(id,book_id,character_id,scene_id,category,quote,note_en,"
            "source_segment_id,confidence,origin,s2_snapshot_id,status,dedupe_key,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,'active',?,?,?)",
            (new_id("trt"), book_id, cid, scene_id, cat, quote, (note_en or None) and str(note_en)[:200],
             source_segment_id, confidence, origin, s2_snapshot_id, key, now, now))
    return cur.rowcount > 0


def traits_of(ctx: Ctx, book_id: str, character_id: str | None = None, include_deleted: bool = False) -> list[dict]:
    q = "SELECT t.*, s.sequence FROM character_traits t LEFT JOIN books b ON b.id=t.book_id LEFT JOIN segments s " \
        "ON s.snapshot_id=b.s1_snapshot_id AND s.segment_id=t.source_segment_id WHERE t.book_id=?"
    args: list = [book_id]
    if character_id is not None:
        q += " AND t.character_id=?"
        args.append(character_id)
    if not include_deleted:
        q += " AND t.status='active'"
    return ctx.db.all(q + " ORDER BY t.character_id, IFNULL(s.sequence, 1e18), t.created_at", tuple(args))


def traits_by_character(ctx: Ctx, book_id: str) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for t in traits_of(ctx, book_id):
        if t["character_id"]:
            out.setdefault(t["character_id"], []).append(t)
    return out


def move_traits(ctx: Ctx, book_id: str, src: str, dst: str) -> None:
    """Entity merge: the merged entity's description evidence now describes the target."""
    with ctx.db.tx():
        ctx.db.execute("UPDATE character_traits SET character_id=?, updated_at=? WHERE book_id=? AND character_id=?",
                       (dst, utcnow(), book_id, src))


def attach_adjacent_traits(ctx: Ctx, book_id: str, segment_id: str, character_id: str, span: int = 2) -> int:
    """Unattached evidence in the narration right around a line ("누군가 쉰 목소리로 소리쳤다." before "멈춰라!")
    describes whoever speaks it – also across a chunk boundary."""
    b = ctx.db.one("SELECT s1_snapshot_id FROM books WHERE id=?", (book_id,))
    seg = ctx.db.one("SELECT sequence FROM segments WHERE snapshot_id=? AND segment_id=?",
                     (b["s1_snapshot_id"], segment_id)) if b else None
    if not seg:
        return 0
    near = [r["segment_id"] for r in ctx.db.all(
        "SELECT segment_id FROM segments WHERE snapshot_id=? AND sequence BETWEEN ? AND ?",
        (b["s1_snapshot_id"], seg["sequence"] - span, seg["sequence"] + span))]
    with ctx.db.tx():
        return ctx.db.execute(
            f"UPDATE character_traits SET character_id=?, updated_at=? WHERE book_id=? AND character_id IS NULL AND "
            f"status='active' AND source_segment_id IN ({','.join('?' * len(near))})",
            (character_id, utcnow(), book_id, *near)).rowcount


def attach_scene_traits(ctx: Ctx, book_id: str, scene_id: str, character_id: str) -> int:
    """Give a scene's unattached description evidence to that scene's unnamed speaker."""
    with ctx.db.tx():
        return ctx.db.execute("UPDATE character_traits SET character_id=?, updated_at=? WHERE book_id=? AND "
                              "character_id IS NULL AND scene_id=? AND status='active'",
                              (character_id, utcnow(), book_id, scene_id)).rowcount


# ------------------------------------------------------------ user editing
def user_add(ctx: Ctx, book_id: str, character_id: str, category: str, quote: str,
             source_segment_id: str | None = None) -> dict:
    from app.processing.snapshots import review_event
    if not ctx.db.one("SELECT 1 FROM characters WHERE book_id=? AND id=?", (book_id, character_id)):
        raise KeyError(character_id)
    if not normalize_category(category):
        raise ValueError("invalid category")
    if not (quote or "").strip():
        raise ValueError("quote is required")
    key = new_id("ut")
    if not add_trait(ctx, book_id, character_id=character_id, category=category, quote=quote, origin="user",
                     source_segment_id=source_segment_id or None, confidence=1.0, dedupe=key):
        raise ValueError("could not add (merged or built-in speaker)")
    row = ctx.db.one("SELECT * FROM character_traits WHERE book_id=? AND dedupe_key=?", (book_id, key))
    with ctx.db.tx():
        review_event(ctx, book_id=book_id, stage="S3", action="add_trait", item_type="trait", item_id=row["id"],
                     after={k: row[k] for k in ("character_id", "category", "quote", "source_segment_id")})
    return row


def user_update(ctx: Ctx, book_id: str, trait_id: str, **fields) -> dict:
    """User edit: the item becomes a user value (origin 'user'); automatic collections never touch it again."""
    from app.processing.snapshots import review_event
    t = ctx.db.one("SELECT * FROM character_traits WHERE book_id=? AND id=?", (book_id, trait_id))
    if not t:
        raise KeyError(trait_id)
    vals: dict = {}
    if fields.get("category") is not None:
        c = normalize_category(fields["category"])
        if not c:
            raise ValueError("invalid category")
        vals["category"] = c
    if fields.get("quote") is not None:
        q = str(fields["quote"]).strip()[:MAX_QUOTE]
        if not q:
            raise ValueError("quote is required")
        vals["quote"] = q
        vals["note_en"] = None  # the English hint described the old text
    if fields.get("character_id") is not None:
        cid = _live_id(ctx, book_id, fields["character_id"])
        if not cid or cid in (NARRATOR_ID, SYSTEM_ID, UNKNOWN_ID):
            raise ValueError("invalid character")
        vals["character_id"] = cid
    vals = {k: v for k, v in vals.items() if v != t.get(k)}
    if not vals:
        return t
    vals |= {"origin": "user", "updated_at": utcnow()}
    with ctx.db.tx():
        ctx.db.update("character_traits", {"id": trait_id}, vals)
        review_event(ctx, book_id=book_id, stage="S3", action="update_trait", item_type="trait", item_id=trait_id,
                     before={k: t.get(k) for k in vals}, after=vals)
    return ctx.db.one("SELECT * FROM character_traits WHERE id=?", (trait_id,))


def user_delete(ctx: Ctx, book_id: str, trait_id: str) -> None:
    from app.processing.snapshots import review_event
    t = ctx.db.one("SELECT * FROM character_traits WHERE book_id=? AND id=?", (book_id, trait_id))
    if not t:
        raise KeyError(trait_id)
    with ctx.db.tx():
        ctx.db.update("character_traits", {"id": trait_id}, {"status": "deleted", "updated_at": utcnow()})
        review_event(ctx, book_id=book_id, stage="S3", action="delete_trait", item_type="trait", item_id=trait_id,
                     before={k: t[k] for k in ("character_id", "category", "quote", "origin")})


# ---------------------------------------------------------------- collection
def _names(ctx: Ctx, book_id: str) -> dict[str, list[str]]:
    from app.processing.s2_analysis import registry
    return {c["id"]: [c["name"], *c["aliases"]] for c in registry(ctx, book_id)}


def _alias_owner(quote: str, names: dict[str, list[str]]) -> str | None:
    hits = [cid for cid, ns in names.items() if any(len(n) >= 2 and (n in quote) for n in ns if n)]
    return hits[0] if len(hits) == 1 else None


def collect_rules(ctx: Ctx, book_id: str, window: list[dict], chunk_ids: set[str], speakers: dict[str, str | None],
                  *, scene_id: str | None, s2_snapshot_id: str | None) -> list[dict]:
    """Rule traits for the narration segments of one chunk. `window` = ordered {segment_id, text, is_speech} incl.
    context; `speakers` = segment id → decided speaker. Returns the stored (or already present) items."""
    names = _names(ctx, book_id)
    out = []
    for i, w in enumerate(window):
        if w["segment_id"] not in chunk_ids or w.get("is_speech"):
            continue
        found = extract(w["text"])
        subj = attribution.subjects(w["text"], names)
        owner_seg = attribution.owned_quote(window, i)
        owner = speakers.get(owner_seg) if owner_seg else None
        if owner in (None, NARRATOR_ID, SYSTEM_ID, UNKNOWN_ID) or owner not in names:
            owner = None
        if not found:
            # bare person noun as the subject of attribution narration ("노인이 말했다") → age/gender cue
            if owner and attribution.SPEECH_VERB.search(w["text"]):
                m = re.search(r"([가-힣]+)(?:은|는|이|가|께서)\s", w["text"])
                noun = _person_noun(m.group(1)) if m else None
                if noun:
                    found = [{"category": "age_gender", "quote": noun, "note_en": None, "_noun": True}]
            if not found:
                continue
        for f in found:
            target, conf = None, None
            if len(subj) == 1:
                target, conf = subj[0], 0.7
            elif owner:
                target, conf = owner, 0.6
            else:
                target = _alias_owner(f["quote"], names)
                conf = 0.5 if target else 0.4
            dedupe = stable_hash(["noun", f["category"], f["quote"], target]) if f.get("_noun") else None
            item = {"character_id": target, "scene_id": scene_id, "category": f["category"], "quote": f["quote"],
                    "note_en": f.get("note_en"), "source_segment_id": w["segment_id"], "confidence": conf,
                    "origin": "rule", **({"dedupe": dedupe} if dedupe else {})}
            if f.get("_noun") and not target:
                continue
            add_trait(ctx, book_id, s2_snapshot_id=s2_snapshot_id, **item)
            out.append(item)
    return out


def collect_model(ctx: Ctx, book_id: str, items: list[dict], temp_map: dict[str, str], texts: dict[str, str],
                  *, scene_id: str | None, s2_snapshot_id: str | None) -> list[dict]:
    """Model traits from the S2 response. A quote must occur verbatim in its segment (or another chunk segment) –
    otherwise it is dropped (no invented evidence)."""
    out = []
    for t in items:
        cid = temp_map.get(t.get("entity"), t.get("entity"))
        q = (t.get("quote") or "").strip()
        seg = t.get("segment_id")
        if not q or not cid:
            continue
        if seg not in texts or q not in texts[seg]:
            seg = next((s for s, tx in texts.items() if q in tx), None)
            if seg is None:
                continue
        item = {"character_id": cid, "scene_id": scene_id, "category": t["category"], "quote": q,
                "note_en": t.get("en"), "source_segment_id": seg, "confidence": t.get("confidence"), "origin": "model"}
        add_trait(ctx, book_id, s2_snapshot_id=s2_snapshot_id, **item)
        out.append(item)
    return out


def replay(ctx: Ctx, book_id: str, items: list[dict], s2_snapshot_id: str | None) -> None:
    for it in items:
        add_trait(ctx, book_id, s2_snapshot_id=s2_snapshot_id, **it)


def recollect(ctx: Ctx, book_id: str) -> dict:
    """Run the deterministic collection over the current S2 result (no Groq call) – for books analysed before
    trait collection existed. Effective speakers (product decisions included) decide attribution."""
    from app.processing import chunkplan as CP
    from app.processing.s3_review import _overrides, effective
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    s2 = book["s2_snapshot_id"] or book["s2_draft_id"]
    s1 = book["s1_snapshot_id"]
    if not s2 or not s1:
        return {"items": 0, "attached": 0}
    ov = _overrides(ctx, book_id)
    before = ctx.db.scalar("SELECT COUNT(*) FROM character_traits WHERE book_id=?", (book_id,)) or 0
    for plan in list(CP.rows(ctx, s2)):
        rows = ctx.db.all("SELECT s.segment_id, s.preprocessed_text, s.text_hash, s.possible_kind, a.kind, a.speaker_id, "
                          "a.emotion, a.delivery FROM segments s LEFT JOIN source_annotations a ON a.snapshot_id=? AND "
                          "a.segment_id=s.segment_id WHERE s.snapshot_id=? AND s.sequence BETWEEN ? AND ? ORDER BY s.sequence",
                          (s2, s1, plan["first_seq"] - 2, plan["last_seq"] + 2))
        window, speakers, ids = [], {}, set()
        for r in rows:
            e = effective(r, ov.get(r["segment_id"]), r["text_hash"]) if r["kind"] else {"speaker_id": None, "kind": None}
            speakers[r["segment_id"]] = e["speaker_id"]
            window.append({"segment_id": r["segment_id"], "text": r["preprocessed_text"],
                           "is_speech": (e["kind"] in SPEECH_KINDS) or r["possible_kind"] in ("dialogue", "thought")})
        seqs = ctx.db.all("SELECT segment_id FROM segments WHERE snapshot_id=? AND sequence BETWEEN ? AND ?",
                          (s1, plan["first_seq"], plan["last_seq"]))
        ids = {r["segment_id"] for r in seqs}
        collect_rules(ctx, book_id, window, ids, speakers, scene_id=plan["unit_id"], s2_snapshot_id=s2)
    # scene speakers created by S3 automatic assignment get their scene's unattached evidence
    for c in ctx.db.all("SELECT id, first_segment_id, evidence FROM characters WHERE book_id=? AND origin='auto' AND "
                        "merged_into IS NULL", (book_id,)):
        sc = (jload(c["evidence"], {}) or {}).get("scene_id")
        if sc:
            attach_scene_traits(ctx, book_id, sc, c["id"])
    for o in ov.values():  # lines assigned automatically: the narration right around them describes the speaker
        if (o.get("origin") or "user") == "auto" and o.get("speaker_id") not in (None, NARRATOR_ID, SYSTEM_ID, UNKNOWN_ID):
            attach_adjacent_traits(ctx, book_id, o["segment_id"], o["speaker_id"])
    after = ctx.db.scalar("SELECT COUNT(*) FROM character_traits WHERE book_id=?", (book_id,)) or 0
    attached = ctx.db.scalar("SELECT COUNT(*) FROM character_traits WHERE book_id=? AND character_id IS NOT NULL AND "
                             "status='active'", (book_id,)) or 0
    ctx.log.app("traits_recollected", book_id=book_id, stage_id="S3", message="rule-based description evidence",
                counts={"new": after - before, "attached": attached})
    return {"items": after - before, "attached": attached}


EXPORT_COLS = ["id", "character_id", "category", "quote", "note_en", "source_segment_id", "confidence", "origin",
               "status", "scene_id", "s2_snapshot_id", "created_at", "updated_at"]


def export_rows(ctx: Ctx, book_id: str) -> list[dict]:
    return [{c: t.get(c) for c in EXPORT_COLS} for t in traits_of(ctx, book_id, include_deleted=True)]
