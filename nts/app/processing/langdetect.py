"""Local (no-API) natural-language detection (§2.3, §2.8, AT-01/28/32).

Encoding detection and language detection are separate concerns: this module
works on *decoded* text only. Script statistics decide CJK/Cyrillic/etc.; Latin
script languages are told apart with stop-word profiles. Gibberish tokens
(spells, alien speech, codes) are excluded so they never flip the book language.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from typing import Iterable

from app.processing.protect import gibberish_score

_WORD = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)?", re.UNICODE)

STOPWORDS: dict[str, set[str]] = {
    "en": set("the and of to in is was that he she it you i his her with for as on at but not they this had have be "
              "are were said what from by would there their them all could been so no if my me we an or do did".split()),
    "de": set("der die das und ist nicht ich sie er es ein eine zu den mit sich des auf für im dem auch wie war aber "
              "noch nur wenn schon mir mich dich du wir ihr hatte hat sein".split()),
    "fr": set("le la les et est un une des du que qui dans pas pour sur il elle je ne au avec ce se vous nous mais "
              "était lui son sa ses mon ma tu y en plus comme bien".split()),
    "es": set("el la los las y es un una de que en no por con para se lo su al como pero más yo del era muy ella "
              "le me mi tu ya está fue sus hay".split()),
    "it": set("il la le e è un una di che non per con si lo gli del della sono ma come anche io era mi ti ci "
              "nel alla delle questo quella sua suo".split()),
    "pt": set("o a os as e é um uma de que não em para com se do da no na mas por você eu ele ela foi dos das "
              "seu sua isso muito já está".split()),
    "nl": set("de het een en is van dat niet ik je hij zij met op te zijn maar voor er aan ook als bij nog wel".split()),
    "sv": set("och att det som en är på för med jag inte han hon av till var de den har men om så".split()),
    "pl": set("i w nie na się że to jest z do jak ale co tak jego jej już był była mnie".split()),
    "tr": set("ve bir bu da de ne için ile çok ama gibi olan daha sonra kadar ben sen".split()),
    "id": set("yang dan di itu dengan untuk tidak ini dari dalam akan pada saya ada juga kamu dia".split()),
}

_HANS_ONLY = set("们这说时会为国个来对后过还没让两开关门问见间东车长发书话动钱实点")
_HANT_ONLY = set("們這說時會為國個來對後過還沒讓兩開關門問見間東車長發書話動錢實點")


def _script(ch: str) -> str | None:
    o = ord(ch)
    if 0xAC00 <= o <= 0xD7A3 or 0x1100 <= o <= 0x11FF or 0x3130 <= o <= 0x318F:
        return "Hang"
    if 0x3040 <= o <= 0x30FF or 0x31F0 <= o <= 0x31FF or 0xFF66 <= o <= 0xFF9D:
        return "Kana"
    if 0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF or 0xF900 <= o <= 0xFAFF:
        return "Hani"
    if 0x0400 <= o <= 0x04FF:
        return "Cyrl"
    if 0x0370 <= o <= 0x03FF:
        return "Grek"
    if 0x0600 <= o <= 0x06FF:
        return "Arab"
    if 0x0590 <= o <= 0x05FF:
        return "Hebr"
    if 0x0E00 <= o <= 0x0E7F:
        return "Thai"
    if 0x0900 <= o <= 0x097F:
        return "Deva"
    if 0x0980 <= o <= 0x09FF:
        return "Beng"
    if ch.isalpha() and unicodedata.name(ch, "").startswith("LATIN"):
        return "Latn"
    return None


def script_counts(text: str) -> Counter:
    c: Counter = Counter()
    for ch in text:
        s = _script(ch)
        if s:
            c[s] += 1
    return c


def detect(text: str) -> tuple[str, float, dict]:
    """Detect the language of a short text. Returns (tag, confidence 0..1, detail)."""
    # Remove gibberish tokens before counting (they must not decide the language).
    tokens = _WORD.findall(text)
    gib = [t for t in re.findall(r"[A-Za-z0-9]{6,}", text) if gibberish_score(t) >= 0.6]
    cleaned = text
    for g in gib:
        cleaned = cleaned.replace(g, " ")
    sc = script_counts(cleaned)
    total = sum(sc.values())
    detail = {"scripts": dict(sc), "letters": total, "gibberish_tokens": len(gib)}
    if total < 3:
        return "und", 0.0, detail
    top, top_n = sc.most_common(1)[0]
    cjk = sc["Hang"] + sc["Kana"] + sc["Hani"]
    if cjk / total >= 0.3:
        if sc["Hang"] >= max(sc["Kana"], 1) and sc["Hang"] / max(cjk, 1) >= 0.3:
            return "ko", round(min(1.0, sc["Hang"] / total + 0.2), 3), detail
        if sc["Kana"] / max(cjk, 1) >= 0.05:
            return "ja", round(min(1.0, cjk / total), 3), detail
        hans = sum(1 for ch in cleaned if ch in _HANS_ONLY)
        hant = sum(1 for ch in cleaned if ch in _HANT_ONLY)
        tag = "zh-Hant" if hant > hans else "zh-Hans"
        detail["hans_hant"] = [hans, hant]
        return tag, round(min(1.0, cjk / total), 3), detail
    share = top_n / total
    if top == "Cyrl":
        uk = sum(1 for ch in cleaned.lower() if ch in "іїєґ")
        return ("uk" if uk >= 2 else "ru"), round(share, 3), detail
    simple = {"Grek": "el", "Hebr": "he", "Thai": "th", "Deva": "hi", "Beng": "bn"}
    if top in simple:
        return simple[top], round(share, 3), detail
    if top == "Arab":
        fa = sum(1 for ch in cleaned if ch in "پچژگ")
        return ("fa" if fa >= 2 else "ar"), round(share, 3), detail
    if top == "Latn":
        low = cleaned.lower()
        if sum(1 for ch in low if ch in "ơưđăạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ") >= 3:
            return "vi", round(share, 3), detail
        words = [w.lower() for w in tokens if gibberish_score(w) < 0.6]
        if not words:
            return "und", 0.0, detail
        scores = {lang: sum(1 for w in words if w in sw) for lang, sw in STOPWORDS.items()}
        best = max(scores, key=scores.get)
        hits = scores[best]
        detail["stopword_hits"] = {k: v for k, v in scores.items() if v}
        if hits == 0:
            return "und", 0.2, detail
        second = sorted(scores.values(), reverse=True)[1]
        margin = (hits - second) / max(hits, 1)
        coverage = hits / max(len(words), 1)
        conf = min(1.0, 0.45 + coverage * 1.2) * (0.6 + 0.4 * margin) * share
        return best, round(conf, 3), detail
    return "und", 0.1, detail


def detect_blocks(blocks: Iterable[tuple[int, int, str]], *, min_letters: int = 12,
                  max_mixed: int = 200) -> dict:
    """Aggregate detection over (start, end, text) blocks of a document.

    Returns main language, weighted confidence and mixed-language spans.
    """
    weight: Counter = Counter()
    conf_sum: Counter = Counter()
    per_block = []
    for start, end, text in blocks:
        lang, conf, d = detect(text)
        letters = d.get("letters", 0)
        if letters < min_letters or lang == "und":
            if d.get("gibberish_tokens"):
                per_block.append((start, end, "und", conf))
            continue
        weight[lang] += letters
        conf_sum[lang] += conf * letters
        per_block.append((start, end, lang, conf))
    total = sum(weight.values())
    if not total:
        return {"language": "und", "confidence": 0.0, "distribution": {}, "mixed_spans": [], "needs_review": True}
    main, w = weight.most_common(1)[0]
    share = w / total
    avg_conf = conf_sum[main] / w
    confidence = round(share * avg_conf, 3)
    mixed = [{"start": s, "end": e, "language": l, "confidence": c}
             for s, e, l, c in per_block if l != main][:max_mixed]
    dist = {k: round(v / total, 4) for k, v in weight.most_common()}
    return {"language": main, "confidence": confidence, "distribution": dist, "mixed_spans": mixed,
            "mixed_span_count": sum(1 for b in per_block if b[2] != main),
            "needs_review": confidence < 0.5 or share < 0.7}
