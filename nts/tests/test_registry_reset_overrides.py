"""TASK-089: S2 다시 진행 + 인물 목록 초기화 also clears the old speaker saves (product decision: no separate option).

The reset archives the book's user speaker saves (direct and TASK-087 bulk) in the reset batch, clears them, and
hides every entry but the narrator/system (TASK-090 – user edits, user-made, voice, acting lock no longer keep an
entry). Restoring the batch / an entry brings the saves back without overwriting a newer user save. A re-run without
the reset changes nothing (as before)."""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.api.main import app
from app.processing import registry_reset as RR
from app.processing import rerun
from app.storage.db import jload, utcnow
from tests.conftest import run_until_idle
from tests.test_registry_reset import H, _char, _protected_book, _row


def _segs(ctx, b, n):
    return ctx.db.all("SELECT segment_id, text_hash FROM segments WHERE snapshot_id=? ORDER BY sequence LIMIT ?",
                      (b["s1_snapshot_id"], n))


def _ov(ctx, bid, seg, speaker, origin="user", note=None):
    ctx.db.execute("INSERT OR REPLACE INTO source_overrides(book_id,segment_id,text_hash,speaker_id,decided_at,origin,"
                   "note) VALUES(?,?,?,?,?,?,?)", (bid, seg["segment_id"], seg["text_hash"], speaker, utcnow(),
                                                   origin, note))


def _ovs(ctx, bid):
    return {r["segment_id"]: r for r in ctx.db.all("SELECT * FROM source_overrides WHERE book_id=?", (bid,))}


def _book_with_saves(ctx, engine, fake_groq):
    """_protected_book (char_o kept only by a direct S3 save) + a bulk-only entry, and saves on entries that have
    other keep reasons too (gender chosen by the user, S6 voice) and one automatic S3 value."""
    b = _protected_book(ctx, engine, fake_groq)
    bid = b["id"]
    _char(ctx, bid, "char_b", "Bulk saved")
    segs = _segs(ctx, b, 5)
    _ov(ctx, bid, segs[0], "char_b", note="bulk_confidence:bd_x")
    _ov(ctx, bid, segs[1], "char_b", note="bulk_confidence:bd_x")
    _ov(ctx, bid, segs[2], "char_g")
    _ov(ctx, bid, segs[3], "char_v", note="bulk_confidence:bd_x")
    _ov(ctx, bid, segs[4], "char_m1", origin="auto")          # automatic S3 value – not a user save
    return ctx.db.one("SELECT * FROM books WHERE id=?", (bid,)), segs


def test_preview_counts(ctx, engine, fake_groq):
    b, _ = _book_with_saves(ctx, engine, fake_groq)
    rr = rerun.plan(ctx, b["id"], "S2")["registry_reset"]
    ov = rr["overrides"]
    user = ctx.db.scalar("SELECT COUNT(*) FROM source_overrides WHERE book_id=? AND origin='user'", (b["id"],))
    assert ov["count"] == user == 5 and ov["bulk"] == 3 and ov["direct"] == 2
    arch = {a["id"]: a["reasons"] for a in rr["archive"]}
    assert {"char_o", "char_b", "char_g", "char_v", "char_m1"} <= arch.keys()
    assert "s3_override" in arch["char_b"] and "user_edited" in arch["char_g"] and "voice" in arch["char_v"]
    assert {k["id"] for k in rr["keep"]} == {"narrator", "system"}
    assert "보관" in ov["note"] and "되살립니다" in ov["note"]
    # previewing changes nothing
    assert len([o for o in _ovs(ctx, b["id"]).values() if o["origin"] == "user"]) == 5
    assert not RR.hidden(ctx, b["id"])


def test_rerun_without_reset_is_unchanged(ctx, engine, fake_groq):
    b, _ = _book_with_saves(ctx, engine, fake_groq)
    bid = b["id"]
    before = {k: dict(v) for k, v in _ovs(ctx, bid).items()}
    r = rerun.request(ctx, bid, "S2")
    assert r["applied"] and not r["plan"]["reset_registry"]
    after = _ovs(ctx, bid)
    assert after.keys() == before.keys()
    assert all(after[k]["speaker_id"] == v["speaker_id"] and after[k]["origin"] == v["origin"]
               for k, v in before.items())
    assert not RR.hidden(ctx, bid)
    assert not ctx.db.scalar("SELECT COUNT(*) FROM registry_archives WHERE book_id=?", (bid,))


def test_reset_archives_clears_and_hides_all(ctx, engine, fake_groq):
    b, segs = _book_with_saves(ctx, engine, fake_groq)
    bid = b["id"]
    expected = {a["id"] for a in RR.preview(ctx, bid)["archive"]}
    r = rerun.request(ctx, bid, "S2", reset_registry=True)
    assert r["applied"] and r["plan"]["reset_registry"]
    left = _ovs(ctx, bid)
    assert all(o["origin"] == "auto" for o in left.values()) and left[segs[4]["segment_id"]]["speaker_id"] == "char_m1"
    hidden = {c["id"] for c in RR.hidden(ctx, bid)}
    assert hidden == expected and {"char_o", "char_b", "char_m1", "char_m2"} <= hidden
    for cid in ("char_u", "char_e", "char_g", "char_ev", "char_t", "char_mg", "char_sp", "char_p", "char_v"):
        assert _row(ctx, bid, cid)["archived_at"], cid
    for cid in ("narrator", "system"):
        assert _row(ctx, bid, cid)["archived_at"] is None
    batch = ctx.db.one("SELECT * FROM registry_archives WHERE book_id=? AND kind='reset'", (bid,))
    stored = jload(batch["overrides"], [])
    assert len(stored) == 5 and {o["origin"] for o in stored} == {"user"}
    assert sum(1 for o in stored if (o["note"] or "").startswith("bulk_confidence:")) == 3
    ev = ctx.db.one("SELECT after_json FROM review_events WHERE book_id=? AND action='archive_characters'", (bid,))
    assert jload(ev["after_json"], {})["overrides_cleared"] == 5
    # the new S2 runs without the old saves; the batch keeps them
    run_until_idle(engine)
    assert not _ovs(ctx, bid).get(segs[0]["segment_id"]) or \
        _ovs(ctx, bid)[segs[0]["segment_id"]]["origin"] != "user"


