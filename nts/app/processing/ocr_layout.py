"""Layout-based clean-up of OCR pages into paragraphs (TASK-088 step 5).

OCR gives lines with positions (left edge, top, width, height, confidence – `providers/ocr/tesseract.py`). A book page
wraps sentences at the page width, repeats a running head / page number on every page and sometimes comes back from
OCR with Korean syllables spaced apart. From the line geometry this module rebuilds the text the way it was written:

1. running heads / footers / page numbers – short lines in the top or bottom 8 % of the page that are a page number
   (``12``, ``- 12 -``, ``12/300``) or repeat (digits ignored) on at least 3 pages and 30 % of the pages → removed and
   listed (the user can bring one back – `keep`).
2. paragraphs – a line starts a new paragraph when it is indented (≥ 0.8 line height right of the page's body margin),
   after a larger vertical gap (> 1.6 × the usual line pitch), after a short line that ends a sentence, or when it
   opens a quotation (" “ 「 『 ‘ ') while the previous paragraph is not inside an open quotation; otherwise it
   continues the previous line (also across a page break).
3. joining – Latin: a space, or nothing for an end-of-line hyphen before a lower-case letter (``exam-`` + ``ple``);
   Japanese / Chinese: nothing; Korean: a space (Korean typesetting breaks lines between words).
4. Korean OCR spacing – four or more one-syllable Hangul tokens in a row (``그 는 문 을``) are joined; joined words are
   left to the S1 spacing suggestions.

Pages without line geometry (a PDF text layer, a page the user typed) are kept as they are – their line breaks are the
author's or the user's. The output is one paragraph per block separated by a blank line, which the S1 preprocessing
already reads as paragraphs; `layout.jsonl` next to the volume keeps each paragraph's pages and signals.
"""
from __future__ import annotations

import re
import statistics
from dataclasses import dataclass, field

ZONE = 0.08
HEADER_MAX_CHARS = 40
REPEAT_MIN_PAGES = 3
REPEAT_MIN_SHARE = 0.3
INDENT_EM = 0.8
GAP_FACTOR = 1.6
SHORT_EM = 2.0

_PAGE_NO = re.compile(r"^[\s\-–—·•\[\(]*(?:p\.?\s*)?\d{1,4}(?:\s*/\s*\d{1,4})?[\s\-–—·•\]\)]*$", re.I)
_SENT_END = re.compile(r"[.!?。！？…」』”’\"')\]]\s*$")
_OPEN_Q = "\"“「『‘'"
_PAIRS = {"“": "”", "「": "」", "『": "』", "‘": "’"}
_HANGUL = re.compile(r"[가-힣]")
_CJK = re.compile(r"[぀-ヿ一-鿿]")
_SYLLABLE_RUN = re.compile(r"(?<![가-힣])((?:[가-힣] ){3,}[가-힣])(?![가-힣])")


@dataclass
class Para:
    text: str
    pages: list[str] = field(default_factory=list)
    indent: bool = False
    dialogue: bool = False
    lines: int = 0
    spacing_fixed: int = 0

    def as_dict(self) -> dict:
        return {"pages": self.pages, "indent": self.indent, "dialogue": self.dialogue, "lines": self.lines,
                "spacing_fixed": self.spacing_fixed, "chars": len(self.text)}


def _norm(t: str) -> str:
    return re.sub(r"\d+", "#", re.sub(r"\s+", "", t))


def find_running_lines(pages: list[dict]) -> set[tuple[str, int]]:
    """(page_id, line index) of running heads / footers / page numbers."""
    cand: dict[str, list[tuple[str, int]]] = {}
    out: set[tuple[str, int]] = set()
    geo = [p for p in pages if p.get("lines") and p.get("height")]
    for p in geo:
        h = p["height"]
        for i, ln in enumerate(p["lines"]):
            t = (ln.get("text") or "").strip()
            if not t or len(t) > HEADER_MAX_CHARS:
                continue
            top, bottom = ln["top"], ln["top"] + ln["height"]
            zone = "top" if top < h * ZONE else "bottom" if bottom > h * (1 - ZONE) else None
            if not zone:
                continue
            if _PAGE_NO.match(t):
                out.add((p["page_id"], i))
                continue
            cand.setdefault(f"{zone}:{_norm(t)}", []).append((p["page_id"], i))
    need = max(REPEAT_MIN_PAGES, int(len(geo) * REPEAT_MIN_SHARE + 0.999))
    for hits in cand.values():
        if len({pid for pid, _ in hits}) >= need:
            out.update(hits)
    return out


NOISE_CONF = 70.0


