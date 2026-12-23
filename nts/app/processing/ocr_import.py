"""OCR import of PDFs and image ZIPs (TASK-088) – upload, page list, reading order, text layer, volumes.

Flow: an upload of a ``.pdf`` or a ``.zip`` of images becomes a book whose pages are
listed (``ocr_pages``) without recognising anything. The user sets the reading order on the S0 screen – folders in /
out, a folder per volume or one volume, natural / reverse / modification-time / manual order, single pages left out –
and confirms. The S0 step then reads the pages in that order (a PDF page with a usable text layer is taken as is;
the others go to the OCR engine) with one checkpoint per page, writes one UTF-8 ``original.txt`` per volume and
hands over to the ordinary S0 analysis (encoding, language) – S1 and later do not change.

The original upload is kept unchanged; page images are read from it on demand.
"""
from __future__ import annotations

import datetime as _dt
import io
import re
import shutil
import zipfile
from pathlib import Path, PurePosixPath

from app.context import Ctx
from app.processing.snapshots import review_event
from app.scheduler.steps import GateError, StepResult
from app.storage.db import jdump, jload, utcnow
from app.storage.files import sha256_file

IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff")
STEP_BUDGET_S = 20.0           # one scheduler step reads pages for about this long (OCR of a page takes seconds)
LOW_CONF = 60.0                # mean word confidence below this → the page is flagged for a look
SORTS = ("natural", "reverse", "mtime", "manual")
THUMB_W = 240
TEXT_LAYER_MIN_CHARS = 20      # a PDF page with fewer real characters is treated as an image page
PAGES_PER_STEP = 8             # pages per scheduler step (pause/cancel is seen between steps)

_ENGINE = None                 # tests set a fake engine here (set_engine)


def set_engine(engine) -> None:
    global _ENGINE
    _ENGINE = engine


def tessdata_dir(ctx: Ctx) -> Path:
    return Path(ctx.settings.ocr_tessdata_dir) if ctx.settings.ocr_tessdata_dir else ctx.settings.data_dir / "ocr" / "tessdata"


def get_engine(ctx: Ctx):
    """The OCR engine, or None when there is none (Tesseract not installed / OCR_PROVIDER=text_layer)."""
    if _ENGINE is not None:
        return _ENGINE
    if ctx.settings.ocr_provider == "text_layer":
        return None
    from app.providers.ocr.tesseract import Tesseract, binary
    if not binary():
        return None
    return Tesseract(tessdata_dir(ctx), download=ctx.settings.ocr_lang_download)


# ------------------------------------------------------------------ upload inspection
def _err(msg: str):
    from app.processing.s0_import import ImportError_
    return ImportError_(msg)


def zip_kind(path: Path) -> str:
    """'txt' or 'images' by the visible entries of a ZIP (a ZIP mixing both is rejected – what to do is ambiguous)."""
    try:
        with zipfile.ZipFile(path) as zf:
            names = [i.filename for i in zf.infolist() if not i.is_dir()]
    except zipfile.BadZipFile as e:
        raise _err(f"invalid ZIP file: {e}") from None
    vis = [n for n in names if not _hidden(n)]
    txt = any(n.lower().endswith(".txt") for n in vis)
    img = any(n.lower().endswith(IMAGE_EXT) for n in vis)
    if txt and img:
        raise _err("ZIP mixes .txt files and images – upload the text volumes and the page images separately")
    return "images" if img else "txt"


def _hidden(name: str) -> bool:
    pp = PurePosixPath(name.replace("\\", "/"))
    return bool(pp.parts) and (pp.parts[0] == "__MACOSX" or any(p.startswith(".") for p in pp.parts))


def _image_limits(ctx: Ctx):
    """PIL with our own pixel check (`_check_pixels`, before decoding). PIL's global MAX_IMAGE_PIXELS is not touched –
    it is process-wide state (other code / other books); its own bomb guard stays as a second limit."""
    from PIL import Image
    return Image


def _check_pixels(ctx: Ctx, im) -> None:
    w, h = im.size  # from the header – nothing decoded yet
    if w * h > ctx.settings.ocr_max_pixels:
        from PIL import Image
        raise Image.DecompressionBombError(f"image has too many pixels ({w}x{h} > {ctx.settings.ocr_max_pixels})")


def inspect_image_zip(ctx: Ctx, path: Path) -> dict:
    """Validate an image ZIP (same safety checks as the TXT ZIP + image header, size and pixel limits)."""
    from app.processing.s0_import import natural_key, safe_zip_entries
    s = ctx.settings
    Image = _image_limits(ctx)
    pages, ignored, errors = [], [], []
    max_img = s.ocr_max_image_mb * 1024 * 1024
    with zipfile.ZipFile(path) as zf:
        for info, norm, pp in safe_zip_entries(zf, max_total_bytes=s.zip_max_total_mb * 1024 * 1024,
                                               max_ratio=s.zip_max_ratio, max_files=max(s.zip_max_files,
                                                                                         s.ocr_max_pages + 50)):
            if _hidden(norm):
                ignored.append({"name": norm, "reason": "metadata/hidden file"})
                continue
            if not pp.name.lower().endswith(IMAGE_EXT):
                ignored.append({"name": norm, "reason": "not an image"})
                continue
            if info.file_size == 0:
                errors.append({"name": norm, "reason": "empty file"})
                continue
            if info.file_size > max_img:
                errors.append({"name": norm, "reason": f"image larger than {s.ocr_max_image_mb} MiB"})
                continue
            try:
                with zf.open(info) as f, Image.open(io.BytesIO(f.read(min(info.file_size, max_img)))) as im:
                    _check_pixels(ctx, im)
                    w, h = im.size
            except Image.DecompressionBombError:
                errors.append({"name": norm, "reason": f"image has too many pixels (> {s.ocr_max_pixels})"})
                continue
            except Exception as e:  # noqa: BLE001 – anything PIL cannot read is not a page
                errors.append({"name": norm, "reason": f"not a readable image ({type(e).__name__})"})
                continue
            if w * h > s.ocr_max_pixels:
                errors.append({"name": norm, "reason": f"image has too many pixels (> {s.ocr_max_pixels})"})
                continue
            folder = str(pp.parent) if str(pp.parent) != "." else ""
            pages.append({"entry": info.filename, "folder": folder, "name": pp.name, "size": info.file_size,
                          "width": w, "height": h, "mtime": _dt.datetime(*info.date_time).isoformat()})
    if not pages:
        raise _err("ZIP contains no readable page images")
    if len(pages) > s.ocr_max_pages:
        raise _err(f"too many pages ({len(pages)} > {s.ocr_max_pages})")
    pages.sort(key=lambda p: (natural_key(p["folder"]), natural_key(p["name"])))
    return {"pages": pages, "ignored": ignored, "errors": errors}


