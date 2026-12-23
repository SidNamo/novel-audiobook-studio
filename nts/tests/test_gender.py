"""Character gender (reported issue "누가 봐도 남자인데 여자 목소리가 나온다").

* deterministic rules on names / descriptions / '그녀' (no AI call), address terms never mistaken for the addressee;
* the user's value is never overwritten; rule vs AI disagreement → 확인 필요;
* the VoiceDesign prompt names the gender first ("A male, elderly …", correct a/an), '높은 어조로' = raised/loud;
* a speaker without any gender cue blocks S6 until the user picks one;
* F0 safety net: synthetic sine "voices" judged male/female, mismatch → new seed (max retries) → flagged and left
  out of bulk approval unless chosen explicitly; S8 first utterance checked the same way;
* S3 [성별·연령 다시 추정] API: rules first, one small request for the rest, usage recorded, no key → 409.
Fake Groq / fake Qwen only – real VoiceDesign output and real model answers are not verified here.
"""
from __future__ import annotations

import json

import numpy as np
from fastapi.testclient import TestClient

from app.api.main import app
from app.processing import gender as G
from app.processing import s6_voice as S6
from app.providers.audio.pitch import check as f0_check
from app.providers.audio.pitch import judge
from app.storage.db import jload, utcnow
from tests import fakes
from tests.conftest import drop_key, run_until_idle, upload
from tests.fakes import FakeQwenModel

H = {"X-NTS-Client": "1"}


def _rule(name, desc=None, aliases=(), entity_type=None):
    c = {"name": name, "description_ko": desc, "entity_type": entity_type}
    return G.combine(G.rule_cues(None, None, c, list(aliases), []))


# ------------------------------------------------------------------ rules
def test_rules_on_server_characters():
    r = _rule("무명 사내")
    assert r["gender"] == "male" and r["confidence"] >= 0.8
    assert _rule("무명 인물", "무정한 눈빛을 가진 사내")["gender"] == "male"
    assert _rule("모욕적인 사내")["gender"] == "male" and _rule("흑의를 입은 사내")["gender"] == "male"
    r = _rule("장사치 사내", "40대 남성")
    assert r["gender"] == "male" and r["confidence"] >= 0.9 and r["age"] == "middle_aged"
    r = _rule("소년", "어린 소년")
    assert r["gender"] == "male" and r["age"] == "teen"
    r = _rule("노인", "노인 대장장이")  # wuxia default: male, but only medium confidence
    assert r["gender"] == "male" and 0.5 <= r["confidence"] < 0.8 and r["age"] == "elderly"
    r = _rule("원명선사", "수도사, 사색적이며 격식 있는 말투")
    assert r["gender"] == "male" and 0.5 <= r["confidence"] < 0.8
    assert _rule("이름 없는 인물 – 장면 6")["gender"] is None
    assert _rule("이유강", "신비로운 인물, 차분하고 약간 불길한 어조")["gender"] is None
    assert _rule("인영")["gender"] is None
    # female cues
    for n in ("노파", "월하낭자", "소녀", "여인", "비구니"):
        assert _rule(n)["gender"] == "female", n
    assert _rule("방씨", "50대 여성")["gender"] == "female"
    # head noun: "소녀를 쫓는 사내" is a man
    assert _rule("소녀를 쫓는 사내")["gender"] == "male"
    # an address term as an ALIAS (how others call the character) is about the character
    assert _rule("태린", aliases=["오라버니"])["gender"] == "male"
    assert _rule("포위한 무리", entity_type="group")["gender"] == "mixed"


TEXT = """제1화 만남

"오라버니, 같이 가요."
Alice, 그녀가 웃으며 말했다.
"누님, 걱정 마시오. 금방 다녀오겠소."
Bob이 대답했다.
"흥, 둘 다 조용히 해라."
alien이 차갑게 말했다.
"""


def _book(ctx, engine, monkeypatch, genders):
    monkeypatch.setattr(fakes, "FAKE_GENDERS", genders)
    book = upload(ctx, TEXT, target="ko", auto_speakers=True)
    run_until_idle(engine)
    return ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],))


def _c(ctx, book_id, name):
    return ctx.db.one("SELECT * FROM characters WHERE book_id=? AND name=?", (book_id, name))


