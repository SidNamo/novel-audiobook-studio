"""Reading options for titles / repeated book-title lines / post information (TASK-074).

Fake Groq / fake Qwen3-TTS only. Checked: the deterministic book-title-line rule (matches and non-matches), the three
modes per target (first = first chapter title of each volume / once in the book), defaults leave S8/S9 inputs and
results unchanged, changing options re-runs only S8/S9 (S1–S5 snapshots kept, cached clips re-used, only newly read
segments synthesized), post information read aloud (same-language edition: original text, narrator; translated
edition without translation: '번역 필요', skipped), S9 packages without the skipped segments and keeps the pauses."""
from __future__ import annotations

import io
import json
import zipfile

from fastapi.testclient import TestClient

from app.api.main import app
from app.processing import reading as R
from app.processing import s6_voice as S6
from app.processing.s9_package import plan_parts
from app.scheduler import jobs as J
from app.storage.db import jload
from tests.conftest import run_until_idle, upload
from tests.fakes import FakeQwenModel

H = {"X-NTS-Client": "1"}
TITLE = "[연재] 청람(靑嵐) 1-3화"


def post(n: int, heading: str, body: str) -> str:
    return (f"제 목:[연재] 청람(靑嵐) {n}화                          관련자료:없음 [{13820 + n}]\n"
            f"보낸이:홍길동  (hong    )  2002-02-2{n} 01:47  조회:27{n}0\n\n"
            f"청람(靑嵐)\n\n{heading}\n\n{body}\n\n")


BODY = [
    "하늘이 어두웠다. 사내는 검을 들었다.\n\"누구냐?\" 청운진인이 물었다.\n사내는 대답하지 않았다.",
    "그날 밤\n\n바람이 불었다. 산이 울었다.\n\"돌아가라.\" 사내가 말했다.\n청운진인은 고개를 숙였다.",
    "그날 밤\n\n비가 내렸다. 길이 젖었다.\n\"끝이다.\" 사내가 말했다.\n모두가 침묵했다.",
]
TEXT = "".join(post(i + 1, f"제{i + 1}장 {['서문', '바람', '비'][i]}", BODY[i]) for i in range(3))


def book_done(ctx, engine, text=TEXT, name=TITLE + ".txt", target="ko"):
    b = upload(ctx, text, name=name, target=target, auto_speakers=True)
    run_until_idle(engine)
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],))
    assert b["s3_snapshot_id"], J.job_for(ctx, b["id"])
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    r = S6.approve_all(ctx, ed["id"])
    assert not r["missing"], r
    run_until_idle(engine)
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (ed["id"],))
    assert J.job_for(ctx, b["id"], ed["id"])["state"] == "completed", J.job_for(ctx, b["id"], ed["id"])
    return ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],)), ed


def _clones():
    return [c for c in FakeQwenModel.calls if c[0] == "clone"]


def _cues(ctx, ed):
    return [r["localized_segment_id"] for r in ctx.db.all(
        "SELECT t.localized_segment_id FROM audio_timings t JOIN audio_parts p ON p.id=t.part_id WHERE t.mp3_snapshot_id=? "
        "ORDER BY p.part_no, t.start_ms", (ed["s9_snapshot_id"],))]


def _ed(ctx, ed):
    return ctx.db.one("SELECT * FROM editions WHERE id=?", (ed["id"],))


def _ids(ctx, b, ed):
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],))
    ed = _ed(ctx, ed)
    return {k: b[f"{k.lower()}_snapshot_id"] for k in ("S1", "S2", "S3")} | \
        {k: ed[f"{k.lower()}_snapshot_id"] for k in ("S4", "S5", "S6", "S7", "S8", "S9")}


def _loc(ctx, ed, text):
    return [r["localized_segment_id"] for r in ctx.db.all(
        "SELECT localized_segment_id FROM localized_segments WHERE snapshot_id=? AND localized_text LIKE ? ORDER BY sequence",
        (ed["s5_snapshot_id"], text))]


# ------------------------------------------------------------------ detection rule
def test_book_title_line_rule_matches_and_non_matches(ctx, engine):
    v = R.title_variants(TITLE)
    assert "청람靑嵐" in v and "청람" in v                         # without [tags] / trailing '1-3화'
    assert R._title_reason(R.norm("청람(靑嵐)"), v)[0] == "책 제목과 같음"
    assert R._title_reason(R.norm("《청람 靑嵐》"), v)[0] == "책 제목과 같음"   # brackets/spaces ignored
    assert R._title_reason(R.norm("청람(靑嵐)ㄱ"), v)[0].startswith("책 제목과 거의 같음")
    for line in ("하늘이 어두웠다.", "그날 밤", "암흑의 하늘", "제1장 서문"):
        assert R._title_reason(R.norm(line), v)[0] is None, line

    b, ed = book_done(ctx, engine)
    det = R.detect(ctx, b)
    assert [g["key"] for g in det["groups"]] == ["청람靑嵐"]
    g = det["groups"][0]
    assert g["count"] == 3 and g["chapters"] == 3 and g["reason"] == "책 제목과 같음" and g["auto"]
    # a short line at the start of only 2 of 3 chapters is a candidate, not a detection (needs ≥ max(3, 30 %))
    assert [c["key"] for c in det["candidates"]] == ["그날밤"] and not det["candidates"][0]["selected"]
    # no title match (another file name): the same line opening every chapter is found by the repeat rule
    det2 = R.detect(ctx, {**b, "title": "novel"})
    assert [g["key"] for g in det2["groups"]] == ["청람靑嵐"] and "반복" in det2["groups"][0]["reason"]
    # chapter headings (run_kind title) are never taken by the repeat rule, the body never at all
    assert all(k not in {"제1장서문", "하늘이어두웠다"} for k in [g["key"] for g in det2["groups"] + det2["candidates"]])
    # user overrides: whole line out, a candidate in, one segment back in
    seg = g["segments"][1]["segment_id"]
    o = R.clean_options({"overrides": {"texts": {"청람靑嵐": False, "그날밤": True}, "segments": {seg: True}}},
                        R.options(b))
    det3 = R.detect(ctx, b, o)
    assert set(det3["selected"]) == {seg, *[s["segment_id"] for s in det["candidates"][0]["segments"]]}


