"""'확인 필요' card – sort by confidence and '신뢰도 X 이상 일괄 저장' (TASK-087): sort orders (one kind / all kinds,
paging without gaps), which segments a threshold selects and which are left out, the preview numbers, saved rows leave
the list as product decisions with the source and threshold recorded, undo restores the batch but keeps segments the user
changed afterwards, and a bulk decision is locked like a single save."""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.api.main import app
from app.processing import s3_review as S3
from app.storage.db import jdump, jload
from tests.test_pipeline_e2e import drive_source
from tests.test_review_items import _ri

H = {"X-NTS-Client": "1"}


def seed(ctx, book: dict, specs: list[dict]) -> list[str]:
    """Append spoken segments with the given annotation fields to the book's S1/S2 snapshots; returns their ids.
    spec: speaker ('unknown' or an id), conf, cands (list), needs_review (default 1)."""
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],))
    s1, s2 = b["s1_snapshot_id"], b["s2_draft_id"] or b["s2_snapshot_id"]
    seg0 = ctx.db.one("SELECT * FROM segments WHERE snapshot_id=? AND spoken=1 ORDER BY sequence LIMIT 1", (s1,))
    ann0 = ctx.db.one("SELECT * FROM source_annotations WHERE snapshot_id=? LIMIT 1", (s2,))
    top = ctx.db.scalar("SELECT MAX(sequence) FROM segments WHERE snapshot_id=?", (s1,))
    segs, anns, ids = [], [], []
    for i, sp in enumerate(specs, 1):
        sid = f"bk_{i:05d}"
        ids.append(sid)
        text = f'"Bulk line {i}," someone said.'
        segs.append({**seg0, "segment_id": sid, "sequence": top + i, "base_text": text, "preprocessed_text": text,
                     "text_hash": f"bh{i}"})
        anns.append({**ann0, "segment_id": sid, "kind": "dialogue", "speaker_id": sp["speaker"],
                     "speaker_candidates": jdump(sp.get("cands", [])), "needs_review": sp.get("needs_review", 1),
                     "review_reason": "ambiguous_speaker", "confidence": sp["conf"], "emotion": "neutral",
                     "delivery": "normal"})
    with ctx.db.tx():
        ctx.db.insert_many("segments", segs)
        ctx.db.insert_many("source_annotations", anns)
    return ids


def chars2(ctx, bid: str) -> tuple[str, str]:
    cs = [r["id"] for r in ctx.db.all("SELECT id FROM characters WHERE book_id=? AND role='character' AND merged_into IS "
                                      "NULL AND archived_at IS NULL ORDER BY id", (bid,))]
    assert len(cs) >= 2, cs
    return cs[0], cs[1]


def _all(c, bid, **kw):
    first = _ri(c, bid, **kw, offset=0, limit=500)
    out = list(first["items"])
    for off in range(500, first["total"], 500):
        out += _ri(c, bid, **kw, offset=off, limit=500)["items"]
    return first, out


def _pv(c, bid, **kw):
    r = c.get(f"/api/books/{bid}/review-items/bulk-preview", params=kw)
    assert r.status_code == 200, r.text
    return r.json()


def _save(c, bid, pv, **over):
    body = {"stage": pv["stage"], "kind": pv["kind"], "threshold": pv["threshold"], "token": pv["token"], **over}
    return c.post(f"/api/books/{bid}/review-items/bulk-save", json=body, headers=H)


