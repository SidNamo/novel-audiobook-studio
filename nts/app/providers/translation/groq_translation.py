"""S4 TranslationProvider backed by Groq (§5.2, §5.4, AT-07/26/28).

* protected spans are replaced by immutable placeholders ⟦Pn⟧ before the call and
  restored/verified byte-for-byte afterwards;
* the output must cover every input segment id in order (1:1, 1:N splits and
  N:1 merges of adjacent ids are allowed);
* risk checks: target script, numbers, glossary terms, omissions.
"""
from __future__ import annotations

import json
import re

from app.domain import languages
from app.domain.model import PROMPT_VERSION
from app.processing.langdetect import script_counts
from app.processing.protect import mask_protected, unmask_protected, verify_preserved
from app.providers.base import ProviderMeta, TranslatedSegments, ValidationFailed
from app.storage.files import stable_hash

STYLE_RULES = {
    "faithful": "FAITHFUL translation: keep the original meaning, nuance, honorific level and each character's "
                "speech style as closely as the target language allows.",
    "localized": "LOCALIZED translation: natural, idiomatic phrasing for target-language readers; adapt idioms and "
                 "cultural references while keeping every event, number, line of dialogue and system text.",
}

SYSTEM = """You are a professional literary translator producing an audiobook script.
Translate from {src} to {tgt} ({tgt_tag}). {style}
Hard rules:
- Translate EVERY input segment completely. Never summarize, omit, add, censor or explain.
- Keep placeholders like ⟦P1⟧ exactly as they are (they stand for untranslatable strings such as spells,
  alien speech or codes). Never translate, transliterate, respace or drop them.
- Keep numbers and system/status-window text; keep sound effects (render them naturally).
- Use the glossary target terms for names and terms consistently.
- Output one item per input segment by default. You may split one input into several items, or merge
  ADJACENT inputs that share the same speaker, only when the target language truly requires it.
  Never merge segments of different speakers.
- Each item lists the source segment ids it covers, in original order.
Return ONLY JSON: {{"segments":[{{"source_ids":["id"],"text":"translation"}}]}}"""

_SCRIPT_OK = {
    "Hang": {"Hang", "Hani"}, "Jpan": {"Kana", "Hani"}, "Hans": {"Hani"}, "Hant": {"Hani"}, "Latn": {"Latn"},
    "Cyrl": {"Cyrl"}, "Grek": {"Grek"}, "Arab": {"Arab"}, "Hebr": {"Hebr"}, "Thai": {"Thai"}, "Deva": {"Deva"},
    "Beng": {"Beng"},
}
_NUM = re.compile(r"\d+(?:[.,]\d+)?")


def script_ok(text: str, target: str, protected: list[str]) -> tuple[bool, float]:
    exp = languages.script_of(target)
    if not exp or exp not in _SCRIPT_OK:
        return True, 1.0
    t = text
    for p in protected:
        t = t.replace(p, " ")
    sc = script_counts(t)
    total = sum(sc.values())
    if total < 3:
        return True, 1.0
    ok_n = sum(v for k, v in sc.items() if k in _SCRIPT_OK[exp])
    ratio = ok_n / total
    return ratio >= 0.5, round(ratio, 3)


