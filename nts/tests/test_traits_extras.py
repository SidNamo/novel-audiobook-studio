"""Unnamed extras get their own voice (user request 2026-11-25).

* S2 keeps description evidence (character_traits) for named and provisional entities: model items from the same
  request (only verbatim quotes are kept), deterministic rule items ("걸걸한 목소리로", "쉰 목소리로 소리쳤다");
  merging an entity moves its evidence;
* S3 never stops on a line nobody can attribute: the model's provisional guess / a single candidate, otherwise a
  scene-level unnamed speaker ("이름 없는 인물 – 장면 N") with that scene's evidence; the line stays visible as
  "자동 배정" and the user can change it; user edits of evidence survive re-collection;
* S6 builds the VoiceDesign prompt from the evidence (text evidence and estimates kept apart) and an extra with a
  one-word line still gets a usable reference clip.
Scripted fake Groq / fake Qwen only – no real model quality is implied.
"""
from __future__ import annotations

from pathlib import Path

from app.processing import s2_analysis as S2
from app.processing import s3_review as S3
from app.processing import s6_voice as S6
from app.processing import traits as TR
from app.storage.db import jload
from tests.conftest import run_until_idle, upload

TEXT = """제1화 흑의 사내

깊은 밤, 장원의 문 앞에 흑의를 입은 사내가 홀로 서 있었다. 달빛이 그의 어깨 위로 차갑게 내려앉았다.
"길을 비켜라. 오늘 밤 이곳을 지나가야 한다."
사내가 걸걸한 목소리로 말했다.
"누구냐! 이름을 밝혀라!"
강도현이 외쳤다.
그때 담장 위에서 누군가 쉰 목소리로 소리쳤다.
"멈춰라!"
장원의 하인들이 웅성거리며 횃불을 들고 몰려들었다. 마당은 순식간에 밝아졌다.

제2화 정체

사내는 천천히 고개를 들어 강도현을 바라보았다. 그의 눈빛에는 아무런 감정도 없었다.
"내가 바로 천마다. 너희가 그토록 찾던 사람이지."
천마의 목소리는 낮게 깔렸다.
강도현은 검을 뽑아 들고 한 걸음 물러섰다. 하인들은 겁에 질려 뒤로 물러났다.
"물러서지 마라. 아직 끝나지 않았다."
강도현이 나직이 중얼거렸다.
"""

PROV = {"흑의 사내": {"aliases": ["사내"], "provisional": True}}


def _script(user):
    """Scripted S2 answer: speakers from adjacent narration, a provisional entity, traits (one invented)."""
    reg = {c["name"]: c["id"] for c in user["character_registry"]}
    for c in user["character_registry"]:
        for a in c.get("aliases", []):
            reg.setdefault(a, c["id"])
    segs = user["segments"]
    window = user["previous_segments"] + segs + user["following_segments_read_only"]
    new, temp, anns, traits, res = [], {}, [], [], []

    def sid_of(name):
        if name in reg:
            return reg[name]
        if name not in temp:
            temp[name] = f"new_{len(temp) + 1}"
            p = PROV.get(name, {})
            new.append({"temp_id": temp[name], "name": name, "aliases": p.get("aliases", []),
                        "provisional": p.get("provisional", False), "entity_type": "individual", "gender": "male",
                        "age": "adult", "description": "", "description_ko": None})
        return temp[name]

    def seg(prefix):
        return next(w["segment_id"] for w in window if w["text"].startswith(prefix))
    speakers = {"\"길을": ("흑의 사내", "사내가 걸걸한"), "\"누구냐": ("강도현", "강도현이 외쳤다"),
                "\"내가 바로": ("천마", "천마의 목소리"), "\"물러서지": ("강도현", "강도현이 나직이")}
    for s in segs:
        hit = next((v for k, v in speakers.items() if s["text"].startswith(k)), None)
        if hit:
            anns.append({"segment_id": s["segment_id"], "kind": "dialogue", "speaker_id": sid_of(hit[0]),
                         "emotion": "angry", "delivery": "shout" if "!" in s["text"] else "normal", "confidence": 0.9,
                         "evidence_segment_ids": [seg(hit[1])], "evidence_type": "adjacent_narration"})
        elif s.get("hint") == "dialogue":  # "멈춰라!" – nobody can tell who shouts
            anns.append({"segment_id": s["segment_id"], "kind": "dialogue", "speaker_id": "unknown",
                         "speaker_candidates": [], "emotion": "angry", "delivery": "shout", "confidence": 0.2,
                         "needs_review": True, "review_reason": "no_adjacent_attribution"})
        else:
            anns.append({"segment_id": s["segment_id"], "kind": "title" if s.get("hint") == "title" else "narration",
                         "speaker_id": "narrator", "emotion": "neutral", "delivery": "normal", "confidence": 0.9})
        if s["text"].startswith("깊은 밤"):
            traits.append({"entity": sid_of("흑의 사내"), "category": "appearance", "quote": "흑의를 입은 사내",
                           "segment_id": s["segment_id"], "confidence": 0.9, "en": "dressed in black"})
            traits.append({"entity": sid_of("흑의 사내"), "category": "appearance", "quote": "키가 아주 큰 거한",
                           "segment_id": s["segment_id"], "confidence": 0.9})  # not in the text → dropped
        if s["text"].startswith("사내는 천천히"):
            res.append({"entity_id": reg["흑의 사내"], "resolved_to": sid_of("천마"), "new_name": None,
                        "evidence_segment_ids": [seg("\"내가 바로")], "reason": "사내가 스스로 천마라고 밝힘"})
            traits.append({"entity": sid_of("천마"), "category": "personality", "quote": "아무런 감정도 없었다",
                           "segment_id": s["segment_id"], "confidence": 0.8, "en": "emotionless"})
    return {"new_characters": new, "character_updates": [], "entity_resolutions": res, "annotations": anns,
            "character_traits": traits, "scene_summary": "scene"}