def test_sort_orders_kind_and_all(ctx, engine, fake_groq):
    b = drive_source(ctx, engine, fake_groq)
    a, _ = chars2(ctx, b["id"])
    confs = [0.3, 0.95, 0.6, None, 0.9, 0.99, 0.1, 0.75]
    seed(ctx, b, [{"speaker": a if i % 2 else "unknown", "conf": cf, "cands": [a]} for i, cf in enumerate(confs)])
    c = TestClient(app)
    seq = [x for x in _all(c, b["id"], stage="S2", kind="needs_review", sort="sequence")[1]]
    assert [x["sequence"] for x in seq] == sorted(x["sequence"] for x in seq)
    head, desc = _all(c, b["id"], stage="S2")  # default = confidence high → low
    assert head["sort"] == "confidence_desc"
    segs = [x for x in desc if x.get("segment_id")]
    cf = [x["confidence"] for x in segs if x["confidence"] is not None]
    assert cf == sorted(cf, reverse=True)
    # 'all' sorted by confidence is one ordering across both segment kinds (not one kind after the other)
    kinds_in_order = [x["kind"] for x in segs]
    assert {"speaker_unknown", "needs_review"} <= set(kinds_in_order)
    first_review = kinds_in_order.index("needs_review")
    assert "speaker_unknown" in kinds_in_order[first_review:]
    assert all(x["confidence"] is not None for x in segs[:len(cf)])  # no confidence → last
    asc = [x["confidence"] for x in _all(c, b["id"], stage="S2", sort="confidence_asc")[1]
           if x.get("segment_id") and x["confidence"] is not None]
    assert asc == sorted(asc)
    # paging through the sorted 'all' list: no gaps, no repeats
    keys = []
    for off in range(0, head["total"], 7):
        keys += [x["key"] for x in _ri(c, b["id"], stage="S2", offset=off, limit=7)["items"]]
    assert len(keys) == len(set(keys)) == head["total"]
    # S3 card sorts its pending items too
    s3 = [x["confidence"] for x in _all(c, b["id"], stage="S3")[1] if x.get("confidence") is not None]
    assert s3 == sorted(s3, reverse=True)
    assert c.get(f"/api/books/{b['id']}/review-items", params={"stage": "S2", "sort": "nope"}).status_code == 400


def test_targets_threshold_exclusions_and_preview(ctx, engine, fake_groq):
    b = drive_source(ctx, engine, fake_groq)
    a, z = chars2(ctx, b["id"])
    ids = seed(ctx, b, [
        {"speaker": a, "conf": 0.9},                                  # 0 review, current speaker a
        {"speaker": a, "conf": 0.95},                                 # 1 review a
        {"speaker": z, "conf": 1.0},                                  # 2 review z
        {"speaker": a, "conf": 0.85},                                 # 3 review a, below 0.9
        {"speaker": "unknown", "conf": 0.92, "cands": ["unknown", z, a]},  # 4 unknown → first live candidate z
        {"speaker": "unknown", "conf": 0.97, "cands": []},           # 5 unknown, nothing to propose
        {"speaker": "unknown", "conf": 0.91, "cands": ["nobody_x"]},  # 6 candidate not in the registry
        {"speaker": "unknown", "conf": None, "cands": [a]},          # 7 no confidence
        {"speaker": "unknown", "conf": 0.5, "cands": [a]},           # 8 below
    ])
    c = TestClient(app)
    base = _pv(c, b["id"], stage="S2", threshold=0.9)
    mine = {x["segment_id"] for x in _all(c, b["id"], stage="S2")[1] if x.get("segment_id") in ids}
    assert mine == set(ids)
    pv = _pv(c, b["id"], stage="S2", threshold=0.9)
    # the book's own lines may add targets; count ours through a kind-free check of the examples / speakers
    t = {x["segment_id"] for x in pv["examples"]}
    assert ids[2] in t  # 1.0 is the top
    from app.processing import bulk_confirm as BC
    tg = BC.targets(ctx, b["id"], "S2", None, 0.9)
    got = {x["segment_id"]: x for x in tg["targets"] if x["segment_id"] in ids}
    assert set(got) == {ids[0], ids[1], ids[2], ids[4]}
    assert got[ids[4]]["speaker_id"] == z and got[ids[4]]["from"] == "candidate" and got[ids[0]]["from"] == "current"
    own_ex = tg["excluded"]
    assert own_ex["no_proposal"] >= 2  # 5, 6
    assert pv["count"] == len(tg["targets"]) == base["count"]
    # preview numbers: per speaker, per 0.05 band, by kind, examples high → low
    assert sum(s["n"] for s in pv["by_speaker"]) == pv["count"] == sum(x["n"] for x in pv["by_band"])
    assert pv["by_band"][0]["from"] == 1.0 and all(x["from"] >= 0.9 for x in pv["by_band"])
    assert [e["confidence"] for e in pv["examples"]] == sorted((e["confidence"] for e in pv["examples"]), reverse=True)
    assert len(pv["examples"]) <= 5 and pv["examples"][0]["speaker_name"]
    assert set(pv["not_covered"]) >= {"failed_chunk", "gender", "provisional"}
    # a lower threshold selects more; the kind filter limits; non-segment kinds select nothing
    lo = BC.targets(ctx, b["id"], "S2", None, 0.5)
    assert {ids[3], ids[8]} <= {x["segment_id"] for x in lo["targets"]} and len(lo["targets"]) > len(tg["targets"])
    only_u = BC.targets(ctx, b["id"], "S2", "speaker_unknown", 0.9)
    assert all(x["kind"] == "speaker_unknown" for x in only_u["targets"]) and ids[4] in \
        {x["segment_id"] for x in only_u["targets"]}
    assert _pv(c, b["id"], stage="S2", kind="gender", threshold=0.5)["count"] == 0
    assert _pv(c, b["id"], stage="S2", kind="failed_chunk", threshold=0.0)["count"] == 0
    assert c.get(f"/api/books/{b['id']}/review-items/bulk-preview", params={"stage": "S2", "threshold": 1.5}).status_code == 400
    assert c.get(f"/api/books/{b['id']}/review-items/bulk-preview", params={"stage": "S5"}).status_code == 400
    # a merged candidate resolves to the entry it was merged into
    ctx.db.execute("UPDATE characters SET merged_into=? WHERE book_id=? AND id=?", (a, b["id"], z))
    tg2 = {x["segment_id"]: x for x in BC.targets(ctx, b["id"], "S2", None, 0.9)["targets"]}
    assert tg2[ids[2]]["speaker_id"] == a and tg2[ids[4]]["speaker_id"] == a


