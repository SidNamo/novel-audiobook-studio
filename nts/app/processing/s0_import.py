"""S0 – import TXT / multi-volume ZIP, safety checks, encoding & language detection (§2, AT-01/20/32)."""
from __future__ import annotations

import codecs
import os
import re
import shutil
import stat
import unicodedata
import zipfile
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Iterator

from app.context import Ctx
from app.domain import languages
from app.processing import langdetect
from app.storage.db import jdump, jload, new_id, utcnow
from app.storage.files import AtomicWriter, sha256_file


class ImportError_(ValueError):
    """User-facing import validation error."""


CANDIDATE_ENCODINGS = ["utf-8", "cp949", "cp932", "gb18030", "big5", "utf-16", "cp1252", "latin-1"]


# --------------------------------------------------------------------- upload
def save_upload_stream(ctx: Ctx, stream: BinaryIO, max_bytes: int) -> tuple[Path, str, int]:
    """Stream an uploaded file to disk (never fully in RAM)."""
    tmp_dir = ctx.settings.tmp_dir
    tmp_dir.mkdir(parents=True, exist_ok=True)
    dest = tmp_dir / f"upload_{new_id('u')}.bin"
    w = AtomicWriter(dest)
    try:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            if w.size + len(chunk) > max_bytes:
                raise ImportError_(f"file exceeds upload limit ({max_bytes // (1024 * 1024)} MiB, MAX_UPLOAD_MB)")
            w.write(chunk)
        w.__exit__(None, None, None)
    except BaseException as e:
        w.__exit__(type(e), e, None)
        raise
    return dest, w.sha256, w.size


def natural_key(name: str) -> list:
    parts = re.split(r"(\d+)", name.lower())
    return [(0, int(p)) if p.isdigit() else (1, p) for p in parts]


# ------------------------------------------------------------------ zip safety
def safe_zip_entries(zf: zipfile.ZipFile, *, max_total_bytes: int, max_ratio: int,
                     max_files: int) -> Iterator[tuple[zipfile.ZipInfo, str, PurePosixPath]]:
    """The file entries of an open ZIP, each after the safety checks (encryption, symbolic link, zip slip, duplicate
    path, total size, compression ratio); raises ImportError_ at the first unsafe entry. Shared by the TXT ZIP and
    the image ZIP (TASK-088)."""
    infos = zf.infolist()
    if len(infos) > max_files:
        raise ImportError_(f"ZIP has too many entries ({len(infos)} > {max_files})")
    seen: dict[str, str] = {}
    total = 0
    for info in infos:
        name = info.filename
        if info.flag_bits & 0x1:
            raise ImportError_(f"encrypted ZIP entries are not supported: {name}")
        mode = (info.external_attr >> 16) & 0xFFFF
        if stat.S_ISLNK(mode):
            raise ImportError_(f"symbolic link inside ZIP rejected: {name}")
        norm = name.replace("\\", "/")
        pp = PurePosixPath(norm)
        if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm) or ".." in pp.parts:
            raise ImportError_(f"unsafe path in ZIP (zip slip): {name}")
        if info.is_dir():
            continue
        key = unicodedata.normalize("NFC", norm).lower()
        if key in seen:
            raise ImportError_(f"duplicate path in ZIP: {name}")
        seen[key] = name
        total += info.file_size
        if total > max_total_bytes:
            raise ImportError_(f"ZIP expands beyond limit ({max_total_bytes // (1024 * 1024)} MiB)")
        if info.compress_size > 0 and info.file_size / info.compress_size > max_ratio and info.file_size > 1024 * 1024:
            raise ImportError_(f"suspicious compression ratio (zip bomb) for {name}")
        yield info, norm, pp