# ------------------------------------------------------------------ defaults, modes, re-run of S8/S9 only
def test_defaults_unchanged_then_options_rerun_only_s8_s9(ctx, engine):
    b, ed = book_done(ctx, engine)
    before = _ids(ctx, b, ed)
    s8 = ctx.db.one("SELECT * FROM stage_snapshots WHERE id=?", (before["S8"],))
    assert "reading" not in jload(s8["input_snapshot_ids"], {})      # default options: S8 inputs as before
    assert R.plan_for(ctx, ed).empty and R.plan_for(ctx, ed).key is None
    cues0 = _cues(ctx, ed)
    meta = _loc(ctx, ed, "제 목:%")
    titles = _loc(ctx, ed, "제_장 %")
    bt = _loc(ctx, ed, "청람(靑嵐)")
    assert len(meta) == 3 and len(titles) == 3 and len(bt) == 3
    assert not set(meta) & set(cues0) and set(titles) <= set(cues0) and set(bt) <= set(cues0)

    c = TestClient(app)
    v = c.get(f"/api/books/{b['id']}/reading").json()
    assert v["is_default"] and v["options"] == R.DEFAULTS and v["edition"]["applied"]
    g = v["edition"]["groups"]
    assert (g["chapter_title"]["segments"], g["book_title"]["segments"], g["metadata"]["segments"]) == (3, 3, 3)
    assert g["metadata"]["read"] == 0 and g["chapter_title"]["read"] == 3
    # saving the defaults changes nothing (no re-run)
    r = c.put(f"/api/books/{b['id']}/reading", json=R.DEFAULTS, headers=H).json()
    assert not r["requeued"] and _ids(ctx, b, ed) == before
    # guard and validation
    assert c.put(f"/api/books/{b['id']}/reading", json={"metadata": "all"}).status_code == 403
    assert c.put(f"/api/books/{b['id']}/reading", json={"metadata": "loud"}, headers=H).status_code == 400

    want = {"chapter_title": "none", "book_title": "first", "metadata": "all"}
    pv = c.post(f"/api/books/{b['id']}/reading/preview", json=want, headers=H).json()["edition"]
    assert (pv["skip"], pv["add"], pv["synth_new"], pv["changes_s8"]) == (5, 3, 3, True)  # 3 titles + 2 book lines
    assert R.options(ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],)))["metadata"] == "keep"  # not saved
    n_clone = len(_clones())
    r = c.put(f"/api/books/{b['id']}/reading", json=want, headers=H).json()
    assert r["requeued"] and not r["edition"]["applied"]
    assert J.job_for(ctx, b["id"], ed["id"])["stage"] == "S8"
    run_until_idle(engine)
    after = _ids(ctx, b, ed)
    assert {k: after[k] for k in ("S1", "S2", "S3", "S4", "S5", "S6", "S7")} == \
        {k: before[k] for k in ("S1", "S2", "S3", "S4", "S5", "S6", "S7")}       # S1–S5 (and voices) kept
    assert after["S8"] != before["S8"] and after["S9"] != before["S9"]
    assert J.job_for(ctx, b["id"], ed["id"])["state"] == "completed"
    made = _clones()[n_clone:]
    assert sorted(t for c_ in made for t in c_[1]) == sorted(
        ctx.db.scalar("SELECT localized_text FROM localized_segments WHERE snapshot_id=? AND localized_segment_id=?",
                      (ed["s5_snapshot_id"], m)) for m in meta)                     # only the 3 blocks synthesized
    ed2 = _ed(ctx, ed)
    cues = _cues(ctx, ed2)
    assert not set(titles) & set(cues) and [x for x in bt if x in cues] == bt[:1]      # first book line only
    assert set(meta) <= set(cues)
    assert [x for x in cues if x not in meta] == [x for x in cues0 if x not in titles and x not in bt[1:]]
    a = ctx.db.one("SELECT * FROM audio_segments WHERE edition_id=? AND localized_segment_id=?", (ed["id"], meta[0]))
    assert a["voice_version_id"] == S6.current_voice_map(ctx, ed["id"])["narrator"]["id"]  # narrator reads it
    assert c.get(f"/api/books/{b['id']}/reading").json()["edition"]["applied"]
    # S8 screen marks the rows the options leave out
    s8v = c.get(f"/api/editions/{ed['id']}/s8").json()
    exc = {x["localized_segment_id"]: x["reading_excluded"] for x in s8v["rows"]}
    assert exc[titles[0]] == "chapter_title" and exc[bt[1]] == "book_title" and exc[bt[0]] is None
    assert s8v["reading"]["skip"] == 5 and s8v["reading"]["add"] == 3

    # S9 pauses: the skipped chapter title leaves the chapter pause before the next chapter's first read segment
    # (packed per volume so chapters share a part; nothing saved)
    parts = plan_parts(ctx, {**ed2, "settings_json": json.dumps({"part_grouping": "volume"})})
    items = [it for p in parts for it in p["items"]]
    i = next(k for k, it in enumerate(items) if it.get("loc") == meta[1])
    assert items[i - 1] == {"type": "pause", "ms": 1500}
    # ... and the read block is followed by the next read line, the skipped book line / title leaving a paragraph pause
    assert items[i + 1] == {"type": "pause", "ms": 600} and items[i + 2]["loc"] == _loc(ctx, ed, "그날 밤")[0]
    assert all(it.get("kind") != "title" for it in items)

    # back to the defaults: S8/S9 again, nothing synthesized, the original cue list
    n_clone = len(_clones())
    assert c.put(f"/api/books/{b['id']}/reading", json=R.DEFAULTS, headers=H).json()["requeued"]
    run_until_idle(engine)
    assert len(_clones()) == n_clone and _cues(ctx, _ed(ctx, ed)) == cues0
    s8 = ctx.db.one("SELECT * FROM stage_snapshots WHERE id=?", (_ed(ctx, ed)["s8_snapshot_id"],))
    assert "reading" not in jload(s8["input_snapshot_ids"], {})