def test_save_leaves_list_undo_keeps_later_edits_and_lock(ctx, engine, fake_groq):
    b = drive_source(ctx, engine, fake_groq)
    a, z = chars2(ctx, b["id"])
    ids = seed(ctx, b, [{"speaker": a, "conf": 0.95}, {"speaker": "unknown", "conf": 0.93, "cands": [z]},
                        {"speaker": z, "conf": 0.91}, {"speaker": a, "conf": 0.4}])
    c = TestClient(app)
    # one of them had an old automatic value for an older text (not valid now) – undo must bring it back as it was
    ctx.db.execute("INSERT INTO source_overrides(book_id,segment_id,text_hash,kind,speaker_id,emotion,delivery,decided_at,"
                   "note,origin,s2_snapshot_id) VALUES(?,?,?,?,?,?,?,?,?,'auto','s2_old')",
                   (b["id"], ids[2], "old_hash", "dialogue", a, "neutral", "normal", "2026-01-01", "auto_candidate"))
    before_total = _ri(c, b["id"], stage="S2")["total_all"]
    pv = _pv(c, b["id"], stage="S2", threshold=0.9)
    # the list changed after the preview → nothing written
    seed_extra = ctx.db.one("SELECT * FROM source_annotations WHERE segment_id=?", (ids[3],))
    ctx.db.execute("UPDATE source_annotations SET confidence=0.99 WHERE segment_id=?", (ids[3],))
    r = _save(c, b["id"], pv)
    assert r.status_code == 409 and "미리 보기" in r.json()["error"]
    ctx.db.execute("UPDATE source_annotations SET confidence=? WHERE segment_id=?", (seed_extra["confidence"], ids[3]))
    r = _save(c, b["id"], pv)
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["count"] == pv["count"] and res["threshold"] == 0.9
    bid = res["batch_id"]
    # saved = ordinary product decisions with the source + batch, one batch row with the threshold
    ov = {o["segment_id"]: o for o in ctx.db.all("SELECT * FROM source_overrides WHERE book_id=?", (b["id"],))}
    for s, spk in ((ids[0], a), (ids[1], z), (ids[2], z)):
        assert ov[s]["origin"] == "user" and ov[s]["speaker_id"] == spk and ov[s]["note"] == f"bulk_confidence:{bid}"
    assert ids[3] not in ov
    row = ctx.db.one("SELECT * FROM bulk_decisions WHERE id=?", (bid,))
    assert row["threshold"] == 0.9 and row["source"] == "bulk_confidence" and row["count"] == res["count"]
    ev = ctx.db.one("SELECT * FROM review_events WHERE item_id=? AND action='bulk_set_annotation'", (bid,))
    assert jload(ev["after_json"])["source"] == "bulk_confidence"
    # left the card list, counts lowered; the card offers the batch for undo
    after = _ri(c, b["id"], stage="S2")
    assert after["total_all"] == before_total - res["count"]
    keys = {x.get("segment_id") for x in _all(c, b["id"], stage="S2")[1]}
    assert not keys & {ids[0], ids[1], ids[2]} and ids[3] in keys
    assert after["bulk"]["recent"][0]["id"] == bid and after["bulk"]["recent"][0]["still"] == res["count"]
    # lock: same as a single save – S3 treats it as a product decision (manual_override), the S2P input keeps it
    eff = S3.effective(ctx.db.one("SELECT * FROM source_annotations WHERE segment_id=?", (ids[1],)),
                       S3._overrides(ctx, b["id"]).get(ids[1]), "bh2")
    assert eff["manual_override"] == 1 and eff["speaker_id"] == z
    # the user changes one segment afterwards → undo keeps that one
    assert c.post(f"/api/books/{b['id']}/s3/annotations/{ids[0]}", json={"speaker_id": z}, headers=H).status_code == 200
    u = c.post(f"/api/books/{b['id']}/review-items/bulk/{bid}/undo", headers=H)
    assert u.status_code == 200, u.text
    assert u.json()["skipped"] == 1 and u.json()["restored"] == res["count"] - 1
    ov2 = {o["segment_id"]: o for o in ctx.db.all("SELECT * FROM source_overrides WHERE book_id=?", (b["id"],))}
    assert ov2[ids[0]]["speaker_id"] == z and ov2[ids[0]]["note"] is None  # the later manual save stays
    assert ids[1] not in ov2                                                # had nothing before → removed
    assert ov2[ids[2]]["origin"] == "auto" and ov2[ids[2]]["s2_snapshot_id"] == "s2_old"  # old row back as it was
    keys2 = {x.get("segment_id") for x in _all(c, b["id"], stage="S2")[1]}
    assert {ids[1], ids[2]} <= keys2 and ids[0] not in keys2
    assert not _ri(c, b["id"], stage="S2")["bulk"]["recent"]
    assert c.post(f"/api/books/{b['id']}/review-items/bulk/{bid}/undo", headers=H).status_code == 409
    assert c.post(f"/api/books/{b['id']}/review-items/bulk/bulk_nope/undo", headers=H).status_code == 404