def inspect_zip(path: Path, *, max_total_bytes: int, max_ratio: int, max_files: int) -> dict:
    """Validate a ZIP without extracting. Raises ImportError_ for unsafe archives."""
    try:
        zf = zipfile.ZipFile(path)
    except zipfile.BadZipFile as e:
        raise ImportError_(f"invalid ZIP file: {e}") from None
    with zf:
        txt, ignored, errors = [], [], []
        total = 0
        for info, norm, pp in safe_zip_entries(zf, max_total_bytes=max_total_bytes, max_ratio=max_ratio,
                                               max_files=max_files):
            name = info.filename
            total += info.file_size
            base = pp.name
            if pp.parts[0] == "__MACOSX" or base.startswith("."):
                ignored.append({"name": name, "reason": "metadata/hidden file"})
                continue
            if not base.lower().endswith(".txt"):
                ignored.append({"name": name, "reason": "not a .txt file"})
                continue
            if info.file_size == 0:
                errors.append({"name": name, "reason": "empty file"})
                continue
            txt.append({"name": name, "size": info.file_size, "compressed": info.compress_size})
        if not txt:
            raise ImportError_("ZIP contains no non-empty .txt volume files")
        txt.sort(key=lambda t: natural_key(t["name"]))
        return {"volumes": txt, "ignored": ignored, "errors": errors, "total_uncompressed": total}


def _extract_entry(zf: zipfile.ZipFile, name: str, dest: Path, max_bytes: int) -> tuple[str, int]:
    """Stream-extract one entry; enforce real decompressed size (headers may lie)."""
    w = AtomicWriter(dest)
    try:
        with zf.open(name) as src:
            while True:
                b = src.read(1024 * 1024)
                if not b:
                    break
                if w.size + len(b) > max_bytes:
                    raise ImportError_(f"entry {name} decompresses beyond the limit")
                w.write(b)
        w.__exit__(None, None, None)
    except BaseException as e:
        w.__exit__(type(e), e, None)
        raise
    return w.sha256, w.size


# -------------------------------------------------------------- create book
def create_book(ctx: Ctx, upload_path: Path, filename: str, sha: str, size: int,
                target_language: str, style: str = "faithful", title: str | None = None) -> dict:
    s = ctx.settings
    target = languages.normalize_tag(target_language)
    if style not in ("faithful", "localized"):
        raise ImportError_("style must be faithful or localized")
    lower = (filename or "").lower()
    is_zip = lower.endswith(".zip") or zipfile.is_zipfile(upload_path)
    is_pdf = not is_zip and (lower.endswith(".pdf") or _looks_pdf(upload_path))
    if is_zip or is_pdf:  # TASK-088: a PDF or a ZIP of page images → OCR book (pages listed, nothing read yet)
        from app.processing import ocr_import as OCR
        kind = "pdf" if is_pdf else OCR.zip_kind(upload_path)
        if kind != "txt":
            return _create_ocr_book(ctx, upload_path, filename, sha, size, target, style, title, kind)
    book_id = new_id("book")
    bdir = ctx.files.book_dir(book_id)
    ctx.files.abs(bdir).mkdir(parents=True, exist_ok=True)
    zip_report = None
    volumes = []
    try:
        if is_zip:
            zip_report = inspect_zip(upload_path, max_total_bytes=s.zip_max_total_mb * 1024 * 1024,
                                     max_ratio=s.zip_max_ratio, max_files=s.zip_max_files)
            orig_rel = f"{bdir}/original_upload.zip"
            shutil.move(str(upload_path), ctx.files.abs(orig_rel))
            with zipfile.ZipFile(ctx.files.abs(orig_rel)) as zf:
                for i, v in enumerate(zip_report["volumes"], start=1):
                    vid = new_id("vol")
                    rel = f"{bdir}/volumes/{vid}/original.txt"
                    vsha, vsize = _extract_entry(zf, v["name"], ctx.files.abs(rel), s.zip_max_total_mb * 1024 * 1024)
                    volumes.append({"id": vid, "ordinal": i, "original_name": v["name"], "rel_path": rel,
                                    "sha256": vsha, "size": vsize})
        else:
            if not lower.endswith(".txt") and not _looks_text(upload_path):
                raise ImportError_("only .txt, .zip or .pdf uploads are supported")
            if size == 0:
                raise ImportError_("empty file")
            orig_rel = f"{bdir}/original_upload.txt"
            shutil.move(str(upload_path), ctx.files.abs(orig_rel))
            vid = new_id("vol")
            rel = f"{bdir}/volumes/{vid}/original.txt"
            dest = ctx.files.abs(rel)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ctx.files.abs(orig_rel), dest)
            volumes.append({"id": vid, "ordinal": 1, "original_name": filename or "upload.txt", "rel_path": rel,
                            "sha256": sha256_file(dest), "size": size})
    except BaseException:
        shutil.rmtree(ctx.files.abs(bdir), ignore_errors=True)
        if upload_path.exists():
            upload_path.unlink()
        raise
    now = utcnow()
    prio = int(ctx.db.scalar("SELECT IFNULL(MAX(priority),0)+1 FROM books") or 1)
    with ctx.db.tx():
        ctx.db.insert("books", {
            "id": book_id, "title": title or _title_from(filename), "upload_kind": "zip" if is_zip else "txt",
            "original_filename": filename, "original_path": orig_rel, "original_sha256": sha, "original_size": size,
            "uploaded_at": now, "requested_target_language": target, "requested_style": style,
            "priority": prio, "settings_json": jdump({"preprocess_mode": "rules", "zip_report": zip_report}),
            "created_at": now, "updated_at": now,
        })
        for v in volumes:
            ctx.db.insert("volumes", {"book_id": book_id, **v})
    ctx.log.app("book_uploaded", book_id=book_id, stage_id="S0",
                message=f"upload stored ({'zip' if is_zip else 'txt'}, {len(volumes)} volume(s), {size} bytes)")
    return ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))


