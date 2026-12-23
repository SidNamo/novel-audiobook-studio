"""S2 AnalysisProvider backed by Groq (§4.1/4.2, §10.1).

The model returns only IDs/classification metadata – never the segment text.
Responses are validated against the chunk's segment IDs before anything is stored.
"""
from __future__ import annotations

import json

from app.domain import languages
from app.domain.model import (SPEECH_KINDS, DELIVERIES, EMOTIONS, KINDS, MODEL_REVIEW_CODES, NARRATOR_ID, PROMPT_VERSION, SYSTEM_ID,
                              UNKNOWN_ID, normalize_delivery, normalize_emotion, normalize_kind, normalize_review_reason,
                              review_reason)
from app.processing.traits import CATEGORIES as TRAIT_CATEGORIES, normalize_category
from app.providers.base import ProviderMeta, SourceAnnotations, ValidationFailed
from app.storage.files import stable_hash


def legacy_config_hash(provider: str | None, model: str | None) -> str:
    """S2 cache key before TASK-079 (provider + model + prompt version) – kept to recognise existing drafts."""
    return stable_hash({"provider": provider or "groq", "model": model, "prompt": PROMPT_VERSION["analysis"]})


def routed_config_hash() -> str:
    """S2 cache key since TASK-079: the prompt version only (any provider of the purpose's list)."""
    return stable_hash({"text_ai": "routed", "prompt": PROMPT_VERSION["analysis"]})

def _is_ann_list(v) -> bool:
    return isinstance(v, list) and bool(v) and all(isinstance(x, dict) and "segment_id" in x for x in v)


def normalize_shape(data):
    """Safe shape repairs of an analysis answer (TASK-080, reasoning models drift from the schema):
    * a top-level list of segment annotations → {"annotations": [...]};
    * one wrapper object ({"result": {"annotations": …}}) → its content;
    * no "annotations" key but exactly one list of objects that all carry segment_id → that list.
    Anything else is left as is (the validator rejects it); IDs are always checked against the chunk afterwards."""
    if _is_ann_list(data):
        return {"annotations": data}
    if not isinstance(data, dict) or isinstance(data.get("annotations"), list):
        return data
    if len(data) == 1:
        inner = next(iter(data.values()))
        if isinstance(inner, dict) and isinstance(inner.get("annotations"), list):
            return inner
    lists = [k for k, v in data.items() if _is_ann_list(v)]
    if len(lists) == 1:
        return {**{k: v for k, v in data.items() if k != lists[0]}, "annotations": data[lists[0]]}
    return data


