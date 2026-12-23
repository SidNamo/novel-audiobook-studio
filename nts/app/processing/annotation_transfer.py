"""AnnotationTransfer – carries confirmed S3 source annotations onto target-language segments (§5.2-1/3/5).

Deterministic first: IDs and classification codes are copied, never translated.
Only when one translated unit covers sources of *different* speakers do we try
the alignment-assist model; if that fails the unit is left `needs_review` with
no guessed speaker (never a silent bulk assignment).
"""
from __future__ import annotations

from collections import Counter

from app.providers.base import ProviderError, ValidationFailed


class AnnotationTransfer:
    def __init__(self, split_fn=None):
        """split_fn(merged_text, sources) -> list[str] | raises; None disables the alignment assist."""
        self.split_fn = split_fn

    def apply(self, source_annotations: dict[str, dict], items: list[dict], source_texts: dict[str, str],
              target_lang: str) -> list[dict]:
        """items: validated translation items {source_ids, text, part_index, part_count, preserved, risk}.
        Returns localized segment dicts (without ids/sequence)."""
        out: list[dict] = []
        for it in items:
            anns = [source_annotations[s] for s in it["source_ids"]]
            spoken_anns = [a for a in anns if a.get("speaker_id")]
            speakers = list(dict.fromkeys(a["speaker_id"] for a in spoken_anns))
            relation = "1:1"
            if len(it["source_ids"]) > 1:
                relation = "N:1"
            elif it.get("part_count", 1) > 1:
                relation = "1:N"
            risk = list(it.get("risk") or [])
            if len(speakers) > 1:
                pieces = None
                if self.split_fn is not None and it.get("part_count", 1) == 1:
                    try:
                        pieces = self.split_fn(it["text"], [{"segment_id": s, "text": source_texts[s],
                                                             "speaker_id": source_annotations[s].get("speaker_id")}
                                                            for s in it["source_ids"]])
                    except (ValidationFailed, ProviderError) as e:
                        risk.append({"type": "alignment_assist_failed", "detail": str(e)[:200]})
                        if isinstance(e, ProviderError) and e.wait_state:
                            raise
                if pieces:
                    for sid, piece in zip(it["source_ids"], pieces):
                        a = source_annotations[sid]
                        out.append(self._seg([sid], piece, a, "N:1→split", it, [r for r in risk if r["type"] != "alignment_assist_failed"],
                                             extra={"aligned_by": "alignment_model"}))
                    continue
                risk.append({"type": "multi_speaker_merge",
                             "detail": f"one translated unit covers speakers {speakers}; split or choose in S5"})
                seg = self._seg(it["source_ids"], it["text"], anns[0], relation, it, risk)
                seg.update({"speaker_id": None, "needs_review": True,
                            "speaker_candidates": speakers})
                out.append(seg)
                continue
            base = spoken_anns[0] if spoken_anns else anns[0]
            kinds = Counter(a.get("kind") for a in anns)
            emos = Counter(a.get("emotion") for a in anns)
            dels = Counter(a.get("delivery") for a in anns)
            seg = self._seg(it["source_ids"], it["text"], base, relation, it, risk)
            seg["kind"] = kinds.most_common(1)[0][0]
            seg["emotion"] = emos.most_common(1)[0][0]
            seg["delivery"] = dels.most_common(1)[0][0]
            if len(kinds) > 1:
                seg["risk"].append({"type": "kind_merge", "detail": dict(kinds)})
            out.append(seg)
        return out

    @staticmethod
    def _seg(source_ids, text, ann, relation, it, risk, extra=None) -> dict:
        blocking = {"multi_speaker_merge", "language_mismatch", "protected_altered", "translation_failed",
                    "possible_omission", "alignment_assist_failed"}
        r = [dict(x) for x in risk]
        return {"source_segment_ids": list(source_ids), "localized_text": text,
                "speaker_id": ann.get("speaker_id"), "kind": ann.get("kind"), "emotion": ann.get("emotion"),
                "delivery": ann.get("delivery"), "preserved_spans": it.get("preserved", []),
                "alignment": {"relation": relation, "part_index": it.get("part_index", 0),
                              "part_count": it.get("part_count", 1), **(extra or {})},
                "risk": r, "needs_review": any(x["type"] in blocking for x in r) or bool(r)}


def identity_transfer(source_annotations: dict[str, dict], segments: list[dict]) -> list[dict]:
    """Same source/target language: 1:1 copy, no API call (AT-06)."""
    out = []
    for s in segments:
        a = source_annotations[s["segment_id"]]
        out.append({"source_segment_ids": [s["segment_id"]], "localized_text": s["preprocessed_text"],
                    "speaker_id": a.get("speaker_id"), "kind": a.get("kind"), "emotion": a.get("emotion"),
                    "delivery": a.get("delivery"), "preserved_spans": [p["text"] for p in s.get("protected", [])],
                    "alignment": {"relation": "identity", "part_index": 0, "part_count": 1},
                    "risk": [], "needs_review": False})
    return out
