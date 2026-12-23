"""Deterministic checks on S2 speaker attributions (§4.1 "근거·후보·검토 사유").

The LLM decides speakers, but a character speaker on a speech segment is only accepted when the response names
evidence segments (narration around the line, turn-taking, ...) that actually support it. The typical failure in
fiction is taking a *name that appears inside the quote* (vocative/mention: "강도현인가? …") as the speaker, or
taking the narration that attributes a *neighbouring* quote ("강도현은 … 일갈성을 토했다" belongs to the line
before it). Such attributions are turned into `unknown` + candidates + a review reason – never silently kept.

The opposite failure (the model answering `unknown` although the adjacent narration plainly reports who spoke) is
handled by `rescue`: a quote immediately followed by speech narration with exactly one known subject
("태린이 외치며 튀어나갔다", "강도현은 … 일갈성을 토했다"), or immediately preceded by narration that opens speech
("사내의 입이 열리며 … 목소리가 흘러나왔다"), gets that speaker with the narration as evidence.

Review reasons are codes from `REVIEW_CODES` ("code: detail"); the UI shows Korean labels.
"""
from __future__ import annotations

import re

from app.domain.model import NARRATOR_ID, SPEECH_KINDS, SYSTEM_ID, UNKNOWN_ID, review_reason

# narration that reports speech (Korean-centred, plus a few English/Japanese/Chinese verbs)
SPEECH_VERB = re.compile(
    r"(말[했하]|말을\s*(했|이었|꺼냈|건넸)|외[쳤치]|소리[쳤치]|소리를\s*(질렀|높였)|고함|중얼|토했|토하며|물었|되물|대답|답했|"
    r"내뱉|뇌까|일갈|속삭|흘러나왔|입이\s*열리|입을\s*열|입을\s*뗐|투덜|읊조|부르짖|호통|비웃[었으]|웃으며\s*말|덧붙였|말꼬리|"
    r"\bsaid\b|\basked\b|\breplied\b|\bshouted\b|\bwhispered\b|\bmuttered\b|\bcried\b|\byelled\b|"
    r"言った|叫んだ|呟いた|尋ねた|答えた|说道|说|问道|喊道|答道)")
# narration that OPENS speech of its subject (attributes the following quote)
OPENS_SPEECH = re.compile(r"(입이\s*열리|입을\s*열|입을\s*뗐|목소리가\s*흘러나|말을\s*꺼냈|말문을\s*열)")
_SUBJ = "(?:은|는|이|가|께서)"
_GEN_SPEECH = r"의\s*(?:입|목소리|입술)"   # "사내의 입이 열리며", "그녀의 목소리가"


def _subject_of(name: str, text: str) -> bool:
    n = re.escape(name)
    return bool(re.search(n + _SUBJ + r"(?=[\s,.]|$)", text)) or \
        bool(re.search(n + _GEN_SPEECH, text)) or \
        bool(re.search(r"\b" + n + r"\b\s+(said|asked|replied|shouted|whispered|muttered|cried)", text))


def owned_quote(window: list[dict], idx: int) -> str | None:
    """The speech segment that narration window[idx] attributes: a speech-verb narration right after a quote
    belongs to that quote; otherwise narration right before a quote introduces it."""
    seg = window[idx]
    if seg.get("is_speech"):
        return None
    prev = window[idx - 1] if idx > 0 else None
    nxt = window[idx + 1] if idx + 1 < len(window) else None
    if prev is not None and prev.get("is_speech") and SPEECH_VERB.search(seg["text"]) \
            and not OPENS_SPEECH.search(seg["text"]):
        return prev["segment_id"]
    if nxt is not None and nxt.get("is_speech"):
        return nxt["segment_id"]
    if prev is not None and prev.get("is_speech") and SPEECH_VERB.search(seg["text"]):
        return prev["segment_id"]
    return None


def _long_names(ns: list[str]) -> list[str]:
    return [n for n in ns if n and len(n) >= 2] or [n for n in ns if n]


def subjects(text: str, names: dict[str, list[str]]) -> list[str]:
    """Speaker ids whose name/alias is the grammatical subject (or speaking 'X의 입') of a narration."""
    return [cid for cid, ns in names.items() if any(_subject_of(n, text) for n in _long_names(ns))]


