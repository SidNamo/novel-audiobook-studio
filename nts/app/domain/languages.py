"""BCP 47 handling, language search and TTS capability mapping (§0.3, §5.1, §8.2).

There is no fixed list of allowed target languages: any well-formed BCP 47 tag
can be requested for translation. The table below only powers search/display.
"""
from __future__ import annotations

import re

# code -> (Korean name, English name, native name, expected script)
LANGUAGES: dict[str, tuple[str, str, str, str]] = {
    "ko": ("한국어", "Korean", "한국어", "Hang"),
    "en": ("영어", "English", "English", "Latn"),
    "ja": ("일본어", "Japanese", "日本語", "Jpan"),
    "zh-Hans": ("중국어(간체)", "Chinese (Simplified)", "简体中文", "Hans"),
    "zh-Hant": ("중국어(번체)", "Chinese (Traditional)", "繁體中文", "Hant"),
    "de": ("독일어", "German", "Deutsch", "Latn"),
    "fr": ("프랑스어", "French", "Français", "Latn"),
    "es": ("스페인어", "Spanish", "Español", "Latn"),
    "it": ("이탈리아어", "Italian", "Italiano", "Latn"),
    "pt": ("포르투갈어", "Portuguese", "Português", "Latn"),
    "pt-BR": ("포르투갈어(브라질)", "Portuguese (Brazil)", "Português (Brasil)", "Latn"),
    "ru": ("러시아어", "Russian", "Русский", "Cyrl"),
    "uk": ("우크라이나어", "Ukrainian", "Українська", "Cyrl"),
    "pl": ("폴란드어", "Polish", "Polski", "Latn"),
    "nl": ("네덜란드어", "Dutch", "Nederlands", "Latn"),
    "sv": ("스웨덴어", "Swedish", "Svenska", "Latn"),
    "da": ("덴마크어", "Danish", "Dansk", "Latn"),
    "no": ("노르웨이어", "Norwegian", "Norsk", "Latn"),
    "fi": ("핀란드어", "Finnish", "Suomi", "Latn"),
    "cs": ("체코어", "Czech", "Čeština", "Latn"),
    "hu": ("헝가리어", "Hungarian", "Magyar", "Latn"),
    "ro": ("루마니아어", "Romanian", "Română", "Latn"),
    "tr": ("튀르키예어", "Turkish", "Türkçe", "Latn"),
    "el": ("그리스어", "Greek", "Ελληνικά", "Grek"),
    "ar": ("아랍어", "Arabic", "العربية", "Arab"),
    "he": ("히브리어", "Hebrew", "עברית", "Hebr"),
    "fa": ("페르시아어", "Persian", "فارسی", "Arab"),
    "hi": ("힌디어", "Hindi", "हिन्दी", "Deva"),
    "bn": ("벵골어", "Bengali", "বাংলা", "Beng"),
    "th": ("태국어", "Thai", "ไทย", "Thai"),
    "vi": ("베트남어", "Vietnamese", "Tiếng Việt", "Latn"),
    "id": ("인도네시아어", "Indonesian", "Bahasa Indonesia", "Latn"),
    "ms": ("말레이어", "Malay", "Bahasa Melayu", "Latn"),
    "tl": ("타갈로그어", "Tagalog", "Tagalog", "Latn"),
    "sw": ("스와힐리어", "Swahili", "Kiswahili", "Latn"),
    "la": ("라틴어", "Latin", "Latina", "Latn"),
    "eo": ("에스페란토", "Esperanto", "Esperanto", "Latn"),
    "mn": ("몽골어", "Mongolian", "Монгол", "Cyrl"),
}

# Qwen3-TTS official language names (README, 10 major languages). Used to map a
# BCP47 tag to the `language=` argument. Membership is ALWAYS re-checked against
# the loaded model's get_supported_languages() before S6/S8 run (§6.1).
QWEN_LANGUAGE_NAMES = {
    "zh": "chinese", "en": "english", "ja": "japanese", "ko": "korean", "de": "german",
    "fr": "french", "ru": "russian", "pt": "portuguese", "es": "spanish", "it": "italian",
}

_TAG_RE = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z]{4})?(-([A-Za-z]{2}|\d{3}))?(-[A-Za-z0-9]{5,8})*$")


class LanguageError(ValueError):
    pass


