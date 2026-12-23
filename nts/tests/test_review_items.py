"""'확인 필요' card (TASK-086): GET /api/books/{id}/review-items – counts per kind, kind filter, paging through the
kinds, a handled item leaves the list, the S3 jump filter (`segment_id`), nothing → total_all 0, and an 8,000+ segment
S2 answers fast."""
from __future__ import annotations

import time

from fastapi.testclient import TestClient

from app.api.main import app
from app.processing import s3_review as S3
from app.storage.db import jdump
from tests.conftest import run_until_idle
from tests.test_failed_chunks import s2_failed_book
from tests.test_pipeline_e2e import drive_source

H = {"X-NTS-Client": "1"}


def grow_s2(ctx, book: dict, n: int, unknown_every: int = 10, review_every: int = 7) -> dict:
    """Append n spoken segments (+ annotations) to the book's S1/S2 snapshots: every `unknown_every`-th has no speaker,
    every `review_every`-th (that is not unknown) is flagged by the model with a candidate list; the rest are narration."""
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],))
    s1, s2 = b["s1_snapshot_id"], b["s2_draft_id"] or b["s2_snapshot_id"]
    seg0 = ctx.db.one("SELECT * FROM segments WHERE snapshot_id=? AND spoken=1 ORDER BY sequence LIMIT 1", (s1,))
    ann0 = ctx.db.one("SELECT * FROM source_annotations WHERE snapshot_id=? LIMIT 1", (s2,))
    top = ctx.db.scalar("SELECT MAX(sequence) FROM segments WHERE snapshot_id=?", (s1,))
    char = ctx.db.one("SELECT id FROM characters WHERE book_id=? AND role='character' AND merged_into IS NULL "
                      "ORDER BY id LIMIT 1", (b["id"],))["id"]
    segs, anns = [], []
    for i in range(1, n + 1):
        sid = f"big_{i:06d}"
        text = f'"Line number {i} of the big test book," someone said.'
        segs.append({**seg0, "segment_id": sid, "sequence": top + i, "base_text": text, "preprocessed_text": text,
                     "text_hash": f"h{i}"})
        unknown, review = i % unknown_every == 0, i % review_every == 0
        anns.append({**ann0, "segment_id": sid, "kind": "dialogue" if unknown or review else "narration",
                     "speaker_id": "unknown" if unknown else (char if review else "narrator"),
                     "speaker_candidates": jdump([char, "narrator"]) if review else "[]",
                     "needs_review": 1 if (unknown or review) else 0,
                     "review_reason": "no_evidence" if unknown else ("model_flagged: two people talk" if review else None),
                     "confidence": 0.4 if review else 0.9})
    with ctx.db.tx():
        ctx.db.insert_many("segments", segs)
        ctx.db.insert_many("source_annotations", anns)
    return {"unknown": n // unknown_every, "review": sum(1 for i in range(1, n + 1)
                                                         if i % review_every == 0 and i % unknown_every)}


def _ri(c, bid, **kw):
    r = c.get(f"/api/books/{bid}/review-items", params=kw)
    assert r.status_code == 200, r.text
    return r.json()


