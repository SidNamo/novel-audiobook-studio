"""TASK-078: S2 re-run with "인물·임시 엔티티 목록 초기화" (preview, keep rules, safe-boundary apply, old versions),
hiding entries without lines at S2 commit (restore, revival with the same id), and the named/descriptive
provisional rule (examples from the user's book, English names in a Korean book, existing data)."""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.api.main import app
from app.processing import entity_names as EN
from app.processing import registry_reset as RR
from app.processing import rerun
from app.processing import s2_analysis as S2
from app.processing import s3_review as S3
from app.processing.s2_consolidate import normalize_registry
from app.processing.snapshots import review_event
from app.scheduler import jobs as J
from app.storage.db import jdump, utcnow
from tests.conftest import run_until_idle
from tests.test_pipeline_e2e import drive_source

H = {"X-NTS-Client": "1"}


def _char(ctx, book_id, cid, name, **kw):
    now = utcnow()
    ctx.db.insert("characters", {"id": cid, "book_id": book_id, "name": name, "role": "character", "origin": "model",
                                 "created_at": now, "updated_at": now, **kw})


def _row(ctx, book_id, cid):
    return ctx.db.one("SELECT * FROM characters WHERE book_id=? AND id=?", (book_id, cid))


def _protected_book(ctx, engine, fake_groq):
    """A book through S2/S3 plus registry entries for every keep reason (and two untouched model entries)."""
    b = drive_source(ctx, engine, fake_groq, auto_speakers=True)
    bid = b["id"]
    _char(ctx, bid, "char_m1", "Old guard", provisional=1)
    _char(ctx, bid, "char_m2", "Stranger", provisional=1)
    _char(ctx, bid, "char_u", "Made by user", origin="user", manual=1)
    _char(ctx, bid, "char_e", "Renamed by user", manual=1)
    _char(ctx, bid, "char_g", "Gender picked", gender="male", gender_source="user")
    _char(ctx, bid, "char_ev", "Edited via event")
    review_event(ctx, book_id=bid, stage="S3", action="update_character", item_type="character", item_id="char_ev",
                 before={"description_ko": None}, after={"description_ko": "x"})
    _char(ctx, bid, "char_t", "Has user trait")
    ctx.db.insert("character_traits", {"id": "tr_x", "book_id": bid, "character_id": "char_t", "category": "voice",
                                       "quote": "q", "origin": "user", "status": "active", "dedupe_key": "u:x",
                                       "created_at": utcnow(), "updated_at": utcnow()})
    _char(ctx, bid, "char_mg", "Merge target")
    _char(ctx, bid, "char_ms", "Merge source", merged_into="char_mg")
    review_event(ctx, book_id=bid, stage="S3", action="merge_character", item_type="character", item_id="char_ms",
                 before={"id": "char_ms"}, after={"merged_into": "char_mg"})
    _char(ctx, bid, "char_sp", "Separated")
    ctx.db.insert("source_review_items", {"id": "sri_x", "book_id": bid, "s2_snapshot_id": b["s2_snapshot_id"],
                                          "item_type": "character_merge", "reason": "x", "status": "dismissed",
                                          "resolution": jdump({"pair": "char_sp|char_m9", "action": "dismiss"}),
                                          "created_at": utcnow()})
    _char(ctx, bid, "char_o", "S3 decision")
    seg = ctx.db.one("SELECT segment_id, text_hash FROM segments WHERE snapshot_id=? ORDER BY sequence DESC LIMIT 1",
                     (b["s1_snapshot_id"],))
    ctx.db.execute("INSERT OR REPLACE INTO source_overrides(book_id,segment_id,text_hash,speaker_id,decided_at,origin) "
                   "VALUES(?,?,?,?,?,'user')", (bid, seg["segment_id"], seg["text_hash"], "char_o", utcnow()))
    _char(ctx, bid, "char_p", "Acting lock")
    ctx.db.insert("performance_annotations", {"book_id": bid, "segment_id": "seg_perf", "speaker_id": "char_x",
                                              "listener_ids": jdump(["char_p"]), "data": "{}", "locked": 1,
                                              "origin": "user", "updated_at": utcnow()})
    _char(ctx, bid, "char_v", "Has voice")
    ctx.db.insert("voice_candidates", {"id": "vc_x", "edition_id": b["active_edition_id"] or "ed_x", "book_id": bid,
                                       "character_id": "char_v", "status": "ready", "created_at": utcnow()})
    return ctx.db.one("SELECT * FROM books WHERE id=?", (bid,))