def _looks_pdf(p: Path) -> bool:
    with open(p, "rb") as f:
        return f.read(5) == b"%PDF-"


def _create_ocr_book(ctx: Ctx, upload_path: Path, filename: str, sha: str, size: int, target: str, style: str,
                     title: str | None, kind: str) -> dict:
    from app.processing import ocr_import as OCR
    book_id = new_id("book")
    bdir = ctx.files.book_dir(book_id)
    ctx.files.abs(bdir).mkdir(parents=True, exist_ok=True)
    orig_rel = f"{bdir}/original_upload.{'pdf' if kind == 'pdf' else 'zip'}"
    try:
        report = OCR.inspect_pdf(ctx, upload_path) if kind == "pdf" else OCR.inspect_image_zip(ctx, upload_path)
        shutil.move(str(upload_path), ctx.files.abs(orig_rel))
    except BaseException:
        shutil.rmtree(ctx.files.abs(bdir), ignore_errors=True)
        if upload_path.exists():
            upload_path.unlink()
        raise
    now = utcnow()
    prio = int(ctx.db.scalar("SELECT IFNULL(MAX(priority),0)+1 FROM books") or 1)
    with ctx.db.tx():
        ctx.db.insert("books", {
            "id": book_id, "title": title or _title_from(filename), "upload_kind": kind,
            "original_filename": filename, "original_path": orig_rel, "original_sha256": sha, "original_size": size,
            "uploaded_at": now, "requested_target_language": target, "requested_style": style,
            "priority": prio, "settings_json": jdump({"preprocess_mode": "rules",
                                                       "ocr": OCR.default_settings(kind, report)}),
            "created_at": now, "updated_at": now,
        })
        OCR.register_pages(ctx, book_id, kind, report)
    ctx.log.app("book_uploaded", book_id=book_id, stage_id="S0",
                message=f"upload stored ({kind}, {len(report['pages'])} page(s), {size} bytes)")
    return ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))


def _title_from(filename: str | None) -> str:
    base = os.path.basename(filename or "untitled")
    return re.sub(r"\.(txt|zip)$", "", base, flags=re.I) or "untitled"


def _looks_text(p: Path) -> bool:
    with open(p, "rb") as f:
        head = f.read(4096)
    return b"\x00" not in head or head.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))


# --------------------------------------------------------- encoding detection
def _strict_decodes(path: Path, enc: str) -> bool:
    dec = codecs.getincrementaldecoder(enc)("strict")
    try:
        with open(path, "rb") as f:
            while True:
                b = f.read(1024 * 1024)
                if not b:
                    dec.decode(b"", final=True)
                    return True
                dec.decode(b)
    except (UnicodeDecodeError, LookupError):
        return False


