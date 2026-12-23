"""Local Tesseract OCR (TASK-088) – the `tesseract` command line, no network, no paid calls.

* ``osd(image)`` – script / orientation detection (``--psm 0``, needs ``osd.traineddata``).
* ``recognize(image, langs)`` – one page: the text comes from the ``txt`` output (its spaces are right – the ``tsv``
  word split is not, e.g. Korean '문 / 을'), the line geometry (left edge, top, height) and word confidences from the
  ``tsv`` output of the same run; lines are matched in order.
* language data lives in one folder (`tessdata_dir`): the image's packaged languages (osd, eng, kor) are copied there
  on first use and other languages are downloaded into it on first use (tessdata_fast, OCR_LANG_DOWNLOAD).
"""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

TIMEOUT_S = 600
TESSDATA_URL = "https://github.com/tesseract-ocr/tessdata_fast/raw/main/{lang}.traineddata"
_SYS_DIRS = ("/usr/share/tesseract-ocr/5/tessdata", "/usr/share/tesseract-ocr/4.00/tessdata", "/usr/share/tessdata",
             "/usr/local/share/tessdata")


class OCRError(RuntimeError):
    """The engine could not read a page (missing engine / language data, crash, timeout)."""


@dataclass
class Line:
    text: str
    left: int
    top: int
    width: int
    height: int
    conf: float | None
    block: int = 0
    par: int = 0

    def as_dict(self) -> dict:
        return {"text": self.text, "left": self.left, "top": self.top, "width": self.width, "height": self.height,
                "conf": self.conf, "block": self.block, "par": self.par}


@dataclass
class PageResult:
    text: str
    lines: list[Line] = field(default_factory=list)
    width: int = 0
    height: int = 0
    confidence: float | None = None   # mean word confidence 0..100
    langs: str = ""

    def as_dict(self) -> dict:
        return {"text": self.text, "lines": [ln.as_dict() for ln in self.lines], "width": self.width,
                "height": self.height, "confidence": self.confidence, "lang": self.langs}


def binary() -> str | None:
    return shutil.which("tesseract")


def system_tessdata() -> Path | None:
    exe = binary()
    if exe:
        try:
            out = subprocess.run([exe, "--list-langs"], capture_output=True, text=True, timeout=30)
            m = re.search(r'"([^"]+)"', out.stdout + out.stderr)
            if m and Path(m.group(1)).is_dir():
                return Path(m.group(1))
        except (OSError, subprocess.SubprocessError):
            pass
    return next((Path(d) for d in _SYS_DIRS if Path(d).is_dir()), None)