def test_reset_preview_and_every_keep_reason(ctx, engine, fake_groq):
    """TASK-090: the reset hides everything but the narrator/system; the keep reasons are only reported."""
    b = _protected_book(ctx, engine, fake_groq)
    p = rerun.plan(ctx, b["id"], "S2")["registry_reset"]
    arch = {a["id"]: a["reasons"] for a in p["archive"]}
    keep = {k["id"]: k["reasons"] for k in p["keep"]}
    assert {"char_m1", "char_m2"} <= arch.keys() and not arch["char_m1"]
    assert set(keep) == {"narrator", "system"} and all("builtin" in v for v in keep.values())
    expect = {"char_u": "user_created", "char_e": "user_edited", "char_g": "user_edited", "char_ev": "user_edited",
              "char_t": "user_traits", "char_mg": "user_merge", "char_sp": "user_merge", "char_p": "perf_lock",
              "char_v": "voice", "char_o": "s3_override"}
    for cid, why in expect.items():
        assert why in arch.get(cid, []), (cid, arch.get(cid))
        assert RR.KEEP_LABELS[why] in next(a for a in p["archive"] if a["id"] == cid)["labels"]
    assert "char_ms" not in arch and "char_ms" not in keep    # already merged (hidden by the merge)
    assert p["counts"]["user_edited"] == 3 + ("user_edited" in arch["char_u"])
    assert p["counts"]["user_created"] == 1
    assert p["counts"]["voice"] == sum(1 for v in arch.values() if "voice" in v) >= 1
    assert p["counts"]["user_any"] == sum(1 for v in arch.values() if v)
    # the plan without the option changes nothing
    assert not ctx.db.scalar("SELECT COUNT(*) FROM characters WHERE book_id=? AND archived_at IS NOT NULL", (b["id"],))


def test_reset_applies_keeps_old_versions_and_revives_same_ids(ctx, engine, fake_groq):
    b = _protected_book(ctx, engine, fake_groq)
    bid, old_s2 = b["id"], b["s2_snapshot_id"]
    model_named = {c["name"]: c["id"] for c in S2.registry(ctx, bid) if c["name"] in ("Alice", "Bob")}
    assert model_named
    p = rerun.plan(ctx, bid, "S2")["registry_reset"]
    r = rerun.request(ctx, bid, "S2", reset_registry=True)
    assert r["applied"] and r["plan"]["reset_registry"]
    hidden = {c["id"] for c in RR.hidden(ctx, bid)}
    assert hidden == {a["id"] for a in p["archive"]}
    live = {c["id"] for c in S2.registry(ctx, bid)}
    assert not live                       # registry() lists role=character only: all hidden
    assert {"char_u", "char_v", "char_g", "char_o"} <= hidden            # TASK-090: user-touched entries too
    batch = ctx.db.one("SELECT * FROM registry_archives WHERE book_id=? AND kind='reset'", (bid,))
    assert batch and batch["rerun_request_id"] == r["request_id"] and "char_v" in batch["archived"]
    assert "char_v" not in batch["kept"] and "narrator" in batch["kept"]
    assert batch["overrides"] and "char_o" in batch["overrides"]       # the cleared save is kept in the batch
    # old S2 version still points at the same ids and can show their names (rows are not deleted)
    old_speakers = {x["speaker_id"] for x in ctx.db.all("SELECT speaker_id FROM source_annotations WHERE snapshot_id=?",
                                                        (old_s2,))}
    names = {c["id"]: c["name"] for c in S3.characters_with_stats(ctx, bid)}
    assert all(s in names for s in old_speakers if s and s != "unknown")
    run_until_idle(engine)
    b2 = ctx.db.one("SELECT * FROM books WHERE id=?", (bid,))
    assert b2["s2_snapshot_id"] != old_s2
    # the new S2 met Alice/Bob again → the hidden entries came back with the SAME ids (no char_0xx duplicates)
    for name, cid in model_named.items():
        row = _row(ctx, bid, cid)
        assert row["archived_at"] is None, name
        assert ctx.db.scalar("SELECT COUNT(*) FROM characters WHERE book_id=? AND name=? AND merged_into IS NULL",
                             (bid, name)) == 1
    # entries the new S2 does not use stay hidden
    assert _row(ctx, bid, "char_m1")["archived_at"] and _row(ctx, bid, "char_m2")["archived_at"]