def _text_chars(t: str) -> int:
    return sum(1 for ch in t if ch.isalnum())


def inspect_pdf(ctx: Ctx, path: Path) -> dict:
    import pypdfium2 as pdfium
    try:
        doc = pdfium.PdfDocument(str(path))
    except pdfium.PdfiumError as e:
        raise _err(f"invalid or password-protected PDF ({e})") from None
    try:
        n = len(doc)
        if n == 0:
            raise _err("PDF has no pages")
        if n > ctx.settings.ocr_max_pages:
            raise _err(f"too many pages ({n} > {ctx.settings.ocr_max_pages})")
        pages = []
        for i in range(n):
            pg = doc[i]
            try:
                w, h = pg.get_size()
                tp = pg.get_textpage()
                try:
                    chars = _text_chars(tp.get_text_range() or "")
                finally:
                    tp.close()
            finally:
                pg.close()
            pages.append({"pdf_index": i, "name": f"{i + 1}쪽", "folder": "", "width": int(w), "height": int(h),
                          "text_chars": chars})
    finally:
        doc.close()
    return {"pages": pages, "ignored": [], "errors": []}


def register_pages(ctx: Ctx, book_id: str, kind: str, report: dict) -> None:
    now = utcnow()
    rows = []
    for i, p in enumerate(report["pages"], start=1):
        rows.append({"book_id": book_id, "page_id": f"p{i:05d}", "source": "pdf" if kind == "pdf" else "zip",
                     "entry": p.get("entry"), "pdf_index": p.get("pdf_index"), "folder": p.get("folder") or "",
                     "name": p["name"], "ordinal": i, "include": 1, "mtime": p.get("mtime"), "width": p.get("width"),
                     "height": p.get("height"), "size": p.get("size"), "text_chars": p.get("text_chars"),
                     "status": "listed", "updated_at": now})
    ctx.db.insert_many("ocr_pages", rows)


def default_settings(kind: str, report: dict) -> dict:
    folders = {p.get("folder") or "" for p in report["pages"]}
    return {"kind": kind, "sort": "natural", "folders_as_volumes": kind == "images" and len(folders) > 1,
            "confirmed_at": None, "report": {"ignored": report["ignored"][:200], "errors": report["errors"][:200],
                                             "pages": len(report["pages"])}}


# ------------------------------------------------------------------ settings / summary
def _book(ctx: Ctx, book_id: str) -> dict:
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    if not b:
        raise KeyError(book_id)
    return b


def is_ocr_book(book: dict) -> bool:
    return book.get("upload_kind") in ("pdf", "images")


def ocr_settings(book: dict) -> dict:
    return (jload(book["settings_json"], {}) or {}).get("ocr") or {}


def _save_settings(ctx: Ctx, book: dict, ocr: dict) -> None:
    st = jload(book["settings_json"], {}) or {}
    st["ocr"] = ocr
    ctx.db.update("books", {"id": book["id"]}, {"settings_json": jdump(st), "updated_at": utcnow()})


def pages(ctx: Ctx, book_id: str) -> list[dict]:
    return ctx.db.all("SELECT * FROM ocr_pages WHERE book_id=? ORDER BY ordinal", (book_id,))


