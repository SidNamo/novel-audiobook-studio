"""OCR import, step 5 (TASK-088): layout-based preprocessing – running heads / page numbers removed (and brought
back by the user), wrapped lines joined into paragraphs (indent, larger gap, short line ending a sentence, quotation
start, across page breaks), end-of-line hyphens, CJK / Korean joining, Korean syllable spacing, OCR noise lines,
pages without geometry kept as they are; volumes written from it with layout.jsonl; TXT imports unchanged."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.processing import ocr_import as OCR
from app.processing import ocr_layout as LY
from tests.conftest import run_until_idle, upload
from tests.fakes_ocr import FakeOCR
from tests.ocr_fixtures import page_image
from tests.test_ocr_engine import H, _zip

W, HT = 1000, 1500


def L(text, left=100, top=0, width=800, height=30, conf=92.0):
    return {"text": text, "left": left, "top": top, "width": width, "height": height, "conf": conf}


def page(pid, rows, head="페스트 · 제1부", no=None, start=200, pitch=45):
    """rows: (text, indent?, full width?) – a body line every `pitch` px; optional running head and page number."""
    lines = []
    if head:
        lines.append(L(head, left=420, top=40, width=200))
    y = start
    for r in rows:
        if r is None:  # an empty line (larger gap)
            y += pitch
            continue
        text, ind, full = (r + (False, True))[:3] if isinstance(r, tuple) else (r, False, True)
        lines.append(L(text, left=140 if ind else 100, top=y, width=800 if full else 300))
        y += pitch
    if no is not None:
        lines.append(L(f"- {no} -", left=470, top=1440, width=60))
    return {"page_id": pid, "lines": lines, "height": HT, "text": "\n".join(x["text"] for x in lines)}


def texts(paras):
    return [p.text for p in paras]


def test_running_heads_page_numbers_and_keep():
    ps = [page(f"p{i}", [("본문 한 줄입니다.", False, False)], no=10 + i) for i in range(4)]
    run = LY.find_running_lines(ps)
    assert all((f"p{i}", 0) in run for i in range(4))            # the repeated head
    assert all((f"p{i}", 2) in run for i in range(4))            # '- 12 -'
    paras, removed = LY.paragraphs(ps)
    assert not any("페스트" in t or "- 1" in t for t in texts(paras)) and len(removed) == 8
    # a head on two pages only is not 'repeated' (≥ 3 pages); page numbers always go
    two = [page(f"q{i}", [("본문.", False, False)], no=i + 1) for i in range(2)]
    run2 = LY.find_running_lines(two)
    assert ("q0", 0) not in run2 and ("q0", 2) in run2 and ("q1", 2) in run2
    # the user brings one back
    paras, _ = LY.paragraphs(ps, keep={("p0", 0)})
    assert texts(paras)[0].startswith("페스트")


def test_paragraph_rules():
    ps = [page("p1", [("그는 문을 열고 밖으로 나갔다. 바람이 차가웠고 거리에는", True), "아무도 없었다. 노인은 창가에 서서 그를",
                      ("기다리고 있었다.", False, False),                     # short + sentence end → paragraph ends
                      "\"그놈들이 나오는 걸 보셨어요?\"",                       # quotation → own paragraph
                      ("노인이 물었다. 리외는 대답하지 않고 계단을", True), "내려가 문 앞에 섰다. 그는 오래 망설였지만 결국"],
                head=None),
          page("p2", ["손잡이를 잡고 천천히 돌렸다.", None, "한 줄 띄운 다음 문단.", ("\"그건 말이야,", True),
                      "그가 말했다. 아직 따옴표 안이다.\"", ("Exam-", False, False)], head=None),
          page("p3", ["ple of hyphen join.", ("彼は扉を開けて外に", True), "出た。"], head=None)]
    t = texts(LY.paragraphs(ps)[0])
    assert t[0] == "그는 문을 열고 밖으로 나갔다. 바람이 차가웠고 거리에는 아무도 없었다. 노인은 창가에 서서 그를 기다리고 있었다."
    assert t[1] == "\"그놈들이 나오는 걸 보셨어요?\""
    assert t[2] == ("노인이 물었다. 리외는 대답하지 않고 계단을 내려가 문 앞에 섰다. 그는 오래 망설였지만 결국 "
                    "손잡이를 잡고 천천히 돌렸다.")                              # across the page break
    assert t[3] == "한 줄 띄운 다음 문단."                                       # larger gap
    assert t[4].startswith("\"그건 말이야, 그가 말했다.")                          # still inside the quotation
    assert "Example of hyphen join." in t[4] or t[5].startswith("Example")
    assert t[-1] == "彼は扉を開けて外に出た。"                                     # Japanese: no space


def test_spacing_noise_and_plain_pages():
    assert LY.fix_syllable_spacing("그 는 문 을 열었다") == ("그는문을 열었다", 1)
    assert LY.fix_syllable_spacing("할 수 있다")[1] == 0  # two in a row is ordinary Korean
    p = page("p1", ["그 는 문 을 열고 나갔다.", "바람이 차가웠다."], head=None)
    p["lines"].insert(1, L("[=] Lo", left=300, top=210, conf=40))   # phantom line over the first one
    p["lines"].append(L("—", left=500, top=900, width=20, conf=30))   # a speck
    paras, removed = LY.paragraphs([p, {"page_id": "p2", "text": "직접 입력한 쪽.\n줄바꿈 그대로.\n\n둘째 문단."}])
    assert texts(paras) == ["그는문을 열고 나갔다. 바람이 차가웠다.", "직접 입력한 쪽.\n줄바꿈 그대로.", "둘째 문단."]
    assert {r["why"] for r in removed} == {"noise"} and len(removed) == 2
    assert paras[0].spacing_fixed == 1


@pytest.fixture
def fake(ctx):
    f = FakeOCR()
    OCR.set_engine(f)
    yield f
    OCR.set_engine(None)


def test_volume_from_layout_with_keep(ctx, engine, fake):
    ims, z = [], []
    for i in range(3):
        im = page_image([f"page {i}"], size=(W // 2, HT // 2), fs=20, top=100 + 7 * i)
        pg = page(f"x{i}", [("그는 문을 열고 밖으로 나갔다. 바람이 차가웠고 거리에는", True), "아무도 없었다. 노인은 창가에서 그를",
                            ("기다렸다.", False, False)], no=12 + i)
        fake.register(im, pg["text"], script="Korean",
                      lines=[(x["text"], x["left"], x["top"], x["width"], x["height"], x["conf"]) for x in pg["lines"]])
        z.append((f"{i}.png", im))
    b = upload(ctx, _zip(z), name="lay.zip", target="en")
    c = TestClient(app)
    c.post(f"/api/books/{b['id']}/ocr/confirm", headers=H)
    run_until_idle(engine)
    c.post(f"/api/books/{b['id']}/ocr/language", json={"language": "ko"}, headers=H)
    run_until_idle(engine)
    v = ctx.db.one("SELECT * FROM volumes WHERE book_id=?", (b["id"],))
    text = ctx.files.abs(v["rel_path"]).read_text("utf-8")
    paras = text.strip().split("\n\n")
    assert len(paras) == 3 and all(p.endswith("그를 기다렸다.") for p in paras), text
    assert "페스트" not in text and "- 12 -" not in text
    lay = [json.loads(x) for x in ctx.files.abs(v["rel_path"]).with_name("layout.jsonl").read_text().splitlines()]
    assert len(lay) == 3 and lay[0]["indent"] and lay[0]["lines"] == 3 and lay[0]["pages"] == ["p00001"]
    d = c.get(f"/api/books/{b['id']}/ocr/pages/p00001").json()
    assert {r["text"] for r in d["removed"]} == {"페스트 · 제1부", "- 12 -"}
    # bring the head of page 1 back → the volume is rebuilt with it
    head = [r for r in d["removed"] if r["text"].startswith("페스트")][0]
    bk = ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],))
    if not bk["import_confirmed"]:
        r = c.post(f"/api/books/{b['id']}/ocr/layout/keep", json={"page_id": "p00001", "line": head["line"],
                                                                    "keep": True}, headers=H)
        assert r.status_code == 200 and head["line"] in r.json()["kept"]
        run_until_idle(engine)
        v = ctx.db.one("SELECT * FROM volumes WHERE book_id=?", (b["id"],))
        assert ctx.files.abs(v["rel_path"]).read_text("utf-8").startswith("페스트 · 제1부")


def test_txt_import_unchanged(ctx, engine):
    raw = "첫 줄입니다.\n둘째 줄은\n이어집니다.\n\n\"대사\"\n"
    b = upload(ctx, raw, name="a.txt")
    v = ctx.db.one("SELECT * FROM volumes WHERE book_id=?", (b["id"],))
    assert ctx.files.abs(v["rel_path"]).read_text("utf-8") == raw
    assert not ctx.files.abs(v["rel_path"]).with_name("layout.jsonl").exists()