def test_reset_waits_for_running_unit(ctx, engine, fake_groq):
    b = _protected_book(ctx, engine, fake_groq)
    bid = b["id"]
    j = J.job_for(ctx, bid, None)
    ctx.db.update("jobs", {"id": j["id"]}, {"lease_owner": "w1", "lease_until": 9e12})
    r = rerun.request(ctx, bid, "S2", reset_registry=True)
    assert not r["applied"] and r["plan"]["deferred"]
    assert not RR.hidden(ctx, bid)                       # nothing hidden while the unit runs
    assert rerun.pending_for(ctx, bid)["plan"]["reset_registry"]
    ctx.db.update("jobs", {"id": j["id"]}, {"lease_owner": None, "lease_until": None})
    assert rerun.apply_pending(ctx, bid) == 1
    assert {"char_m1", "char_m2"} <= {c["id"] for c in RR.hidden(ctx, bid)}


def test_reset_option_only_for_s2_and_api(ctx, engine, fake_groq):
    b = _protected_book(ctx, engine, fake_groq)
    c = TestClient(app)
    assert c.post(f"/api/books/{b['id']}/stages/S3/rerun", json={"reset_registry": True}, headers=H).status_code >= 400
    assert c.post(f"/api/books/{b['id']}/stages/S2/rerun", json={"reset_registry": True}).status_code == 403
    plan = c.get(f"/api/books/{b['id']}/stages/S2/rerun-plan").json()
    assert plan["registry_reset"]["archive"]
    r = c.post(f"/api/books/{b['id']}/stages/S2/rerun", json={"reset_registry": True}, headers=H).json()
    assert r["plan"]["reset_registry"]
    h = c.get(f"/api/books/{b['id']}/characters/hidden").json()
    assert {"char_m1", "char_m2"} <= {x["id"] for x in h["hidden"]} and h["batches"][0]["kind"] == "reset"
    assert c.post(f"/api/books/{b['id']}/characters/restore", json={"ids": ["char_m1"]}, headers=H).json()["restored"] == 1
    assert _row(ctx, b["id"], "char_m1")["archived_at"] is None
    n = c.post(f"/api/books/{b['id']}/characters/restore", json={"batch": h["batches"][0]["id"]}, headers=H).json()
    assert n["restored"] >= 1 and _row(ctx, b["id"], "char_m2")["archived_at"] is None
    # a plain re-run (no body) works as before
    assert c.post(f"/api/books/{b['id']}/stages/S2/rerun", headers=H).status_code == 200