def summary(ctx: Ctx, book_id: str) -> dict:
    book = _book(ctx, book_id)
    if not is_ocr_book(book):
        raise ValueError("this book was not uploaded as a PDF or image ZIP")
    o = ocr_settings(book)
    ps = pages(ctx, book_id)
    folders: dict[str, dict] = {}
    for p in ps:
        f = folders.setdefault(p["folder"], {"folder": p["folder"], "pages": 0, "included": 0})
        f["pages"] += 1
        f["included"] += 1 if p["include"] else 0
    from app.processing.s0_import import natural_key
    inc = [p for p in ps if p["include"]]
    counts = {"pages": len(ps), "included": len(inc),
              "done": sum(1 for p in inc if p["status"] == "done"),
              "needs_ocr": sum(1 for p in inc if p["status"] == "needs_ocr"),
              "failed": sum(1 for p in inc if p["status"] == "failed"),
              "text_layer": sum(1 for p in ps if (p["text_chars"] or 0) >= TEXT_LAYER_MIN_CHARS),
              "low_conf": sum(1 for p in inc if p["status"] == "done" and p["confidence"] is not None
                              and p["confidence"] < LOW_CONF),
              "need_ocr": sum(1 for p in inc if not _usable_text_layer(ctx, p))}
    from app.processing import ocr_lang as OL
    return {"book_id": book_id, "kind": o.get("kind") or book["upload_kind"], "sort": o.get("sort", "natural"),
            "folders_as_volumes": bool(o.get("folders_as_volumes")), "confirmed_at": o.get("confirmed_at"),
            "editable": not (book["import_confirmed"] or book["s1_snapshot_id"] or book["s1_draft_id"]),
            "lang": o.get("lang"), "lang_confirmed_at": o.get("lang_confirmed_at"),
            "ocr_lang": o.get("ocr_lang"), "languages": OL.supported(),
            "engine": (get_engine(ctx).name if get_engine(ctx) is not None else None), "provider": ctx.settings.ocr_provider,
            "report": o.get("report") or {}, "counts": counts,
            "folders": sorted(folders.values(), key=lambda f: natural_key(f["folder"])),
            "pages": [{k: p[k] for k in ("page_id", "source", "folder", "name", "ordinal", "include", "mtime", "width",
                                         "height", "size", "text_chars", "status", "method", "lang", "confidence",
                                         "chars", "error", "user_edited")} for p in ps]}


# ------------------------------------------------------------------ reading order
def _ordered(ps: list[dict], sort: str, manual: list[str] | None) -> list[dict]:
    from app.processing.s0_import import natural_key
    if sort == "manual":
        ids = [p["page_id"] for p in ps]
        if manual is None:
            return sorted(ps, key=lambda p: p["ordinal"])
        if sorted(manual) != sorted(ids):
            raise ValueError("order must list every page exactly once")
        pos = {pid: i for i, pid in enumerate(manual)}
        return sorted(ps, key=lambda p: pos[p["page_id"]])
    fk = {f: natural_key(f) for f in {p["folder"] for p in ps}}

    def inner(p: dict):
        if sort == "mtime":
            return (p["mtime"] or "", natural_key(p["name"]))
        return natural_key(p["name"])
    out = sorted(ps, key=lambda p: (fk[p["folder"]], inner(p)))
    if sort == "reverse":  # folders keep their order; pages inside each folder run backwards
        by: dict[str, list] = {}
        for p in out:
            by.setdefault(p["folder"], []).append(p)
        out = [p for f in sorted(by, key=lambda f: fk[f]) for p in reversed(by[f])]
    return out


def set_order(ctx: Ctx, book_id: str, *, sort: str | None = None, order: list[str] | None = None,
              include: dict[str, bool] | None = None, folders: dict[str, bool] | None = None,
              folders_as_volumes: bool | None = None) -> dict:
    book = _book(ctx, book_id)
    if not is_ocr_book(book):
        raise ValueError("this book was not uploaded as a PDF or image ZIP")
    o = ocr_settings(book)
    if o.get("confirmed_at"):
        raise GateError("읽을 순서가 이미 확정됐습니다 – [순서 다시 정하기]를 먼저 누르세요")
    sort = sort or o.get("sort") or "natural"
    if sort not in SORTS:
        raise ValueError(f"sort must be one of {', '.join(SORTS)}")
    ps = pages(ctx, book_id)
    known = {p["page_id"] for p in ps}
    inc = {p["page_id"]: bool(p["include"]) for p in ps}
    for f, on in (folders or {}).items():
        for p in ps:
            if p["folder"] == f:
                inc[p["page_id"]] = bool(on)
    for pid, on in (include or {}).items():
        if pid not in known:
            raise ValueError(f"unknown page {pid}")
        inc[pid] = bool(on)
    if not any(inc.values()):
        raise ValueError("at least one page must stay included")
    out = _ordered(ps, sort, order)
    now = utcnow()
    with ctx.db.tx():
        for i, p in enumerate(out, start=1):
            if p["ordinal"] != i or bool(p["include"]) != inc[p["page_id"]]:
                ctx.db.execute("UPDATE ocr_pages SET ordinal=?, include=?, updated_at=? WHERE book_id=? AND page_id=?",
                               (i, 1 if inc[p["page_id"]] else 0, now, book_id, p["page_id"]))
        o["sort"] = sort
        if folders_as_volumes is not None:
            o["folders_as_volumes"] = bool(folders_as_volumes)
        _save_settings(ctx, book, o)
        review_event(ctx, book_id=book_id, stage="S0", action="ocr_order", item_type="ocr_pages",
                     after={"sort": sort, "manual": order is not None, "excluded": sum(1 for v in inc.values() if not v),
                            "folders_as_volumes": o.get("folders_as_volumes")})
    return summary(ctx, book_id)


def confirm(ctx: Ctx, book_id: str) -> dict:
    book = _book(ctx, book_id)
    if not is_ocr_book(book):
        raise ValueError("this book was not uploaded as a PDF or image ZIP")
    o = ocr_settings(book)
    if not any(p["include"] for p in pages(ctx, book_id)):
        raise ValueError("at least one page must stay included")
    with ctx.db.tx():
        o["confirmed_at"] = utcnow()
        _save_settings(ctx, book, o)
        review_event(ctx, book_id=book_id, stage="S0", action="ocr_confirm_order", item_type="ocr_pages")
    from app.scheduler import jobs as J
    J.ensure_job(ctx, book_id, None, "S0")
    ctx.log.app("ocr_order_confirmed", book_id=book_id, stage_id="S0",
                message=f"읽을 순서 확정 – 포함 {sum(1 for p in pages(ctx, book_id) if p['include'])}쪽")
    return summary(ctx, book_id)