def test_she_pronoun_address_terms_and_user_value(ctx, engine, fake_groq, monkeypatch):
    b = _book(ctx, engine, monkeypatch, {"Alice": "unknown", "Bob": "unknown", "alien": "male"})
    a, bob = _c(ctx, b["id"], "Alice"), _c(ctx, b["id"], "Bob")
    # '그녀' in the narration attributing Alice's line → female, with the source segment kept as evidence
    assert a["gender"] == "female" and a["gender_source"] == "rule"
    cues = jload(a["gender_basis"])["rule"]["cues"]
    assert any(x["source"] == "pronoun" and x["cue"] == "그녀" and x["segment_id"] for x in cues)
    tr = ctx.db.all("SELECT * FROM character_traits WHERE book_id=? AND character_id=? AND category='age_gender' "
                    "AND dedupe_key LIKE 'gcue:%'", (b["id"], a["id"]))
    assert any("그녀" in t["quote"] and t["source_segment_id"] for t in tr)
    # Alice says "오라버니" to Bob: that is NOT a cue that Bob is female (nor anything about the addressee);
    # Bob says "누님": only a weak cue about Bob himself (speaker) → at most a male guess, never female
    assert bob["gender"] != "female"
    vg = G.voice_gender(bob)
    assert vg["gender"] in (None, "male") and (vg["estimated"] or vg["blocked"])
    if vg["gender"] == "male":
        assert any(x["source"] == "own_line_address" for x in jload(bob["gender_basis"])["rule"]["cues"])
    # rule-gender traits are reviewer evidence, not VoiceDesign text
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    row = next(r for r in S6.ordered_rows(ctx, ed) if r["character_id"] == a["id"])
    assert all(not (t.get("dedupe_key") or "").startswith("gcue:") for t in S6._evidence(row["traits"]))

    # user's choice is kept by every later estimate
    c = TestClient(app)
    r = c.patch(f"/api/books/{b['id']}/characters/{a['id']}", json={"gender": "male"}, headers=H)
    assert r.status_code == 200 and r.json()["gender_source"] == "user"
    drop_key(ctx)   # the connection has no key
    r = c.post(f"/api/books/{b['id']}/characters/estimate-gender", headers=H)
    assert r.status_code in (200, 409)
    a2 = _c(ctx, b["id"], "Alice")
    assert a2["gender"] == "male" and a2["gender_source"] == "user" and a2["gender_review"] == 0
    G.record_source(ctx, b["id"], a["id"], "ai", "female", None, 0.95, "그녀")
    assert _c(ctx, b["id"], "Alice")["gender"] == "male"


def test_rule_vs_ai_conflict_needs_review(ctx):
    now = utcnow()
    book = upload(ctx, "제1화\n\n본문.\n", target="ko")
    with ctx.db.tx():
        ctx.db.execute("INSERT INTO characters(id,book_id,name,role,origin,created_at,updated_at) "
                       "VALUES('char_009',?,'무명 사내','character','model',?,?)", (book["id"], now, now))
    G.estimate_rules(ctx, book["id"])
    c = _c(ctx, book["id"], "무명 사내")
    assert c["gender"] == "male" and c["gender_review"] == 0
    G.record_source(ctx, book["id"], "char_009", "ai", "female", "adult", 0.8, "사내")
    c = _c(ctx, book["id"], "무명 사내")
    assert c["gender"] == "male" and c["gender_review"] == 1 and jload(c["gender_basis"])["conflict"]
    assert G.voice_gender(c)["review"]


# ------------------------------------------------------------------ prompt
def _row(cid, name, gender=None, age=None, traits=(), provisional=0, source="rule", conf=0.7, basis=None):
    return {"character_id": cid, "profile": {}, "style": {},
            "character": {"id": cid, "name": name, "gender": gender or "unknown", "age": age or "unknown",
                          "gender_source": source if gender else None, "gender_confidence": conf,
                          "gender_basis": json.dumps(basis or {}), "provisional": provisional, "role": "character"},
            "traits": [{"category": t[0], "quote": t[1], "note_en": t[2] if len(t) > 2 else None} for t in traits]}