def _noise(ln: dict, prev: dict | None) -> bool:
    """A recognised 'line' that is no text: low confidence and either sitting on the line above (OCR found a second,
    phantom line over a real one) or a few marks without letters."""
    t = (ln.get("text") or "").strip()
    conf = ln.get("conf")
    if conf is None or conf >= NOISE_CONF:
        return False
    if prev is not None and ln["top"] < prev["top"] + prev["height"] * 0.6:
        return True
    letters = sum(1 for ch in t if ch.isalpha())
    return letters <= 2 and len(t) <= 4


def fix_syllable_spacing(t: str) -> tuple[str, int]:
    n = 0

    def rep(m):
        nonlocal n
        n += 1
        return m.group(1).replace(" ", "")
    return _SYLLABLE_RUN.sub(rep, t), n


def _join(prev: str, nxt: str) -> str:
    if not prev:
        return nxt
    if re.search(r"[A-Za-z]-$", prev) and re.match(r"[a-z]", nxt):
        return prev[:-1] + nxt
    if _CJK.search(prev[-1:]) and _CJK.search(nxt[:1]) and not _HANGUL.search(prev[-1:] + nxt[:1]):
        return prev + nxt
    return prev + " " + nxt


def _open_quote(text: str) -> bool:
    """Is a quotation still open at the end of the text?"""
    straight = text.count('"') % 2 == 1
    curly = any(text.count(o) > text.count(c) for o, c in _PAIRS.items())
    return straight or curly


def _metrics(lines: list[dict]) -> dict:
    lefts = sorted(ln["left"] for ln in lines)
    rights = sorted(ln["left"] + ln["width"] for ln in lines)
    hs = [ln["height"] for ln in lines if ln["height"] > 0] or [20]
    tops = sorted(ln["top"] for ln in lines)
    pitches = [b - a for a, b in zip(tops, tops[1:]) if b > a]
    return {"margin": lefts[len(lefts) // 4], "right": rights[int(len(rights) * 0.9)] if rights else 0,
            "em": statistics.median(hs), "pitch": statistics.median(pitches) if pitches else statistics.median(hs) * 1.6}


def paragraphs(pages: list[dict], keep: set[tuple[str, int]] | None = None) -> tuple[list[Para], list[dict]]:
    """pages (reading order): {page_id, lines?, height?, text} → paragraphs + the removed running lines."""
    running = find_running_lines(pages) - (keep or set())
    removed = []
    paras: list[Para] = []
    cur: Para | None = None
    prev_line: dict | None = None
    prev_m: dict | None = None

    def close():
        nonlocal cur
        if cur and cur.text.strip():
            paras.append(cur)
        cur = None

    for p in pages:
        lines = p.get("lines") or []
        if not lines or not p.get("height"):   # no geometry: the page text as it is
            close()
            for block in re.split(r"\n\s*\n", p.get("text") or ""):
                if block.strip():
                    paras.append(Para(block.strip("\n"), [p["page_id"]], lines=block.count("\n") + 1))
            prev_line = prev_m = None
            continue
        body = []
        for i, ln in enumerate(lines):
            if (p["page_id"], i) in running:
                removed.append({"page_id": p["page_id"], "line": i, "text": ln.get("text", ""), "why": "running"})
            elif (p["page_id"], i) not in (keep or set()) and _noise(ln, body[-1] if body else None):
                removed.append({"page_id": p["page_id"], "line": i, "text": ln.get("text", ""), "why": "noise"})
            elif (ln.get("text") or "").strip():
                body.append(ln)
        if not body:
            continue
        m = _metrics(body)
        if len(body) < 4 and prev_m:  # too few lines to know this page's margin: the previous page's
            m = {**m, "margin": prev_m["margin"], "em": prev_m["em"], "right": prev_m["right"]}
        for k, ln in enumerate(body):
            t, fixed = fix_syllable_spacing(ln["text"].strip())
            indent = ln["left"] - m["margin"] > INDENT_EM * m["em"]
            new = cur is None or indent
            if not new and prev_line is not None:
                if k > 0 and ln["top"] - prev_line["top"] > GAP_FACTOR * m["pitch"]:
                    new = True
                pm = prev_m or m
                short = prev_line["left"] + prev_line["width"] < pm["right"] - SHORT_EM * pm["em"]
                if short and _SENT_END.search(cur.text):
                    new = True
                if t[:1] in _OPEN_Q and not _open_quote(cur.text) and _SENT_END.search(cur.text):
                    new = True
            if new:
                close()
                cur = Para(t, [p["page_id"]], indent=indent, dialogue=t[:1] in _OPEN_Q, lines=1, spacing_fixed=fixed)
            else:
                cur.text = _join(cur.text, t)
                cur.lines += 1
                cur.spacing_fixed += fixed
                if p["page_id"] not in cur.pages:
                    cur.pages.append(p["page_id"])
            prev_line, prev_m = ln, m
    close()
    return paras, removed