def guard(annotations: list[dict], window: list[dict], names: dict[str, list[str]]) -> list[dict]:
    """Check speech annotations against their evidence. `window` = ordered segments (previous context + chunk +
    following context) as {segment_id, text, is_speech}; `names` = speaker id → [name, aliases...].
    Returns the (possibly downgraded) annotations; each downgrade carries `guard` diagnostics."""
    pos = {w["segment_id"]: i for i, w in enumerate(window)}
    owners = {w["segment_id"]: owned_quote(window, i) for i, w in enumerate(window)}
    out = []
    for a in annotations:
        a = dict(a)
        spk = a.get("speaker_id")
        sid = a["segment_id"]
        if a.get("kind") not in SPEECH_KINDS or spk in (None, NARRATOR_ID, SYSTEM_ID, UNKNOWN_ID) or sid not in pos:
            out.append(a)
            continue
        text = window[pos[sid]]["text"]
        ev = [e for e in dict.fromkeys(a.get("evidence_segment_ids") or []) if e in pos and e != sid]
        spk_names = _long_names(names.get(spk, []))
        problem = None
        if not ev:
            problem = ("no_evidence", "화자 근거(evidence_segment_ids)가 없음")
        else:
            supporting = []
            contradicting = []
            for e in ev:
                w = window[pos[e]]
                if w.get("is_speech"):
                    supporting.append(e)  # turn-taking evidence (another line of the exchange)
                    continue
                own = owners.get(e)
                mentions = any(n in w["text"] for n in spk_names)
                is_subject = any(_subject_of(n, w["text"]) for n in spk_names)
                if own is not None and own != sid:
                    # continuation: "X은 … 중얼거렸다." right before this quote → X goes on speaking
                    if is_subject and pos[e] + 1 == pos[sid]:
                        supporting.append(e)
                    elif mentions:
                        contradicting.append((e, "evidence_other_quote", f"근거 서술 {e}는 다른 대사 {own}의 화자를 가리킴"))
                    continue
                others = [(cid, n) for cid, ns in names.items() if cid != spk for n in ns
                          if n and len(n) >= 2 and _subject_of(n, w["text"]) and not any(m in n or n in m for m in spk_names)]
                if own == sid and others and not is_subject:
                    contradicting.append((e, "evidence_subject_mismatch",
                                          f"근거 서술 {e}의 주어는 {others[0][1]}({others[0][0]})"))
                    a.setdefault("_alt", others[0][0])
                    continue
                supporting.append(e)
            in_quote = [n for n in spk_names if n in text]
            named_in_evidence = any(n in window[pos[e]]["text"] for e in supporting for n in spk_names)
            if contradicting and not supporting:
                problem = contradicting[0][1:]
            elif in_quote and not named_in_evidence:
                problem = ("name_only_in_quote", f"이름 '{in_quote[0]}'은 대사 안의 호칭·언급일 뿐 화자 근거가 아님")
            elif not supporting:
                problem = ("evidence_not_supporting", "근거로 든 구간이 이 대사의 화자를 뒷받침하지 않음")
        guess = a.get("guess") or str(a.get("review_reason") or "").startswith("provisional_guess")
        if problem and guess and problem[0] not in ("evidence_other_quote", "evidence_subject_mismatch"):
            # the model's own guess at an unregistered (provisional) speaker: keep it, but for review
            a.update({"needs_review": True,
                      "review_reason": a.get("review_reason") or review_reason("provisional_guess")})
        elif problem:
            cands = [c for c in [a.get("_alt"), spk, *(a.get("speaker_candidates") or [])] if c and c != UNKNOWN_ID]
            a.update({"speaker_id": UNKNOWN_ID, "needs_review": True,
                      "speaker_candidates": list(dict.fromkeys(cands))[:5],
                      "review_reason": review_reason(problem[0], f"{problem[1]} (모델 추정 {spk})"),
                      "guard": {"model_speaker": spk, "problem": problem[1], "code": problem[0], "evidence": ev}})
        a.pop("_alt", None)
        a.pop("guess", None)
        out.append(a)
    return out


def rescue(annotations: list[dict], window: list[dict], names: dict[str, list[str]]) -> list[dict]:
    """Fill `unknown` speech lines from adjacent attribution narration (see module doc). Only clear cues assign a
    speaker: speech narration right AFTER the quote with exactly one known subject, or narration right BEFORE it
    that opens speech ("X의 입이 열리며"). If the model had named someone else (downgraded by `guard`) the rule's
    speaker is kept for review. Weak cues (a subject in the preceding narration without a speech verb, or the
    previous line's speaker continuing) only become the first candidate – the line stays unknown."""
    pos = {w["segment_id"]: i for i, w in enumerate(window)}
    out = []
    for a in annotations:
        sid = a["segment_id"]
        if a.get("kind") not in SPEECH_KINDS or a.get("speaker_id") not in (None, UNKNOWN_ID) or sid not in pos:
            out.append(a)
            continue
        i = pos[sid]
        nxt = window[i + 1] if i + 1 < len(window) else None
        prv = window[i - 1] if i > 0 else None
        strong = weak = None
        if nxt is not None and not nxt.get("is_speech") and SPEECH_VERB.search(nxt["text"]) \
                and not OPENS_SPEECH.search(nxt["text"]):
            s = subjects(nxt["text"], names)
            if len(s) == 1:
                strong = (s[0], nxt["segment_id"])
        if strong is None and prv is not None and not prv.get("is_speech"):
            s = subjects(prv["text"], names)
            if len(s) == 1:
                if OPENS_SPEECH.search(prv["text"]):
                    strong = (s[0], prv["segment_id"])
                else:
                    weak = (s[0], prv["segment_id"])
        a = dict(a)
        if strong is None:
            if weak is not None:
                cands = [x for x in [weak[0], *(a.get("speaker_candidates") or [])] if x and x != UNKNOWN_ID]
                a["speaker_candidates"] = list(dict.fromkeys(cands))[:5]
            out.append(a)
            continue
        cid, ev = strong
        model_said = (a.get("guard") or {}).get("model_speaker")
        overrode = model_said is not None and model_said != cid
        cands = [x for x in [cid, *(a.get("speaker_candidates") or [])] if x and x != UNKNOWN_ID]
        a.update({"speaker_id": cid, "speaker_candidates": list(dict.fromkeys(cands))[:5],
                  "evidence_segment_ids": [ev], "evidence_type": "adjacent_narration", "rule": "adjacent_attribution"})
        if overrode:
            a.update({"needs_review": True, "confidence": min(a.get("confidence") or 0.6, 0.6),
                      "review_reason": review_reason("rule_overrode_model",
                                                     f"인접 서술 {ev}의 주어 {cid} (모델 추정 {model_said})")})
        else:
            a.update({"needs_review": False, "review_reason": None, "confidence": max(a.get("confidence") or 0, 0.75)})
        out.append(a)
    return out