def set_language(ctx: Ctx, book_id: str, *, language: str | None = None, redetect: bool = False) -> dict:
    """Confirm the OCR language (the detected one, or another from the list) – the whole book is then read with it;
    or detect again from the sample pages."""
    from app.processing import ocr_lang as OL
    book = _book(ctx, book_id)
    if not is_ocr_book(book):
        raise ValueError("this book was not uploaded as a PDF or image ZIP")
    o = ocr_settings(book)
    if not o.get("confirmed_at"):
        raise GateError("읽을 순서를 먼저 확정하세요")
    if redetect:
        o.pop("lang", None)
        o.pop("lang_confirmed_at", None)
        o.pop("ocr_lang", None)
    else:
        lang = language or (o.get("lang") or {}).get("language")
        bundle = OL.bundle_for(lang or "")
        if not bundle:
            raise ValueError("OCR이 지원하지 않는 언어입니다 – 목록에서 고르세요")
        eng = get_engine(ctx)
        if eng is None:
            raise GateError("OCR 엔진(Tesseract)이 이 서버에 없습니다")
        failed = eng.ensure(bundle.split("+"))
        if failed:
            raise GateError(f"언어 데이터를 받지 못했습니다: {', '.join(failed)} – 인터넷 연결을 확인하거나 다른 언어를 고르세요")
        o["ocr_lang"] = {"language": lang, "bundle": bundle, "name": OL.LANG_KO.get(lang, lang),
                         "manual": lang != (o.get("lang") or {}).get("language")}
        o["lang_confirmed_at"] = utcnow()
    with ctx.db.tx():
        _save_settings(ctx, book, o)
        review_event(ctx, book_id=book_id, stage="S0", action="ocr_language", item_type="ocr",
                     after={"redetect": True} if redetect else o["ocr_lang"])
    from app.scheduler import jobs as J
    J.ensure_job(ctx, book_id, None, "S0")
    return summary(ctx, book_id)


def retry_pages(ctx: Ctx, book_id: str, page_ids: list[str] | None = None) -> dict:
    """Read failed pages (or the given pages) again."""
    book = _book(ctx, book_id)
    if not ocr_settings(book).get("confirmed_at"):
        raise GateError("읽을 순서를 먼저 확정하세요")
    if ctx.db.scalar("SELECT COUNT(*) FROM volumes WHERE book_id=?", (book_id,)):
        raise GateError("권이 이미 만들어졌습니다 – [순서 다시 정하기] 후 다시 읽으세요")
    with ctx.db.tx():
        if page_ids:
            for pid in page_ids:
                ctx.db.execute("UPDATE ocr_pages SET status='listed', error=NULL, updated_at=? WHERE book_id=? AND "
                               "page_id=?", (utcnow(), book_id, pid))
        else:
            ctx.db.execute("UPDATE ocr_pages SET status='listed', error=NULL, updated_at=? WHERE book_id=? AND "
                           "status IN ('failed','needs_ocr')", (utcnow(), book_id))
    from app.scheduler import jobs as J
    J.ensure_job(ctx, book_id, None, "S0")
    return summary(ctx, book_id)


def reopen(ctx: Ctx, book_id: str) -> dict:
    """Change the reading order again (before S0 is confirmed). Page results are kept – only the volumes go."""
    book = _book(ctx, book_id)
    if book["import_confirmed"] or book["s1_snapshot_id"] or book["s1_draft_id"]:
        # S1 segments point at the volumes: they cannot be rebuilt once S1 used them
        raise GateError("S0가 확정됐거나 S1이 이미 이 권들을 써서 읽을 순서를 바꿀 수 없습니다")
    o = ocr_settings(book)
    vols = ctx.db.all("SELECT * FROM volumes WHERE book_id=?", (book_id,))
    with ctx.db.tx():
        o["confirmed_at"] = None
        _save_settings(ctx, book, o)
        ctx.db.execute("DELETE FROM volumes WHERE book_id=?", (book_id,))
        ctx.db.update("books", {"id": book_id}, {"source_language_detail": None})
        review_event(ctx, book_id=book_id, stage="S0", action="ocr_reopen_order", item_type="ocr_pages")
    for v in vols:
        shutil.rmtree(ctx.files.abs(str(PurePosixPath(v["rel_path"]).parent)), ignore_errors=True)
    from app.scheduler import jobs as J
    J.ensure_job(ctx, book_id, None, "S0")
    return summary(ctx, book_id)


# ------------------------------------------------------------------ page images
def _orig(ctx: Ctx, book: dict) -> Path:
    return ctx.files.abs(book["original_path"])


def page_image(ctx: Ctx, book: dict, page: dict, *, width: int | None = None, dpi: int | None = None):
    """The page as a PIL image (PDF: rendered; ZIP: decoded from the archive)."""
    Image = _image_limits(ctx)
    if page["source"] == "pdf":
        import pypdfium2 as pdfium
        doc = pdfium.PdfDocument(str(_orig(ctx, book)))
        try:
            pg = doc[page["pdf_index"]]
            try:
                w_pt = pg.get_size()[0] or 1
                scale = (width / w_pt) if width else ((dpi or ctx.settings.ocr_dpi) / 72)
                return pg.render(scale=scale).to_pil().convert("RGB")
            finally:
                pg.close()
        finally:
            doc.close()
    with zipfile.ZipFile(_orig(ctx, book)) as zf, zf.open(page["entry"]) as f:
        im = Image.open(io.BytesIO(f.read()))
        _check_pixels(ctx, im)
        im.load()
    if im.mode not in ("RGB", "L"):
        im = im.convert("RGB")
    if width and im.width > width:
        im = im.resize((width, max(1, round(im.height * width / im.width))))
    return im