class Tesseract:
    name = "tesseract"

    def __init__(self, tessdata: Path, *, download: bool = True, fetch=None):
        self.tessdata = Path(tessdata)
        self.download = download
        self._fetch = fetch  # (url) -> bytes; injectable for tests

    # ------------------------------------------------------------ language data
    def available(self) -> bool:
        return binary() is not None

    def installed(self) -> set[str]:
        self._seed()
        return {p.stem for p in self.tessdata.glob("*.traineddata")}

    def _seed(self) -> None:
        self.tessdata.mkdir(parents=True, exist_ok=True)
        sysd = system_tessdata()
        if sysd and sysd.resolve() != self.tessdata.resolve():
            for p in sysd.glob("*.traineddata"):
                dst = self.tessdata / p.name
                if not dst.exists():
                    tmp = dst.with_suffix(".tmp")
                    shutil.copyfile(p, tmp)
                    tmp.replace(dst)
            for sub in ("configs", "tessconfigs"):  # the 'txt' / 'tsv' output configs live here
                if (sysd / sub).is_dir() and not (self.tessdata / sub).is_dir():
                    shutil.copytree(sysd / sub, self.tessdata / sub, dirs_exist_ok=True)

    def ensure(self, langs: list[str]) -> list[str]:
        """Make the language files present (download what is missing); returns the ones that could not be had."""
        have = self.installed()
        missing = [lg for lg in langs if lg not in have]
        failed = []
        for lg in missing:
            if not self.download or not re.fullmatch(r"[a-z_]{3,16}", lg):
                failed.append(lg)
                continue
            try:
                data = self._get(TESSDATA_URL.format(lang=lg))
                if len(data) < 10_000:
                    raise OCRError("downloaded file is too small")
                dst = self.tessdata / f"{lg}.traineddata"
                tmp = dst.with_suffix(".tmp")
                tmp.write_bytes(data)
                tmp.replace(dst)
            except Exception:  # noqa: BLE001 – reported as unavailable
                failed.append(lg)
        return failed

    def _get(self, url: str) -> bytes:
        if self._fetch:
            return self._fetch(url)
        import httpx
        r = httpx.get(url, follow_redirects=True, timeout=120)
        r.raise_for_status()
        return r.content

    # ------------------------------------------------------------ running
    def _run(self, image, args: list[str], outputs: list[str]) -> dict[str, str]:
        exe = binary()
        if not exe:
            raise OCRError("tesseract is not installed")
        self._seed()
        with tempfile.TemporaryDirectory(prefix="nts_ocr_") as td:
            src = Path(td) / "page.png"
            image.save(src, "PNG")
            base = Path(td) / "out"
            cmd = [exe, str(src), str(base), "--tessdata-dir", str(self.tessdata), *args, *outputs]
            try:
                p = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT_S)
            except subprocess.TimeoutExpired:
                raise OCRError(f"tesseract timed out after {TIMEOUT_S}s") from None
            res = {o: (base.with_suffix(f".{o}").read_text("utf-8", errors="replace")
                       if base.with_suffix(f".{o}").exists() else "") for o in outputs}
            if p.returncode != 0 and not any(res.values()):
                raise OCRError((p.stderr or "tesseract failed").strip()[-300:])
            res["_stderr"] = p.stderr or ""
            return res

    def osd(self, image) -> dict:
        """{'script', 'script_conf', 'orientation', 'orientation_conf'} – empty dict when OSD cannot decide."""
        try:
            r = self._run(image, ["--psm", "0", "-l", "osd"], ["osd"])
        except OCRError:
            return {}
        txt = r.get("osd", "") + "\n" + r.get("_stderr", "")
        out = {}
        for key, pat, conv in (("script", r"Script:\s*(\S+)", str), ("script_conf", r"Script confidence:\s*([\d.]+)", float),
                               ("orientation", r"Rotate:\s*(\d+)", int),
                               ("orientation_conf", r"Orientation confidence:\s*([\d.]+)", float)):
            m = re.search(pat, txt)
            if m:
                out[key] = conv(m.group(1))
        return out

    def recognize(self, image, langs: str, *, psm: int = 4) -> PageResult:
        # psm 4 = one column of text of variable sizes: a book page. psm 3 (automatic layout) split a clean test page
        # into fragments and lost lines.
        r = self._run(image, ["-l", langs, "--psm", str(psm)], ["txt", "tsv"])
        return parse(r.get("txt", ""), r.get("tsv", ""), image.size, langs)


def parse(txt: str, tsv: str, size: tuple[int, int], langs: str) -> PageResult:
    """Lines from the tsv (geometry, word confidences) paired in order with the txt lines (correct spacing)."""
    rows = []
    for ln in tsv.splitlines()[1:]:
        f = ln.split("\t")
        if len(f) >= 12:
            rows.append(f)
    lines: list[Line] = []
    words: dict[tuple, list] = {}
    for f in rows:
        lvl = int(f[0])
        key = (int(f[2]), int(f[3]), int(f[4]))
        if lvl == 4:
            lines.append(Line("", int(f[6]), int(f[7]), int(f[8]), int(f[9]), None, int(f[2]), int(f[3])))
            words[key] = []
        elif lvl == 5 and f[11].strip():
            words.setdefault(key, []).append((f[11], float(f[10])))
    keyed = list(words.items())
    out_lines: list[Line] = []
    for ln, (_, ws) in zip(lines, keyed):
        if not ws:
            continue
        ln.text = " ".join(w for w, _ in ws)
        cs = [c for _, c in ws if c >= 0]
        ln.conf = round(sum(cs) / len(cs), 1) if cs else None
        out_lines.append(ln)
    # pair each tsv line with the txt line of the same characters (spaces ignored), in order – the counts can differ
    # (a phantom tsv line over a real one), so not by position
    txt_lines = [t.strip() for t in txt.replace("\f", "").splitlines() if t.strip()]
    j = 0
    for ln in out_lines:
        key = re.sub(r"\s+", "", ln.text)
        for k in range(j, min(j + 3, len(txt_lines))):
            if re.sub(r"\s+", "", txt_lines[k]) == key:
                ln.text, j = txt_lines[k], k + 1
                break
    all_c = [c for _, ws in keyed for _, c in ws if c >= 0]
    text = "\n".join(t for t in txt.replace("\f", "").splitlines()).strip("\n")
    return PageResult(text=text, lines=out_lines, width=size[0], height=size[1],
                      confidence=round(sum(all_c) / len(all_c), 1) if all_c else None, langs=langs)
