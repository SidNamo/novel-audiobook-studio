"""Optional Groq-assisted correction proposals for S1 (§3.1).

The model only *proposes* minimal substring replacements. Nothing is applied
without approval; proposals touching protected candidates are dropped.
"""
from __future__ import annotations

from app.domain.model import PROMPT_VERSION
from app.providers.base import NormalizedChunk, ProviderMeta
from app.storage.files import stable_hash

SYSTEM = """You are a conservative proofreading assistant for novel manuscripts in {lang}.
Find ONLY clear technical errors: OCR character confusions, broken spacing, obvious typos, broken punctuation
or encoding garbage. NEVER rewrite style, summarize, translate, censor or add content. NEVER touch words that look
like spells, alien speech, codes, invented names or intentionally strange strings.
Return JSON: {{"proposals":[{{"segment_id":"...","original":"exact substring","proposed":"replacement",
"reason":"short reason","confidence":0.0}}]}}. "original" must be copied exactly from the segment text.
Return {{"proposals":[]}} when nothing is clearly wrong."""


class GroqPreprocessor:
    name = "groq"

    def __init__(self, client, model: str):
        self.client = client
        self.model = model
        self.name = getattr(client, "PROVIDER", None) or "groq"

    def process(self, source_chunk: list[dict], source_ranges, options: dict) -> NormalizedChunk:
        lang = options.get("language") or "und"
        payload = [{"segment_id": s["segment_id"], "text": s["preprocessed_text"]} for s in source_chunk]
        import json
        messages = [{"role": "system", "content": SYSTEM.format(lang=lang)},
                    {"role": "user", "content": json.dumps({"segments": payload}, ensure_ascii=False)}]
        data, info = self.client.chat_json(stage="S1", purpose="preprocess", model=self.model, messages=messages,
                                           book_id=options.get("book_id"), unit_id=options.get("unit_id"),
                                           snapshot_id=options.get("snapshot_id"), max_tokens=4096, temperature=0.0,
                                           n_units=len(source_chunk))
        by_id = {s["segment_id"]: s for s in source_chunk}
        protected = options.get("protected", {})  # segment_id -> [(start,end)]
        items, diags = [], []
        for p in (data.get("proposals") or []) if isinstance(data, dict) else []:
            sid = p.get("segment_id")
            seg = by_id.get(sid)
            orig = p.get("original")
            new = p.get("proposed")
            if not seg or not isinstance(orig, str) or not isinstance(new, str) or not orig or orig == new:
                diags.append({"dropped": sid, "why": "invalid proposal shape"})
                continue
            text = seg["preprocessed_text"]
            pos = text.find(orig)
            if pos < 0:
                diags.append({"dropped": sid, "why": "original substring not found"})
                continue
            end = pos + len(orig)
            if any(not (end <= s or pos >= e) for s, e in protected.get(sid, [])):
                diags.append({"dropped": sid, "why": "touches protected candidate"})
                continue
            if len(new) < len(orig) * 0.5 and len(orig) > 10:
                diags.append({"dropped": sid, "why": "proposal deletes too much text"})
                continue
            try:
                conf = float(p.get("confidence") or 0.5)
            except (TypeError, ValueError):
                conf = 0.5
            items.append({"segment_id": sid, "item_type": "correction", "risk": "risky", "start": pos, "end": end,
                          "original": orig, "proposed": new, "reason": f"AI: {str(p.get('reason') or '')[:200]}",
                          "confidence": max(0.0, min(1.0, conf)), "provider": self.name, "model": self.model})
        meta = ProviderMeta(provider=self.name, model=self.model,
                            config_hash=stable_hash({"m": self.model, "pv": PROMPT_VERSION["preprocess"]}),
                            input_snapshot_hash=options.get("input_hash"), schema_version=1,
                            unit_id=options.get("unit_id", ""), diagnostics=diags,
                            usage={"known": info["usage_known"], **(info["usage"] or {})})
        return NormalizedChunk(segments=[], items=items, meta=meta)
