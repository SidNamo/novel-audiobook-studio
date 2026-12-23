"""OCR import, step 4 (TASK-088): the review of one page – recognised lines with confidence and position, the page
picture, the user's corrected text (kept over a re-read, back to the recognised text), reading one page again with
another language or with the language detected from that page alone, low-confidence / unreadable pages in the S0
'확인 필요' card and in the S0 auto-confirm reasons, volumes rebuilt after a correction, no change after S0."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.processing import ocr_import as OCR
from tests.conftest import run_until_idle
from tests.fakes_ocr import FakeOCR, fingerprint
from tests.test_ocr_engine import EN, KO1, KO2, H, _book
from tests.test_review_items import _ri


@pytest.fixture
def fake(ctx):
    f = FakeOCR()
    OCR.set_engine(f)
    yield f
    OCR.set_engine(None)


def _read_all(ctx, engine, c, bid, lang="ko"):
    c.post(f"/api/books/{bid}/ocr/confirm", headers=H)
    run_until_idle(engine)
    assert c.post(f"/api/books/{bid}/ocr/language", json={"language": lang}, headers=H).status_code == 200
    run_until_idle(engine)


def _vol_text(ctx, bid):
    v = ctx.db.one("SELECT * FROM volumes WHERE book_id=? ORDER BY ordinal", (bid,))
    return ctx.files.abs(v["rel_path"]).read_text("utf-8") if v else None


def test_page_detail_edit_revert_and_rebuild(ctx, engine, fake):
    b, pages = _book(ctx, fake, [("1.png", KO1 + KO2, "Korean"), ("2.png", KO2 + KO1, "Korean"),
                                 ("3.png", EN + EN, "Korean")])
    # page 3 is English inside a Korean book: low confidence when read as Korean
    fake.pages[fingerprint(pages[2][1])]["conf"] = 41.0
    ctx.settings  # noqa: B018
    c = TestClient(app)
    st = ctx.db.one("SELECT settings_json FROM books WHERE id=?", (b["id"],))
    _read_all(ctx, engine, c, b["id"])
    d = c.get(f"/api/books/{b['id']}/ocr/pages/p00001").json()
    assert d["page"]["status"] == "done" and d["lines"] and d["lines"][0]["left"] > d["lines"][1]["left"]
    assert d["text"].startswith("그는 문을 열고") and d["user_text"] is None and d["next"] == "p00002" and not d["prev"]
    assert c.get(f"/api/books/{b['id']}/ocr/pages/p00001/image?w=400").headers["content-type"] == "image/png"
    # the low-confidence page is in the S0 '확인 필요' card and keeps S0 from confirming itself
    r = _ri(c, b["id"], stage="S0")
    assert {k["kind"]: k["count"] for k in r["kinds"]} == {"ocr_low_conf": 1} and r["items"][0]["page_id"] == "p00003"
    bk = ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],))
    assert not bk["import_confirmed"]
    job = ctx.db.one("SELECT * FROM jobs WHERE book_id=?", (b["id"],))
    assert "OCR 인식 신뢰도가 낮은 쪽 1개" in job["detail"]
    assert "그는 문을 열고" in _vol_text(ctx, b["id"])
    # the user corrects page 1 → volumes are made again with the corrected text; the low page is still listed
    r = c.put(f"/api/books/{b['id']}/ocr/pages/p00001/text", json={"text": "고친 첫 쪽입니다. 그는 문을 열었다."}, headers=H)
    assert r.status_code == 200 and r.json()["user_text"].startswith("고친 첫 쪽") and r.json()["page"]["user_edited"]
    assert _vol_text(ctx, b["id"]) is None  # dropped – S0 rebuilds them
    run_until_idle(engine)
    assert _vol_text(ctx, b["id"]).startswith("고친 첫 쪽입니다.")
    # correcting the low page takes it out of the card; S0 then confirms itself as usual
    c.put(f"/api/books/{b['id']}/ocr/pages/p00003/text", json={"text": "\n".join(EN)}, headers=H)
    assert _ri(c, b["id"], stage="S0")["total_all"] == 0
    run_until_idle(engine)
    # back to the recognised text (only while S0 is open)
    bk = ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],))
    if bk["import_confirmed"]:
        assert c.put(f"/api/books/{b['id']}/ocr/pages/p00001/text", json={"text": None}, headers=H).status_code == 409
        assert c.post(f"/api/books/{b['id']}/ocr/pages/p00001/reocr", json={}, headers=H).status_code == 409
        assert not c.get(f"/api/books/{b['id']}/ocr/pages/p00001").json()["editable"]
    assert st  # settings existed from upload


def test_reread_one_page_language_and_user_text_kept(ctx, engine, fake):
    b, pages = _book(ctx, fake, [("1.png", KO1 + KO2, "Korean"), ("2.png", EN + EN, "Latin")])
    fake.pages[fingerprint(pages[1][1])]["conf"] = 38.0
    c = TestClient(app)
    _read_all(ctx, engine, c, b["id"])
    # the English page was read with kor+eng; [이 쪽만 언어 다시 판별] → English → read again with eng
    r = c.post(f"/api/books/{b['id']}/ocr/pages/p00002/reocr", json={"redetect": True}, headers=H)
    assert r.status_code == 200, r.text
    x = r.json()
    assert x["detected"]["language"] == "en" and x["page"]["lang"] == "eng"
    assert fake.calls[-1][1] == "eng"
    # a chosen language
    x = c.post(f"/api/books/{b['id']}/ocr/pages/p00001/reocr", json={"language": "ja"}, headers=H)
    assert x.status_code == 409  # jpn data not available in the fake (not downloadable)
    fake.downloadable = {"jpn"}
    x = c.post(f"/api/books/{b['id']}/ocr/pages/p00001/reocr", json={"language": "ja"}, headers=H).json()
    assert x["page"]["lang"] == "jpn+eng"
    # the user's text is never overwritten by a re-read
    c.put(f"/api/books/{b['id']}/ocr/pages/p00001/text", json={"text": "사용자 글"}, headers=H)
    x = c.post(f"/api/books/{b['id']}/ocr/pages/p00001/reocr", json={"language": "ko"}, headers=H).json()
    assert x["user_text"] == "사용자 글" and x["page"]["lang"] == "kor+eng"
    x = c.put(f"/api/books/{b['id']}/ocr/pages/p00001/text", json={"text": None}, headers=H).json()
    assert x["user_text"] is None and not x["page"]["user_edited"]
    assert c.post(f"/api/books/{b['id']}/ocr/pages/p00001/reocr", json={"language": "xx"}, headers=H).status_code == 400
    assert c.get(f"/api/books/{b['id']}/ocr/pages/p09999").status_code == 404


def test_unreadable_page_in_card_and_typed_by_user(ctx, engine, fake):
    b, pages = _book(ctx, fake, [("1.png", KO1 + KO2, "Korean"), ("2.png", KO2 + KO1, "Korean")])
    fake.fail.add(fingerprint(pages[1][1]))
    c = TestClient(app)
    _read_all(ctx, engine, c, b["id"])
    r = _ri(c, b["id"], stage="S0")
    assert [k["kind"] for k in r["kinds"]] == ["ocr_failed"] and "인식 실패" in r["items"][0]["reason"]
    # typing the page makes it done → the volumes are built
    c.put(f"/api/books/{b['id']}/ocr/pages/p00002/text", json={"text": "직접 입력한 둘째 쪽."}, headers=H)
    run_until_idle(engine)
    assert _ri(c, b["id"], stage="S0")["total_all"] == 0
    assert "직접 입력한 둘째 쪽." in _vol_text(ctx, b["id"])
    # a TXT book has no S0 card items
    from tests.conftest import upload
    t = upload(ctx, "그는 말했다.", name="t.txt")
    assert _ri(c, t["id"], stage="S0")["total_all"] == 0
