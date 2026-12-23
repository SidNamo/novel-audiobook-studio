"""OCR import, step 3 (TASK-088): language from sample pages (cover / blank / table of contents skipped, Korean /
English / Japanese, the user can change it, missing language data), reading every page with the confirmed language
bundle, page checkpoints (a page read once is never read again after a pause), failed pages and [다시 읽기], the
confirmed language becoming the book's source language – with a fake engine; and once with the real Tesseract when it
is installed."""
from __future__ import annotations

import io
import zipfile

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.processing import ocr_import as OCR
from app.processing import ocr_lang as OL
from app.providers.ocr.tesseract import binary
from app.storage.db import jload
from tests.conftest import run_until_idle, upload
from tests.fakes_ocr import FakeOCR, fingerprint
from tests.ocr_fixtures import FONT_JA, page_image, png_bytes

H = {"X-NTS-Client": "1"}
KO1 = ["　그는 문을 열고 밖으로 나갔다. 바람이 차가웠다.", "거리에는 아무도 없었다. 노인은 오래 기다렸다.",
       "\"그놈들이 나오는 걸 보셨어요?\"", "노인이 물었다. 리외는 대답하지 않았다."]
KO2 = ["　다음 날 아침에도 바람은 그치지 않았다.", "리외는 창문을 닫고 책상 앞에 앉았다.", "\"오늘은 아무도 오지 않을 거예요.\"",
       "그가 혼잣말처럼 말했다. 창밖으로 마차 한 대가 천천히 지나갔다.", "리외는 그 소리를 오래 듣고 있었다."]
EN = ["He opened the door and went out. The wind was cold.", "Nobody was in the street and the old man waited.",
      "\"Did you see them come out?\" the old man asked.", "He did not answer and went back to the house."]
JA = ["彼は扉を開けて外に出た。風が冷たかった。", "通りには誰もいなかった。老人は長い間待った。", "「あいつらが出てくるのを見ましたか？」",
      "と老人が尋ねた。彼は答えなかった。"]


@pytest.fixture
def fake(ctx):
    f = FakeOCR()
    OCR.set_engine(f)
    yield f
    OCR.set_engine(None)


def _zip(pages: list[tuple[str, object]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, im in pages:
            zf.writestr(name, png_bytes(im))
    return buf.getvalue()


def _book(ctx, fake, spec: list[tuple[str, list[str], str | None]], font=None):
    """spec: (file name, lines, OSD script) → registers each page with the fake engine and uploads the ZIP."""
    pages = []
    for i, (name, lines, script) in enumerate(spec):
        im = page_image(lines, size=(620, 877), fs=22, top=60 + i, left=50, step=40, **({"font": font} if font else {}))
        fake.register(im, "\n".join(x.strip("　") for x in lines), script=script, indent={0})
        pages.append((name, im))
    return upload(ctx, _zip(pages), name="scan.zip", target="en"), pages


def _ocr(c, bid):
    r = c.get(f"/api/books/{bid}/ocr")
    assert r.status_code == 200, r.text
    return r.json()


def test_language_from_samples_then_whole_book(ctx, engine, fake):
    b, pages = _book(ctx, fake, [("01.png", ["소설"], "Korean"), ("02.png", ["차례", "1장 바람 ........ 3",
                                                                               "2장 거리 ........ 17", "3장 노인 ........ 42",
                                                                               "4장 대답 ........ 77", "5장 아침 ........ 98"],
                                                                  "Korean"),
                                  ("03.png", KO1, "Korean"), ("04.png", KO2, "Korean"), ("05.png", KO1[:2] + KO2[:2], "Korean")])
    c = TestClient(app)
    c.post(f"/api/books/{b['id']}/ocr/confirm", headers=H)
    run_until_idle(engine)
    s = _ocr(c, b["id"])
    lg = s["lang"]
    assert lg["language"] == "ko" and lg["bundle"] == "kor+eng" and s["engine"] == "fake"
    assert [x["name"] for x in lg["samples"]] == ["03.png", "04.png", "05.png"]
    assert {x["name"] for x in lg["skipped"]} == {"01.png", "02.png"}  # cover, table of contents
    assert not s["lang_confirmed_at"] and not ctx.db.all("SELECT * FROM volumes WHERE book_id=?", (b["id"],))
    job = ctx.db.one("SELECT * FROM jobs WHERE book_id=?", (b["id"],))
    assert job["state"] == "waiting_review" and "감지된 언어: 한국어" in job["detail"]
    n_samples = len(fake.calls)
    assert c.post(f"/api/books/{b['id']}/ocr/language", json={"language": "ko"}, headers=H).status_code == 200
    run_until_idle(engine)
    s = _ocr(c, b["id"])
    assert s["counts"]["done"] == 5 and s["ocr_lang"]["bundle"] == "kor+eng" and not s["ocr_lang"]["manual"]
    after = fake.calls[n_samples:]
    assert len(after) == 5 and all(langs == "kor+eng" for _, langs in after)   # every page once, with the bundle
    vols = ctx.db.all("SELECT * FROM volumes WHERE book_id=?", (b["id"],))
    text = ctx.files.abs(vols[0]["rel_path"]).read_text("utf-8")
    assert "그놈들이 나오는 걸 보셨어요?" in text and text.index("그는 문을 열고") < text.index("다음 날 아침에도")
    bk = ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],))
    assert bk["source_language"] == "ko" and bk["source_language_manual"] == 1  # the confirmed OCR language
    page = OCR.pages(ctx, b["id"])[2]
    res = jload(ctx.files.abs(OCR._result_rel(ctx, b["id"], page["page_id"])).read_text())
    assert res["method"] == "ocr" and res["lines"][0]["left"] > res["lines"][1]["left"]  # indent kept for step 5