def test_first_modes_per_volume_and_book(ctx, engine):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("청람(靑嵐) 1권.txt", (post(1, "제1장 서문", BODY[0]) + post(2, "제2장 바람", BODY[1])).encode())
        zf.writestr("청람(靑嵐) 2권.txt", (post(3, "제3장 비", BODY[2]) + post(4, "제4장 눈", BODY[0])).encode())
    b, ed = book_done(ctx, engine, text=buf.getvalue(), name="청람(靑嵐).zip")
    titles = _loc(ctx, ed, "제_장 %")
    bt = _loc(ctx, ed, "청람(靑嵐)")
    meta = _loc(ctx, ed, "제 목:%")
    assert len(titles) == 4 and len(bt) == 4 and len(meta) == 4
    o = R.clean_options({"chapter_title": "first", "book_title": "first", "metadata": "first"}, R.options(b))
    p = R.plan_for(ctx, ed, o, b)
    assert set(p.skip) == {titles[1], titles[3], *bt[1:]}       # chapter titles: the first of each volume kept
    assert set(p.add) == {meta[0]} and not p.need_translation   # post information: once in the book
    o = R.clean_options({"chapter_title": "all", "book_title": "none", "metadata": "none"}, R.options(b))
    p = R.plan_for(ctx, ed, o, b)
    assert set(p.skip) == set(bt) and not p.add


def test_translated_edition_post_information_needs_translation(ctx, engine):
    en = ("Posted by: hong\n" "Hits: 12\n\nChapter 1: Dark\n\nThe sky was dark. \"Who?\" he asked.\n\n"
          "Posted by: hong\n" "Hits: 13\n\nChapter 2: Wind\n\nThe wind blew. \"Go,\" he said.\n")
    meta_lines = "\n".join(["제 목:Dark sky 1  관련자료:없음 [1]", "보낸이:hong  2002-02-26 01:47  조회:10"])
    text = meta_lines + "\n\nChapter 1: Dark\n\nThe sky was dark. Alice opened the door. \"Hello,\" Alice said.\n\n" + \
        meta_lines.replace("1  ", "2  ") + "\n\nChapter 2: Wind\n\nThe wind blew hard that night. Bob slept.\n"
    del en
    b, ed = book_done(ctx, engine, text=text, name="Dark sky.txt", target="ko")
    assert not ed["identity"]
    meta = [r["localized_segment_id"] for r in ctx.db.all(
        "SELECT localized_segment_id FROM localized_segments WHERE snapshot_id=? AND non_spoken_reason='post_metadata' "
        "ORDER BY sequence", (ed["s5_snapshot_id"],))]
    assert len(meta) == 2
    o = R.clean_options({"metadata": "all"}, R.options(b))
    p = R.plan_for(ctx, ed, o, b)
    assert set(p.need_translation) == set(meta) and not p.add and p.empty and p.key is None
    v = R.view(ctx, b, ed, o)
    assert v["edition"]["need_translation"] == 2 and v["edition"]["groups"]["metadata"]["need_translation"] == 2
    assert not v["edition"]["changes_s8"]