def _book(ctx, engine, fake_groq, monkeypatch, **kw):
    monkeypatch.setattr(S2, "MAX_SEGMENTS_PER_CHUNK", 8)
    fake_groq.analysis_answer = _script
    book = upload(ctx, TEXT, target="ko", auto_speakers=True, **kw)
    run_until_idle(engine)
    return ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],))


def _chars(ctx, book_id):
    return {c["name"]: c for c in S3.characters_with_stats(ctx, book_id)}


def test_traits_collected_merged_and_extras_assigned_without_blocking_s3(ctx, engine, fake_groq, monkeypatch):
    b = _book(ctx, engine, fake_groq, monkeypatch)
    assert b["s2_snapshot_id"]
    # S3 did not stop although one line has no attributable speaker – the gate accepted the automatic value
    assert b["s3_snapshot_id"], "S3 must be committed automatically"
    s3 = ctx.db.one("SELECT * FROM stage_snapshots WHERE id=?", (b["s3_snapshot_id"],))
    assert jload(s3["stats_json"])["auto_assigned"] >= 1 and jload(s3["stats_json"])["committed_by"] == "auto"
    assert b["active_edition_id"]  # S4… started for the requested language
    chars = _chars(ctx, b["id"])
    black = ctx.db.one("SELECT * FROM characters WHERE book_id=? AND name='흑의 사내'", (b["id"],))
    assert black["merged_into"] == chars["천마"]["id"]
    # description evidence: model quote kept (verbatim), invented quote dropped, rule voice items attached,
    # and everything the provisional entity had moved to 천마 with the merge
    tm = {(t["category"], t["quote"]): t for t in chars["천마"]["traits"]}
    assert tm[("appearance", "흑의를 입은 사내")]["origin"] == "model"
    assert not any(q == "키가 아주 큰 거한" for _, q in tm)
    assert tm[("voice", "걸걸한 목소리로")]["origin"] == "rule"
    assert ("personality", "아무런 감정도 없었다") in tm
    yu = {t["quote"]: t for t in chars["강도현"]["traits"]}
    assert "나직이 중얼거렸다" in yu and yu["나직이 중얼거렸다"]["category"] == "voice"
    assert not TR.traits_of(ctx, b["id"], black["id"])
    # the unattributable "멈춰라!" → scene-level unnamed speaker with that scene's unattached evidence
    seg = ctx.db.one("SELECT * FROM segments WHERE snapshot_id=? AND preprocessed_text LIKE '\"멈춰라%'",
                     (b["s1_snapshot_id"],))
    item = ctx.db.one("SELECT * FROM source_review_items WHERE segment_id=? AND s2_snapshot_id=?",
                      (seg["segment_id"], b["s2_snapshot_id"]))
    assert item["status"] == "auto" and item["item_type"] == "speaker_auto"
    assert item["reason"].startswith("auto_scene_speaker: 이름 없는 인물 – 장면 ")
    ann = ctx.db.one("SELECT * FROM source_annotations WHERE snapshot_id=? AND segment_id=?",
                     (b["s3_snapshot_id"], seg["segment_id"]))
    extra = next(c for c in chars.values() if c["id"] == ann["speaker_id"])
    assert extra["origin"] == "auto" and extra["provisional"] == 1 and extra["name"].startswith("이름 없는 인물 – 장면")
    assert ann["review_status"] == "auto_assigned" and ann["manual_override"] == 0
    assert any(t["quote"] == "쉰 목소리로 소리쳤다" or t["quote"] == "쉰 목소리로" for t in extra["traits"])
    # S2/S3 downloads carry the evidence (JSONL + CSV)
    names = {Path(a["rel_path"]).name for a in ctx.db.all("SELECT rel_path FROM artifacts WHERE snapshot_id IN (?,?)",
                                                          (b["s2_snapshot_id"], b["s3_snapshot_id"]))}
    assert {"character_traits.jsonl", "character_traits.csv"} <= names
    from app.processing.exports import listing
    assert any(f["name"].endswith("character_traits_current.csv") for f in listing(ctx, b["id"], "S3")["files"])

    # ---- S6: VoiceDesign prompts from the evidence; the extra with a one-word line still gets a valid clip
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    assert ed["identity"] == 1 and ed["s5_snapshot_id"]
    view = {r["character_id"]: r for r in S6.approval_view(ctx, ed["id"])["rows"]}
    tc = view[chars["천마"]["id"]]
    assert "gravelly" in tc["auto_prompt"] and "걸걸한 목소리로" in tc["auto_prompt"]
    assert tc["auto_prompt"].index("Voice described in the text") < tc["auto_prompt"].index("Described in the text as")
    ev = {(e["category"], e["quote"]) for e in tc["prompt_basis"]["evidence"]}
    assert ("voice", "걸걸한 목소리로") in ev and ("appearance", "흑의를 입은 사내") in ev
    assert tc["prompt_basis"]["inferred"]["gender"] == "male"  # an estimate, recorded apart from the evidence
    xr = view[extra["id"]]
    assert xr["auto_speaker"] and "hoarse" in xr["auto_prompt"] and "unnamed minor character" in xr["auto_prompt"]
    assert "forceful and loud" in xr["auto_prompt"]  # scene role from the line's delivery (estimate)
    cand = xr["candidates"][0]
    assert cand["valid"], cand["invalid_reason"]
    assert cand["ref_text"].startswith("\"멈춰라!\"") and len(cand["ref_text"]) > len("\"멈춰라!\"") + 10
    ref = next(x for x in cand["samples"] if x["sample_kind"] == "reference")
    assert ref["text"] == cand["ref_text"] and any(x["text"] == "\"멈춰라!\"" for x in cand["samples"])
    assert cand["quality"]["prompt_basis"]["evidence"]  # what the prompt was built from is stored with the sample

    # ---- the user can still change the automatic line (S7 bulk approval gate is untouched)
    S3.set_annotation(ctx, b["id"], seg["segment_id"], {"speaker_id": chars["강도현"]["id"]})
    o = ctx.db.one("SELECT * FROM source_overrides WHERE book_id=? AND segment_id=?", (b["id"], seg["segment_id"]))
    assert o["origin"] == "user" and o["speaker_id"] == chars["강도현"]["id"]
    assert ctx.db.one("SELECT status FROM source_review_items WHERE id=?", (item["id"],))["status"] == "resolved"
    assert S3.auto_count(ctx, b["id"]) == 0
    res = S6.approve_all(ctx, ed["id"])
    assert res["approved"]  # one explicit user action, as before