def test_batch_restore_brings_saves_back_but_not_over_new_ones(ctx, engine, fake_groq):
    b, segs = _book_with_saves(ctx, engine, fake_groq)
    bid = b["id"]
    rerun.request(ctx, bid, "S2", reset_registry=True)
    batch = ctx.db.one("SELECT id FROM registry_archives WHERE book_id=? AND kind='reset'", (bid,))["id"]
    _ov(ctx, bid, segs[0], "char_u")                              # a new user save after the reset
    _ov(ctx, bid, segs[2], "char_e", origin="auto")              # a new automatic S3 value
    d = RR.restore(ctx, bid, batch=batch, detail=True)
    assert d["overrides_restored"] == 4 and d["overrides_skipped"] == 1 and d["restored"] >= 3
    now = _ovs(ctx, bid)
    assert now[segs[0]["segment_id"]]["speaker_id"] == "char_u"   # newer save kept
    assert now[segs[1]["segment_id"]]["speaker_id"] == "char_b" and \
        now[segs[1]["segment_id"]]["note"] == "bulk_confidence:bd_x"
    assert now[segs[2]["segment_id"]]["speaker_id"] == "char_g" and now[segs[2]["segment_id"]]["origin"] == "user"
    assert now[segs[3]["segment_id"]]["speaker_id"] == "char_v"
    assert _row(ctx, bid, "char_o")["archived_at"] is None and _row(ctx, bid, "char_b")["archived_at"] is None
    st = {o["segment_id"]: o.get("_state") for o in jload(ctx.db.scalar(
        "SELECT overrides FROM registry_archives WHERE id=?", (batch,)), [])}
    assert st[segs[0]["segment_id"]] == "skipped" and st[segs[1]["segment_id"]] == "restored"
    # a second restore does nothing more
    assert RR.restore(ctx, bid, batch=batch, detail=True)["overrides_restored"] == 0


def test_single_restore_and_automatic_revival(ctx, engine, fake_groq):
    b, segs = _book_with_saves(ctx, engine, fake_groq)
    bid = b["id"]
    rerun.request(ctx, bid, "S2", reset_registry=True)
    # automatic revival (a new S2 meets the entry again) never brings the old saves back
    RR.restore(ctx, bid, ["char_o"], actor="auto")
    assert _row(ctx, bid, "char_o")["archived_at"] is None
    assert not any(o["origin"] == "user" for o in _ovs(ctx, bid).values())
    # a user restore of one entry brings back only the saves naming it
    d = RR.restore(ctx, bid, ["char_b"], detail=True)
    assert d == {"restored": 1, "overrides_restored": 2, "overrides_skipped": 0}
    users = {k: v["speaker_id"] for k, v in _ovs(ctx, bid).items() if v["origin"] == "user"}
    assert users == {segs[0]["segment_id"]: "char_b", segs[1]["segment_id"]: "char_b"}
    # the batch restore still has the rest (entries already visible – the saves alone come back)
    batch = ctx.db.one("SELECT id FROM registry_archives WHERE book_id=? AND kind='reset'", (bid,))["id"]
    d = RR.restore(ctx, bid, batch=batch, detail=True)
    assert d["overrides_restored"] == 3 and d["overrides_skipped"] == 0


def test_deferred_request_and_api(ctx, engine, fake_groq):
    from app.scheduler import jobs as J
    b, segs = _book_with_saves(ctx, engine, fake_groq)
    bid = b["id"]
    c = TestClient(app)
    plan = c.get(f"/api/books/{bid}/stages/S2/rerun-plan").json()
    assert plan["registry_reset"]["overrides"]["count"] == 5
    j = J.job_for(ctx, bid, None)
    ctx.db.update("jobs", {"id": j["id"]}, {"lease_owner": "w1", "lease_until": 9e12})
    r = c.post(f"/api/books/{bid}/stages/S2/rerun", json={"reset_registry": True}, headers=H).json()
    assert not r["applied"] and r["plan"]["reset_registry"]
    assert len([o for o in _ovs(ctx, bid).values() if o["origin"] == "user"]) == 5   # nothing yet
    ctx.db.update("jobs", {"id": j["id"]}, {"lease_owner": None, "lease_until": None})
    assert rerun.apply_pending(ctx, bid) == 1
    assert not [o for o in _ovs(ctx, bid).values() if o["origin"] == "user"]
    h = c.get(f"/api/books/{bid}/characters/hidden").json()
    bt = h["batches"][0]
    assert bt["overrides"] == {"count": 5, "pending": 5, "restored": 0, "skipped": 0, "bulk": 3}
    x = c.post(f"/api/books/{bid}/characters/restore", json={"batch": bt["id"]}, headers=H).json()
    assert x["overrides_restored"] == 5 and x["restored"] >= 3
    assert c.get(f"/api/books/{bid}/characters/hidden").json()["batches"][0]["overrides"]["restored"] == 5