def _plausibility(sample: str) -> float:
    if not sample:
        return 0.0
    good = bad = 0
    for ch in sample:
        o = ord(ch)
        if ch in "\r\n\t" or 0x20 <= o < 0x7F:
            good += 1
        elif 0xAC00 <= o <= 0xD7A3 or 0x3040 <= o <= 0x30FF or 0x4E00 <= o <= 0x9FFF or 0x3000 <= o <= 0x303F \
                or 0xFF01 <= o <= 0xFF5E or 0x2010 <= o <= 0x2027 or 0x00C0 <= o <= 0x024F or 0x0400 <= o <= 0x04FF:
            good += 1
        elif o < 0x20 or 0xE000 <= o <= 0xF8FF or o == 0xFFFD or 0x0080 <= o <= 0x009F:
            bad += 3
        else:
            good += 0.3
            bad += 0.7
    return max(0.0, good / (good + bad))


def detect_encoding(path: Path) -> dict:
    with open(path, "rb") as f:
        head = f.read(256 * 1024)
    if head.startswith(codecs.BOM_UTF8):
        return {"encoding": "utf-8-sig", "confidence": 1.0, "candidates": [{"encoding": "utf-8-sig", "valid": True}],
                "lossy": False}
    if head.startswith(codecs.BOM_UTF16_LE) or head.startswith(codecs.BOM_UTF16_BE):
        return {"encoding": "utf-16", "confidence": 1.0, "candidates": [{"encoding": "utf-16", "valid": True}],
                "lossy": False}
    cands = []
    for enc in CANDIDATE_ENCODINGS:
        if enc == "utf-16" and head.count(b"\x00") < len(head) // 8:
            continue
        valid = _strict_decodes(path, enc)
        sample = head.decode(enc, errors="replace") if valid else ""
        cands.append({"encoding": enc, "valid": valid, "plausibility": round(_plausibility(sample), 4)})
    valid = [c for c in cands if c["valid"]]
    if any(c["encoding"] == "utf-8" for c in valid):
        has_non_ascii = any(b >= 0x80 for b in head)
        return {"encoding": "utf-8", "confidence": 0.99 if has_non_ascii else 1.0, "candidates": cands, "lossy": False}
    guess = None
    try:
        from charset_normalizer import from_bytes  # optional, pinned in requirements
        best = from_bytes(head).best()
        if best is not None:
            guess = codecs.lookup(best.encoding).name
    except Exception:  # pragma: no cover
        guess = None
    norm = {codecs.lookup(c["encoding"]).name: c for c in valid}
    if guess in ("euc_kr", "johab"):
        guess = "cp949"
    if guess and guess in norm and norm[guess]["plausibility"] >= 0.8:
        chosen = norm[guess]
        conf = round(0.6 + 0.35 * chosen["plausibility"], 3)
        return {"encoding": chosen["encoding"], "confidence": conf, "candidates": cands, "lossy": False,
                "detector": "charset_normalizer"}
    if valid:
        chosen = max(valid, key=lambda c: (c["plausibility"], -CANDIDATE_ENCODINGS.index(c["encoding"])))
        conf = round(0.4 + 0.5 * chosen["plausibility"], 3) if chosen["encoding"] != "latin-1" else 0.3
        return {"encoding": chosen["encoding"], "confidence": conf, "candidates": cands, "lossy": False}
    return {"encoding": "utf-8", "confidence": 0.1, "candidates": cands, "lossy": True}


def decode_volume(ctx: Ctx, vol: dict, encoding: str) -> dict:
    """Decode raw bytes → UTF-8 `decoded.txt` (original bytes untouched). Streams in chunks."""
    src = ctx.files.abs(vol["rel_path"])
    rel = str(PurePosixPath(vol["rel_path"]).parent / "decoded.txt")
    dec = codecs.getincrementaldecoder(encoding)("replace")
    replacements = 0
    chars = 0
    nl = {"crlf": 0, "lf": 0, "cr": 0}
    prev_cr = False
    with ctx.files.atomic_writer(rel) as w:
        with open(src, "rb") as f:
            while True:
                b = f.read(1024 * 1024)
                final = not b
                text = dec.decode(b, final=final)
                if text:
                    replacements += text.count("�")
                    chars += len(text)
                    crlf = text.count("\r\n")
                    nl["crlf"] += crlf
                    nl["lf"] += text.count("\n") - crlf
                    nl["cr"] += text.count("\r") - crlf
                    if prev_cr and text.startswith("\n"):
                        nl["crlf"] += 1
                        nl["lf"] -= 1
                        nl["cr"] -= 1
                    prev_cr = text.endswith("\r")
                    w.write(text)
                if final:
                    break
    style = max(nl, key=nl.get) if any(nl.values()) else "none"
    warnings = []
    if replacements:
        warnings.append({"type": "lossy_decode", "replacement_chars": replacements,
                         "message": f"{replacements} undecodable byte sequences replaced (original bytes preserved)"})
    return {"decoded_path": rel, "char_count": chars, "newline_style": style, "warnings": warnings}


