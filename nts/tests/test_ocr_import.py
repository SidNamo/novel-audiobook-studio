"""OCR import, step 2 (TASK-088): PDF / image-ZIP uploads become page lists, the reading order (folders, folder per
volume, natural / reverse / mtime / manual, single pages left out) is set and confirmed on the S0 screen, a PDF with a
text layer is read without OCR into volumes, image pages wait for the OCR engine, ZIP safety checks also hold for
image ZIPs, and TXT / TXT-ZIP imports are unchanged."""
from __future__ import annotations

import io
import stat
import zipfile

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.processing import ocr_import as OCR
from app.processing import s0_import as S0
from tests.conftest import run_until_idle, upload
from tests.ocr_fixtures import blank_png, image_pdf, image_zip, page_image, text_pdf

H = {"X-NTS-Client": "1"}


def _zip_bytes(entries: dict[str, bytes], dates: dict | None = None, symlink: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for n, b in entries.items():
            zi = zipfile.ZipInfo(n, date_time=(dates or {}).get(n, (2024, 1, 1, 0, 0, 0)))
            zi.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(zi, b)
        if symlink:
            zi = zipfile.ZipInfo(symlink)
            zi.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(zi, "/etc/passwd")
    return buf.getvalue()


def _ocr(c, bid):
    r = c.get(f"/api/books/{bid}/ocr")
    assert r.status_code == 200, r.text
    return r.json()


def test_text_layer_pdf_reads_without_ocr_into_one_volume(ctx, engine):
    pdf = text_pdf([["Chapter 1", "He opened the door and went out.", "\"Did you see them?\" the old man asked."],
                    ["The wind was cold. Nobody was in the street.", "He did not answer."]])
    b = upload(ctx, pdf, name="novel.pdf", target="ko")
    assert b["upload_kind"] == "pdf"
    c = TestClient(app)
    s = _ocr(c, b["id"])
    assert s["kind"] == "pdf" and s["counts"]["pages"] == 2 and s["counts"]["text_layer"] == 2
    assert [p["name"] for p in s["pages"]] == ["1쪽", "2쪽"] and not s["confirmed_at"]
    # nothing is read before the order is confirmed: S0 waits for the user
    run_until_idle(engine)
    assert not ctx.db.all("SELECT * FROM volumes WHERE book_id=?", (b["id"],))
    job = ctx.db.one("SELECT * FROM jobs WHERE book_id=?", (b["id"],))
    assert job["state"] == "waiting_review" and "읽을 순서" in job["detail"]
    assert c.get(f"/api/books/{b['id']}/ocr/pages/p00001/thumb").headers["content-type"] == "image/png"
    assert c.post(f"/api/books/{b['id']}/ocr/confirm", headers=H).status_code == 200
    run_until_idle(engine)
    vols = ctx.db.all("SELECT * FROM volumes WHERE book_id=? ORDER BY ordinal", (b["id"],))
    assert len(vols) == 1 and vols[0]["encoding"] == "utf-8"
    text = ctx.files.abs(vols[0]["rel_path"]).read_text("utf-8")
    assert text.index("He opened the door") < text.index("The wind was cold")
    s = _ocr(c, b["id"])
    assert s["counts"]["done"] == 2 and all(p["method"] == "text_layer" for p in s["pages"])
    b2 = ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],))
    assert b2["source_language"] == "en"   # the ordinary S0 analysis ran on the extracted text
    # once S0 is confirmed / S1 uses the volumes, the order cannot be reopened (volumes would vanish under S1)
    if b2["import_confirmed"] or b2["s1_draft_id"] or b2["s1_snapshot_id"]:
        assert c.post(f"/api/books/{b['id']}/ocr/reopen", headers=H).status_code == 409
        assert not _ocr(c, b["id"])["editable"]


