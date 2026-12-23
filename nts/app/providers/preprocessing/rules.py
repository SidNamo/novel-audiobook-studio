"""Conservative rule-based preprocessing (S1 default engine, §3).

Guarantees:
* never deletes or rewrites meaningful text; only whitespace/zero-width
  normalisation is auto-applied and every output char keeps its source offset;
* meaning-changing fixes (spacing after punctuation, OCR-like confusions,
  mojibake) are *proposals* that need approval;
* protected-string candidates and quote ambiguities are surfaced as hints;
* decorative separators are kept as `non_spoken` with a reason.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from typing import Iterable, Iterator

from app.processing.protect import find_candidates, gibberish_score
from app.providers.base import NormalizedChunk, ProviderMeta

PROVIDER = "rules"
RULES_VERSION = 2

_WS = set(" \t　    \r\n\f\v")
_ZERO_WIDTH = set("​‌‍﻿⁠")
_TERMINAL = set(".!?。！？…‥")
_CLOSERS = set("\"'”’」』»)]】）")
_ABBR = {"mr", "mrs", "ms", "dr", "st", "jr", "sr", "vs", "etc", "e.g", "i.e", "no", "prof", "mt", "fig", "vol",
         "ch", "p", "pp", "inc", "ltd", "co", "u.s", "a.m", "p.m"}

HEADING_PATTERNS = [
    (re.compile(r"^(제\s*[0-9０-９一二三四五六七八九十百千]+\s*[화장권부편회막])(\s|[.:：\-—–]|$)"), 0.95),
    (re.compile(r"^[0-9０-９]{1,4}\s*[화장회](\s|[.:：\-—–]|$)"), 0.9),
    (re.compile(r"^(프롤로그|에필로그|외전|서장|종장|막간|후기|작가의\s*말)(\s|[.:：\-—–(]|$)"), 0.9),
    (re.compile(r"^(chapter|chap\.|part|book|episode|prologue|epilogue|interlude|afterword)\b"
                r"(\s+([0-9]+|[ivxlcdm]+|[a-z]+))?\s*([.:\-—–]|$|\s)", re.I), 0.9),
    (re.compile(r"^第\s*[0-9０-９一二三四五六七八九十百千零〇]+\s*[章話话回節节卷部幕]"), 0.95),
    (re.compile(r"^(序章|終章|终章|序幕|尾声|尾聲|番外|プロローグ|エピローグ)"), 0.9),
    (re.compile(r"^#\s*[0-9]+"), 0.75),
    (re.compile(r"^[-=~〓]\s*([0-9０-９]{1,4}|서\s*문|서\s*장|종\s*장|후\s*기|프롤로그|에필로그|외\s*전|[一-龥]{1,4}|[가-힣]{1,2})\s*[-=~〓]$"), 0.75),
    (re.compile(r"^[0-9]{1,4}\.?$"), 0.6),
]
SEPARATOR = re.compile(r"^[\s*＊\-–—=_~#◆◇■□●○★☆·•.。…※♦♢+<>〜～]+$")
_MOJIBAKE = re.compile(r"(Ã[\x80-\xbfŒ-™]|Â[\x80-\xbf]|â€[\x80-\xbfŒ-™]|ì[\x80-\xbf]|ë[\x80-\xbf]|í[\x80-\xbf])")
_MISSING_SPACE = re.compile(r"(?<=[a-z가-힣])([.!?])(?=[A-Z가-힣])")
_OCR_TOKEN = re.compile(r"\b[A-Za-z]*[0-9|][A-Za-z0-9|]*\b")
_OCR_MAP = {"0": "o", "1": "l", "5": "s", "|": "l", "8": "b"}

Chars = list[tuple[str, int]]


# ----------------------------------------------------------------- reading
def iter_lines(path) -> Iterator[tuple[int, str]]:
    """Yield (start_offset, line_without_newline) in code points, streaming."""
    pos = 0
    with open(path, encoding="utf-8", newline="") as f:
        for line in f:
            body = line.rstrip("\r\n")
            yield pos, body
            pos += len(line)


def _ends_sentence(s: str) -> bool:
    s = s.rstrip()
    while s and s[-1] in _CLOSERS:
        s = s[:-1]
    return bool(s) and s[-1] in _TERMINAL


# ------------------------------------------------------- layout / hard wrap
_HANGUL = re.compile(r"[가-힣]+")
_BLANKISH = " \t　 "
# post-header ("글 정보") lines of BBS / web-novel captures: never split into kinds/speakers (§3.1)
_META_STRONG = [
    re.compile(r"^\s*(제\s*목|글\s*제\s*목)\s*[:：]"),
    re.compile(r"^\s*(보낸\s*이|올린\s*이|작성자|글\s*쓴\s*이|보낸\s*사람|게시자|등록자)\s*[:：]"),
    re.compile(r"(조\s*회\s*(수)?\s*[:：]\s*\d+|관련\s*자료\s*[:：]|추\s*천\s*[:：]\s*\d+)"),
    re.compile(r"^\s*(번\s*호|글\s*번\s*호|날\s*짜|등록일|작성일|게시일)\s*[:：]"),
]
_META_WEAK = [
    re.compile(r"^\s*\[\s*\d{1,8}\s*\]\s*$"),
    re.compile(r"^\s*\d{4}[-./]\d{1,2}[-./]\d{1,2}(\s+\d{1,2}:\d{2}(:\d{2})?)?\s*$"),
    re.compile(r"^\s*[-=_~─━]{5,}\s*$"),
]
# a join where the next line starts with one of these is a word cut by the wrap (no space)
_STRONG_CONT = {"을", "를", "은", "는", "의", "에", "와", "과", "로", "으로", "에서", "에게", "께서", "한테", "이랑",
                "부터", "까지", "처럼", "보다", "마저", "조차", "이나", "라고", "다고", "냐고", "자고", "는데", "은데",
                "인데", "지만", "어서", "아서", "여서", "었다", "았다", "였다", "했다", "다", "요", "죠", "며", "면서",
                "니까", "므로", "러자", "러운", "러나", "려고", "려는", "던", "든지", "도록", "니다", "습니다", "다.",
                "었고", "았고", "였고", "했고", "지", "게", "고", "서"}
_WEAK_CONT = {"이", "가", "도", "만", "나", "라", "란", "니", "네", "군"}


def char_width(c: str) -> int:
    return 2 if unicodedata.east_asian_width(c) in ("W", "F") else 1


def line_width(s: str) -> int:
    return sum(char_width(c) for c in s.rstrip(_BLANKISH))


def is_meta_line(body: str, in_block: bool = False) -> bool:
    if any(p.search(body) for p in _META_STRONG):
        return True
    return in_block and any(p.search(body) for p in _META_WEAK)


def post_title(text: str) -> str | None:
    m = re.search(r"(?:제\s*목|글\s*제\s*목)\s*[:：]\s*(.+?)(?:\s{2,}|관련\s*자료|$)", text)
    return m.group(1).strip()[:200] if m else None


class LayoutProfile:
    """Per-volume layout facts from one streaming pre-pass (bounded memory).

    hard_wrap: the text was broken at a fixed display width (old BBS/terminal captures), so line ends are not
    paragraph ends. width/slack are in display columns (wide CJK = 2). spaces_kept: wrapped lines keep the
    space at the break (then a break without whitespace is a word cut). vocab: interior Hangul tokens."""

    def __init__(self):
        self.hard_wrap = False
        self.width = 0
        self.slack = 0
        self.lines = 0
        self.band_fraction = 0.0
        self.open_end_fraction = 0.0
        self.spaces_kept = False
        self.char_wrap = False
        self.vocab: Counter = Counter()
        self.prefix2: Counter = Counter()   # first two syllables of interior Hangul words
        self.prefix1: Counter = Counter()
        self.vocab_tokens = 0

    def as_dict(self) -> dict:
        return {"hard_wrap": self.hard_wrap, "width": self.width, "slack": self.slack, "lines": self.lines,
                "band_fraction": round(self.band_fraction, 3), "open_end_fraction": round(self.open_end_fraction, 3),
                "spaces_kept": self.spaces_kept, "char_wrap": self.char_wrap}

    def is_full(self, body: str) -> bool:
        return self.hard_wrap and line_width(body) >= self.width - self.slack


VOCAB_MAX = 300_000


def analyze_layout(path) -> LayoutProfile:
    prof = LayoutProfile()
    hist: Counter = Counter()
    ends: list[tuple[int, bool, bool]] = []  # sampled (width, open_end, edge_space) – bounded
    in_meta = False
    for _, body in iter_lines(path):
        if not body.strip():
            in_meta = False
            continue
        if is_meta_line(body, in_meta):
            in_meta = True
            continue
        in_meta = False
        w = line_width(body)
        if w < 8:
            continue
        hist[w] += 1
        if len(ends) < 200_000:
            ends.append((w, not _ends_sentence(body), body[-1:] in _BLANKISH or body[:1] in _BLANKISH))
    n = sum(hist.values())
    prof.lines = n
    if n < 20:
        return prof
    acc, width = 0, 0
    for w in sorted(hist):
        acc += hist[w]
        if acc >= 0.9 * n:
            width = w
            break
    slack = max(6, int(width * 0.2))
    band = [e for e in ends if width - slack <= e[0] <= width + 2]
    prof.width, prof.slack = width, slack
    prof.band_fraction = len(band) / max(1, len(ends))
    prof.open_end_fraction = sum(1 for e in band if e[1]) / max(1, len(band))
    prof.hard_wrap = width <= 200 and prof.band_fraction >= 0.45 and prof.open_end_fraction >= 0.35
    if not prof.hard_wrap:
        return prof
    prof.spaces_kept = sum(1 for e in band if e[2]) >= max(3, 0.05 * len(band))
    # interior Hangul tokens (first/last token of a wrapped line may be a fragment → not counted)
    cut = total = 0
    prev = None
    for _, body in iter_lines(path):
        toks = body.split()
        for t in toks[1:-1]:
            for h in _HANGUL.findall(t):
                prof.vocab_tokens += 1
                if h in prof.vocab or len(prof.vocab) < VOCAB_MAX:
                    prof.vocab[h] += 1
                if len(h) >= 2 and (h[:2] in prof.prefix2 or len(prof.prefix2) < VOCAB_MAX):
                    prof.prefix2[h[:2]] += 1
                if len(h) == 1:
                    prof.prefix1[h] += 1
        if prev is not None and body.strip() and prof.is_full(prev) and not _ends_sentence(prev):
            b = body.lstrip(_BLANKISH)
            if prev.rstrip(_BLANKISH)[-1:].isalpha() and b[:1].isalpha():
                total += 1
                m = _HANGUL.match(b)
                if m and m.group(0) in _STRONG_CONT:
                    cut += 1
        prev = body if body.strip() else None
    prof.char_wrap = total >= 5 and cut / total >= 0.08
    return prof


def decide_join(a: str, b: str, prof: LayoutProfile, in_quote: bool = False) -> tuple[str, bool, str]:
    """How to join wrapped line `a` with continuation `b`: (separator, uncertain, reason)."""
    if a[-1:] in _BLANKISH or b[:1] in _BLANKISH:
        return " ", False, "줄 경계에 공백 있음"
    ac, bc = a[-1:], b[:1]
    if in_quote and bc in ("\"", "”", "」", "』", "’", "'"):
        return "", False, "닫는 따옴표"
    if not ac or not bc:
        return " ", False, ""
    a_h, b_h = bool(_HANGUL.match(ac)), bool(_HANGUL.match(bc))
    if not (a_h and b_h):
        if ac in _TERMINAL or ac in _CLOSERS or ac in ",，、;:" or bc in _DOUBLE_OPEN or bc in "([{【「『":
            return " ", False, "문장부호 경계"
        if a_h and (bc in _TERMINAL or bc in ",，、"):
            return "", False, "문장부호가 다음 줄로 넘어감"
        if ac.isdigit() and (bc.isdigit() or b_h):
            return "", True, "숫자가 줄에서 잘림"
        if ac.isalpha() and bc.isalpha() and ac.isascii() and bc.isascii():
            return " ", False, "영문 단어 경계"
        return " ", True, "문자 종류가 다른 경계"
    if prof.spaces_kept:
        return "", False, "원문이 줄 끝 공백을 보존 → 공백 없는 경계는 단어 잘림"
    at = _HANGUL.findall(a)[-1]
    bt = _HANGUL.match(b).group(0)
    v = prof.vocab
    big = prof.vocab_tokens >= 5000
    concat, a_seen, b_seen = v.get(at + bt, 0), v.get(at, 0), v.get(bt, 0)
    b_start = prof.prefix2.get(bt[:2], 0) if len(bt) >= 2 else prof.prefix1.get(bt, 0)
    join = space = 0
    why = []
    if bt in _STRONG_CONT or (len(bt) > 1 and bt[:2] in _STRONG_CONT and not b_seen):
        join += 2
        why.append(f"'{bt}'는 조사·어미")
    elif bt in _WEAK_CONT:
        join += 1
        why.append(f"'{bt}'는 조사일 수 있음")
    if concat:
        join += 2 if concat >= 2 else 1
        why.append(f"'{at + bt}'가 본문에 {concat}회")
    if a_seen and b_start >= 2 and bt not in _STRONG_CONT and bt not in _WEAK_CONT:
        space += 2
        why.append(f"'{at}'는 완결된 단어, '{bt[:2]}…'로 시작하는 단어가 본문에 있음")
    elif a_seen >= 2 and b_seen >= 2:
        space += 2
        why.append(f"'{at}'·'{bt}' 각각 단어로 쓰임")
    if big and not b_start and not concat:
        join += 1
    if big and not a_seen:
        join += 1
    if prof.char_wrap:
        join += 1
    else:
        space += 1
    sep = "" if join >= space else " "
    return sep, abs(join - space) < 2, ("단어 잘림으로 판단" if sep == "" else "단어 경계로 판단") + \
        (f" ({', '.join(why)})" if why else " (근거 부족)")


class Para(list):
    """A paragraph as [(char, source_pos)], plus how it was assembled."""

    def __init__(self, chars=(), kind: str = "text"):
        super().__init__(chars)
        self.kind = kind          # text | metadata | title_line
        self.joins: list[dict] = []  # {"pos": newline pos, "sep": " "|"", "uncertain": bool, "reason": str}
        self.lines = 1


def _quote_open(chars: list) -> bool:
    t = "".join(c for c, _ in chars)
    return t.count('"') % 2 == 1 or t.count("“") > t.count("”") or t.count("「") > t.count("」") \
        or t.count("『") > t.count("』")


_ONLY_CLOSERS = re.compile(r"^[\s\"”’'」』)\]】）.,!?…]+$")


def iter_paragraphs(path, profile: LayoutProfile | None = None) -> Iterator[Para]:
    """Group source lines into paragraphs without losing a single source offset.

    * plain text (one line = one paragraph): a line is a paragraph; it is joined with the next line only for
      obvious Latin hard wraps (no terminal punctuation, lowercase start) or when the next line is only a
      closing quote;
    * fixed-width hard-wrapped text (`profile.hard_wrap`): a full-width line that does not end a sentence, or any
      line inside an unclosed quotation, continues on the next line. Words cut by the wrap are joined without a
      space, word boundaries with a space (`decide_join`); uncertain joins are recorded for review;
    * post-header lines (제목/보낸이/조회/관련자료/[번호]) form one `metadata` paragraph;
    * a short line between blank lines without sentence punctuation is a `title_line` (a hint for S2)."""
    prof = profile or LayoutProfile()
    cur: Para | None = None
    prev_body = ""
    prev_blank = True
    pending: list[tuple[int, str]] = []
    it = iter_lines(path)

    def nxt():
        if pending:
            return pending.pop(0)
        return next(it, None)

    def peek():
        if not pending:
            x = next(it, None)
            if x is None:
                return None
            pending.append(x)
        return pending[0]

    while True:
        item = nxt()
        if item is None:
            break
        start, body = item
        if not body.strip():
            if cur:
                yield cur
            cur, prev_body, prev_blank = None, "", True
            continue
        chars = [(ch, start + i) for i, ch in enumerate(body)]
        nl_prev = start - 1  # position of the newline that ended the previous line (\n of \r\n)
        if is_meta_line(body, cur is not None and cur.kind == "metadata"):
            if cur is not None and cur.kind == "metadata":
                cur.append((" ", nl_prev))
                cur.extend(chars)
                cur.lines += 1
            else:
                if cur:
                    yield cur
                cur = Para(chars, "metadata")
            prev_body, prev_blank = body, False
            continue
        if cur is not None and cur.kind == "metadata":
            yield cur
            cur = None
        stripped = body.strip(_BLANKISH)
        if cur is not None and _ONLY_CLOSERS.match(body) and _quote_open(cur):
            cur.extend(c for c in chars if c[0] not in _BLANKISH)  # lone closing quote belongs to the utterance
            cur.joins.append({"pos": nl_prev, "sep": "", "uncertain": False, "reason": "닫는 따옴표만 있는 줄"})
            cur.lines += 1
            prev_body = body
            continue
        join, sep, unc, why = False, " ", False, ""
        if cur is not None and cur.kind == "text":
            if prof.hard_wrap:
                if _quote_open(cur) and len(cur) < 1500:
                    join = True
                elif prof.is_full(prev_body) and not _ends_sentence(prev_body):
                    join = True
                if join:
                    sep, unc, why = decide_join(prev_body, body, prof, _quote_open(cur))
            elif not _ends_sentence(prev_body) and stripped[:1].islower() and stripped[:1].isascii() \
                    and prev_body.rstrip()[-1:].isalpha():
                join, why = True, "영문 줄바꿈"
        if join:
            if sep:
                cur.append((" ", nl_prev))  # newline → space (the space maps to the newline char)
            cur.extend(chars)
            cur.joins.append({"pos": nl_prev, "sep": sep, "uncertain": unc, "reason": why})
            cur.lines += 1
        else:
            if cur:
                yield cur
            nx = peek()
            nx_blank = nx is None or not nx[1].strip()
            if prev_blank and nx_blank and len(stripped) <= 20 and line_width(stripped) <= 30 \
                    and not _ends_sentence(stripped) and stripped[:1] not in _DOUBLE_OPEN and stripped[-1:] not in ",":
                cur = Para(chars, "title_line")
            else:
                cur = Para(chars, "text")
        prev_body, prev_blank = body, False
    if cur:
        yield cur


# ----------------------------------------------------------- normalisation
def normalize(chars: Chars) -> tuple[Chars, Counter]:
    stats: Counter = Counter()
    out: Chars = []
    pending_ws: tuple[str, int] | None = None
    for ch, pos in chars:
        if ch in _ZERO_WIDTH:
            stats["zero_width_removed"] += 1
            continue
        if ch in _WS:
            if pending_ws is None:
                pending_ws = (ch, pos)
            else:
                stats["whitespace_collapsed"] += 1
            continue
        if pending_ws is not None:
            if out:
                if pending_ws[0] != " ":
                    stats["whitespace_normalized"] += 1
                out.append((" ", pending_ws[1]))
            else:
                stats["leading_whitespace_trimmed"] += 1
            pending_ws = None
        out.append((ch, pos))
    if pending_ws is not None:
        stats["trailing_whitespace_trimmed"] += 1
    return out, stats


def text_of(chars: Chars) -> str:
    return "".join(c for c, _ in chars)


def offset_map(chars: Chars) -> list[list[int]]:
    """Compress per-char source positions into [out_start, out_end, src_start, src_end] runs."""
    runs: list[list[int]] = []
    for i, (_, pos) in enumerate(chars):
        if runs and runs[-1][1] == i and runs[-1][3] == pos:
            runs[-1][1] += 1
            runs[-1][3] += 1
        else:
            runs.append([i, i + 1, pos, pos + 1])
    return runs


def heading_confidence(text: str) -> float:
    t = text.strip()
    if not t or len(t) > 80:
        return 0.0
    for pat, conf in HEADING_PATTERNS:
        if pat.search(t):
            return conf
    return 0.0


def is_separator(text: str) -> bool:
    t = text.strip()
    return len(t.replace(" ", "")) >= 3 and bool(SEPARATOR.match(t)) and not any(c.isalnum() for c in t)


# --------------------------------------------------------------- run split
_DOUBLE_OPEN = {'"': '"', "“": "”", "「": "」", "『": "』", "«": "»", "„": "“"}
_BRACKETS = {"[": "]", "【": "】"}


def split_runs(chars: Chars) -> list[tuple[str, Chars, dict]]:
    """Split a paragraph into narration / quote / thought / bracket runs."""
    t = text_of(chars)
    n = len(t)
    runs: list[tuple[str, Chars, dict]] = []
    i = 0
    last = 0

    def flush(upto: int):
        if upto > last:
            seg = chars[last:upto]
            if text_of(seg).strip():
                runs.append(("narration", seg, {}))

    while i < n:
        ch = t[i]
        close = None
        kind = None
        if ch in _DOUBLE_OPEN:
            close, kind = _DOUBLE_OPEN[ch], "quote"
        elif ch in _BRACKETS:
            close, kind = _BRACKETS[ch], "bracket"
        elif ch == "‘":
            close, kind = "’", "thought"
        elif ch == "'" and (i == 0 or not t[i - 1].isalnum()) and i + 1 < n and not t[i + 1].isspace():
            close, kind = "'", "thought"
        if close is None:
            i += 1
            continue
        j = i + 1
        found = -1
        while j < n:
            if t[j] == close:
                if close in ("'", "’") and j + 1 < n and t[j + 1].isalnum() and t[j - 1].isalnum():
                    j += 1  # apostrophe inside a word
                    continue
                found = j
                break
            j += 1
        if kind == "bracket" and found != -1:
            before = t[:i].rstrip()
            after = t[found + 1:]
            # an inline [term] inside a sentence stays narration; only a free-standing [block] is its own run
            if not ((not before or before[-1] in _TERMINAL or before[-1] in _CLOSERS) and (not after or after[0] == " ")):
                i = found + 1
                continue
        if found == -1:
            if kind in ("quote",):
                flush(i)
                runs.append((kind, chars[i:], {"unclosed": True}))
                last = n
                i = n
                break
            i += 1  # stray single quote / bracket → narration text
            continue
        end = found + 1
        while end < n and t[end] in _CLOSERS and t[end] != close:
            end += 1
        while end < n and (t[end] in _TERMINAL or t[end] in ",，、"):  # keep "…".  / ",  with the utterance
            end += 1
        flush(i)
        runs.append((kind, chars[i:end], {}))
        last = end
        i = end
    flush(n)
    # trim whitespace at run edges
    out = []
    for kind, seg, meta in runs:
        while seg and seg[0][0] == " ":
            seg = seg[1:]
        while seg and seg[-1][0] == " ":
            seg = seg[:-1]
        if seg:
            out.append((kind, seg, meta))
    return out


_SYSTEM_BRACKET = re.compile(r"(시스템|레벨|스킬|퀘스트|상태\s*창|알림|보상|획득|경험치|HP|MP|SP|EXP|LV|Lv|STR|DEX|INT|"
                             r"system|level|skill|quest|status|notice|[:：]\s*\S)", re.I)
_SFX_BRACKET = re.compile(r"^[\[【]\s*[^\]】]{1,8}[!！~…]+\s*[\]】]$")


def bracket_hint(text: str) -> str:
    """Brackets are not automatically `system` (§3.1): game window vs post info vs sound effect vs note."""
    if _SFX_BRACKET.match(text.strip()):
        return "sound_effect"
    if _SYSTEM_BRACKET.search(text):
        return "system"
    return "bracket"


# Korean sentence endings that close a sentence even without punctuation ("…했다 그는…").
_KO_END = re.compile(r"(?:[었았였했겠있없]다|[한된간온진친준낸본는]다|니다|[어아해]요|[에예]요|[군네지세까]요|죠)(?= )")
_KO_NOT_AFTER = re.compile(r"^ (하|해|했|고|며|면|보니|는|라|싶|던|든|라고|고는)")


def split_sentences(chars: Chars, max_len: int = 0) -> list[Chars]:
    t = text_of(chars)
    n = len(t)
    cuts = []
    for m in _KO_END.finditer(t):
        if not _KO_NOT_AFTER.match(t[m.end():]) and m.end() < n:
            cuts.append(m.end())
    i = 0
    while i < n:
        if t[i] in _TERMINAL:
            j = i
            while j + 1 < n and (t[j + 1] in _TERMINAL or t[j + 1] in _CLOSERS):
                j += 1
            if j + 1 >= n or t[j + 1] == " ":
                if t[i] == ".":
                    m = re.search(r"([A-Za-z.]+)\.$", t[:i + 1])
                    if m and m.group(1).lower().rstrip(".") in _ABBR:
                        i = j + 1
                        continue
                    if re.search(r"(^|\s)[A-Z]\.$", t[:i + 1]):  # initials "J. K."
                        i = j + 1
                        continue
                cuts.append(j + 1)
            i = j + 1
        else:
            i += 1
    pieces = []
    prev = 0
    for c in sorted(set(cuts)):
        if c > prev:
            pieces.append(chars[prev:c])
        prev = c
    if prev < n:
        pieces.append(chars[prev:])
    out = []
    for p in pieces:
        while p and p[0][0] == " ":
            p = p[1:]
        while p and p[-1][0] == " ":
            p = p[:-1]
        if p:
            out.append(p)
    return out


# ---------------------------------------------------------- suggestions
def suggestions_for(text: str, vocab: Counter | None) -> list[dict]:
    items = []
    if _MOJIBAKE.search(text):
        for enc in ("cp1252", "latin-1"):
            try:
                fixed = text.encode(enc).decode("utf-8")
            except (UnicodeEncodeError, UnicodeDecodeError):
                continue
            if fixed != text and not _MOJIBAKE.search(fixed):
                items.append({"item_type": "encoding", "risk": "risky", "start": 0, "end": len(text),
                              "original": text, "proposed": fixed, "confidence": 0.7,
                              "reason": f"mojibake suspected (UTF-8 decoded as {enc})"})
                break
    for m in _MISSING_SPACE.finditer(text):
        before = text[:m.start()]
        word = re.findall(r"[A-Za-z]+$", before)
        if word and word[0].lower() in _ABBR:
            continue
        items.append({"item_type": "correction", "risk": "low", "start": m.start(), "end": m.end(),
                      "original": m.group(1), "proposed": m.group(1) + " ", "confidence": 0.8,
                      "reason": "missing space after sentence punctuation"})
    if vocab:
        for m in _OCR_TOKEN.finditer(text):
            tok = m.group(0)
            if not re.search(r"[A-Za-z]", tok) or not re.search(r"[0-9|]", tok) or len(tok) < 3:
                continue
            if gibberish_score(tok) >= 0.6:
                continue
            cand = "".join(_OCR_MAP.get(c, c) for c in tok)
            if cand != tok and vocab.get(cand.lower(), 0) >= 3 and cand.isalpha():
                items.append({"item_type": "correction", "risk": "risky", "start": m.start(), "end": m.end(),
                              "original": tok, "proposed": cand, "confidence": 0.6,
                              "reason": f"OCR-like character confusion (‘{cand}’ appears {vocab[cand.lower()]}× elsewhere)"})
    return items


def build_vocab(path) -> Counter:
    vocab: Counter = Counter()
    for _, body in iter_lines(path):
        for w in re.findall(r"[A-Za-z]{3,}", body):
            vocab[w.lower()] += 1
    return vocab


# ----------------------------------------------------------------- provider
class RuleBasedPreprocessor:
    """PreprocessingProvider implementation (rules)."""

    name = PROVIDER

    def __init__(self, quote_max_chars: int = 400):
        self.quote_max_chars = quote_max_chars

    def process(self, source_chunk: list[Chars], source_ranges: list[tuple[int, int]], options: dict) -> NormalizedChunk:
        """source_chunk: paragraphs (list of (char, src_pos)); options: volume_ordinal, next_index,
        para_index, vocab, chapter_hook(callable(title_seg_text, src_start, conf) -> chapter_id)."""
        vol_ord = options["volume_ordinal"]
        idx = options["next_index"]
        para_idx = options.get("para_index", 0)
        vocab = options.get("vocab")
        on_heading = options["on_heading"]
        current_chapter = options["current_chapter"]
        segments: list[dict] = []
        items: list[dict] = []
        stats: Counter = Counter()
        for para in source_chunk:
            pkind = getattr(para, "kind", "text")
            joins = getattr(para, "joins", [])
            norm, st = normalize(para)
            stats.update(st)
            if not norm:
                continue
            para_idx += 1
            ptext = text_of(norm)
            conf = heading_confidence(ptext) if pkind != "metadata" else 0.0
            pieces: list[tuple[str, Chars, dict]]
            if pkind == "metadata":
                title = post_title(ptext)
                if options.get("body_since_heading", 1) > 0 or current_chapter == options.get("virtual_chapter"):
                    current_chapter = on_heading(title or ptext[:80], norm[0][1], 0.8, "post header (글 정보)")
                    options["body_since_heading"] = 0
                pieces = [("metadata", norm, {"post_title": title, "lines": getattr(para, "lines", 1)})]
                stats["metadata_blocks"] += 1
            elif conf > 0:
                if options.get("body_since_heading", 1) > 0 or current_chapter == options.get("virtual_chapter"):
                    current_chapter = on_heading(ptext, norm[0][1], conf, "heading pattern")
                    options["body_since_heading"] = 0
                pieces = [("title", norm, {"heading_confidence": conf})]
            elif is_separator(ptext):
                pieces = [("separator", norm, {})]
            elif pkind == "title_line":
                pieces = [("title_line", norm, {})]
            else:
                pieces = []
                for kind, run, meta in split_runs(norm):
                    if kind == "narration" or len(run) > self.quote_max_chars:
                        for s in split_sentences(run):
                            pieces.append((kind, s, meta))
                    else:
                        pieces.append((kind, run, meta))
                options["body_since_heading"] = options.get("body_since_heading", 0) + len(pieces)
            if joins:
                stats["lines_joined"] += len(joins)
                stats["lines_joined_nospace"] += sum(1 for j in joins if j["sep"] == "")
            first = True
            for kind, sc, meta in pieces:
                idx += 1
                seg_id = f"prep_v{vol_ord:02d}_{idx:06d}"
                text = text_of(sc)
                spoken = 1
                reason = None
                if kind == "separator":
                    spoken, reason = 0, "decorative_separator"
                elif kind == "metadata":
                    spoken, reason = 0, "post_metadata"
                elif not any(c.isalnum() for c in text):
                    spoken, reason = 0, "no_pronounceable_content"
                possible = {"quote": "dialogue", "thought": "thought", "title": "title", "title_line": "title",
                            "metadata": "metadata"}.get(kind)
                if kind == "bracket":
                    possible = bracket_hint(text)
                seg = {
                    "segment_id": seg_id, "chapter_id": current_chapter, "para_index": para_idx, "run_kind": kind,
                    "source_start": sc[0][1], "source_end": sc[-1][1] + 1, "base_text": text,
                    "preprocessed_text": text, "spoken": spoken, "non_spoken_reason": reason,
                    "possible_kind": possible, "offset_map": offset_map(sc), "paragraph_start": 1 if first else 0,
                    "meta": meta,
                }
                first = False
                segments.append(seg)
                for j in joins:
                    if not j["uncertain"] or not (sc[0][1] < j["pos"] < sc[-1][1]):
                        continue
                    k = next((i for i in range(1, len(sc)) if sc[i - 1][1] < j["pos"] <= sc[i][1]), None)
                    if k is None:
                        continue
                    has_space = sc[k][0] == " " and sc[k][1] == j["pos"]
                    ctx_txt = text[max(0, k - 8):k] + "|" + text[k + (1 if has_space else 0):k + 8 + (1 if has_space else 0)]
                    items.append({"segment_id": seg_id, "item_type": "line_join", "risk": "info",
                                  "original": " " if has_space else "", "proposed": "" if has_space else " ",
                                  "start": k, "end": k + 1 if has_space else k, "confidence": 0.5,
                                  "reason": f"줄바꿈 이음 확인: '{ctx_txt}' → {'공백으로 이음' if has_space else '공백 없이 이음'}"
                                            f" – {j['reason']}. 승인하면 반대로({'붙임' if has_space else '띄움'}) 바꿉니다"})
                if kind == "metadata":
                    items.append({"segment_id": seg_id, "item_type": "metadata", "risk": "info", "original": text[:200],
                                  "proposed": None, "start": 0, "end": len(text), "confidence": 0.9,
                                  "reason": "게시글 정보(글 정보) 블록 – 기본은 읽지 않음(post_metadata). "
                                            "승인하면 내레이터가 낭독합니다"})
                if meta.get("unclosed"):
                    items.append({"segment_id": seg_id, "item_type": "ambiguity", "risk": "info",
                                  "original": text[:80], "proposed": None, "start": 0, "end": len(text),
                                  "reason": "opening quote without closing quote – dialogue extent left for S2/S3",
                                  "confidence": 0.5})
                if kind == "title" and meta.get("heading_confidence", 1) < 0.8:
                    items.append({"segment_id": seg_id, "item_type": "chapter", "risk": "info", "original": text,
                                  "proposed": None, "start": 0, "end": len(text), "confidence": meta["heading_confidence"],
                                  "reason": "low-confidence chapter heading (kept as spoken title)"})
                if spoken:
                    for sug in suggestions_for(text, vocab):
                        items.append({"segment_id": seg_id, **sug})
                    for cand in find_candidates(text):
                        items.append({"segment_id": seg_id, "item_type": "protect", "risk": "risky",
                                      "original": cand["text"], "proposed": None, "start": cand["start"],
                                      "end": cand["end"], "confidence": cand["score"],
                                      "reason": "possible non-language string (spell / alien speech / code) – "
                                                "protect from correction & translation?"})
        meta = ProviderMeta(provider=self.name, model=None, config_hash=f"rules-v{RULES_VERSION}",
                            input_snapshot_hash=options.get("input_hash"), schema_version=1,
                            unit_id=options.get("unit_id", ""), diagnostics=[dict(stats)])
        options["next_index"] = idx
        options["para_index"] = para_idx
        options["current_chapter"] = current_chapter
        return NormalizedChunk(segments=segments, items=items, meta=meta)


def apply_edit(text: str, omap: list[list[int]], start: int, end: int, new: str) -> tuple[str, list[list[int]]]:
    """Replace text[start:end] with `new`, keeping the offset map consistent."""
    if not (0 <= start <= end <= len(text)):
        raise ValueError("edit range out of bounds")
    delta = len(new) - (end - start)
    src_lo = src_hi = None
    out: list[list[int]] = []
    for os_, oe, ss, se in omap:
        if oe <= start:
            out.append([os_, oe, ss, se])
        elif os_ >= end:
            out.append([os_ + delta, oe + delta, ss, se])
        else:
            # overlapping run: keep non-overlapping prefix/suffix, record covered src range
            if os_ < start:
                out.append([os_, start, ss, ss + (start - os_)])
            lo = ss + max(0, start - os_)
            hi = ss + min(oe, end) - os_
            src_lo = lo if src_lo is None else min(src_lo, lo)
            src_hi = hi if src_hi is None else max(src_hi, hi)
            if oe > end:
                out.append([end + delta, oe + delta, ss + (end - os_), se])
    if src_lo is None:  # pure insertion: anchor to the source position at `start`
        anchor = None
        for os_, oe, ss, se in omap:
            if os_ <= start <= oe:
                anchor = ss + (start - os_)
                break
        src_lo = src_hi = anchor if anchor is not None else (omap[-1][3] if omap else 0)
    if new:
        out.append([start, start + len(new), src_lo, src_hi])
    out.sort(key=lambda r: r[0])
    return text[:start] + new + text[end:], out


def src_to_out(omap: list[list[int]], src: int) -> int | None:
    for os_, oe, ss, se in omap:
        if ss <= src < se:
            return os_ + min(src - ss, oe - os_ - 1)
    return None


def out_to_src(omap: list[list[int]], out: int) -> int | None:
    for os_, oe, ss, se in omap:
        if os_ <= out < oe:
            if oe - os_ == se - ss:
                return ss + (out - os_)
            return ss
    return None