SYSTEM = """You annotate a novel written in <<LANG>> for multi-voice audiobook production.
For EVERY input segment decide: kind, speaker, emotion, delivery. Never rewrite, translate or repeat the text.
kind ∈ <<KINDS>>
emotion ∈ <<EMOTIONS>>
delivery ∈ <<DELIVERIES>>
Speakers: "<<NARRATOR>>" for narration/titles/descriptions/post information, "<<SYSTEM>>" only for in-story
game-like system windows or machine announcements, an existing registry id, a new temp id ("new_1", "new_2"...)
that you define in new_characters, or "<<UNKNOWN>>" when you cannot decide.
SPEAKER RULES (most important):
1. A name that appears INSIDE a quoted line is usually the person being addressed or talked about (vocative or
   mention), NOT the speaker. "강도현인가? …" is said TO/ABOUT 강도현 by someone else.
2. Decide the speaker from the narration around the line. Narration right AFTER a quote that reports speech
   ("X이 외치며 튀어나갔다", "X은 검을 들며 일갈성을 토했다", "X이 중얼거렸다", "said X") is the STRONGEST
   evidence: it attributes THAT preceding quote to X – use it, also when it is in following_segments_read_only.
   Narration right BEFORE a quote that opens speech ("X의 입이 열리며 … 목소리가 흘러나왔다", "X이 입을 열었다")
   attributes the FOLLOWING quote. Narration attributes only its own adjacent quote, never one further away; a
   quote right after "X은 … 중얼거렸다" with no new speaker in between is usually X continuing.
3. Use turn-taking (lines alternate in an exchange), who was just addressed (the addressee answers), and scene
   participants.
4. For every dialogue/thought/monologue line with a character speaker give evidence_segment_ids: the OTHER
   segments (from previous_segments, segments or following_segments_read_only) that justify the speaker, and
   evidence_type ∈ ["adjacent_narration","turn_taking","addressed_reply","self_identification","scene_context"].
5. Prefer a best guess with evidence over "<<UNKNOWN>>". If the likely speaker is NOT in the registry (an unnamed
   man, a group), create a provisional entity in new_characters and use its temp id, with needs_review=true and
   review_reason "provisional_guess" – never answer "<<UNKNOWN>>" with "likely X". Use "<<UNKNOWN>>" only when no
   candidate at all is plausible; then give speaker_candidates.
6. review_reason is a CODE from <<REVIEW_CODES>>, optionally followed by ": " and a short Korean detail.
OTHER RULES:
- hint values come from punctuation only. "metadata" = post information block; "title" = heading/title line.
- Square brackets are NOT automatically system: decide from context – a game status window or system message
  (kind system, speaker system), a sound effect ([쾅!] → sound_effect, narrator), post/board information
  (metadata, narrator), an author's note or an inline label (narration).
- Onomatopoeia lines ("빡!", "슈악!") are sound_effect read by the narrator unless a character clearly utters them.
- Track EVERY participant across the book, including unnamed ones: create a provisional entity for an unnamed
  individual or group that acts or speaks ("흑의 사내", "혈의를 입은 인형", "포위한 백여 명") with provisional=true,
  entity_type "individual" or "group", a descriptive name, aliases (other descriptions used for it), a short
  description and first_segment_id. Reuse registry entities (named or provisional) instead of duplicating them.
- provisional=true ONLY for someone the text refers to by a description, never by a name: "사내", "검은 옷의 남자",
  "경비병들", "수위", "리외의 아내", "늙은 스페인 환자". A person with a proper name is NOT provisional, also a
  transliterated foreign name or a name with a title: "장 타루", "그랑", "코타르", "메르시에 과장", "미셸 씨"
  → provisional=false. Write "name" in the SOURCE language exactly as the text writes it (a Korean text gets a
  Korean name or Korean description such as "이름 없는 환자", never an English one like "Unnamed patient").
- When the text reveals who a provisional entity is (its name, or that it is an existing character), report it in
  entity_resolutions: {"entity_id": registry id, "resolved_to": existing id or temp id or null, "new_name": name or
  null, "evidence_segment_ids": [...], "reason": ""}. Report new aliases of known characters in character_updates.
- Registry entries marked "needs_description_ko": true have no Korean display profile yet. For each such entry that
  appears or is mentioned in THESE segments, add "description_ko" (short natural Korean profile: role, personality,
  speech style) to its character_updates item; if its "description" is empty, also add an English "description".
- gender/age (VoiceDesign needs them; a missing gender gives a random voice): for each NEW character, and for
  registry entries marked "needs_gender": true that THESE segments reveal, give "gender" (male|female|mixed for a
  group|unknown), "age", "gender_confidence" (0–1) and "gender_quote" (a SHORT VERBATIM excerpt that shows it:
  "사내", "소녀", "그녀가 말했다", "40대 남성"; for an update also "gender_segment_id"). Evidence only: person nouns,
  titles (선사·스님·도사 usually male), '그녀' referring to that person. A term of address the character USES for
  someone else (오라버니, 누님) is evidence about the SPEAKER, not the person addressed. Unsure → leave it out.
- Keep every code value in English exactly as listed. For each new character write "description" in English (used
  internally for voice design) AND "description_ko": the same short profile in natural Korean (shown to the user).
  Write resolution reasons as short Korean phrases for a Korean reviewer.
- speaker_guess (optional): when speaker_id is "<<UNKNOWN>>" but you have a likely speaker, its name or a short
  description ("흑의 사내"); it becomes a provisional entity for review.
- character_traits (optional): ONLY passages in THESE segments that add something NEW about a character's voice
  that the registry description does not already say – named or provisional, also an extra who speaks only once.
  At most 6 per response; omit the list when there is nothing new. category ∈ <<TRAIT_CATEGORIES>> (voice = voice
  quality / manner of speaking such as "걸걸한 목소리로", "나직이 중얼거렸다"; age_gender = "30대 사내", "노파";
  appearance = clothing/looks "흑의를 입은"; personality; status = rank, affiliation). "entity" is the registry id or
  temp id, "quote" a SHORT VERBATIM excerpt copied from that segment (never paraphrase), "en" a few English words for
  the voice designer. Only what the text says; no guesses.
OUTPUT SIZE (the answer has a hard token limit – keep it compact):
- OMIT every field that has its default value: kind "narration"; speaker_id "<<NARRATOR>>" for non-speech kinds
  ("<<SYSTEM>>" for kind system); emotion "neutral"; delivery "normal"; confidence 0.9 or higher; needs_review false;
  review_reason null; empty lists; evidence_type/speaker_guess empty. A dialogue/thought line ALWAYS states its
  speaker_id (an omitted speaker of a speech line means "<<UNKNOWN>>").
- A segment WITHOUT a hint that is plain narration with all defaults may be left out of "annotations" entirely
  (it becomes narration by the narrator). Every segment with a hint, and every segment whose values differ from
  the defaults, MUST be listed.
- Omit new_characters, character_updates, entity_resolutions and character_traits when they are empty. In a new
  character omit aliases [], provisional false, entity_type "individual", gender/age "unknown". description_ko is
  written only for NEW characters and for registry entries marked needs_description_ko.
Return ONLY JSON (shape; leave out defaults as described):
{"new_characters":[{"temp_id":"new_1","name":"","aliases":[],"provisional":true,"entity_type":"group","first_segment_id":"","gender":"female|male|mixed","age":"child|teen|young_adult|adult|middle_aged|elderly","gender_confidence":0.0,"gender_quote":"","description":"short profile in English (personality, speech style)","description_ko":"same profile in Korean"}],
 "character_updates":[{"id":"char_001","add_aliases":[],"description_ko":"","description":"","gender":"","age":"","gender_confidence":0.0,"gender_quote":"","gender_segment_id":""}],
 "entity_resolutions":[],
 "annotations":[{"segment_id":"","kind":"dialogue","speaker_id":"char_001","evidence_segment_ids":[],"evidence_type":"adjacent_narration","emotion":"angry","delivery":"shout","confidence":0.7,"needs_review":true,"review_reason":"ambiguous_speaker","speaker_candidates":[],"speaker_guess":""}],
 "character_traits":[{"entity":"new_1","category":"voice","quote":"","segment_id":"","confidence":0.0,"en":""}],
 "scene_summary":"one or two sentences about what happens in THESE segments (place, participants, action)"}"""