class GroqTranslationProvider:
    """Prompt-based S4 translation on an OpenAI-compatible chat client (Groq or Cloudflare). `aligner` (optional) is
    the provider used for the alignment helper when the alignment route differs from the translation route."""
    name = "groq"

    def __init__(self, client, model: str, aligner=None):
        self.client = client
        self.model = model
        self.name = getattr(client, "PROVIDER", None) or "groq"
        self.aligner = aligner

    def config_hash(self, style: str, target: str) -> str:
        return stable_hash({"provider": self.name, "model": self.model, "prompt": PROMPT_VERSION["translation"],
                            "style": style, "target": target})

    def translate(self, source_segments: list[dict], source_annotations: dict, source_lang: str, target_lang: str,
                  glossary: list[dict], context: dict, style: str, *, stage: str = "S4",
                  purpose: str = "translation") -> TranslatedSegments:
        masked = []
        maps = {}
        counter = 1
        for s in source_segments:
            mtext, mapping = mask_protected(s["text"], s.get("protected", []), start_index=counter)
            counter += len(mapping)
            maps[s["segment_id"]] = mapping
            ann = source_annotations.get(s["segment_id"], {})
            masked.append({"id": s["segment_id"], "text": mtext, "speaker": ann.get("speaker_name"),
                           "speaker_id": ann.get("speaker_id"), "kind": ann.get("kind")})
        rel_gloss = [{"source": g["source_term"], "target": g["target_term"]} for g in glossary]
        user = {"glossary": rel_gloss, "characters": context.get("characters", []),
                "previous_translation": context.get("previous", []), "segments": masked}
        messages = [{"role": "system", "content": SYSTEM.format(src=languages.english_name(source_lang),
                                                                 tgt=languages.english_name(target_lang),
                                                                 tgt_tag=target_lang, style=STYLE_RULES[style])},
                    {"role": "user", "content": json.dumps(user, ensure_ascii=False)}]
        total_chars = sum(len(s["text"]) for s in source_segments)
        items, info = self.client.chat_json(
            stage=stage, purpose=purpose, model=self.model, messages=messages, book_id=context.get("book_id"),
            edition_id=context.get("edition_id"), unit_id=context.get("unit_id"),
            snapshot_id=context.get("snapshot_id"), max_tokens=min(32768, 512 + total_chars * 4), temperature=0.2,
            n_units=len(source_segments),
            validate=lambda data, _info: validate_translation(data, source_segments, maps, target_lang, glossary))
        meta = ProviderMeta(provider=info.get("provider") or self.name, model=info.get("model") or self.model,
                            config_hash=self.config_hash(style, target_lang),
                            input_snapshot_hash=context.get("input_hash"), schema_version=1,
                            unit_id=context.get("unit_id", ""), usage={"known": info["usage_known"], **(info["usage"] or {})})
        return TranslatedSegments(segments=items, meta=meta)

    # ------------------------------------------------------------ profiles
    def translate_profiles(self, profiles: list[dict], source_lang: str, target_lang: str, context: dict) -> list[dict]:
        if not profiles:
            return []
        system = ("Localize character profiles for an audiobook from {src} to {tgt} ({tag}). For each character give the "
                  "display name as readers of the target language would see it (transliterate personal names, translate "
                  "titles/nicknames), aliases, and a short description in the target language. Keep the id unchanged. "
                  "Return ONLY JSON {{\"profiles\":[{{\"id\":\"\",\"display_name\":\"\",\"aliases\":[],\"description\":\"\"}}]}}")
        messages = [{"role": "system", "content": system.format(src=languages.english_name(source_lang),
                                                                 tgt=languages.english_name(target_lang), tag=target_lang)},
                    {"role": "user", "content": json.dumps({"profiles": profiles}, ensure_ascii=False)}]
        out, _ = self.client.chat_json(stage="S4", purpose="profile_translation", model=self.model, messages=messages,
                                       book_id=context.get("book_id"), edition_id=context.get("edition_id"),
                                       unit_id="profiles", max_tokens=4096, temperature=0.1, n_units=len(profiles),
                                       validate=lambda data, _info: _validate_profiles(data, profiles))
        return out

    # ------------------------------------------------------------ alignment
    def split_by_source(self, merged_text: str, sources: list[dict], target_lang: str, context: dict,
                        model: str) -> list[str]:
        """Alignment assist (the alignment route's connection + model): split a merged translation back per source segment."""
        system = ("You align a {tgt} translation to its source segments. Split the given translation into exactly one "
                  "piece per source segment, in order, WITHOUT changing any character: the pieces concatenated must equal "
                  "the translation (ignoring whitespace at piece boundaries). Return ONLY JSON {{\"pieces\":[\"...\"]}}")
        messages = [{"role": "system", "content": system.format(tgt=languages.english_name(target_lang))},
                    {"role": "user", "content": json.dumps({"translation": merged_text,
                                                            "sources": [{"id": s["segment_id"], "text": s["text"],
                                                                         "speaker_id": s.get("speaker_id")} for s in sources]},
                                                           ensure_ascii=False)}]
        out, _ = self.client.chat_json(stage="S4", purpose="alignment", model=model, messages=messages,
                                       book_id=context.get("book_id"), edition_id=context.get("edition_id"),
                                       unit_id=context.get("unit_id"), max_tokens=4096, temperature=0.0,
                                       n_units=len(sources),
                                       validate=lambda data, _info: _validate_pieces(data, sources, merged_text))
        return out


def _validate_profiles(data, profiles: list[dict]) -> list[dict]:
    ids = {p["id"] for p in profiles}
    out = []
    for p in (data.get("profiles") or []) if isinstance(data, dict) else []:
        if isinstance(p, dict) and p.get("id") in ids and str(p.get("display_name") or "").strip():
            out.append({"id": p["id"], "display_name": str(p["display_name"]).strip()[:100],
                        "aliases": [str(a)[:100] for a in (p.get("aliases") or []) if str(a).strip()][:20],
                        "description": str(p.get("description") or "")[:500]})
    if {p["id"] for p in out} != ids:
        raise ValidationFailed("profile translation did not return every character id")
    return out