def test_commit_hides_entries_without_lines_restore_and_reappear(ctx, engine, fake_groq):
    b = drive_source(ctx, engine, fake_groq, auto_speakers=True)
    bid = b["id"]
    _char(ctx, bid, "char_z1", "Nobody speaks", provisional=1)
    _char(ctx, bid, "char_z2", "Edited nobody", manual=1)
    _char(ctx, bid, "char_z3", "Candidate only", provisional=1)
    alice = next(c for c in S2.registry(ctx, bid) if c["name"] == "Alice")
    rerun.request(ctx, bid, "S2")
    # a line that still needs a decision names char_z3 as candidate in the new draft
    orig_store = S2._store_annotations

    def store(ctx_, book, draft, anns, scene_id=None):
        anns = [dict(a) for a in anns]
        for a in anns:
            if a.get("speaker_id") == "unknown":
                a["speaker_candidates"] = list(a.get("speaker_candidates") or []) + ["char_z3"]
        return orig_store(ctx_, book, draft, anns, scene_id)
    S2._store_annotations = store
    try:
        run_until_idle(engine)
    finally:
        S2._store_annotations = orig_store
    b2 = ctx.db.one("SELECT * FROM books WHERE id=?", (bid,))
    z1, z2, z3 = (_row(ctx, bid, x) for x in ("char_z1", "char_z2", "char_z3"))
    assert z1["archived_at"] and z1["archive_reason"] == "no_lines"
    assert z2["archived_at"] is None                      # user-edited: kept
    if ctx.db.scalar("SELECT COUNT(*) FROM source_annotations WHERE snapshot_id=? AND speaker_id='unknown'",
                     (b2["s2_snapshot_id"],)):
        assert z3["archived_at"] is None                  # candidate of an open line: kept
    st = ctx.db.one("SELECT stats_json FROM stage_snapshots WHERE id=?", (b2["s2_snapshot_id"],))["stats_json"]
    assert '"registry_hidden"' in st
    assert alice["id"] in {c["id"] for c in S2.registry(ctx, bid)}   # has lines → stays
    # S3 list: hidden rows are still returned (flagged) so names resolve; restore brings it back
    cs = {c["id"]: c for c in S3.characters_with_stats(ctx, bid)}
    assert cs["char_z1"]["archived_at"]
    assert RR.restore(ctx, bid, ["char_z1"]) == 1 and _row(ctx, bid, "char_z1")["archived_at"] is None
    # an entry hidden earlier that the next S2 meets again comes back with the same id
    RR.archive(ctx, bid, [alice["id"]], kind="no_lines", actor="auto")
    rerun.request(ctx, bid, "S2")
    run_until_idle(engine)
    assert _row(ctx, bid, alice["id"])["archived_at"] is None
    assert ctx.db.scalar("SELECT COUNT(*) FROM characters WHERE book_id=? AND name='Alice'", (bid,)) == 1


# ------------------------------------------------------------- provisional rule
def test_named_vs_descriptive_rule_examples():
    named = ["레이몽 랑베르", "장 타루", "그랑", "코타르", "리샤르", "메르시에 과장", "미셸 씨", "오통 씨", "이유강", "Rambert"]
    desc = ["리외의 아내", "수위", "늙은 스페인 환자", "수위의 아내", "사내", "검은 옷의 남자", "경비병들", "흑의 사내",
            "혈의를 입은 인형", "포위한 백여 명", "Unnamed patient", "the old man"]
    for n in named:
        assert EN.classify(n, "ko")[0] == EN.NAMED, n
    for n in desc:
        assert EN.classify(n, "ko")[0] == EN.DESCRIPTIVE, n
    assert EN.classify("포위자", "ko")[0] == EN.UNCERTAIN          # unknown common noun? → the model's flag stays
    assert EN.decide_provisional("포위자", True, "ko") == (True, None)
    assert EN.decide_provisional("장 타루", True, "ko")[0] is False
    assert EN.decide_provisional("수위", False, "ko")[0] is True
    # English label in a Korean book → Korean label (alias first, word list, quote, fallback); source spelling kept
    assert EN.source_language_label("Unnamed patient", "ko") == "이름 없는 환자"
    assert EN.source_language_label("Unnamed patient", "ko", aliases=["무명 환자"]) == "무명 환자"
    assert EN.source_language_label("unnamed figure", "ko", quotes=["기묘한 노인"]) == "기묘한 노인"
    assert EN.source_language_label("unnamed figure", "ko") == "이름 없는 인물"
    assert EN.source_language_label("alien", "ko", in_text=lambda n: True) is None   # the text writes "alien"
    assert EN.source_language_label("Rambert", "ko") is None                         # a proper name: kept
    assert EN.source_language_label("Unnamed patient", "en") is None
    nc, notes = EN.normalize_new({"name": "Unnamed patient", "provisional": False, "aliases": []}, "ko")
    assert nc["name"] == "이름 없는 환자" and nc["provisional"] and "Unnamed patient" in nc["aliases"] and notes