def test_user_trait_edits_survive_recollection_and_change_the_voice(ctx, engine, fake_groq, monkeypatch):
    b = _book(ctx, engine, fake_groq, monkeypatch)
    chars = _chars(ctx, b["id"])
    cid = chars["천마"]["id"]
    tm = {t["quote"]: t for t in chars["천마"]["traits"]}
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    row = next(r for r in S6.ordered_rows(ctx, ed) if r["character_id"] == cid)
    key_before = S6.voice_key(ctx, ed, row)
    # delete a rule item, edit a model item, add a user item
    TR.user_delete(ctx, b["id"], tm["걸걸한 목소리로"]["id"])
    TR.user_update(ctx, b["id"], tm["흑의를 입은 사내"]["id"], quote="흑의를 입은 사내가 홀로")
    added = TR.user_add(ctx, b["id"], cid, "voice", "얼음장처럼 차가운 목소리")
    TR.recollect(ctx, b["id"])  # rules again (no Groq call) – must not resurrect / overwrite product decisions
    rows = {t["id"]: t for t in TR.traits_of(ctx, b["id"], cid, include_deleted=True)}
    assert rows[tm["걸걸한 목소리로"]["id"]]["status"] == "deleted"
    assert sum(1 for t in rows.values() if t["quote"] == "걸걸한 목소리로" and t["status"] == "active") == 0
    edited = rows[tm["흑의를 입은 사내"]["id"]]
    assert edited["quote"] == "흑의를 입은 사내가 홀로" and edited["origin"] == "user"
    assert not any(t["quote"] == "흑의를 입은 사내" and t["status"] == "active" for t in rows.values())
    assert rows[added["id"]]["origin"] == "user" and rows[added["id"]]["status"] == "active"
    row = next(r for r in S6.ordered_rows(ctx, ed) if r["character_id"] == cid)
    prompt, basis = S6.auto_prompt(row, "ko")
    assert "얼음장처럼 차가운 목소리" in prompt and "걸걸한" not in prompt
    assert basis["evidence"][0]["origin"] == "user"  # user voice evidence first
    assert S6.voice_key(ctx, ed, row) != key_before  # evidence changed → new samples / re-approval
    # API: add / patch / delete / list
    from fastapi.testclient import TestClient
    from app.api.main import app
    cl = TestClient(app)
    h = {"X-NTS-Client": "1"}
    r = cl.post(f"/api/books/{b['id']}/characters/{cid}/traits", json={"category": "status", "quote": "마교의 교주"},
                headers=h)
    assert r.status_code == 200, r.text
    tid = r.json()["id"]
    assert cl.patch(f"/api/books/{b['id']}/traits/{tid}", json={"category": "bogus"}, headers=h).status_code == 400
    assert cl.delete(f"/api/books/{b['id']}/traits/{tid}", headers=h).status_code == 200
    lst = cl.get(f"/api/books/{b['id']}/traits?character_id={cid}").json()
    assert all(t["id"] != tid for t in lst)
    s3 = cl.get(f"/api/books/{b['id']}/s3?status=auto").json()
    assert "auto_assigned" in s3 and s3["auto_assign"] is True