def thumb_path(ctx: Ctx, book_id: str, page_id: str) -> Path:
    book = _book(ctx, book_id)
    page = ctx.db.one("SELECT * FROM ocr_pages WHERE book_id=? AND page_id=?", (book_id, page_id))
    if not page:
        raise KeyError(page_id)
    rel = f"{ctx.files.book_dir(book_id)}/ocr/thumbs/{page_id}.png"
    p = ctx.files.abs(rel)
    if not p.exists():
        im = page_image(ctx, book, page, width=THUMB_W)
        im.thumbnail((THUMB_W, THUMB_W * 3))
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        im.save(tmp, "PNG")
        tmp.replace(p)
    return p


# ------------------------------------------------------------------ S0 step: read pages, build volumes
def _result_rel(ctx: Ctx, book_id: str, page_id: str) -> str:
    return f"{ctx.files.book_dir(book_id)}/ocr/pages/{page_id}.json"


def page_text(ctx: Ctx, book_id: str, page: dict) -> str:
    user = ctx.files.abs(f"{ctx.files.book_dir(book_id)}/ocr/pages/{page['page_id']}.user.txt")
    if user.exists():
        return user.read_text("utf-8")
    p = ctx.files.abs(_result_rel(ctx, book_id, page["page_id"]))
    return (jload(p.read_text("utf-8"), {}) or {}).get("text", "") if p.exists() else ""


def _write_result(ctx: Ctx, book_id: str, page_id: str, result: dict) -> None:
    p = ctx.files.abs(_result_rel(ctx, book_id, page_id))
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(jdump(result), "utf-8")
    tmp.replace(p)


def _text_layer(ctx: Ctx, book: dict, page: dict) -> str:
    import pypdfium2 as pdfium
    doc = pdfium.PdfDocument(str(_orig(ctx, book)))
    try:
        pg = doc[page["pdf_index"]]
        try:
            tp = pg.get_textpage()
            try:
                return (tp.get_text_range() or "").replace("\r\n", "\n").replace("\r", "\n")
            finally:
                tp.close()
        finally:
            pg.close()
    finally:
        doc.close()


def _usable_text_layer(ctx: Ctx, page: dict) -> bool:
    return (page["source"] == "pdf" and ctx.settings.ocr_provider in ("auto", "text_layer")
            and (page["text_chars"] or 0) >= TEXT_LAYER_MIN_CHARS)


def _read_page(ctx: Ctx, book: dict, page: dict, engine, bundle: str | None) -> dict:
    """One page → result dict (status done / failed)."""
    if _usable_text_layer(ctx, page):
        text = _text_layer(ctx, book, page)
        return {"status": "done", "method": "text_layer", "text": text, "lines": [], "confidence": None}
    if ctx.settings.ocr_provider == "text_layer" or engine is None:
        return {"status": "failed", "error": "텍스트 층이 없는 쪽입니다 (OCR_PROVIDER=text_layer)"
                if ctx.settings.ocr_provider == "text_layer" else "OCR 엔진(Tesseract)이 이 서버에 없습니다"}
    from app.providers.ocr.tesseract import OCRError
    try:
        im = page_image(ctx, book, page)
        r = engine.recognize(im, bundle or "eng")
    except OCRError as e:
        return {"status": "failed", "error": f"인식 실패: {e}"[:300]}
    except Exception as e:  # noqa: BLE001 – a broken image is a failed page, not a crashed job
        return {"status": "failed", "error": f"쪽을 읽지 못함: {type(e).__name__}: {e}"[:300]}
    if not r.text.strip():
        return {"status": "failed", "error": "글자를 찾지 못함(빈 쪽이면 [빼기])", "method": "ocr"}
    d = r.as_dict()
    return {"status": "done", "method": "ocr", "text": r.text, "lines": d["lines"], "confidence": r.confidence,
            "lang": bundle, "width": d["width"], "height": d["height"]}