def test_rule_applies_to_new_and_existing_entries(ctx, engine, fake_groq):
    b = drive_source(ctx, engine, fake_groq, auto_speakers=True)
    bid = b["id"]
    ctx.db.update("books", {"id": bid}, {"source_language": "ko"})
    # new entities: the model's flag is corrected before matching
    cid, created = S2.resolve_or_create(ctx, bid, {"name": "장 타루", "provisional": True, "aliases": []}, None)
    assert created and _row(ctx, bid, cid)["provisional"] == 0
    cid2, created2 = S2.resolve_or_create(ctx, bid, {"name": "장 타루", "provisional": False, "aliases": ["타루"]}, None)
    assert cid2 == cid and not created2
    pid, _ = S2.resolve_or_create(ctx, bid, {"name": "수위", "provisional": False, "aliases": []}, None)
    assert _row(ctx, bid, pid)["provisional"] == 1
    # an older entry with the model's (wrong) flag still matches the same label (line 89 problem)
    _char(ctx, bid, "char_old", "그랑", provisional=1)
    got, made = S2.resolve_or_create(ctx, bid, {"name": "그랑", "provisional": False, "aliases": []}, None)
    assert got == "char_old" and not made
    eid, _ = S2.resolve_or_create(ctx, bid, {"name": "Unnamed patient", "provisional": True, "aliases": []}, None)
    assert _row(ctx, bid, eid)["name"] == "이름 없는 환자"
    # existing data: fixed at the next consolidation – user-edited entries are not touched
    _char(ctx, bid, "char_a", "코타르", provisional=1)
    _char(ctx, bid, "char_b", "Unnamed doorman", provisional=1)
    _char(ctx, bid, "char_c", "리샤르", provisional=1, manual=1)
    _char(ctx, bid, "char_d", "경비병들", provisional=0)
    draft = ctx.db.one("SELECT * FROM stage_snapshots WHERE id=?", (b["s2_snapshot_id"],))
    res = normalize_registry(ctx, ctx.db.one("SELECT * FROM books WHERE id=?", (bid,)), draft)
    assert _row(ctx, bid, "char_a")["provisional"] == 0
    assert _row(ctx, bid, "char_b")["name"] == "이름 없는 수위" and _row(ctx, bid, "char_b")["provisional"] == 1
    assert _row(ctx, bid, "char_c")["provisional"] == 1 and _row(ctx, bid, "char_c")["name"] == "리샤르"
    assert _row(ctx, bid, "char_d")["provisional"] == 1
    assert res["renamed"] >= 1 and res["provisional_fixed"] >= 3
    logged = ctx.db.all("SELECT * FROM speaker_reassignments WHERE book_id=? AND origin='rule'", (bid,))
    assert {r["action"] for r in logged} >= {"rename", "provisional"}
    assert "Unnamed doorman" in [a["alias"] for a in ctx.db.all(
        "SELECT alias FROM character_aliases WHERE book_id=? AND character_id='char_b'", (bid,))]