def normalize_tag(value: str) -> str:
    """Normalize a user supplied language name or BCP 47 tag.

    * Chinese without explicit script defaults to Simplified (`zh-Hans`).
    * Unknown but well-formed tags are accepted (no fixed whitelist).
    """
    if value is None:
        raise LanguageError("language is required")
    v = value.strip()
    if not v:
        raise LanguageError("language is required")
    low = v.lower().replace("_", "-")
    # name lookup (Korean / English / native)
    for code, (ko, en, native, _s) in LANGUAGES.items():
        if low in (ko.lower(), en.lower(), native.lower()):
            return code
    if low in ("중국어", "chinese", "中文", "zh", "zh-cn", "zh-sg", "cmn", "zh-hans-cn"):
        return "zh-Hans"
    if low in ("zh-tw", "zh-hk", "zh-mo", "zh-hant-tw"):
        return "zh-Hant"
    if not _TAG_RE.match(v.replace("_", "-")):
        raise LanguageError(f"not a valid BCP 47 language tag or known language name: {value!r}")
    parts = v.replace("_", "-").split("-")
    out = [parts[0].lower()]
    for p in parts[1:]:
        if len(p) == 4 and p.isalpha():
            out.append(p.title())
        elif len(p) == 2 and p.isalpha():
            out.append(p.upper())
        else:
            out.append(p.lower() if not p.isdigit() else p)
    tag = "-".join(out)
    if tag == "zh":
        return "zh-Hans"
    return tag


def primary(tag: str | None) -> str:
    return (tag or "und").split("-")[0].lower()


def script_of(tag: str) -> str | None:
    if tag in LANGUAGES:
        return LANGUAGES[tag][3]
    for p in tag.split("-")[1:]:
        if len(p) == 4 and p.isalpha():
            return p.title()
    base = primary(tag)
    for code, meta in LANGUAGES.items():
        if primary(code) == base:
            return meta[3]
    return None


def same_language(a: str | None, b: str | None) -> bool:
    """True when no translation is needed (identity S4)."""
    if not a or not b:
        return False
    if primary(a) != primary(b):
        return False
    if primary(a) == "zh":  # script matters for Chinese
        sa, sb = script_of(a) or "Hans", script_of(b) or "Hans"
        return sa == sb
    return True


def display_name(tag: str | None) -> str:
    if not tag:
        return "미정"
    if tag in LANGUAGES:
        return f"{LANGUAGES[tag][0]} ({tag})"
    base = primary(tag)
    for code, meta in LANGUAGES.items():
        if code == base:
            return f"{meta[0]} ({tag})"
    return tag


def english_name(tag: str) -> str:
    if tag in LANGUAGES:
        return LANGUAGES[tag][1]
    base = primary(tag)
    if base in LANGUAGES:
        return f"{LANGUAGES[base][1]} ({tag})"
    return tag


def search(q: str, limit: int = 20) -> list[dict]:
    q = (q or "").strip().lower()
    out = []
    for code, (ko, en, native, _s) in LANGUAGES.items():
        hay = " ".join([code.lower(), ko.lower(), en.lower(), native.lower()])
        if not q or q in hay:
            out.append({"code": code, "name_ko": ko, "name_en": en, "native": native,
                        "qwen_tts_listed": primary(code) in QWEN_LANGUAGE_NAMES})
    if q and not out:
        try:
            tag = normalize_tag(q)
            out.append({"code": tag, "name_ko": tag, "name_en": tag, "native": tag,
                        "qwen_tts_listed": primary(tag) in QWEN_LANGUAGE_NAMES, "custom": True})
        except LanguageError:
            pass
    return out[:limit]


def qwen_language_name(tag: str, supported: list[str] | None,
                       extra_tags: dict[str, str] | None = None) -> str | None:
    """Map tag → Qwen language name only if the *loaded model* reports it as supported.

    * No nearest-language fallback (never map `yue`→`chinese`).
    * Region/script variants (`pt-BR`, `zh-Hant`) are NOT assumed to be supported;
      they need an explicit, operator-verified mapping (`QWEN_EXTRA_LANGUAGE_TAGS`).
    """
    if supported is None:
        return None
    sup = {s.lower() for s in supported}
    if extra_tags and tag in extra_tags:
        name = extra_tags[tag].lower()
        return name if name in sup else None
    if tag != primary(tag) and tag != "zh-Hans":
        return None
    name = QWEN_LANGUAGE_NAMES.get(primary(tag))
    if name is None or name not in sup:
        return None
    return name


def parse_extra_tags(raw: str | None) -> dict[str, str]:
    out = {}
    for part in (raw or "").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip() and v.strip():
                out[k.strip()] = v.strip().lower()
    return out