def test_prompt_names_gender_first_article_and_raised_voice():
    p, b = S6.auto_prompt(_row("char_004", "원명선사", "male", "elderly",
                               [("voice", "높은 어조로", "high-pitched")]), "ko")
    assert p.startswith("A male, elderly character voice speaking Korean"), p
    assert "high-pitched" not in p and "raised, loud" in p and "높은 어조로" in p
    assert not b["gender_required"] and b["inferred"]["gender"] == "male"
    p, _ = S6.auto_prompt(_row("char_005", "이유강", "male", "adult", [("voice", "나직한 저음")]), "ko")
    assert p.startswith("A male, adult character voice") and "low-pitched" in p
    p, _ = S6.auto_prompt(_row("char_009", "무명 사내", "male", "adult", provisional=1), "ko")
    assert p.startswith("A male, adult unnamed minor character voice")
    p, _ = S6.auto_prompt(_row("char_030", "노파", "female", "elderly", [("voice", "굵은 목소리로")]), "ko")
    assert p.startswith("A female, elderly character voice") and "low for a woman" in p
    # no gender at all → blocked, the text still gets a correct article
    p, b = S6.auto_prompt(_row("char_017", "이름 없는 인물 – 장면 6", provisional=1), "ko")
    assert p.startswith("An adult unnamed minor character voice") and b["gender_required"]
    p, _ = S6.auto_prompt(_row("char_018", "x", None, "elderly"), "ko")
    assert p.startswith("An elderly character voice")
    # weak guess → used, marked as estimated
    p, b = S6.auto_prompt(_row("char_019", "y", basis={"guess": {"gender": "male", "confidence": 0.45,
                                                                "source": "rule"}}), "ko")
    assert p.startswith("A male") and b["gender_estimated"] and not b["gender_required"]
    # a gender change changes the voice key (new samples, re-approval)
    class _C:
        settings = type("S", (), {"qwen_voice_design_model": "vd"})()
    ed = {"target_language": "ko", "rerun_nonces": None}
    k1 = S6.voice_key(_C, ed, _row("char_004", "원명선사", "male"))
    k2 = S6.voice_key(_C, ed, _row("char_004", "원명선사", "female"))
    assert k1 != k2


# ------------------------------------------------------------------ F0
def _voice(f0, sr=24000, sec=3.0):
    t = np.arange(int(sr * sec)) / sr
    return sum((0.3 / k) * np.sin(2 * np.pi * f0 * k * t) for k in range(1, 6)).astype(np.float32), sr


def test_f0_judgement_on_synthetic_voices():
    for f0, g, want in [(110, "male", "match"), (120, "female", "mismatch"), (215, "female", "match"),
                        (230, "male", "mismatch"), (175, "male", "uncertain")]:
        a, sr = _voice(f0)
        res = f0_check(a, sr, g, "adult")
        assert abs(res["f0_hz"] - f0) < 3 and res["verdict"] == want, (f0, g, res)
    assert judge(170, "female", "elderly") == "uncertain" and judge(140, "female", "elderly") == "mismatch"
    assert judge(260, "male", "child") == "skipped" and judge(None, "male", "adult") == "uncertain"
    assert judge(120, "unknown", "adult") == "skipped"
    silent = np.zeros(24000, dtype=np.float32)
    assert f0_check(silent, 24000, "male", "adult")["verdict"] == "uncertain"


def _to_s6(ctx, engine, monkeypatch, genders):
    b = _book(ctx, engine, monkeypatch, genders)
    return b, ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))


def test_unknown_gender_blocks_s6_until_user_picks(ctx, engine, fake_groq, monkeypatch):
    b, ed = _to_s6(ctx, engine, monkeypatch, {"Alice": "female", "Bob": "male", "alien": "unknown"})
    alien = _c(ctx, b["id"], "alien")
    assert alien["gender"] == "unknown"
    j = ctx.db.one("SELECT * FROM jobs WHERE edition_id=?", (ed["id"],))
    assert j["stage"] == "S6" and j["state"] == "waiting_review" and j["waiting_reason"] == "waiting_gender_confirmation"
    assert not ctx.db.one("SELECT 1 FROM voice_candidates WHERE edition_id=? AND character_id=?", (ed["id"], alien["id"]))
    # the others were designed with their gender first in the prompt
    bob = _c(ctx, b["id"], "Bob")
    cand = ctx.db.one("SELECT * FROM voice_candidates WHERE edition_id=? AND character_id=?", (ed["id"], bob["id"]))
    assert cand["prompt"].startswith("A male") and cand["selected"] == 1
    gc = jload(cand["quality"])["gender_check"]
    assert gc["verdict"] == "match" and gc["f0_hz"] < 165
    c = TestClient(app)
    v = c.get(f"/api/editions/{ed['id']}/voices", headers=H).json()
    assert alien["id"] in v["gender_blocked"] and alien["id"] in v["gender_review"]
    row = next(r for r in v["rows"] if r["character_id"] == alien["id"])
    assert row["gender"]["blocked"] and row["prompt_basis"]["gender_required"]
    # the user picks → S6 continues and designs that voice
    c.patch(f"/api/books/{b['id']}/characters/{alien['id']}", json={"gender": "male"}, headers=H)
    run_until_idle(engine)
    cand = ctx.db.one("SELECT * FROM voice_candidates WHERE edition_id=? AND character_id=?", (ed["id"], alien["id"]))
    assert cand and cand["prompt"].startswith("A male")
    j = ctx.db.one("SELECT * FROM jobs WHERE edition_id=?", (ed["id"],))
    assert j["waiting_reason"] == "waiting_voice_approval"