def _validate_pieces(data, sources: list[dict], merged_text: str) -> list[str]:
    pieces = data.get("pieces") if isinstance(data, dict) else None
    if not isinstance(pieces, list) or len(pieces) != len(sources) or not all(isinstance(p, str) and p.strip() for p in pieces):
        raise ValidationFailed("alignment split returned wrong number of pieces")
    if re.sub(r"\s+", "", "".join(pieces)) != re.sub(r"\s+", "", merged_text):
        raise ValidationFailed("alignment split changed the text")
    return [p.strip() for p in pieces]


def validate_translation(data, source_segments: list[dict], maps: dict, target: str, glossary: list[dict]) -> list[dict]:
    if not isinstance(data, dict) or not isinstance(data.get("segments"), list) or not data["segments"]:
        raise ValidationFailed("translation response missing 'segments'", format_error=True)
    order = [s["segment_id"] for s in source_segments]
    pos = {sid: i for i, sid in enumerate(order)}
    src_by = {s["segment_id"]: s for s in source_segments}
    items = []
    flat: list[str] = []
    for it in data["segments"]:
        if not isinstance(it, dict):
            raise ValidationFailed("invalid item")
        ids = it.get("source_ids")
        if isinstance(ids, str):
            ids = [ids]
        text = it.get("text")
        if not isinstance(ids, list) or not ids or any(i not in pos for i in ids):
            raise ValidationFailed(f"unknown/missing source ids in item: {ids}")
        if not isinstance(text, str) or not text.strip():
            raise ValidationFailed(f"empty translation for {ids}")
        idx = [pos[i] for i in ids]
        if idx != list(range(idx[0], idx[0] + len(idx))):
            raise ValidationFailed(f"merged ids not contiguous/in order: {ids}")
        items.append({"source_ids": list(ids), "text": text.strip()})
        for i in ids:
            if not flat or flat[-1] != i:
                flat.append(i)
    if flat != order:
        raise ValidationFailed("translation does not cover all segments exactly once in order",)
    # group items per source set to restore placeholders
    out = []
    i = 0
    while i < len(items):
        group = [items[i]]
        ids = items[i]["source_ids"]
        j = i + 1
        while j < len(items) and items[j]["source_ids"] == ids:  # 1:N split pieces
            group.append(items[j])
            j += 1
        mapping = {}
        for sid in ids:
            mapping.update(maps.get(sid, {}))
        joined = "\u0001".join(g["text"] for g in group)
        restored, problems = unmask_protected(joined, mapping)
        if problems:
            raise ValidationFailed(f"protected placeholder problem for {ids}: {problems}")
        parts = restored.split("\u0001")
        originals = list(mapping.values())
        risk = []
        if verify_preserved(restored, originals):
            raise ValidationFailed(f"protected string altered for {ids}")
        src_text = " ".join(src_by[s]["text"] for s in ids)
        ok, ratio = script_ok(restored.replace("\u0001", " "), target, originals)
        if not ok:
            risk.append({"type": "language_mismatch", "detail": f"target script ratio {ratio}"})
        src_nums = sorted(_NUM.findall(src_text))
        tgt_nums = sorted(_NUM.findall(restored))
        if src_nums != tgt_nums:
            risk.append({"type": "number_mismatch", "detail": f"source {src_nums[:10]} vs target {tgt_nums[:10]}"})
        tl = len(restored.replace("\u0001", ""))
        if len(src_text) >= 40 and tl < len(src_text) * 0.2:
            risk.append({"type": "possible_omission", "detail": f"target {tl} chars vs source {len(src_text)} chars"})
        low_src = src_text.casefold()
        for g in glossary:
            if g["source_term"] and g["source_term"].casefold() in low_src and g["target_term"] not in restored:
                risk.append({"type": "glossary_mismatch", "detail": f"{g['source_term']} → {g['target_term']}"})
        for k, (g, txt) in enumerate(zip(group, parts)):
            out.append({"source_ids": ids, "text": txt.strip(), "part_index": k, "part_count": len(group),
                        "preserved": [o for o in originals if o in txt], "risk": risk if k == 0 else
                        [r for r in risk if r["type"] == "language_mismatch"]})
        i = j
    return out