def iter_blocks(path: Path, max_chars: int = 2000) -> Iterator[tuple[int, int, str]]:
    """Yield (start, end, text) blocks in code-point offsets, streaming line by line."""
    pos = 0
    buf: list[str] = []
    start = 0
    size = 0
    with open(path, encoding="utf-8", newline="") as f:
        for line in f:
            if not buf:
                start = pos
            buf.append(line)
            size += len(line)
            pos += len(line)
            if (not line.strip() and size > 200) or size >= max_chars:
                yield start, pos, "".join(buf)
                buf, size = [], 0
    if buf:
        yield start, pos, "".join(buf)


def _sampled(blocks: list, limit: int = 600) -> list:
    if len(blocks) <= limit:
        return blocks
    step = len(blocks) / limit
    return [blocks[int(i * step)] for i in range(limit)]


def analyze_volume(ctx: Ctx, vol: dict, *, encoding_override: str | None = None) -> dict:
    src = ctx.files.abs(vol["rel_path"])
    if encoding_override:
        codecs.lookup(encoding_override)
        enc = {"encoding": encoding_override, "confidence": 1.0, "candidates": jload(vol.get("encoding_candidates"), []),
               "lossy": not _strict_decodes(src, encoding_override), "manual": True}
    else:
        enc = detect_encoding(src)
    d = decode_volume(ctx, vol, enc["encoding"])
    blocks = list(iter_blocks(ctx.files.abs(d["decoded_path"])))
    lang = langdetect.detect_blocks(_sampled(blocks))
    lang["sampled_blocks"] = min(len(blocks), 600)
    lang["total_blocks"] = len(blocks)
    warnings = list(d["warnings"])
    if enc.get("lossy"):
        warnings.append({"type": "encoding_uncertain", "message": "no candidate encoding decoded strictly"})
    upd = {
        "encoding": enc["encoding"], "encoding_confidence": enc["confidence"],
        "encoding_manual": 1 if encoding_override else 0,
        "encoding_candidates": jdump(enc.get("candidates", [])), "decode_warnings": jdump(warnings),
        "decoded_path": d["decoded_path"], "newline_style": d["newline_style"], "char_count": d["char_count"],
        "detected_language": lang["language"], "language_confidence": lang["confidence"],
        "language_detail": jdump(lang),
    }
    with ctx.db.tx():
        ctx.db.update("volumes", {"id": vol["id"]}, upd)
    return {**vol, **upd}


def aggregate_book_language(vols: list[dict]) -> dict:
    weight: dict[str, float] = {}
    conf: dict[str, float] = {}
    mixed = []
    for v in vols:
        detail = jload(v.get("language_detail"), {}) or {}
        n = max(1, v.get("char_count") or 1)
        lang = v.get("detected_language") or "und"
        weight[lang] = weight.get(lang, 0) + n
        conf[lang] = conf.get(lang, 0) + n * (v.get("language_confidence") or 0)
        for m in (detail.get("mixed_spans") or [])[:50]:
            mixed.append({"volume_id": v["id"], **m})
    weight.pop("und", None)
    if not weight:
        return {"language": "und", "confidence": 0.0, "needs_review": True, "mixed_spans": mixed, "by_volume": {}}
    main = max(weight, key=weight.get)
    total = sum(weight.values())
    c = round((conf[main] / weight[main]) * (weight[main] / total), 3)
    return {"language": main, "confidence": c, "needs_review": c < 0.5 or len(weight) > 1,
            "distribution": {k: round(v / total, 4) for k, v in weight.items()},
            "mixed_spans": mixed[:200],
            "by_volume": {v["id"]: [v.get("detected_language"), v.get("language_confidence")] for v in vols}}