CONSOLIDATE = """You consolidate the character registry of a whole novel written in <<LANG>> after per-chunk
speaker analysis. Each entry has aliases, whether it is a provisional (unnamed, descriptive) entity, sample lines and
the narration used as attribution evidence. Find entries that are the SAME person or group (duplicates, alias
spellings, a provisional entity later named), provisional entities whose real name is now known, and lines whose
speaker conflicts with the evidence. Do not merge different people that merely share a title or description.
Keep ids in English; write every "reason" as a short Korean phrase (it is shown to a Korean reviewer).
For every entry marked "needs_description_ko": true, add a short natural Korean profile (role, personality, speech
style) in "descriptions" (and an English "description" when the entry's description is empty).
For every entry marked "needs_gender": true (and any entry whose "gender" contradicts the evidence) add a "genders"
item: gender male|female|mixed|unknown, age, confidence 0–1, "quote" = a SHORT VERBATIM excerpt of the given
evidence that shows it, "reason" a short Korean phrase. Only person nouns, titles, '그녀' for that person or an
explicit statement count; a term of address the character USES (오라버니, 누님) is about the SPEAKER.
Return ONLY JSON:
{"merges":[{"from":"char_00X","into":"char_00Y","confidence":0.0,"reason":"","evidence_segment_ids":[]}],
 "renames":[{"id":"char_00X","name":"","reason":""}],
 "speaker_conflicts":[{"segment_id":"","speaker_id":"","reason":""}],
 "descriptions":[{"id":"char_00X","description_ko":"","description":null}],
 "genders":[{"id":"char_00X","gender":"male","age":"adult","confidence":0.0,"quote":"","reason":""}]}"""

GENDER = """You decide the gender and age group of characters of a novel written in <<LANG>> (a voice actor will be
cast from it). Each entry has the character's name, aliases, profiles, sample lines, the narration around them and
description passages. Evidence only: person nouns (사내, 여인, 소년, 노파), titles (선사·스님·대사·도사·진인 =
usually a man), '그녀' when it refers to this character, a stated age ("40대 남성"). A term of address the character
USES for someone else (오라버니, 누님, 형님) is evidence about the SPEAKER, never about the person addressed. Do not
guess from personality. For every entry return gender male|female|mixed (a group)|unknown, age
child|teen|young_adult|adult|middle_aged|elderly|unknown, confidence 0–1, "quote" = a SHORT VERBATIM excerpt of the
given evidence that shows it ("" when none) and "reason" = a short Korean phrase. Keep ids exactly as given.
Return ONLY JSON: {"genders":[{"id":"char_001","gender":"male","age":"adult","confidence":0.8,"quote":"","reason":""}]}"""