def test_s2_counts_filter_paging_and_handled_items_leave(ctx, engine, fake_groq):
    b = drive_source(ctx, engine, fake_groq)
    base = {k["kind"]: k["count"] for k in _ri(TestClient(app), b["id"], stage="S2")["kinds"]}
    exp = grow_s2(ctx, b, 700)
    c = TestClient(app)
    r = _ri(c, b["id"], stage="S2")
    kinds = {k["kind"]: k["count"] for k in r["kinds"]}
    assert kinds["speaker_unknown"] == base.get("speaker_unknown", 0) + exp["unknown"]
    assert kinds["needs_review"] == base.get("needs_review", 0) + exp["review"]
    assert r["total_all"] == sum(kinds.values()) and r["total"] == r["total_all"]  # no failed chunks here
    assert [k["kind"] for k in r["kinds"]][:2] == ["speaker_unknown", "needs_review"] and len(r["items"]) == 50
    # one kind only, paged by 50; every row has what the card shows
    f = _ri(c, b["id"], stage="S2", kind="needs_review", offset=50, limit=50)
    assert f["total"] == kinds["needs_review"] and all(x["kind"] == "needs_review" for x in f["items"])
    it = f["items"][0]
    assert it["segment_id"] and it["text"] and it["speaker_id"] not in (None, "unknown") and it["candidates"]
    assert it["reason"].startswith("model_flagged") and it["confidence"] == 0.4 and it["volume_id"]
    # 'all' pages run through the kinds in order without gaps or repeats
    keys = []
    for off in range(0, r["total_all"], 50):
        keys += [x["key"] for x in _ri(c, b["id"], stage="S2", offset=off, limit=50)["items"]]
    assert len(keys) == len(set(keys)) == r["total_all"]
    # handled → gone: speaker saved (S3 API, also used by the card), model value confirmed
    u = _ri(c, b["id"], stage="S2", kind="speaker_unknown", limit=1)["items"][0]
    assert c.post(f"/api/books/{b['id']}/s3/annotations/{u['segment_id']}", json={"speaker_id": "narrator"},
                  headers=H).status_code == 200
    assert c.post(f"/api/books/{b['id']}/s3/annotations/{it['segment_id']}",
                  json={k: it[v] for k, v in (("speaker_id", "speaker_id"), ("kind", "seg_kind"), ("emotion", "emotion"),
                                              ("delivery", "delivery"))}, headers=H).status_code == 200
    r2 = _ri(c, b["id"], stage="S2")
    k2 = {k["kind"]: k["count"] for k in r2["kinds"]}
    assert k2["speaker_unknown"] == kinds["speaker_unknown"] - 1 and k2["needs_review"] == kinds["needs_review"] - 1
    allkeys = {x["key"] for off in range(0, r2["total_all"], 500)
               for x in _ri(c, b["id"], stage="S2", offset=off, limit=500)["items"]}
    assert f"speaker_unknown:{u['segment_id']}" not in allkeys and f"needs_review:{it['segment_id']}" not in allkeys


def test_s2_character_kinds_and_their_actions(ctx, engine, fake_groq):
    b = drive_source(ctx, engine, fake_groq)
    c = TestClient(app)
    cid = ctx.db.one("SELECT id FROM characters WHERE book_id=? AND role='character' AND merged_into IS NULL ORDER BY id "
                     "LIMIT 1", (b["id"],))["id"]
    ctx.db.execute("UPDATE characters SET gender='unknown', gender_source=NULL, gender_basis=NULL, provisional=1, manual=0 "
                   "WHERE book_id=? AND id=?", (b["id"], cid))
    r = _ri(c, b["id"], stage="S2", kind="gender", limit=500)
    assert any(x["character"]["id"] == cid and x["character"]["gender_view"]["blocked"] for x in r["items"])
    p = _ri(c, b["id"], stage="S2", kind="provisional", limit=500)
    row = [x for x in p["items"] if x["character"]["id"] == cid][0]
    # card actions: pick a gender (existing PATCH) / confirm the name (PATCH name + aliases → manual)
    assert c.patch(f"/api/books/{b['id']}/characters/{cid}", json={"gender": "female"}, headers=H).status_code == 200
    assert c.patch(f"/api/books/{b['id']}/characters/{cid}", json={"name": row["character"]["name"],
                                                                  "aliases": row["character"]["aliases"]},
                   headers=H).status_code == 200
    for kind in ("gender", "provisional"):
        assert cid not in [x["character"]["id"] for x in _ri(c, b["id"], stage="S2", kind=kind, limit=500)["items"]]


def test_s3_kinds_segment_link_and_accept(ctx, engine, fake_groq):
    b = drive_source(ctx, engine, fake_groq)
    c = TestClient(app)
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],))
    pend = ctx.db.all("SELECT item_type, COUNT(*) AS n FROM source_review_items WHERE s2_snapshot_id=? AND "
                      "status='pending' GROUP BY item_type", (b["s2_snapshot_id"],))
    r = _ri(c, b["id"], stage="S3", limit=500)
    got = {k["kind"]: k["count"] for k in r["kinds"]}
    assert all(got[p["item_type"]] == p["n"] for p in pend) and pend
    seg = [x for x in r["items"] if x.get("segment_id")][0]
    assert seg["item_id"].startswith("sri_")
    # 'S3에서 처리' / '목록에서 보기' link: the S3 list filtered to that one segment
    one = c.get(f"/api/books/{b['id']}/s3?status=all&segment_id={seg['segment_id']}&chars=0&extra=0").json()
    assert one["total"] == 1 and one["items"][0]["segment_id"] == seg["segment_id"]
    assert c.post(f"/api/books/{b['id']}/s3/annotations/{seg['segment_id']}", json={"speaker_id": "narrator"},
                  headers=H).status_code == 200
    r2 = _ri(c, b["id"], stage="S3", limit=500)
    assert seg["key"] not in [x["key"] for x in r2["items"]] and r2["total_all"] == r["total_all"] - 1