def s0_ocr_step(ctx: Ctx, job: dict) -> StepResult | None:
    """S0 for an OCR book. None = the volumes exist; the ordinary S0 analysis continues."""
    book = _book(ctx, job["book_id"])
    o = ocr_settings(book)
    if ctx.db.scalar("SELECT COUNT(*) FROM volumes WHERE book_id=?", (book["id"],)):
        return None
    if not o.get("confirmed_at"):
        return StepResult("review", waiting_reason="waiting_import_review",
                          detail="PDF·이미지 책: S0 화면에서 읽을 순서(폴더·정렬·제외)를 정하고 [순서 확정·읽기 시작]")
    inc = [p for p in pages(ctx, book["id"]) if p["include"]]
    engine = get_engine(ctx)
    need_ocr = [p for p in inc if not _usable_text_layer(ctx, p) and p["status"] != "done"]
    bundle = None
    if need_ocr and ctx.settings.ocr_provider != "text_layer":
        if engine is None:
            return StepResult("review", waiting_reason="waiting_import_review",
                              detail=f"그림으로 된 {len(need_ocr)}쪽을 읽을 OCR 엔진(Tesseract)이 이 서버에 없습니다 – "
                                     f"이미지를 다시 빌드하세요(README OCR)")
        if not o.get("lang_confirmed_at"):
            if not o.get("lang"):  # sample pages first: the language is never assumed
                from app.processing import ocr_lang as OL
                res = OL.detect(ctx, book, inc, engine,
                                text_layer=lambda p: _text_layer(ctx, book, p) if _usable_text_layer(ctx, p) else None,
                                page_image=lambda p, dpi: page_image(ctx, book, p, dpi=dpi))
                o["lang"] = {**res, "detected_at": utcnow()}
                with ctx.db.tx():
                    _save_settings(ctx, book, o)
                ctx.log.app("ocr_language_detected", book_id=book["id"], stage_id="S0",
                            message=f"OCR 언어 판별: {res.get('name') or '모름'} (표본 {len(res['samples'])}쪽)",
                            language=res.get("language"), bundle=res.get("bundle"), confidence=res.get("confidence"))
            lg = o["lang"]
            what = (f"감지된 언어: {lg['name']} (표본 {len(lg['samples'])}쪽)" if lg.get("language")
                    else "본문 쪽을 찾지 못해 언어를 정하지 못했습니다")
            return StepResult("review", waiting_reason="waiting_import_review",
                              detail=f"{what} – S0 화면에서 확인하고 [이 언어로 읽기 시작]")
        bundle = (o.get("ocr_lang") or {}).get("bundle")
    import time as _t
    t0 = _t.monotonic()
    todo = [p for p in inc if p["status"] in ("listed", "needs_ocr")]
    for k, p in enumerate(todo):
        if k and (_t.monotonic() - t0 > STEP_BUDGET_S or k >= PAGES_PER_STEP):
            break  # at least one page per step, so every step makes progress
        r = _read_page(ctx, book, p, engine, bundle)
        upd = {"status": r["status"], "method": r.get("method"), "error": r.get("error"),
               "confidence": r.get("confidence"), "lang": r.get("lang"), "updated_at": utcnow()}
        if r["status"] == "done":
            _write_result(ctx, book["id"], p["page_id"], {k: r.get(k) for k in ("method", "text", "lines", "confidence",
                                                                                 "lang", "width", "height")})
            upd["chars"] = _text_chars(r["text"])
        with ctx.db.tx():
            ctx.db.update("ocr_pages", {"book_id": book["id"], "page_id": p["page_id"]}, upd)
    inc = [p for p in pages(ctx, book["id"]) if p["include"]]
    done = sum(1 for p in inc if p["status"] == "done")
    ctx.log.progress_throttled(f"ocr:{book['id']}", round(100 * done / max(1, len(inc)), 1), book_id=book["id"],
                               stage_id="S0", job_id=job.get("id"), unit_type="page", completed=done, total=len(inc),
                               message=f"OCR {done}/{len(inc)}쪽")
    if any(p["status"] in ("listed", "needs_ocr") for p in inc):
        return StepResult("progress", completed=done, total=len(inc), unit_type="page",
                          detail=f"쪽 읽는 중 {done}/{len(inc)}")
    bad = [p for p in inc if p["status"] == "failed"]
    if bad:
        return StepResult("review", waiting_reason="waiting_import_review",
                          detail=f"읽지 못한 {len(bad)}쪽 – S0 화면에서 [다시 읽기] 또는 [빼기]")
    build_volumes(ctx, book["id"])
    ol = o.get("ocr_lang")
    if ol and any(p["method"] == "ocr" for p in inc):  # the language the user confirmed is the book's source language
        with ctx.db.tx():
            ctx.db.update("books", {"id": book["id"]}, {"source_language": ol["language"], "source_language_manual": 1,
                                                        "source_language_confidence": 1.0, "updated_at": utcnow()})
    return None


def _layout_input(ctx: Ctx, book_id: str, p: dict) -> dict:
    """What the layout step gets for a page: OCR lines with positions, or plain text (text layer / user's text)."""
    up = ctx.files.abs(_user_rel(ctx, book_id, p["page_id"]))
    if up.exists():
        return {"page_id": p["page_id"], "text": up.read_text("utf-8")}
    rp = ctx.files.abs(_result_rel(ctx, book_id, p["page_id"]))
    res = jload(rp.read_text("utf-8"), {}) if rp.exists() else {}
    if res.get("method") == "ocr" and res.get("lines") and res.get("height"):
        return {"page_id": p["page_id"], "lines": res["lines"], "height": res["height"], "text": res.get("text", "")}
    return {"page_id": p["page_id"], "text": res.get("text", "")}


def keep_line(ctx: Ctx, book_id: str, page_id: str, line: int, keep: bool) -> dict:
    """Bring back a line the layout step removed as a running head / page number / noise (or remove it again)."""
    book = _book(ctx, book_id)
    _page(ctx, book_id, page_id)
    if not _editable(book):
        raise GateError("S0가 확정됐거나 S1이 시작돼 바꿀 수 없습니다")
    o = ocr_settings(book)
    kl = [k for k in o.get("keep_lines") or [] if not (k["page_id"] == page_id and int(k["line"]) == int(line))]
    if keep:
        kl.append({"page_id": page_id, "line": int(line)})
    o["keep_lines"] = kl
    with ctx.db.tx():
        _save_settings(ctx, book, o)
        review_event(ctx, book_id=book_id, stage="S0", action="ocr_keep_line", item_type="ocr_page", item_id=page_id,
                     after={"line": int(line), "keep": keep})
    _pages_changed(ctx, _book(ctx, book_id))
    return page_detail(ctx, book_id, page_id)