def _genders(data, ids: set) -> list[dict]:
    """Validated [{id, gender, age, confidence, quote, reason}] from a model answer."""
    out = []
    for d in (data.get("genders") if isinstance(data, dict) else None) or []:
        if not isinstance(d, dict) or d.get("id") not in ids:
            continue
        try:
            conf = max(0.0, min(1.0, float(d.get("confidence"))))
        except (TypeError, ValueError):
            conf = None
        out.append({"id": d["id"], "gender": str(d.get("gender") or "unknown")[:20], "age": str(d.get("age") or "")[:20],
                    "confidence": conf, "quote": str(d.get("quote") or "").strip()[:160] or None,
                    "reason": str(d.get("reason") or "").strip()[:200] or None})
    return out

DESCRIBE_KO = """You write short Korean display profiles for characters of a novel written in <<LANG>>.
Each entry has the character's name, aliases, an English profile (may be empty), sample lines and the narration
around them. For every entry write "description_ko": one short natural Korean phrase or sentence (role,
personality, speech style; no spoilers beyond the evidence). When the English "description" is empty, also write a
short English "description" from the same evidence. Keep ids exactly as given.
Return ONLY JSON: {"descriptions":[{"id":"char_001","description_ko":"","description":null}]}"""


def _descriptions(data, ids: set) -> list[dict]:
    """Validated [{id, description_ko, description}] from a model answer (display-only fields)."""
    out = []
    for d in (data.get("descriptions") if isinstance(data, dict) else None) or []:
        if not isinstance(d, dict) or d.get("id") not in ids:
            continue
        ko = str(d.get("description_ko") or "").strip()[:500]
        en = str(d.get("description") or "").strip()[:500]
        if ko or en:
            out.append({"id": d["id"], "description_ko": ko or None, "description": en or None})
    return out


DEFAULT_CONFIDENCE = 0.9


def _conf(v) -> float | None:
    try:
        return max(0.0, min(1.0, float(v)))
    except (TypeError, ValueError):
        return None


def _default_speaker(kind: str | None) -> str:
    """speaker_id of an annotation that omitted it: narrator for narration-like kinds, system for system windows,
    unknown for speech (a speech line must name its speaker)."""
    if kind in SPEECH_KINDS:
        return UNKNOWN_ID
    return SYSTEM_ID if kind == "system" else NARRATOR_ID


def system_prompt(lang: str) -> str:
    return (SYSTEM.replace("<<LANG>>", lang).replace("<<KINDS>>", str(KINDS)).replace("<<EMOTIONS>>", str(EMOTIONS))
            .replace("<<DELIVERIES>>", str(DELIVERIES)).replace("<<NARRATOR>>", NARRATOR_ID)
            .replace("<<SYSTEM>>", SYSTEM_ID).replace("<<UNKNOWN>>", UNKNOWN_ID)
            .replace("<<REVIEW_CODES>>", str(MODEL_REVIEW_CODES)).replace("<<TRAIT_CATEGORIES>>", str(TRAIT_CATEGORIES)))


