"""OCR language: decided from sample pages, never assumed (TASK-088).

"한국어 일 수 있고, 영어일 수 있고, 그 외 언어일 수 있고. 한 페이지 읽어서 그걸로 분석해봐야 알듯" – so before the whole book
is recognised, 1–3 pages that look like body text are read first:

1. samples: the included pages in reading order; a page with a usable PDF text layer gives its text directly, an image
   page is recognised. Pages with little text (cover, blank, part title) and table-of-contents pages (most lines end
   in a page number) are skipped.
2. script: Tesseract OSD (``--psm 0``) on the image, mapped to an OCR language bundle; the sample is recognised with it.
3. language: the local S0 detector (`langdetect.detect`) on the recognised text. When it disagrees with the bundle the
   page was read with (OSD was unsure / wrong), the page is read again with the detected language's bundle and checked
   once more.
4. result: the language the samples agree on (weighted by letters), its bundle (main + ``eng`` for words in English),
   the samples and the skipped pages – shown on the S0 screen; the user can change it before the whole book is read.
"""
from __future__ import annotations

import re
from collections import defaultdict

from app.processing import langdetect

# BCP 47 (as the S0 detector reports it) → Tesseract language data
LANG_TESS = {"ko": "kor", "ja": "jpn", "zh-Hans": "chi_sim", "zh-Hant": "chi_tra", "en": "eng", "de": "deu",
             "fr": "fra", "es": "spa", "it": "ita", "pt": "por", "nl": "nld", "sv": "swe", "pl": "pol", "tr": "tur",
             "id": "ind", "ru": "rus", "uk": "ukr", "el": "ell", "he": "heb", "th": "tha", "hi": "hin", "bn": "ben",
             "ar": "ara", "fa": "fas", "vi": "vie"}
LANG_KO = {"ko": "한국어", "ja": "일본어", "zh-Hans": "중국어(간체)", "zh-Hant": "중국어(번체)", "en": "영어", "de": "독일어",
           "fr": "프랑스어", "es": "스페인어", "it": "이탈리아어", "pt": "포르투갈어", "nl": "네덜란드어", "sv": "스웨덴어",
           "pl": "폴란드어", "tr": "터키어", "id": "인도네시아어", "ru": "러시아어", "uk": "우크라이나어", "el": "그리스어",
           "he": "히브리어", "th": "태국어", "hi": "힌디어", "bn": "벵골어", "ar": "아랍어", "fa": "페르시아어", "vi": "베트남어"}
# Tesseract OSD script name → the language to try first
OSD_LANG = {"Korean": "ko", "Hangul": "ko", "Japanese": "ja", "Katakana": "ja", "Hiragana": "ja", "Han": "zh-Hans",
            "HanS": "zh-Hans", "HanT": "zh-Hant", "Latin": "en", "Cyrillic": "ru", "Greek": "el", "Hebrew": "he",
            "Arabic": "ar", "Thai": "th", "Devanagari": "hi", "Bengali": "bn"}
MAX_SAMPLES = 3
MAX_TRIED = 10            # pages looked at before giving up on finding body text
MIN_SAMPLE_LETTERS = 60   # fewer letters → cover / blank / part title
SAMPLE_DPI = 200

_TOC_LINE = re.compile(r"(\.{2,}|…+|\s{2,}|·{2,})\s*\d{1,4}\s*$|\s\d{1,4}\s*$")


def supported() -> list[dict]:
    return [{"language": k, "name": LANG_KO[k], "tess": v} for k, v in LANG_TESS.items()]


def bundle_for(lang: str) -> str | None:
    """OCR language bundle for a language: the language + English (words in English inside the text)."""
    main = LANG_TESS.get(lang)
    if not main:
        return None
    return main if main == "eng" else f"{main}+eng"


def letters(text: str) -> int:
    return sum(1 for ch in text if ch.isalpha())


def looks_like_toc(text: str) -> bool:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) < 4:
        return False
    return sum(1 for ln in lines if _TOC_LINE.search(ln)) / len(lines) >= 0.5