@pytest.mark.parametrize("lines,script,lang,bundle", [(EN, "Latin", "en", "eng"), (JA, "Japanese", "ja", "jpn+eng"),
                                                       (KO1, None, "ko", "kor+eng"), (KO1, "Latin", "ko", "kor+eng")])
def test_detect_languages_and_unsure_osd(ctx, engine, fake, lines, script, lang, bundle):
    """English / Japanese pages; OSD with no answer or the wrong script → the page is read again with the language the
    text shows."""
    fake.downloadable = {"jpn"}
    font = FONT_JA if lang == "ja" else None
    b, _ = _book(ctx, fake, [("1.png", lines, script), ("2.png", lines[1:] + lines[:1], script)], font=font)
    c = TestClient(app)
    c.post(f"/api/books/{b['id']}/ocr/confirm", headers=H)
    run_until_idle(engine)
    lg = _ocr(c, b["id"])["lang"]
    assert lg["language"] == lang and lg["bundle"] == bundle, lg
    if lang == "ja":
        assert fake.downloads == ["jpn"]   # language data fetched on first use


def test_user_changes_language_missing_data_and_mixed(ctx, engine, fake):
    mixed = ["　그는 'Hello, world'라고 쓰인 종이를 보았다.", "OK라고 대답했다. 바람이 차가웠다.", "\"Good morning,\" 그가 말했다.",
             "리외는 창문을 닫고 책상 앞에 앉았다."]
    b, _ = _book(ctx, fake, [("1.png", mixed, "Korean"), ("2.png", KO2, "Korean")])
    c = TestClient(app)
    c.post(f"/api/books/{b['id']}/ocr/confirm", headers=H)
    run_until_idle(engine)
    s = _ocr(c, b["id"])
    assert s["lang"]["language"] == "ko" and s["lang"]["bundle"] == "kor+eng"   # English words → '+eng' bundle
    # a language whose data cannot be had → 409, nothing starts
    r = c.post(f"/api/books/{b['id']}/ocr/language", json={"language": "th"}, headers=H)
    assert r.status_code == 409 and "tha" in r.json()["error"]
    assert c.post(f"/api/books/{b['id']}/ocr/language", json={"language": "xx"}, headers=H).status_code == 400
    # the user picks another language (here: English) → the whole book is read with it, marked as the user's choice
    assert c.post(f"/api/books/{b['id']}/ocr/language", json={"language": "en"}, headers=H).status_code == 200
    run_until_idle(engine)
    s = _ocr(c, b["id"])
    assert s["ocr_lang"]["manual"] and s["counts"]["done"] == 2
    assert {langs for _, langs in fake.calls[-2:]} == {"eng"}
    # [다시 판별] is offered until the reading started; detect again works
    b2, _ = _book(ctx, fake, [("1.png", KO1, "Korean")])
    c.post(f"/api/books/{b2['id']}/ocr/confirm", headers=H)
    run_until_idle(engine)
    osd0 = fake.osd_calls
    assert c.post(f"/api/books/{b2['id']}/ocr/language", json={"redetect": True}, headers=H).status_code == 200
    run_until_idle(engine)
    assert fake.osd_calls > osd0 and _ocr(c, b2["id"])["lang"]["language"] == "ko"


