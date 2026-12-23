"""Protected-span heuristics for non-language strings (§0.3, §3.1 protected_span, AT-28/32).

Automatic detection only produces *suggestions*; a mere mix of Latin letters and
digits never confirms protection on its own – the user confirms/rejects in S1
(or S5). Confirmed spans are passed to translation as immutable placeholders and
verified byte-for-byte after translation.
"""
from __future__ import annotations

import re

_KEYBOARD_RUNS = ("asdf", "sdfg", "dfgh", "fghj", "ghjk", "hjkl", "qwer", "wert", "erty", "rtyu", "tyui",
                  "yuio", "uiop", "zxcv", "xcvb", "cvbn", "vbnm", "jkl;", "lkjh", "fdsa", "rewq", "vcxz")
_RARE_BIGRAMS = {"fd", "dsf", "sdf", "qx", "xq", "zx", "xz", "jq", "qj", "vq", "qv", "wq", "qz", "zq", "jx",
                 "xj", "kq", "qk", "vx", "xv", "fq", "qf", "pq", "qp", "gx", "xg", "jz", "zj", "vj", "jv"}
_ORDINAL = re.compile(r"^\d+(st|nd|rd|th|s|kg|km|cm|mm|m|g|ml|l|x|h|k|p|mb|gb|tb|hz|khz)$", re.I)
_VOWELS = set("aeiouyAEIOUYàáâãäåèéêëìíîïòóôõöùúûüýÿ")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9'’\-]*[A-Za-z0-9]|[A-Za-z0-9]")


def gibberish_score(token: str) -> float:
    t = token.strip("'’-")
    if len(t) < 4:
        return 0.0
    if _ORDINAL.match(t):
        return 0.0
    score = 0.0
    low = t.lower()
    letters = [c for c in t if c.isalpha()]
    has_digit = any(c.isdigit() for c in t)
    if letters and has_digit and re.search(r"[A-Za-z]\d+[A-Za-z]", t):
        score += 0.5
    if any(run in low for run in _KEYBOARD_RUNS):
        score += 0.5
    if len(letters) >= 6:
        vr = sum(1 for c in letters if c in _VOWELS) / len(letters)
        if vr == 0:
            score += 0.4
        elif len(letters) >= 8 and vr < 0.12:
            score += 0.3
    runs = re.findall(r"[b-df-hj-np-tv-xzB-DF-HJ-NP-TV-XZ]+", t)
    longest = max((len(r) for r in runs), default=0)
    if longest >= 6:
        score += 0.3
    elif longest == 5:
        score += 0.1
    rare = sum(1 for i in range(len(low) - 1) if low[i:i + 2] in _RARE_BIGRAMS)
    if rare >= 2:
        score += 0.3
    elif rare == 1:
        score += 0.1
    return min(1.0, round(score, 3))


def find_candidates(text: str, *, threshold: float = 0.6) -> list[dict]:
    """Return suggested protected spans [{start,end,text,score,reason}] for one segment text."""
    hits = []
    for m in _TOKEN.finditer(text):
        tok = m.group(0)
        if not re.search(r"[A-Za-z]", tok):
            continue
        s = gibberish_score(tok)
        if s >= threshold:
            hits.append([m.start(), m.end(), s])
    # merge neighbours separated only by spaces/hyphens/apostrophes (multi-word spells)
    merged: list[list] = []
    for h in hits:
        if merged and re.fullmatch(r"[\s\-'’]*", text[merged[-1][1]:h[0]] or ""):
            merged[-1][1] = h[1]
            merged[-1][2] = max(merged[-1][2], h[2])
        else:
            merged.append(h)
    out = []
    for s, e, sc in merged:
        out.append({"start": s, "end": e, "text": text[s:e], "score": sc,
                    "reason": "non_language_string_suspected"})
    return out


def make_placeholder(i: int) -> str:
    return f"⟦P{i}⟧"


PLACEHOLDER_RE = re.compile(r"⟦P(\d+)⟧")


def mask_protected(text: str, spans: list[dict], start_index: int = 1) -> tuple[str, dict[str, str]]:
    """Replace protected spans with immutable placeholders. spans use offsets in `text`."""
    mapping: dict[str, str] = {}
    out = []
    pos = 0
    for i, sp in enumerate(sorted(spans, key=lambda x: x["start"]), start=start_index):
        if sp["start"] < pos:
            continue
        ph = make_placeholder(i)
        mapping[ph] = text[sp["start"]:sp["end"]]
        out.append(text[pos:sp["start"]])
        out.append(ph)
        pos = sp["end"]
    out.append(text[pos:])
    return "".join(out), mapping


def unmask_protected(text: str, mapping: dict[str, str]) -> tuple[str, list[str]]:
    """Restore placeholders; returns (text, problems). Each placeholder must appear exactly once."""
    problems = []
    for ph, original in mapping.items():
        n = text.count(ph)
        if n == 0:
            problems.append(f"placeholder {ph} missing")
        elif n > 1:
            problems.append(f"placeholder {ph} duplicated")
        text = text.replace(ph, original)
    stray = PLACEHOLDER_RE.findall(text)
    if stray:
        problems.append(f"unknown placeholders: {stray}")
    return text, problems


def verify_preserved(text: str, originals: list[str]) -> list[str]:
    """Exact (case/digit/symbol-sensitive) presence check of each protected original."""
    problems = []
    for o in originals:
        if o not in text:
            problems.append(f"protected string altered or missing: {o!r}")
    return problems