def test_gender_mismatch_regenerates_then_flags_and_bulk_approval_skips(ctx, engine, fake_groq, monkeypatch):
    monkeypatch.setattr(fakes, "FAKE_GENDERS", {"Alice": "female", "Bob": "male", "alien": "male"})
    # Bob's design comes out female-sounding every time; Alice's first attempt is wrong, the retry is fine
    orig = FakeQwenModel.generate_voice_design

    def design(self, text, instruct, language=None, **kw):
        ins = instruct[0]
        if ins.startswith("A male") and _cur["name"] == "Bob":
            FakeQwenModel.design_f0.append(230.0)
        if ins.startswith("A female") and _cur["name"] == "Alice" and _cur["alice"] == 0:
            _cur["alice"] = 1
            FakeQwenModel.design_f0.append(120.0)
        return orig(self, text, instruct, language, **kw)
    _cur = {"name": None, "alice": 0}
    real_gen = S6._design_once

    def tracked(ctx_, ed_, row, *a, **kw):
        _cur["name"] = row["name"]
        return real_gen(ctx_, ed_, row, *a, **kw)
    monkeypatch.setattr(FakeQwenModel, "generate_voice_design", design)
    monkeypatch.setattr(S6, "_design_once", tracked)
    book = upload(ctx, TEXT, target="ko", auto_speakers=True)
    run_until_idle(engine)
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],))
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    bob, alice = _c(ctx, b["id"], "Bob"), _c(ctx, b["id"], "Alice")
    bc = ctx.db.all("SELECT * FROM voice_candidates WHERE edition_id=? AND character_id=? ORDER BY created_at",
                    (ed["id"], bob["id"]))
    assert len(bc) == 1 + ctx.settings.voice_gender_max_retries  # 1 + 2 re-generations, same prompt
    assert len({c["seed"] for c in bc}) == len(bc) and len({c["prompt"] for c in bc}) == 1
    assert all(jload(c["quality"])["gender_check"]["verdict"] == "mismatch" for c in bc)
    assert all(c["selected"] == 0 for c in bc) and all(c["valid"] for c in bc)
    ac = ctx.db.all("SELECT * FROM voice_candidates WHERE edition_id=? AND character_id=? ORDER BY created_at",
                    (ed["id"], alice["id"]))
    assert len(ac) == 2 and jload(ac[1]["quality"])["gender_check"]["verdict"] == "match" and ac[1]["selected"] == 1
    v = S6.approval_view(ctx, ed["id"])
    assert bob["id"] in v["gender_mismatch"]
    row = next(r for r in v["rows"] if r["character_id"] == bob["id"])
    assert all(c["gender_mismatch"] and c["f0_hz"] > 200 for c in row["candidates"])
    res = S6.approve_all(ctx, ed["id"])
    assert bob["id"] in res["missing"]
    # an explicit choice of a suspected candidate is allowed
    S6.select_candidate(ctx, ed["id"], bc[0]["id"])
    res = S6.approve_all(ctx, ed["id"])
    assert any(a["character_id"] == bob["id"] for a in res["approved"])


