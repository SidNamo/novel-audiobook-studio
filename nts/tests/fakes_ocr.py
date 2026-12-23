"""Fake OCR engine for TASK-088 tests: no Tesseract needed. A page image is recognised by its pixels' fingerprint –
`FakeOCR.register(image, text, script=...)` says what a page 'contains'; `recognize` returns that text (with one line
per text line, indented lines start at a larger left edge) and counts calls, `osd` returns the registered script."""
from __future__ import annotations

import hashlib

from app.providers.ocr.tesseract import Line, PageResult


def fingerprint(im) -> str:
    g = im.convert("L").resize((48, 64))
    return hashlib.sha1(g.tobytes()).hexdigest()


class FakeOCR:
    name = "fake"

    def __init__(self, langs=("eng", "kor", "osd")):
        self.pages: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.osd_calls = 0
        self.langs = set(langs)
        self.downloadable: set[str] = set()
        self.downloads: list[str] = []
        self.fail: set[str] = set()   # fingerprints that raise

    def register(self, im, text: str, *, script: str | None = "Korean", conf: float = 92.0, indent=(),
                 lines: list[tuple] | None = None) -> str:
        """lines: exact (text, left, top, width, height, conf) rows instead of the generated ones."""
        fp = fingerprint(im)
        self.pages[fp] = {"text": text, "script": script, "conf": conf, "indent": set(indent), "lines": lines}
        return fp

    # engine interface -------------------------------------------------
    def available(self) -> bool:
        return True

    def installed(self) -> set[str]:
        return set(self.langs)

    def ensure(self, langs):
        failed = []
        for lg in langs:
            if lg in self.langs:
                continue
            if lg in self.downloadable:
                self.langs.add(lg)
                self.downloads.append(lg)
            else:
                failed.append(lg)
        return failed

    def osd(self, im) -> dict:
        self.osd_calls += 1
        p = self.pages.get(fingerprint(im))
        return {"script": p["script"], "script_conf": 2.0} if p and p["script"] else {}

    def recognize(self, im, langs: str, *, psm: int = 4) -> PageResult:
        fp = fingerprint(im)
        self.calls.append((fp, langs))
        if fp in self.fail:
            from app.providers.ocr.tesseract import OCRError
            raise OCRError("fake engine failure")
        p = self.pages.get(fp, {"text": "", "conf": 0.0, "indent": set()})
        if p.get("lines"):
            ls = [Line(*row) for row in p["lines"]]
            return PageResult(text="\n".join(x.text for x in ls), lines=ls, width=im.width, height=im.height,
                              confidence=p["conf"], langs=langs)
        lines, y = [], 100
        for i, t in enumerate(p["text"].split("\n")):
            if t.strip():
                lines.append(Line(t, 160 if i in p["indent"] else 110, y, max(10, im.width - 220), 40, p["conf"]))
            y += 70
        return PageResult(text=p["text"], lines=lines, width=im.width, height=im.height,
                          confidence=p["conf"] if lines else None, langs=langs)