def test_scanned_pdf_pages_wait_for_ocr(ctx, engine):
    pdf = image_pdf([page_image(["Only a picture of text"], size=(600, 800))])
    b = upload(ctx, pdf, name="scan.pdf")
    c = TestClient(app)
    assert _ocr(c, b["id"])["counts"]["text_layer"] == 0
    c.post(f"/api/books/{b['id']}/ocr/confirm", headers=H)
    ctx.settings.ocr_provider = "text_layer"
    run_until_idle(engine)
    s = _ocr(c, b["id"])
    assert s["pages"][0]["status"] == "failed" and "텍스트 층" in s["pages"][0]["error"]
    assert not ctx.db.all("SELECT * FROM volumes WHERE book_id=?", (b["id"],))


def test_image_zip_folders_sort_exclude_manual_and_volumes(ctx, engine):
    png = blank_png()
    data = _zip_bytes({"권2/10.png": png, "권2/2.png": png, "권1/b.png": png, "권1/a.png": png, "권1/1.jpg": png,
                       "__MACOSX/._a.png": b"x", "권1/notes.md": b"hello"},
                      dates={"권1/a.png": (2024, 3, 1, 0, 0, 0), "권1/b.png": (2024, 2, 1, 0, 0, 0),
                             "권1/1.jpg": (2024, 4, 1, 0, 0, 0)})
    b = upload(ctx, data, name="scans.zip")
    assert b["upload_kind"] == "images"
    c = TestClient(app)
    s = _ocr(c, b["id"])
    names = [f"{p['folder']}/{p['name']}" for p in s["pages"]]
    assert names == ["권1/1.jpg", "권1/a.png", "권1/b.png", "권2/2.png", "권2/10.png"]  # natural: '2' before '10'
    assert s["folders_as_volumes"] and [f["folder"] for f in s["folders"]] == ["권1", "권2"]
    assert {i["name"] for i in s["report"]["ignored"]} >= {"__MACOSX/._a.png", "권1/notes.md"}
    order = lambda r: [f"{p['folder']}/{p['name']}" for p in r["pages"]]  # noqa: E731
    r = c.post(f"/api/books/{b['id']}/ocr/order", json={"sort": "reverse"}, headers=H).json()
    assert order(r) == ["권1/b.png", "권1/a.png", "권1/1.jpg", "권2/10.png", "권2/2.png"]
    r = c.post(f"/api/books/{b['id']}/ocr/order", json={"sort": "mtime"}, headers=H).json()
    assert order(r)[:3] == ["권1/b.png", "권1/a.png", "권1/1.jpg"]
    ids = {f"{p['folder']}/{p['name']}": p["page_id"] for p in r["pages"]}
    manual = [ids[k] for k in ("권2/10.png", "권1/a.png", "권1/1.jpg", "권1/b.png", "권2/2.png")]
    r = c.post(f"/api/books/{b['id']}/ocr/order", json={"sort": "manual", "order": manual}, headers=H).json()
    assert [p["page_id"] for p in r["pages"]] == manual and r["sort"] == "manual"
    assert c.post(f"/api/books/{b['id']}/ocr/order", json={"sort": "manual", "order": manual[:2]},
                  headers=H).status_code == 400
    # leave out one page and a whole folder; at least one page must stay
    r = c.post(f"/api/books/{b['id']}/ocr/order", json={"sort": "natural", "include": {ids["권1/b.png"]: False},
                                                         "folders": {"권2": False}}, headers=H).json()
    assert r["counts"]["included"] == 2 and [f["included"] for f in r["folders"]] == [2, 0]
    assert c.post(f"/api/books/{b['id']}/ocr/order", json={"folders": {"권1": False}}, headers=H).status_code == 400
    r = c.post(f"/api/books/{b['id']}/ocr/order", json={"folders": {"권2": True}, "folders_as_volumes": True},
               headers=H).json()
    assert r["counts"]["included"] == 4
    # pretend the pages were read (the OCR engine is the next step) → one volume per folder, reading order kept
    for p in r["pages"]:
        if p["include"]:
            OCR._write_result(ctx, b["id"], p["page_id"], {"text": f"[{p['folder']}/{p['name']}]", "method": "test"})
            ctx.db.execute("UPDATE ocr_pages SET status='done' WHERE book_id=? AND page_id=?", (b["id"], p["page_id"]))
    assert c.post(f"/api/books/{b['id']}/ocr/confirm", headers=H).status_code == 200
    assert c.post(f"/api/books/{b['id']}/ocr/order", json={"sort": "reverse"}, headers=H).status_code == 409
    run_until_idle(engine)
    vols = ctx.db.all("SELECT * FROM volumes WHERE book_id=? ORDER BY ordinal", (b["id"],))
    assert [v["original_name"] for v in vols] == ["권1", "권2"]
    assert ctx.files.abs(vols[0]["rel_path"]).read_text("utf-8").split() == ["[권1/1.jpg]", "[권1/a.png]"]
    # change the order again before S0 is confirmed: volumes go, page results stay
    bk = ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],))
    if not bk["import_confirmed"]:
        r = c.post(f"/api/books/{b['id']}/ocr/reopen", headers=H)
        assert r.status_code == 200 and not r.json()["confirmed_at"]
        assert not ctx.db.all("SELECT * FROM volumes WHERE book_id=?", (b["id"],))
        assert all(p["status"] == "done" for p in r.json()["pages"] if p["include"])
        r = c.post(f"/api/books/{b['id']}/ocr/order", json={"folders_as_volumes": False}, headers=H)
        assert r.status_code == 200
        c.post(f"/api/books/{b['id']}/ocr/confirm", headers=H)
        run_until_idle(engine)
        vols = ctx.db.all("SELECT * FROM volumes WHERE book_id=? ORDER BY ordinal", (b["id"],))
        assert len(vols) == 1