def test_s3_bulk_resolves_items_and_undo_reopens(ctx, engine, fake_groq):
    b = drive_source(ctx, engine, fake_groq)
    c = TestClient(app)
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],))
    pend = _ri(c, b["id"], stage="S3", limit=500)
    # the fixture's pending line is an unknown speaker without candidates → nothing to propose
    assert _pv(c, b["id"], stage="S3", threshold=0.0)["count"] == 0
    a, _ = chars2(ctx, b["id"])
    ctx.db.execute("UPDATE source_annotations SET confidence=0.95, speaker_candidates=? WHERE snapshot_id=? AND "
                   "segment_id IN (SELECT segment_id FROM source_review_items WHERE s2_snapshot_id=? AND "
                   "status='pending')", (jdump([a]), b["s2_snapshot_id"], b["s2_snapshot_id"]))
    pv = _pv(c, b["id"], stage="S3", threshold=0.9)
    assert pv["count"] > 0 and pv["by_from"].get("candidate") == pv["count"]
    r = _save(c, b["id"], pv)
    assert r.status_code == 200, r.text
    bid = r.json()["batch_id"]
    after = _ri(c, b["id"], stage="S3", limit=500)
    assert after["total_all"] == pend["total_all"] - pv["count"]
    n_res = ctx.db.scalar("SELECT COUNT(*) FROM source_review_items WHERE s2_snapshot_id=? AND status='resolved' AND "
                          "resolution LIKE ?", (b["s2_snapshot_id"], f"%{bid}%"))
    assert n_res == pv["count"]
    assert c.post(f"/api/books/{b['id']}/review-items/bulk/{bid}/undo", headers=H).status_code == 200
    back = _ri(c, b["id"], stage="S3", limit=500)
    assert back["total_all"] == pend["total_all"]