def test_failed_chunks_counted_not_listed_and_nothing_left(ctx, engine, fake_groq):
    b = s2_failed_book(ctx, engine, fake_groq)
    c = TestClient(app)
    r = _ri(c, b["id"], stage="S2")
    fk = [k for k in r["kinds"] if k["kind"] == "failed_chunk"][0]
    assert fk["count"] == 1 and not fk["listed"] and r["failed_chunks"]["count"] == 1
    assert r["failed_chunks"]["items"][0]["unit_id"].startswith("s2_")
    assert not [x for x in r["items"] if x["kind"] == "failed_chunk"]
    assert _ri(c, b["id"], stage="S2", kind="failed_chunk")["items"] == []
    assert c.post(f"/api/books/{b['id']}/s2/retry-failed", headers=H).json()["retried"] == 1
    assert "failed_chunk" not in [k["kind"] for k in _ri(c, b["id"], stage="S2")["kinds"]]
    run_until_idle(engine)
    # edition stages of a book with nothing to check: total_all 0 (the card folds to one line)
    for st in ("S4", "S5", "S8"):
        z = _ri(c, b["id"], stage=st)
        assert z["total_all"] == 0 and z["kinds"] == [] and z["items"] == [], (st, z)
    assert c.get(f"/api/books/{b['id']}/review-items?stage=S9").status_code == 400
    assert c.get("/api/books/nope/review-items?stage=S2").status_code == 404


def test_s8_failed_and_flagged_items(ctx, engine, fake_groq):
    from tests.test_reading_options import book_done
    b, ed = book_done(ctx, engine)
    c = TestClient(app)
    s8 = ctx.db.one("SELECT id FROM stage_snapshots WHERE edition_id=? AND stage='S8' ORDER BY version DESC LIMIT 1",
                    (ed["id"],))["id"]
    loc = ctx.db.one("SELECT localized_segment_id FROM localized_segments WHERE snapshot_id=? AND spoken=1 LIMIT 1",
                     (ed["s5_snapshot_id"],))["localized_segment_id"]
    ctx.db.insert("tts_review_items", {"id": "tri_test1", "edition_id": ed["id"], "s8_snapshot_id": s8,
                                       "localized_segment_id": loc, "audio_segment_id": None,
                                       "reason": "음성 생성 실패: test", "status": "pending", "created_at": "2026-12-10"})
    r = _ri(c, b["id"], stage="S8")
    assert {k["kind"]: k["count"] for k in r["kinds"]}.get("tts_failed") == 1
    it = [x for x in r["items"] if x["key"] == "tts_failed:tri_test1"][0]
    assert it["localized_segment_id"] == loc and it["text"] and it["audio"] is None
    ctx.db.execute("UPDATE tts_review_items SET status='accepted' WHERE id='tri_test1'")
    assert "tts_failed" not in [k["kind"] for k in _ri(c, b["id"], stage="S8")["kinds"]]


def test_big_s2_answers_fast(ctx, engine, fake_groq):
    """8,611 segments like the real book: counts + first page, a deep page of one kind and the last 'all' page."""
    b = drive_source(ctx, engine, fake_groq)
    exp = grow_s2(ctx, b, 8611)
    c = TestClient(app)
    _ri(c, b["id"], stage="S2")  # warm-up (imports, sqlite cache)
    times = {}
    t = time.perf_counter()
    r = _ri(c, b["id"], stage="S2")
    times["first"] = time.perf_counter() - t
    kinds = {k["kind"]: k["count"] for k in r["kinds"]}
    assert kinds["speaker_unknown"] >= exp["unknown"] and kinds["needs_review"] >= exp["review"]
    t = time.perf_counter()
    last = _ri(c, b["id"], stage="S2", kind="needs_review", offset=(kinds["needs_review"] - 1) // 50 * 50)
    times["deep"] = time.perf_counter() - t
    assert last["items"] and last["items"][-1]["segment_id"].startswith("big_")
    t = time.perf_counter()
    tail = _ri(c, b["id"], stage="S2", offset=(r["total_all"] - 1) // 50 * 50)
    times["tail"] = time.perf_counter() - t
    assert tail["items"]
    print("review-items 8,611 segments:", {k: round(v * 1000, 1) for k, v in times.items()}, "ms")
    assert max(times.values()) < 1.0, times