def test_s8_first_utterance_checked_and_flagged(ctx, engine, fake_groq, monkeypatch):
    b, ed = _to_s6(ctx, engine, monkeypatch, {"Alice": "female", "Bob": "male", "alien": "male"})
    # the clone of Bob's voice comes out female-sounding 3× (first + 2 retries)
    bob = _c(ctx, b["id"], "Bob")
    orig = FakeQwenModel.generate_voice_clone

    def clone(self, text, language=None, voice_clone_prompt=None, **kw):
        if voice_clone_prompt[0].get("f0", 0) < 165:  # Bob/alien (male refs)
            FakeQwenModel.clone_f0.append(240.0)
        return orig(self, text, language, voice_clone_prompt, **kw)
    monkeypatch.setattr(FakeQwenModel, "generate_voice_clone", clone)
    S6.approve_all(ctx, ed["id"])
    run_until_idle(engine)
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (ed["id"],))
    rows = ctx.db.all("SELECT a.*, l.speaker_id FROM audio_segments a JOIN localized_segments l ON l.snapshot_id=? "
                      "AND l.localized_segment_id=a.localized_segment_id WHERE a.edition_id=?",
                      (ed["s5_snapshot_id"], ed["id"]))
    checked = [r for r in rows if "gender_check" in (r["diagnostics"] or "")]
    mine = [r for r in checked if r["speaker_id"] == bob["id"]]
    assert len(mine) == 1
    d = jload(mine[0]["diagnostics"])
    assert d["gender_check"]["verdict"] == "mismatch" and d["gender_check"]["attempt"] == 3
    assert "gender_mismatch_suspected" in d["issues"] and mine[0]["status"] == "flagged"
    alice = _c(ctx, b["id"], "Alice")
    al = [r for r in checked if r["speaker_id"] == alice["id"]]
    assert al and jload(al[0]["diagnostics"])["gender_check"]["verdict"] == "match"


# ------------------------------------------------------------------ button API
def test_estimate_gender_button(ctx, engine, fake_groq, monkeypatch):
    b = _book(ctx, engine, monkeypatch, {"Alice": "unknown", "Bob": "unknown", "alien": "unknown"})
    # legacy book: estimates never ran, the server-like extras exist
    now = utcnow()
    with ctx.db.tx():
        ctx.db.execute("UPDATE characters SET gender='unknown', gender_source=NULL, gender_basis=NULL, gender_review=0 "
                       "WHERE book_id=?", (b["id"],))
        for cid, name, desc in [("char_090", "장사치 사내", "40대 남성"), ("char_091", "소년", "어린 소년"),
                                ("char_092", "이름 없는 인물 – 장면 9", None)]:
            ctx.db.execute("INSERT INTO characters(id,book_id,name,description_ko,role,origin,provisional,created_at,"
                           "updated_at) VALUES(?,?,?,?,'character','auto',1,?,?)", (cid, b["id"], name, desc, now, now))
    fake_groq.content_fn = lambda purpose, user: json.dumps({"genders": [
        {"id": e["id"], "gender": "male", "age": "adult", "confidence": 0.8,
         "quote": e["sample_lines"][0] if e.get("sample_lines") else "", "reason": "대사 말투"}
        for e in user["characters"]]}, ensure_ascii=False) if purpose == "gender" else None
    orig_purpose = fake_groq.purpose
    fake_groq.purpose = lambda system: "gender" if "gender and age group" in system else orig_purpose(system)
    app.state.groq_transport = fake_groq.transport()
    try:
        c = TestClient(app)
        n0 = len(fake_groq.calls)
        r = c.post(f"/api/books/{b['id']}/characters/estimate-gender", headers=H)
        assert r.status_code == 200, r.text
        x = r.json()
        assert x["requests"] == 1 and x["ai_requested"] >= 1
        sent = [k for k in fake_groq.calls[n0:] if k["purpose"] == "gender"]
        assert len(sent) == 1
        ids = {e["id"] for e in sent[0]["user"]["characters"]}
        assert "char_090" not in ids and "char_091" not in ids and "char_092" in ids  # rules handled those
        assert _c(ctx, b["id"], "장사치 사내")["gender"] == "male" and _c(ctx, b["id"], "소년")["age"] == "teen"
        assert ctx.db.one("SELECT stage FROM api_requests WHERE purpose='gender'")["stage"] == "S3"
        # nothing unknown left → no request
        n1 = len(fake_groq.calls)
        x = c.post(f"/api/books/{b['id']}/characters/estimate-gender", headers=H).json()
        assert x["requests"] == 0 and len(fake_groq.calls) == n1
        # no key, unknowns left → rules still run, 409 waiting_credential
        with ctx.db.tx():
            ctx.db.execute("UPDATE characters SET gender='unknown', gender_source=NULL, gender_basis=NULL "
                           "WHERE book_id=? AND id='char_092'", (b["id"],))
        drop_key(ctx)   # the connection has no key
        r = c.post(f"/api/books/{b['id']}/characters/estimate-gender", headers=H)
        assert r.status_code == 409 and r.json()["type"] == "waiting_credential" and "rules" in r.json()
    finally:
        app.state.groq_transport = None