def test_strict_mode_still_blocks_and_old_items_get_assigned_on_commit(ctx, engine, fake_groq, monkeypatch):
    """Book setting auto_assign_speakers=false keeps the strict gate (S4 never starts); switching it on and pressing
    'commit' assigns the old pending lines automatically (books analysed before this feature)."""
    from app.scheduler.steps import GateError
    import pytest
    from app.storage.db import jdump
    monkeypatch.setattr(S2, "MAX_SEGMENTS_PER_CHUNK", 8)
    fake_groq.analysis_answer = _script
    book = upload(ctx, TEXT, target="ko", auto_speakers=False)
    run_until_idle(engine)
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],))
    assert not b["s3_snapshot_id"] and S3.pending_count(ctx, b["id"]) >= 1
    assert fake_groq.count("translation") == 0 and not ctx.db.one("SELECT 1 FROM stage_snapshots WHERE stage='S4'")
    with pytest.raises(GateError):
        S3.commit_s3(ctx, b["id"])
    st = jload(b["settings_json"], {}) or {}
    st["auto_assign_speakers"] = True
    with ctx.db.tx():
        ctx.db.update("books", {"id": b["id"]}, {"settings_json": jdump(st)})
    snap = S3.commit_s3(ctx, b["id"])
    assert jload(snap["stats_json"])["auto_assigned"] >= 1


def test_rule_extraction_and_model_validation():
    got = {(t["category"], t["quote"]) for t in TR.extract("흑의를 입은 사내가 걸걸한 목소리로 말했다.")}
    assert got == {("voice", "걸걸한 목소리로"), ("appearance", "흑의를 입은 사내")}
    got = {(t["category"], t["quote"]) for t in TR.extract("30대 사내가 낮고 쉰 목소리로 물었다.")}
    assert ("age_gender", "30대 사내") in got and ("voice", "낮고 쉰 목소리로") in got
    assert TR.extract("그렇게 말했다. 그의 목소리가 들렸다.") == []
    assert TR.age_gender_hint("노파") == {"gender": "female", "age": "elderly"}
    assert TR.voice_en("걸걸한 목소리로") == "gravelly"
    from app.providers.analysis.groq_analysis import GroqAnalysisProvider, system_prompt
    p = GroqAnalysisProvider(client=None, model="m")
    v = p.validate({"annotations": [{"segment_id": "a", "kind": "narration", "speaker_id": "narrator"}],
                    "new_characters": [{"temp_id": "new_1", "name": "흑의 사내", "provisional": True}],
                    "character_traits": [
                        {"entity": "new_1", "category": "clothing", "quote": "흑의를 입은", "segment_id": "a"},
                        {"entity": "ghost", "category": "voice", "quote": "x", "segment_id": "a"},
                        {"entity": "char_001", "category": "nonsense", "quote": "x", "segment_id": "a"},
                        {"entity": "char_001", "category": "voice", "quote": "걸걸한", "segment_id": "zzz"}]},
                   [{"segment_id": "a"}], [{"id": "char_001", "name": "강도현"}], {"usage_known": False, "usage": None},
                   {})
    ts = [c["trait"] for c in v.characters if "trait" in c]
    assert [(t["entity"], t["category"]) for t in ts] == [("new_1", "appearance"), ("char_001", "voice")]
    assert ts[1]["segment_id"] is None  # unknown segment id is not trusted (quote is searched in the chunk)
    sp = system_prompt("Korean")
    assert "character_traits" in sp and "VERBATIM" in sp