def run_s0_analysis(ctx: Ctx, book_id: str) -> dict:
    vols = ctx.db.all("SELECT * FROM volumes WHERE book_id=? ORDER BY ordinal", (book_id,))
    done = []
    for v in vols:
        done.append(analyze_volume(ctx, v, encoding_override=v["encoding"] if v.get("encoding_manual") else None))
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    agg = aggregate_book_language(done)
    upd = {"source_language_detail": jdump(agg), "updated_at": utcnow()}
    if not book["source_language_manual"]:
        upd["source_language"] = agg["language"]
        upd["source_language_confidence"] = agg["confidence"]
    with ctx.db.tx():
        ctx.db.update("books", {"id": book_id}, upd)
    return agg


def s0_summary(ctx: Ctx, book_id: str) -> dict:
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    vols = ctx.db.all("SELECT * FROM volumes WHERE book_id=? ORDER BY ordinal", (book_id,))
    return {
        "book_id": book_id, "original_sha256": book["original_sha256"], "original_size": book["original_size"],
        "upload_kind": book["upload_kind"], "uploaded_at": book["uploaded_at"],
        "source_language": book["source_language"], "source_language_confidence": book["source_language_confidence"],
        "source_language_manual": bool(book["source_language_manual"]),
        "language_detail": jload(book["source_language_detail"], {}),
        "target_language": book["requested_target_language"],
        "zip_report": (jload(book["settings_json"], {}) or {}).get("zip_report"),
        "ocr": book["upload_kind"] in ("pdf", "images"),
        "volumes": [{
            "id": v["id"], "ordinal": v["ordinal"], "original_name": v["original_name"], "sha256": v["sha256"],
            "size": v["size"], "encoding": v["encoding"], "encoding_confidence": v["encoding_confidence"],
            "encoding_manual": bool(v["encoding_manual"]), "encoding_candidates": jload(v["encoding_candidates"], []),
            "decode_warnings": jload(v["decode_warnings"], []), "newline_style": v["newline_style"],
            "char_count": v["char_count"], "detected_language": v["detected_language"],
            "language_confidence": v["language_confidence"],
        } for v in vols],
    }


def auto_confirm_check(ctx: Ctx, book_id: str) -> tuple[bool, list[str]]:
    """S0 can be confirmed without the user when nothing is ambiguous:
    high-confidence lossless decoding, confident single main language, no skipped/empty files, and a volume
    order that is fully determined by distinct numbers in the file names (or a single volume)."""
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    vols = ctx.db.all("SELECT * FROM volumes WHERE book_id=? ORDER BY ordinal", (book_id,))
    reasons = []
    if not (jload(book["settings_json"], {}) or {}).get("auto_confirm_import", True):
        reasons.append("이 책은 자동 확정을 끔")
    for v in vols:
        if not v["decoded_path"]:
            reasons.append(f"{v['original_name']}: 분석 안 됨")
        elif (v["encoding_confidence"] or 0) < 0.9:
            reasons.append(f"{v['original_name']}: 인코딩 {v['encoding']} 신뢰도 {v['encoding_confidence']}")
        if jload(v["decode_warnings"], []):
            reasons.append(f"{v['original_name']}: 디코딩 경고")
    detail = jload(book["source_language_detail"], {}) or {}
    if not book["source_language"] or book["source_language"] == "und" or detail.get("needs_review"):
        reasons.append(f"원문 언어 불확실 ({book['source_language']}, {book['source_language_confidence']})")
    zr = (jload(book["settings_json"], {}) or {}).get("zip_report") or {}
    if zr.get("errors"):
        reasons.append(f"ZIP 안의 빈/잘못된 파일 {len(zr['errors'])}개")
    if book["upload_kind"] in ("pdf", "images"):  # TASK-088: the user set the reading order; low OCR pages want a look
        from app.processing import ocr_import as OCR
        low = dict(OCR.review_kinds(ctx, book_id))["ocr_low_conf"]
        if low:
            reasons.append(f"OCR 인식 신뢰도가 낮은 쪽 {len(low)}개 – S0 화면에서 확인")
    elif len(vols) > 1:
        keys = []
        for v in vols:
            nums = tuple(int(n) for n in re.findall(r"\d+", PurePosixPath(v["original_name"]).name))
            if not nums:
                reasons.append(f"{v['original_name']}: 파일명에 권 번호 없음")
            keys.append(nums)
        if len(set(keys)) != len(keys):
            reasons.append("파일명의 권 번호가 중복됨")
    return (not reasons), reasons