class GroqAnalysisProvider:
    """Prompt-based S2 analysis on an OpenAI-compatible chat client – Groq or Cloudflare Workers AI (`name` follows
    the client, so the cache key/snapshot record which provider made the result)."""
    name = "groq"

    def __init__(self, client, model: str):
        self.client = client
        self.model = model
        self.name = getattr(client, "PROVIDER", None) or "groq"

    def config_hash(self) -> str:
        # The cache key uses PROMPT_VERSION, not the prompt text: display-only additions (description_ko, Korean
        # reasons) deliberately keep the version so existing S2 chunk results stay reusable (they just lack them).
        # TASK-079: through the provider router the key no longer names a provider/model (a switch keeps results).
        if getattr(self.client, "ROUTED", False):
            return routed_config_hash()
        return legacy_config_hash(self.name, self.model)

    def consolidate(self, summaries: list[dict], context: dict) -> dict:
        lang = languages.english_name(context.get("language") or "und")
        messages = [{"role": "system", "content": CONSOLIDATE.replace("<<LANG>>", lang)},
                    {"role": "user", "content": json.dumps({"registry": summaries}, ensure_ascii=False)}]
        data, _ = self.client.chat_json(stage="S2", purpose="consolidation", model=self.model, messages=messages,
                                        book_id=context.get("book_id"), unit_id="consolidation",
                                        snapshot_id=context.get("snapshot_id"),
                                        max_tokens=min(8192, 300 + 60 * len(summaries)), temperature=0.1,
                                        n_units=len(summaries))
        ids = {c["id"] for c in summaries}
        out = {"merges": [], "renames": [], "speaker_conflicts": [], "descriptions": [], "genders": []}
        if not isinstance(data, dict):
            return out
        out["descriptions"] = _descriptions(data, {c["id"] for c in summaries if c.get("needs_description_ko")})
        out["genders"] = _genders(data, ids)
        for m in data.get("merges") or []:
            if isinstance(m, dict) and m.get("from") in ids and m.get("into") in ids and m["from"] != m["into"]:
                try:
                    conf = max(0.0, min(1.0, float(m.get("confidence") or 0)))
                except (TypeError, ValueError):
                    conf = 0.0
                out["merges"].append({"from": m["from"], "into": m["into"], "confidence": conf,
                                      "reason": str(m.get("reason") or "")[:300],
                                      "evidence_segment_ids": [e for e in (m.get("evidence_segment_ids") or [])
                                                               if isinstance(e, str)][:10]})
        for r in data.get("renames") or []:
            if isinstance(r, dict) and r.get("id") in ids and str(r.get("name") or "").strip():
                out["renames"].append({"id": r["id"], "name": str(r["name"]).strip()[:100],
                                       "reason": str(r.get("reason") or "")[:300]})
        for c in data.get("speaker_conflicts") or []:
            if isinstance(c, dict) and isinstance(c.get("segment_id"), str):
                out["speaker_conflicts"].append({"segment_id": c["segment_id"], "speaker_id": c.get("speaker_id"),
                                                 "reason": str(c.get("reason") or "")[:300]})
        return out

    def describe_ko(self, entries: list[dict], context: dict) -> list[dict]:
        """Korean display profiles for characters that have none (S3 "한글 설명 채우기"; one small request)."""
        lang = languages.english_name(context.get("language") or "und")
        messages = [{"role": "system", "content": DESCRIBE_KO.replace("<<LANG>>", lang)},
                    {"role": "user", "content": json.dumps({"characters": entries}, ensure_ascii=False)}]
        data, _ = self.client.chat_json(stage="S3", purpose="description_ko", model=self.model, messages=messages,
                                        book_id=context.get("book_id"), unit_id="description_ko",
                                        snapshot_id=context.get("snapshot_id"),
                                        max_tokens=min(4096, 200 + 90 * len(entries)), temperature=0.2)
        return _descriptions(data, {e["id"] for e in entries})

    def estimate_gender(self, entries: list[dict], context: dict) -> list[dict]:
        """S3 [성별·연령 다시 추정]: characters still without a gender (one small request)."""
        lang = languages.english_name(context.get("language") or "und")
        messages = [{"role": "system", "content": GENDER.replace("<<LANG>>", lang)},
                    {"role": "user", "content": json.dumps({"characters": entries}, ensure_ascii=False)}]
        data, _ = self.client.chat_json(stage="S3", purpose="gender", model=self.model, messages=messages,
                                        book_id=context.get("book_id"), unit_id="gender",
                                        snapshot_id=context.get("snapshot_id"),
                                        max_tokens=min(4096, 200 + 80 * len(entries)), temperature=0.1)
        return _genders(data, {e["id"] for e in entries})

    def analyze_performance(self, request: dict, info: dict, validate):
        """S2P acting analysis of the dialogue zones of one scene (TASK-077, app/processing/performance.py)."""
        from app.processing.performance import system_prompt as perf_prompt
        n = int(info.get("n_units") or 1)
        messages = [{"role": "system", "content": perf_prompt(info.get("language") or "the source language")},
                    {"role": "user", "content": json.dumps(request, ensure_ascii=False)}]
        out, _ = self.client.chat_json(stage="S2P", purpose="performance", model=self.model, messages=messages,
                                       book_id=info.get("book_id"), unit_id=info.get("unit_id"),
                                       max_tokens=min(8192, 300 + 140 * n), temperature=0.2, n_units=n,
                                       validate=validate)
        return out

    DEFAULT_COMPLETION_PER_SEGMENT = 80   # conservative until real answers have been measured
    COMPLETION_BASE = 200                 # scene summary, new characters, reasoning overhead
    SAFETY = 0.85                         # expected answer must fit this share of max_completion_tokens
    MAX_RATE = 120                        # cap of the measured per-segment rate used for sizing (< 150 allowance)

    def _messages(self, source_segments: list[dict], source_context: dict, character_registry: list[dict]) -> list[dict]:
        lang = languages.english_name(source_context.get("language") or "und")
        user = {
            "character_registry": [{"id": c["id"], "name": c["name"], "aliases": c.get("aliases", [])[:12],
                                    "provisional": bool(c.get("provisional")),
                                    "entity_type": c.get("entity_type") or "individual",
                                    "first_segment_id": c.get("first_segment_id"),
                                    "description": (c.get("description") or "")[:200],
                                    # display-only request (not part of the chunk cache key)
                                    **({} if c.get("description_ko") else {"needs_description_ko": True}),
                                    **({"needs_gender": True} if (c.get("gender") or "unknown") == "unknown" and
                                       c.get("gender_source") != "user" else {})}
                                   for c in character_registry],
            "scene_so_far": source_context.get("scene_summary"),
            "recent_scenes": source_context.get("recent_scenes", []),
            "previous_segments": source_context.get("previous", []),
            "segments": [{"segment_id": s["segment_id"], "text": s["text"], "hint": s.get("hint")}
                         for s in source_segments],
            "following_segments_read_only": source_context.get("following", []),
        }
        return [{"role": "system", "content": system_prompt(lang)},
                {"role": "user", "content": json.dumps(user, ensure_ascii=False)}]

    @staticmethod
    def _max_tokens(n: int) -> int:
        return min(16384, 400 + 150 * n)

    def expected_completion(self, n: int) -> int:
        per = None
        if hasattr(self.client, "completion_per_unit"):
            per = self.client.completion_per_unit("analysis", self.model)
        # the rate is capped below the per-segment completion allowance (_max_tokens): above it, halving would not
        # help (the allowance halves too) – then the budget, not the rate, decides and a cut answer is split anyway
        per = min(per or self.DEFAULT_COMPLETION_PER_SEGMENT, self.MAX_RATE)
        return int(self.COMPLETION_BASE + per * n)

    def fits(self, source_segments: list[dict], source_context: dict, character_registry: list[dict]) -> bool:
        """True when prompt + expected answer fit the per-request budget, so the answer should not be cut at
        max_completion_tokens. S2 splits the segments before sending when this is False."""
        if not hasattr(self.client, "completion_room"):
            return True
        room = self.client.completion_room(self._messages(source_segments, source_context, character_registry),
                                           self._max_tokens(len(source_segments)), self.model)
        return self.expected_completion(len(source_segments)) <= room * self.SAFETY

    def analyze(self, source_segments: list[dict], source_context: dict, character_registry: list[dict],
                schema: dict) -> SourceAnnotations:
        messages = self._messages(source_segments, source_context, character_registry)
        out, _ = self.client.chat_json(
            stage="S2", purpose="analysis", model=self.model, messages=messages,
            book_id=source_context.get("book_id"), unit_id=source_context.get("unit_id"),
            snapshot_id=source_context.get("snapshot_id"), max_tokens=self._max_tokens(len(source_segments)),
            temperature=0.1, n_units=len(source_segments),
            validate=lambda data, info: self.validate(data, source_segments, character_registry, info, source_context))
        return out

    def validate(self, data, source_segments, registry, info, ctx) -> SourceAnnotations:
        data = normalize_shape(data)
        if not isinstance(data, dict) or not isinstance(data.get("annotations"), list):
            raise ValidationFailed("analysis response missing 'annotations' list", format_error=True)
        expected = [s["segment_id"] for s in source_segments]
        exp_set = set(expected)
        reg_ids = {c["id"] for c in registry}
        new_chars = []
        temp_ids = set()
        for c in data.get("new_characters") or []:
            if isinstance(c, dict) and c.get("temp_id") and (c.get("name") or "").strip():
                temp_ids.add(str(c["temp_id"]))
                new_chars.append({"temp_id": str(c["temp_id"]), "name": str(c["name"]).strip()[:100],
                                  "provisional": bool(c.get("provisional")),
                                  "entity_type": "group" if str(c.get("entity_type") or "") == "group" else "individual",
                                  "first_segment_id": c.get("first_segment_id") if isinstance(c.get("first_segment_id"), str) else None,
                                  "aliases": [str(a).strip()[:100] for a in (c.get("aliases") or []) if str(a).strip()][:20],
                                  "gender": str(c.get("gender") or "unknown")[:20],
                                  "age": str(c.get("age") or "unknown")[:20],
                                  "gender_confidence": _conf(c.get("gender_confidence")),
                                  "gender_quote": str(c.get("gender_quote") or "").strip()[:160] or None,
                                  "description": str(c.get("description") or "")[:500],
                                  "description_ko": str(c.get("description_ko") or "").strip()[:500] or None})
        diags = []
        seen = {}
        window_ids = exp_set | {p.get("segment_id") for p in ctx.get("previous", []) if isinstance(p, dict)} | \
            {p.get("segment_id") for p in ctx.get("following", []) if isinstance(p, dict)}
        for a in data["annotations"]:
            if not isinstance(a, dict):
                continue
            sid = a.get("segment_id")
            if sid not in exp_set:
                diags.append({"issue": "unknown segment id returned", "segment_id": sid})
                continue
            if sid in seen:
                diags.append({"issue": "duplicate annotation", "segment_id": sid})
                continue
            # omitted fields carry their defaults (the prompt asks the model to leave them out to save tokens)
            kind = normalize_kind(a.get("kind")) if a.get("kind") not in (None, "") else "narration"
            emo = normalize_emotion(a.get("emotion"))
            dlv = normalize_delivery(a.get("delivery"))
            spk = str(a.get("speaker_id") or "").strip() or _default_speaker(kind)
            needs = bool(a.get("needs_review"))
            reason = normalize_review_reason(a.get("review_reason"))
            guess = False
            if kind is None:
                diags.append({"issue": "invalid kind", "segment_id": sid, "value": a.get("kind")})
                kind, needs, reason = "other", True, reason or review_reason("invalid_kind", str(a.get("kind"))[:40])
            if emo is None:
                diags.append({"issue": "invalid emotion", "segment_id": sid, "value": a.get("emotion")})
                emo = "neutral"
            if dlv is None:
                diags.append({"issue": "invalid delivery", "segment_id": sid, "value": a.get("delivery")})
                dlv = "normal"
            if spk not in reg_ids and spk not in temp_ids and spk not in (NARRATOR_ID, SYSTEM_ID, UNKNOWN_ID):
                diags.append({"issue": "invalid speaker id", "segment_id": sid, "value": spk})
                spk, needs, reason = UNKNOWN_ID, True, reason or review_reason("undefined_speaker", spk[:40])
            sg = str(a.get("speaker_guess") or "").strip()[:100]
            if spk == UNKNOWN_ID and sg and kind in SPEECH_KINDS:
                # "likely X": an existing entity by name, otherwise a provisional entity – kept for review
                hit = next((c["id"] for c in registry if sg == c["name"] or sg in (c.get("aliases") or [])), None) or \
                    next((c["temp_id"] for c in new_chars if sg == c["name"] or sg in c.get("aliases", [])), None)
                if hit is None:
                    hit = f"guess_{len(temp_ids) + 1}"
                    temp_ids.add(hit)
                    new_chars.append({"temp_id": hit, "name": sg, "provisional": True, "entity_type": "individual",
                                      "first_segment_id": sid, "aliases": [], "gender": "unknown", "age": "unknown",
                                      "description": "", "description_ko": None})
                spk, needs, guess = hit, True, True
                reason = review_reason("provisional_guess", sg)
            if spk == UNKNOWN_ID:
                needs = True
                reason = reason or review_reason("no_adjacent_attribution")
            try:
                conf = max(0.0, min(1.0, float(a.get("confidence"))))
            except (TypeError, ValueError):
                conf = DEFAULT_CONFIDENCE if a.get("confidence") is None else None
            cands = [str(c) for c in (a.get("speaker_candidates") or []) if isinstance(c, (str, int))][:5]
            ev = [e for e in (a.get("evidence_segment_ids") or []) if isinstance(e, str) and e in window_ids][:10]
            seen[sid] = {"segment_id": sid, "kind": kind, "speaker_id": spk, "speaker_candidates": cands,
                         "emotion": emo, "delivery": dlv, "confidence": conf, "needs_review": needs,
                         "review_reason": (str(reason)[:300] if reason else None), "evidence_segment_ids": ev,
                         **({"guess": True} if guess else {}),
                         "evidence_type": str(a.get("evidence_type") or "")[:40] or None}
        for s in source_segments:  # plain narration without a hint may be left out of the answer entirely
            if s["segment_id"] not in seen and not s.get("hint"):
                seen[s["segment_id"]] = {"segment_id": s["segment_id"], "kind": "narration", "speaker_id": NARRATOR_ID,
                                         "speaker_candidates": [], "emotion": "neutral", "delivery": "normal",
                                         "confidence": DEFAULT_CONFIDENCE, "needs_review": False, "review_reason": None,
                                         "evidence_segment_ids": [], "evidence_type": None}
        missing = [s for s in expected if s not in seen]
        updates = []
        for u in data.get("character_updates") or []:
            if isinstance(u, dict) and u.get("id") in reg_ids:
                upd = {"id": u["id"], "add_aliases": [str(x).strip()[:100] for x in (u.get("add_aliases") or [])
                                                      if str(x).strip()][:20]}
                for k in ("description_ko", "description"):  # display/profile text only when it was missing
                    v = str(u.get(k) or "").strip()[:500]
                    if v:
                        upd[k] = v
                g = str(u.get("gender") or "").strip().lower()
                if g in ("male", "female", "mixed") or str(u.get("age") or "").strip():
                    upd["gender_info"] = {"gender": g or None, "age": str(u.get("age") or "").strip()[:20] or None,
                                          "confidence": _conf(u.get("gender_confidence")),
                                          "quote": str(u.get("gender_quote") or "").strip()[:160] or None,
                                          "segment_id": u.get("gender_segment_id")
                                          if isinstance(u.get("gender_segment_id"), str) else None}
                updates.append(upd)
        resolutions = []
        for r in data.get("entity_resolutions") or []:
            if not isinstance(r, dict) or r.get("entity_id") not in reg_ids:
                continue
            to = r.get("resolved_to")
            to = str(to) if to and (str(to) in reg_ids or str(to) in temp_ids) else None
            nn = str(r.get("new_name") or "").strip()[:100] or None
            if to or nn:
                resolutions.append({"entity_id": r["entity_id"], "resolved_to": to, "new_name": nn,
                                    "reason": str(r.get("reason") or "")[:300],
                                    "evidence_segment_ids": [e for e in (r.get("evidence_segment_ids") or [])
                                                             if isinstance(e, str) and e in window_ids][:10]})
        traits = []
        for t in data.get("character_traits") or []:
            if not isinstance(t, dict):
                continue
            ent, cat = str(t.get("entity") or t.get("id") or ""), normalize_category(t.get("category"))
            quote = str(t.get("quote") or "").strip()
            if (ent in reg_ids or ent in temp_ids) and cat and quote and len(quote) <= 160:
                try:
                    tc = max(0.0, min(1.0, float(t.get("confidence"))))
                except (TypeError, ValueError):
                    tc = None
                traits.append({"entity": ent, "category": cat, "quote": quote[:120], "confidence": tc,
                               "segment_id": t.get("segment_id") if t.get("segment_id") in window_ids else None,
                               "en": str(t.get("en") or "").strip()[:120] or None})
        meta = ProviderMeta(provider=info.get("provider") or self.name, model=info.get("model") or self.model,
                            config_hash=self.config_hash(),
                            input_snapshot_hash=ctx.get("input_hash"), schema_version=1, unit_id=ctx.get("unit_id", ""),
                            diagnostics=diags, usage={"known": info["usage_known"], **(info["usage"] or {})})
        chars = new_chars + [{"update": u} for u in updates] + [{"resolve": r} for r in resolutions] + \
            [{"trait": t} for t in traits[:60]]
        scene = str(data.get("scene_summary") or "")[:500] or None
        if missing:
            # partial answer: everything valid is kept (annotations, characters, updates, traits, scene summary);
            # the caller fills deterministic omissions by rule and asks Groq only for the rest
            raise ValidationFailed(f"analysis omitted {len(missing)} segment(s)", details={
                "missing": missing, "partial": seen, "new_characters": chars, "scene_summary": scene, "meta": meta})
        return SourceAnnotations(annotations=[seen[s] for s in expected], characters=chars, scene_summary=scene,
                                 meta=meta)