@pytest.mark.parametrize("case", ["slip", "symlink", "mixed", "not_image", "pixels", "none"])
def test_image_zip_safety(ctx, case):
    png = blank_png()
    entries = {"a.png": png}
    kw = {}
    if case == "slip":
        entries = {"../evil.png": png}
    elif case == "symlink":
        kw["symlink"] = "link.png"
    elif case == "mixed":
        entries = {"a.png": png, "1권.txt": "본문".encode()}
    elif case == "not_image":
        entries = {"a.png": b"this is not a png at all"}
    elif case == "pixels":
        ctx.settings.ocr_max_pixels = 1000
        entries = {"a.png": blank_png(100, 100)}
    elif case == "none":
        entries = {"a.md": b"x"}
    data = _zip_bytes(entries, **kw)
    with pytest.raises(S0.ImportError_) as e:
        upload(ctx, data, name="x.zip")
    msg = str(e.value)
    expect = {"slip": "zip slip", "symlink": "symbolic link", "mixed": "mixes", "not_image": "no readable page",
              "pixels": "no readable page", "none": "no non-empty .txt"}[case]
    assert expect in msg, msg


def test_bad_pdf_and_txt_imports_unchanged(ctx, engine, tmp_path):
    with pytest.raises(S0.ImportError_):
        upload(ctx, b"%PDF-1.4 not really a pdf", name="broken.pdf")
    # plain TXT and TXT ZIP still go the old way
    t = upload(ctx, "그는 말했다. 이야기가 시작된다.", name="a.txt")
    z = upload(ctx, _zip_bytes({"1권.txt": "첫 권.".encode(), "2권.txt": "둘째 권.".encode(), "readme.pdf": b"%PDF"}),
               name="b.zip")
    assert t["upload_kind"] == "txt" and z["upload_kind"] == "zip"
    assert len(ctx.db.all("SELECT * FROM volumes WHERE book_id=?", (z["id"],))) == 2
    assert not ctx.db.all("SELECT * FROM ocr_pages WHERE book_id IN (?,?)", (t["id"], z["id"]))
    assert TestClient(app).get(f"/api/books/{t['id']}/ocr").status_code == 400
    # the image fixture helper is importable for the next steps
    assert image_zip({"x.png": blank_png()}, tmp_path / "x.zip").exists()