def build_volumes(ctx: Ctx, book_id: str) -> list[dict]:
    """One UTF-8 original.txt per volume (a folder per volume, or the whole book), pages in reading order."""
    book = _book(ctx, book_id)
    o = ocr_settings(book)
    inc = [p for p in pages(ctx, book_id) if p["include"]]
    groups: list[tuple[str, list[dict]]] = []
    if o.get("folders_as_volumes"):
        for p in inc:
            if not groups or groups[-1][0] != p["folder"]:
                groups.append((p["folder"], []))
            groups[-1][1].append(p)
    else:
        groups = [("", inc)]
    bdir = ctx.files.book_dir(book_id)
    vols = []
    from app.processing import ocr_layout as LY
    from app.storage.db import new_id
    keep = {(k["page_id"], int(k["line"])) for k in o.get("keep_lines") or []}
    removed_all: list[dict] = []
    for i, (folder, ps) in enumerate(groups, start=1):
        vid = new_id("vol")
        rel = f"{bdir}/volumes/{vid}/original.txt"
        dest = ctx.files.abs(rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        # step 5: OCR lines → paragraphs (running heads / page numbers out, wrapped lines joined); a PDF text layer
        # or a page the user typed is taken as it is
        paras, removed = LY.paragraphs([_layout_input(ctx, book_id, p) for p in ps], keep)
        removed_all += removed
        text = "\n\n".join(pa.text for pa in paras)
        tmp = dest.with_suffix(".tmp")
        tmp.write_text(text + ("\n" if text else ""), "utf-8")
        tmp.replace(dest)
        lay = dest.with_name("layout.jsonl")
        tmp = lay.with_suffix(".tmp")
        tmp.write_text("".join(jdump(pa.as_dict()) + "\n" for pa in paras), "utf-8")
        tmp.replace(lay)
        name = folder or book["original_filename"] or "pages"
        vols.append({"id": vid, "book_id": book_id, "ordinal": i, "original_name": name, "rel_path": rel,
                     "sha256": sha256_file(dest), "size": dest.stat().st_size})
    with ctx.db.tx():
        for v in vols:
            ctx.db.insert("volumes", v)
        o["removed_lines"] = removed_all[:5000]
        _save_settings(ctx, book, o)
    ctx.log.app("ocr_volumes_built", book_id=book_id, stage_id="S0",
                message=f"{len(inc)}쪽 → 권 {len(vols)}개", volumes=len(vols), pages=len(inc))
    return vols




# ------------------------------------------------------------------ review of one page (step 4)
def _page(ctx: Ctx, book_id: str, page_id: str) -> dict:
    p = ctx.db.one("SELECT * FROM ocr_pages WHERE book_id=? AND page_id=?", (book_id, page_id))
    if not p:
        raise KeyError(page_id)
    return p


def _user_rel(ctx: Ctx, book_id: str, page_id: str) -> str:
    return f"{ctx.files.book_dir(book_id)}/ocr/pages/{page_id}.user.txt"


def _editable(book: dict) -> bool:
    return not (book["import_confirmed"] or book["s1_snapshot_id"] or book["s1_draft_id"])


def page_detail(ctx: Ctx, book_id: str, page_id: str) -> dict:
    """One page for the review screen: what was recognised (lines with confidence and position), the user's corrected
    text if any, and the neighbours in reading order."""
    book = _book(ctx, book_id)
    p = _page(ctx, book_id, page_id)
    rp = ctx.files.abs(_result_rel(ctx, book_id, page_id))
    res = jload(rp.read_text("utf-8"), {}) if rp.exists() else {}
    up = ctx.files.abs(_user_rel(ctx, book_id, page_id))
    inc = [x["page_id"] for x in pages(ctx, book_id)]
    i = inc.index(page_id)
    return {"page": {k: p[k] for k in ("page_id", "folder", "name", "ordinal", "include", "status", "method", "lang",
                                       "confidence", "chars", "error", "user_edited", "width", "height")},
            "text": res.get("text", ""), "lines": res.get("lines") or [], "result_size": [res.get("width"), res.get("height")],
            "user_text": up.read_text("utf-8") if up.exists() else None, "low_conf": LOW_CONF,
            "prev": inc[i - 1] if i > 0 else None, "next": inc[i + 1] if i + 1 < len(inc) else None,
            "removed": [r for r in (ocr_settings(book).get("removed_lines") or []) if r["page_id"] == page_id],
            "kept": [k["line"] for k in (ocr_settings(book).get("keep_lines") or []) if k["page_id"] == page_id],
            "editable": _editable(book), "volumes_built": bool(ctx.db.scalar(
                "SELECT COUNT(*) FROM volumes WHERE book_id=?", (book_id,)))}


def _pages_changed(ctx: Ctx, book: dict) -> None:
    """A page text changed after the volumes were made: drop them so S0 rebuilds them (and analyses again)."""
    vols = ctx.db.all("SELECT * FROM volumes WHERE book_id=?", (book["id"],))
    if not vols:
        if ocr_settings(book).get("confirmed_at"):  # S0 may be waiting on this page (unreadable → typed by the user)
            from app.scheduler import jobs as J
            J.ensure_job(ctx, book["id"], None, "S0")
        return
    with ctx.db.tx():
        ctx.db.execute("DELETE FROM volumes WHERE book_id=?", (book["id"],))
        ctx.db.update("books", {"id": book["id"]}, {"source_language_detail": None, "updated_at": utcnow()})
    for v in vols:
        shutil.rmtree(ctx.files.abs(str(PurePosixPath(v["rel_path"]).parent)), ignore_errors=True)
    from app.scheduler import jobs as J
    J.ensure_job(ctx, book["id"], None, "S0")


def save_page_text(ctx: Ctx, book_id: str, page_id: str, text: str | None) -> dict:
    """The user's corrected text for a page (None = back to the recognised text). Never overwritten by a re-read."""
    book = _book(ctx, book_id)
    _page(ctx, book_id, page_id)
    if not _editable(book):
        raise GateError("S0가 확정됐거나 S1이 시작돼 OCR 글자를 고칠 수 없습니다 – S1 전처리 화면에서 고치세요")
    up = ctx.files.abs(_user_rel(ctx, book_id, page_id))
    if text is None:
        if up.exists():
            up.unlink()
    else:
        if len(text) > 200_000:
            raise ValueError("page text too long")
        up.parent.mkdir(parents=True, exist_ok=True)
        tmp = up.with_suffix(".tmp")
        tmp.write_text(text.replace("\r\n", "\n"), "utf-8")
        tmp.replace(up)
    upd = {"user_edited": 0 if text is None else 1, "updated_at": utcnow()}
    if text is not None:  # a page the engine could not read is done once the user typed it
        upd.update({"status": "done", "error": None})
    with ctx.db.tx():
        ctx.db.update("ocr_pages", {"book_id": book_id, "page_id": page_id}, upd)
        review_event(ctx, book_id=book_id, stage="S0", action="ocr_page_text", item_type="ocr_page", item_id=page_id,
                     after={"reverted": text is None, "chars": len(text or "")})
    _pages_changed(ctx, book)
    return page_detail(ctx, book_id, page_id)


def reocr_page(ctx: Ctx, book_id: str, page_id: str, *, language: str | None = None, redetect: bool = False) -> dict:
    """Read one page again now – with another language, or with the language detected from this page alone
    (a page whose confidence is far below the rest is often in another language). The user's text stays."""
    from app.processing import ocr_lang as OL
    book = _book(ctx, book_id)
    p = _page(ctx, book_id, page_id)
    if not _editable(book):
        raise GateError("S0가 확정됐거나 S1이 시작돼 다시 인식할 수 없습니다")
    eng = get_engine(ctx)
    if eng is None:
        raise GateError("OCR 엔진(Tesseract)이 이 서버에 없습니다")
    im = page_image(ctx, book, p)
    detected = None
    if redetect:
        res = OL.detect(ctx, book, [p], eng,
                        page_image=lambda _p, dpi: im)
        detected = {k: res.get(k) for k in ("language", "name", "bundle", "confidence", "note")}
        language = res.get("language") or language
    lang = language or (ocr_settings(book).get("ocr_lang") or {}).get("language") or "en"
    bundle = OL.bundle_for(lang)
    if not bundle:
        raise ValueError("OCR이 지원하지 않는 언어입니다")
    failed = eng.ensure(bundle.split("+"))
    if failed:
        raise GateError(f"언어 데이터를 받지 못했습니다: {', '.join(failed)}")
    from app.providers.ocr.tesseract import OCRError
    try:
        r = eng.recognize(im, bundle)
    except OCRError as e:
        raise GateError(f"인식 실패: {e}") from None
    d = r.as_dict()
    _write_result(ctx, book_id, page_id, {"method": "ocr", "text": r.text, "lines": d["lines"],
                                          "confidence": r.confidence, "lang": bundle, "width": d["width"],
                                          "height": d["height"]})
    with ctx.db.tx():
        ctx.db.update("ocr_pages", {"book_id": book_id, "page_id": page_id},
                      {"status": "done" if r.text.strip() else "failed", "method": "ocr", "lang": bundle,
                       "confidence": r.confidence, "chars": _text_chars(r.text),
                       "error": None if r.text.strip() else "글자를 찾지 못함(빈 쪽이면 [빼기])", "updated_at": utcnow()})
        review_event(ctx, book_id=book_id, stage="S0", action="ocr_page_reread", item_type="ocr_page", item_id=page_id,
                     after={"bundle": bundle, "redetect": redetect, "confidence": r.confidence})
    if not ctx.files.abs(_user_rel(ctx, book_id, page_id)).exists():
        _pages_changed(ctx, book)
    return {**page_detail(ctx, book_id, page_id), "detected": detected}


def page_image_path(ctx: Ctx, book_id: str, page_id: str, width: int = 1000) -> Path:
    """The page picture for the review screen (cached PNG, at most `width` px wide)."""
    book = _book(ctx, book_id)
    p = _page(ctx, book_id, page_id)
    width = max(200, min(int(width), 2000))
    rel = f"{ctx.files.book_dir(book_id)}/ocr/view/{page_id}_{width}.png"
    out = ctx.files.abs(rel)
    if not out.exists():
        im = page_image(ctx, book, p, width=width)
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(".tmp")
        im.save(tmp, "PNG")
        tmp.replace(out)
    return out


def review_kinds(ctx: Ctx, book_id: str) -> list[tuple[str, list[dict]]]:
    """'확인 필요' rows for the S0 card: pages that could not be read, and pages read with low confidence."""
    ps = [p for p in pages(ctx, book_id) if p["include"]]

    def row(kind: str, p: dict) -> dict:
        return {"key": f"{kind}:{p['page_id']}", "kind": kind, "page_id": p["page_id"], "name": p["name"],
                "folder": p["folder"], "ordinal": p["ordinal"], "confidence": p["confidence"], "reason": p["error"],
                "user_edited": bool(p["user_edited"])}
    failed = [row("ocr_failed", p) for p in ps if p["status"] == "failed"]
    low = [row("ocr_low_conf", p) for p in ps if p["status"] == "done" and p["method"] == "ocr" and not p["user_edited"]
           and p["confidence"] is not None and p["confidence"] < LOW_CONF]
    return [("ocr_failed", failed), ("ocr_low_conf", low)]
