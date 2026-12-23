"""TASK-090 (product decision "모두 지우게 해줘. 초기화잖아."): S2 다시 진행 + 인물 목록 초기화 hides every entry but the
narrator/system – user-edited, user-made, voiced, acting-locked, merge-related and automatic scene speakers too.
Hidden, not deleted: the user values stay on the rows, a new S2 revives the same ids (keeping manual/gender_source),
S3 revives its hidden scene speaker with the same id, restore (batch / single) brings the entries and their cleared
speaker saves back. The S2 commit cleanup (no_lines) still honours the keep reasons."""
from __future__ import annotations

from app.processing import registry_reset as RR
from app.processing import rerun
from app.processing import s2_analysis as S2
from app.processing import s3_review as S3
from app.storage.db import jdump, utcnow
from tests.conftest import run_until_idle
from tests.test_registry_reset import _char, _protected_book, _row
from tests.test_registry_reset_overrides import _book_with_saves, _ovs


def test_reset_hides_user_entries_but_keeps_their_values(ctx, engine, fake_groq):
    b = _protected_book(ctx, engine, fake_groq)
    bid = b["id"]
    before = {c: dict(_row(ctx, bid, c)) for c in ("char_u", "char_e", "char_g")}
    rerun.request(ctx, bid, "S2", reset_registry=True)
    live = {c["id"] for c in ctx.db.all("SELECT id FROM characters WHERE book_id=? AND archived_at IS NULL AND "
                                        "merged_into IS NULL", (bid,))}
    assert live == {"narrator", "system"}
    for cid, old in before.items():
        row = _row(ctx, bid, cid)
        assert row["archived_at"] and row["archive_reason"] == "reset"
        for k in ("name", "manual", "gender", "gender_source", "origin", "description_ko"):
            assert row[k] == old[k], (cid, k)
    # voice / trait / acting rows are untouched (rows are hidden, never deleted)
    assert ctx.db.scalar("SELECT COUNT(*) FROM voice_candidates WHERE book_id=? AND character_id='char_v'", (bid,)) == 1
    assert ctx.db.scalar("SELECT COUNT(*) FROM character_traits WHERE book_id=? AND character_id='char_t'", (bid,)) == 1


def test_new_s2_revives_same_id_with_user_values(ctx, engine, fake_groq):
    b = _protected_book(ctx, engine, fake_groq)
    bid = b["id"]
    alice = next(c for c in S2.registry(ctx, bid) if c["name"] == "Alice")
    other = "female" if alice.get("gender") != "female" else "male"
    ctx.db.update("characters", {"book_id": bid, "id": alice["id"]},
                  {"manual": 1, "gender": other, "gender_source": "user", "description_ko": "직접 쓴 설명"})
    ctx.db.insert("voice_candidates", {"id": "vc_alice", "edition_id": b["active_edition_id"] or "ed_x",
                                       "book_id": bid, "character_id": alice["id"], "status": "ready",
                                       "created_at": utcnow()})
    assert "user_edited" in next(a for a in RR.preview(ctx, bid)["archive"] if a["id"] == alice["id"])["reasons"]
    rerun.request(ctx, bid, "S2", reset_registry=True)
    assert _row(ctx, bid, alice["id"])["archived_at"]
    run_until_idle(engine)
    row = _row(ctx, bid, alice["id"])
    assert row["archived_at"] is None                                   # same id came back
    assert row["manual"] == 1 and row["gender_source"] == "user" and row["gender"] == other
    assert row["description_ko"] == "직접 쓴 설명"
    assert ctx.db.scalar("SELECT COUNT(*) FROM characters WHERE book_id=? AND name='Alice' AND merged_into IS NULL",
                         (bid,)) == 1
    b2 = ctx.db.one("SELECT * FROM books WHERE id=?", (bid,))
    assert ctx.db.scalar("SELECT COUNT(*) FROM source_annotations WHERE snapshot_id=? AND speaker_id=?",
                         (b2["s2_snapshot_id"] or b2["s2_draft_id"], alice["id"]))
    assert ctx.db.one("SELECT character_id FROM voice_candidates WHERE id='vc_alice'")["character_id"] == alice["id"]


def test_hidden_auto_scene_speaker_is_reused_with_same_id(ctx, engine, fake_groq):
    b = _protected_book(ctx, engine, fake_groq)
    bid = b["id"]
    now = utcnow()
    ctx.db.insert("characters", {"id": "char_as", "book_id": bid, "name": "이름 없는 인물 – 장면 9", "role": "character",
                                 "origin": "auto", "provisional": 1, "evidence": jdump({"scene_id": "scene_x"}),
                                 "created_at": now, "updated_at": now})
    p = RR.preview(ctx, bid)
    assert "auto_scene" in next(a for a in p["archive"] if a["id"] == "char_as")["reasons"]
    rerun.request(ctx, bid, "S2", reset_registry=True)
    assert _row(ctx, bid, "char_as")["archived_at"]
    first = ctx.db.one("SELECT segment_id FROM segments WHERE snapshot_id=? ORDER BY sequence LIMIT 1",
                       (b["s1_snapshot_id"],))["segment_id"]
    n = ctx.db.scalar("SELECT COUNT(*) FROM characters WHERE book_id=?", (bid,))
    assert S3.scene_speaker(ctx, bid, "scene_x", 9, first) == "char_as"
    assert _row(ctx, bid, "char_as")["archived_at"] is None
    assert ctx.db.scalar("SELECT COUNT(*) FROM characters WHERE book_id=?", (bid,)) == n   # no duplicate


def test_restore_brings_user_entries_and_saves_back(ctx, engine, fake_groq):
    b, segs = _book_with_saves(ctx, engine, fake_groq)
    bid = b["id"]
    rerun.request(ctx, bid, "S2", reset_registry=True)
    # single restore of a user-edited entry brings back its own speaker save
    d = RR.restore(ctx, bid, ["char_g"], detail=True)
    assert d == {"restored": 1, "overrides_restored": 1, "overrides_skipped": 0}
    g = _row(ctx, bid, "char_g")
    assert g["archived_at"] is None and g["gender_source"] == "user"
    assert _ovs(ctx, bid)[segs[2]["segment_id"]]["speaker_id"] == "char_g"
    batch = ctx.db.one("SELECT id FROM registry_archives WHERE book_id=? AND kind='reset'", (bid,))["id"]
    d = RR.restore(ctx, bid, batch=batch, detail=True)
    assert d["overrides_restored"] == 4
    for cid in ("char_u", "char_e", "char_ev", "char_t", "char_mg", "char_sp", "char_p", "char_v", "char_b", "char_o"):
        assert _row(ctx, bid, cid)["archived_at"] is None, cid
    assert not RR.hidden(ctx, bid)


def test_commit_cleanup_still_honours_keep_reasons(ctx, engine, fake_groq):
    b = _protected_book(ctx, engine, fake_groq)
    bid = b["id"]
    _char(ctx, bid, "char_n", "Untouched, no lines", provisional=1)
    rerun.request(ctx, bid, "S2")                  # no reset: only the commit cleanup runs
    run_until_idle(engine)
    assert _row(ctx, bid, "char_n")["archive_reason"] == "no_lines"
    for cid in ("char_u", "char_e", "char_g", "char_ev", "char_t", "char_mg", "char_sp", "char_p", "char_v"):
        assert _row(ctx, bid, cid)["archived_at"] is None, cid
    assert not ctx.db.scalar("SELECT COUNT(*) FROM registry_archives WHERE book_id=? AND kind='reset'", (bid,))