def detect(ctx, book: dict, pages: list[dict], engine, *, text_layer=None, page_image=None) -> dict:
    """Pick sample pages and decide the language. `text_layer(page) -> str | None` gives a PDF page's usable text,
    `page_image(page, dpi) -> PIL image` the picture to recognise."""
    samples, skipped, missing = [], [], set()
    tried = 0
    for p in pages:
        if len(samples) >= MAX_SAMPLES or tried >= MAX_TRIED:
            break
        tried += 1
        s = {"page_id": p["page_id"], "name": p["name"], "folder": p.get("folder") or ""}
        txt = text_layer(p) if text_layer else None
        if txt is not None:
            s["method"] = "text_layer"
        else:
            if engine is None:
                skipped.append({**s, "reason": "OCR 엔진 없음"})
                continue
            im = page_image(p, SAMPLE_DPI)
            osd = engine.osd(im)
            s["osd_script"], s["osd_conf"] = osd.get("script"), osd.get("script_conf")
            first = OSD_LANG.get(osd.get("script") or "", "en")
            txt, used = _read(engine, im, first, missing)
            if txt is None:
                skipped.append({**s, "reason": f"{LANG_KO.get(first, first)} 언어 데이터를 받지 못함"})
                continue
            lg, _, _ = langdetect.detect(txt)
            if lg in LANG_TESS and lg != used and letters(txt) >= MIN_SAMPLE_LETTERS // 2:
                again, used2 = _read(engine, im, lg, missing)   # OSD was unsure or wrong: read with the detected one
                if again is not None:
                    txt, used = again, used2
            s["method"], s["read_as"] = "ocr", used
        n = letters(txt)
        if n < MIN_SAMPLE_LETTERS:
            skipped.append({**s, "reason": f"글자가 적음({n}자 – 표지·빈 쪽·간지)"})
            continue
        if looks_like_toc(txt):
            skipped.append({**s, "reason": "목차로 보임"})
            continue
        lg, conf, det = langdetect.detect(txt)
        samples.append({**s, "letters": n, "language": lg, "confidence": conf,
                        "excerpt": re.sub(r"\s+", " ", txt).strip()[:120]})
    return decide(samples, skipped, sorted(missing))


def _read(engine, im, lang: str, missing: set) -> tuple[str | None, str]:
    b = bundle_for(lang) or "eng"
    failed = engine.ensure(b.split("+"))
    if failed:
        missing.update(failed)
        b = "+".join(x for x in b.split("+") if x not in failed)
        if not b:
            return None, lang
    return engine.recognize(im, b).text, lang


def decide(samples: list[dict], skipped: list[dict], missing: list[str]) -> dict:
    if not samples:
        return {"language": None, "bundle": None, "name": None, "confidence": 0.0, "samples": [], "skipped": skipped,
                "missing_langs": missing, "secondary": [],
                "note": "본문으로 보이는 쪽을 찾지 못했습니다 – 언어를 직접 고르세요"}
    weight: dict[str, float] = defaultdict(float)
    for s in samples:
        weight[s["language"]] += s["letters"] * max(s["confidence"], 0.05)
    lang = max(weight, key=weight.get)
    total = sum(weight.values())
    agree = sum(1 for s in samples if s["language"] == lang) / len(samples)
    conf = round(min(1.0, (weight[lang] / total) * sum(s["confidence"] for s in samples if s["language"] == lang)
                     / max(1, sum(1 for s in samples if s["language"] == lang))), 3)
    others = sorted({s["language"] for s in samples if s["language"] != lang})
    return {"language": lang, "name": LANG_KO.get(lang, lang),
            "bundle": bundle_for(lang), "confidence": conf, "agreement": round(agree, 3), "samples": samples,
            "skipped": skipped, "missing_langs": missing, "secondary": others,
            "supported": lang in LANG_TESS,
            "note": None if lang in LANG_TESS else "이 언어는 OCR 미지원 – 텍스트 층이 있는 PDF만 읽을 수 있습니다"}