def test_page_checkpoints_failed_pages_and_retry(ctx, engine, fake, monkeypatch):
    monkeypatch.setattr(OCR, "STEP_BUDGET_S", 0.0)   # one page per scheduler step
    spec = [(f"{i:02d}.png", [KO1[i % 4], KO2[i % 4], KO1[(i + 1) % 4]] * 2, "Korean") for i in range(6)]
    b, pages = _book(ctx, fake, spec)
    bad_fp = fingerprint(pages[4][1])
    fake.fail.add(bad_fp)
    c = TestClient(app)
    c.post(f"/api/books/{b['id']}/ocr/confirm", headers=H)
    run_until_idle(engine)
    c.post(f"/api/books/{b['id']}/ocr/language", json={"language": "ko"}, headers=H)
    n0 = len(fake.calls)
    for _ in range(3):  # a few pages, then the user pauses the job
        engine.run_once()
    from app.scheduler import jobs as J
    J.pause_book(ctx, b["id"])
    done_before = _ocr(c, b["id"])["counts"]["done"]
    assert 0 < done_before < 6
    run_until_idle(engine)
    assert _ocr(c, b["id"])["counts"]["done"] == done_before        # paused: nothing more
    J.resume_book(ctx, b["id"])
    run_until_idle(engine)
    s = _ocr(c, b["id"])
    assert s["counts"]["done"] == 5 and s["counts"]["failed"] == 1
    reads = [fp for fp, _ in fake.calls[n0:]]
    assert all(reads.count(fp) == 1 for fp in set(reads) if fp != bad_fp)  # finished pages never read again
    failed = [p for p in s["pages"] if p["status"] == "failed"][0]
    assert "인식 실패" in failed["error"]
    job = ctx.db.one("SELECT * FROM jobs WHERE book_id=?", (b["id"],))
    assert job["state"] == "waiting_review" and "읽지 못한 1쪽" in job["detail"]
    fake.fail.clear()
    assert c.post(f"/api/books/{b['id']}/ocr/retry", json={}, headers=H).status_code == 200
    run_until_idle(engine)
    assert _ocr(c, b["id"])["counts"]["done"] == 6
    assert ctx.db.all("SELECT * FROM volumes WHERE book_id=?", (b["id"],))


def test_no_engine_and_toc_rule(ctx, engine, monkeypatch):
    monkeypatch.setattr(OCR, "get_engine", lambda c: None)
    im = page_image(KO1, size=(620, 877), fs=22)
    b = upload(ctx, _zip([("1.png", im)]), name="s.zip")
    c = TestClient(app)
    c.post(f"/api/books/{b['id']}/ocr/confirm", headers=H)
    run_until_idle(engine)
    job = ctx.db.one("SELECT * FROM jobs WHERE book_id=?", (b["id"],))
    assert "OCR 엔진(Tesseract)이 이 서버에 없습니다" in job["detail"]
    assert OL.looks_like_toc("차례\n1장 바람 ........ 3\n2장 거리 ........ 17\n3장 노인 ..... 42\n4장 끝 99")
    assert not OL.looks_like_toc("\n".join(KO1))
    assert OL.bundle_for("en") == "eng" and OL.bundle_for("zh-Hant") == "chi_tra+eng" and OL.bundle_for("xx") is None


@pytest.mark.skipif(not binary(), reason="tesseract not installed")
def test_real_tesseract_korean_pages(ctx, engine):
    """The real engine (this container has tesseract-ocr + kor): language detected from the pages, text read."""
    OCR.set_engine(None)
    ims = [page_image(KO1), page_image(KO2)]
    b = upload(ctx, _zip([("1.png", ims[0]), ("2.png", ims[1])]), name="real.zip", target="en")
    c = TestClient(app)
    c.post(f"/api/books/{b['id']}/ocr/confirm", headers=H)
    run_until_idle(engine)
    s = _ocr(c, b["id"])
    assert s["engine"] == "tesseract" and s["lang"]["language"] == "ko" and s["lang"]["bundle"] == "kor+eng", s["lang"]
    c.post(f"/api/books/{b['id']}/ocr/language", json={"language": "ko"}, headers=H)
    run_until_idle(engine)
    s = _ocr(c, b["id"])
    assert s["counts"]["done"] == 2 and all(p["confidence"] > 70 for p in s["pages"]), s["pages"]
    vol = ctx.db.one("SELECT * FROM volumes WHERE book_id=?", (b["id"],))
    text = ctx.files.abs(vol["rel_path"]).read_text("utf-8")
    assert "그놈들이 나오는 걸 보셨어요?" in text and "리외는 창문을 닫고" in text
