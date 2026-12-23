"""S2P acting analysis (TASK-077): dialogue zones, spans tiling the source, validation, locks, suggestions, re-check,
quota wait and resume. The model is the scripted fake (tests/fakes.py) – real model quality is not measured here."""
from __future__ import annotations

import json

import pytest

from app.processing import performance as P
from app.processing import s2_analysis as S2
from app.processing import s3_review as S3
from app.providers.base import ValidationFailed
from app.storage.db import jload
from tests.conftest import run_until_idle, upload

TEXT = """1화

민수가 문을 열었다.
"그래, 네 말이 맞아. 하지만... 난 아직 널 용서할 수 없어."
민수가 낮게 말했다.
"하하, 정말 재미있네. 그래서... 이제 내 차례라는 거지?"
지아가 웃었다.
"누구야?"

바람이 불었다. 창문이 흔들렸다. 개가 짖었다. 시계가 울렸다. 밤이 깊었다.
"뭐? 네가... 네가 그랬다고? 어떻게 나한테 그럴 수 있어!"
지아가 소리쳤다.
"""


def _s2(user):
    """Scripted S2: the name in the next narration line is the speaker; otherwise unknown."""
    reg = {c["name"]: c["id"] for c in user["character_registry"]}
    segs = user["segments"]
    new, temp, anns = [], {}, []
    for i, s in enumerate(segs):
        if s.get("hint") not in ("dialogue", "thought"):
            continue
        nxt = segs[i + 1]["text"] if i + 1 < len(segs) else ""
        name = next((n for n in ("민수", "지아") if n in nxt), None)
        if not name:
            anns.append({"segment_id": s["segment_id"], "kind": "dialogue", "speaker_id": "unknown",
                         "confidence": 0.2, "needs_review": True})
            continue
        if name in reg:
            sid = reg[name]
        else:
            if name not in temp:
                temp[name] = f"new_{len(temp) + 1}"
                new.append({"temp_id": temp[name], "name": name, "gender": "male" if name == "민수" else "female",
                            "description": name, "description_ko": name})
            sid = temp[name]
        anns.append({"segment_id": s["segment_id"], "kind": "dialogue", "speaker_id": sid, "confidence": 0.9})
    return {"new_characters": new, "annotations": anns, "scene_summary": "민수와 지아의 다툼"}


@pytest.fixture
def book(ctx, engine, fake_groq, monkeypatch):
    monkeypatch.setattr(ctx.settings, "performance_analysis", "auto")
    fake_groq.analysis_answer = _s2
    b = upload(ctx, TEXT, target="ko", auto_speakers=False)
    run_until_idle(engine)
    return ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],))


def _default(fake, user):
    keep, fake.performance_answer = fake.performance_answer, None
    try:
        return json.loads(fake._performance(user, ""))
    finally:
        fake.performance_answer = keep


def _seg(ctx, b, start):
    return next(r for r in ctx.db.all("SELECT * FROM segments WHERE snapshot_id=? ORDER BY sequence",
                                      (b["s1_snapshot_id"],)) if r["preprocessed_text"].startswith(start))


# ------------------------------------------------------------------ pure functions
def test_spans_tile_the_source_and_stay_substrings():
    t = "그래, 네 말이 맞아. 하지만... 난 아직 널 용서할 수 없어."
    base = {"e": "resigned", "i": 1, "sup": 0}
    spans, d = P.compute_spans(t, ["그래,", " 네 말이 맞아.", " 하지만..."],
                               [{"e": "resigned"}, {"e": "neutral"}, {"e": "hesitant", "i": 2},
                                {"e": "angry", "i": 2, "sup": 3, "d": "눌러 담아"}], base)
    assert not d and [t[s["a"]:s["b"]] for s in spans] == ["그래,", " 네 말이 맞아.", " 하지만...", " 난 아직 널 용서할 수 없어."]
    assert [s["e"] for s in spans] == ["resigned", "neutral", "hesitant", "angry"] and spans[-1]["sup"] == 3
    # cut written without the leading space is still found (stripped), offsets stay exact
    spans, d = P.compute_spans(t, ["그래,", "네 말이 맞아."], [{"e": "resigned"}, {"e": "neutral"}, {"e": "angry"}], base)
    assert "".join(t[s["a"]:s["b"]] for s in spans) == t and len(spans) == 3
    # a paraphrased cut is not in the text → the line stays whole (never an invented boundary)
    spans, d = P.compute_spans(t, ["그래요,"], [{}, {}], base)
    assert d == ["cut_not_found"] and len(spans) == 1 and spans[0] == {"a": 0, "b": len(t), "e": "resigned", "i": 1,
                                                                       "sup": 0, "d": ""}
    # punctuation-only span joins its neighbour; word-by-word splitting is refused
    spans, _ = P.compute_spans("뭐? 네가...", ["뭐?", " 네가", "..."], [{"e": "surprised"}, {"e": "disbelief"},
                                                                    {"e": "angry"}], base)
    assert [("뭐? 네가..."[s["a"]:s["b"]]) for s in spans] == ["뭐?", " 네가..."]
    w = "아 나 너 그 저 이"
    spans, d = P.compute_spans(w, ["아", " 나", " 너", " 그", " 저"], [{"e": x} for x in
                                                                ("happy", "sad", "angry", "calm", "tense", "playful")], base)
    assert d == ["over_split"] and len(spans) == 1


def test_parse_answer_validates_speakers_codes_and_coverage():
    rows = [{"segment_id": "s1", "text": "누구야?", "spoken": True, "kind": "dialogue"},
            {"segment_id": "s2", "text": "나야.", "spoken": True, "kind": "dialogue"}]
    ans = P.parse_answer({"z": [{"id": "z1", "p": ["c1", "ghost"], "u": [
        {"s": "s1", "sp": "ghost", "e": "joyful", "i": 9, "c": 2},
        {"s": "s2", "sp": "c1", "li": ["c1", "c2"], "e": "contempt", "hid": "contempt", "gap": "shock"}]}]},
        {"z1": rows}, {"c1", "c2"})
    u1, u2 = ans["utts"]["s1"], ans["utts"]["s2"]
    assert u1["sp"] == "unknown" and u1["e"] == "neutral" and u1["i"] == 3 and u1["c"] == 1.0
    assert ans["zones"]["z1"]["p"] == ["c1"] and {"issue": "invalid_speaker", "segment_id": "s1", "value": "ghost"} in ans["diags"]
    assert u2["hid"] is None and u2["gap"] == "shock" and u2["li"] == ["c1", "c2"]
    with pytest.raises(ValidationFailed):   # an utterance left out → the request is re-sent (format error)
        P.parse_answer({"z": [{"id": "z1", "u": [{"s": "s1", "sp": "c1"}]}]}, {"z1": rows}, {"c1"})
    with pytest.raises(ValidationFailed):
        P.parse_answer({"zones": []}, {"z1": rows}, {"c1"})
    # suspicion: speaker answering himself / outside participants
    sus = P.suspicions(rows, {"p": ["c2"]}, {"s1": {**u2, "sp": "c1", "li": ["c1"], "c": 0.9}, "s2": u2})
    assert "speaker_is_listener" in sus and "speaker_outside_participants" in sus


def test_zones_follow_scenes_and_narration_gaps():
    def r(i, kind, scene="a", spoken=True):
        return {"segment_id": f"s{i}", "sequence": i, "chapter_id": "c1", "scene_id": scene, "text": "x",
                "text_hash": str(i), "spoken": spoken, "kind": kind, "speaker_id": "c1", "locked": False}
    rows = [r(1, "narration"), r(2, "dialogue"), r(3, "narration"), r(4, "dialogue"),
            r(5, "narration"), r(6, "narration"), r(7, "narration"), r(8, "narration"), r(9, "dialogue"),
            r(10, "dialogue", scene="b"), r(11, "other", scene="b", spoken=False), r(12, "thought", scene="b")]
    zs = P.build_zones(rows)
    assert [[x["segment_id"] for x in z["rows"]] for z in zs] == [["s2", "s3", "s4"], ["s9"], ["s10", "s12"]]
    assert [z["zone_id"] for z in zs] == ["z00001", "z00002", "z00003"]


# ------------------------------------------------------------------ pipeline
def test_run_after_s2_fills_unknown_keeps_lock_and_suggests(ctx, engine, fake_groq, book):
    b = book
    assert b["s2_snapshot_id"] and not b["s3_snapshot_id"]   # strict gate: S3 waits for the unknown line
    run = ctx.db.one("SELECT * FROM performance_runs WHERE book_id=?", (b["id"],))
    assert run["status"] == "done" and run["actor"] == "auto" and fake_groq.count("performance") >= 1
    cur = P.current(ctx, b["id"])
    first = _seg(ctx, b, '"그래, 네 말이')
    p = cur[first["segment_id"]]
    texts = [first["preprocessed_text"][s["a"]:s["b"]] for s in p["spans"]]
    assert "".join(texts) == first["preprocessed_text"] and len(texts) == 2 and texts[1].lstrip().startswith("하지만")
    assert [s["e"] for s in p["spans"]] == ["resigned", "determined"]
    # strict book (every speaker by hand): the unknown line ("누구야?") only gets a suggestion, nothing is assigned
    who = _seg(ctx, b, '"누구야?"')
    assert not ctx.db.one("SELECT 1 FROM source_overrides WHERE book_id=? AND segment_id=?", (b["id"], who["segment_id"]))
    assert cur[who["segment_id"]]["suggested_speaker"] and cur[who["segment_id"]]["review_reason"] == "zone_speaker_suggestion"
    # automatic assignment allowed and S3 still open: unknown / automatic values are replaced by the zone result
    from app.storage.db import jdump
    with ctx.db.tx():
        ctx.db.update("books", {"id": b["id"]}, {"settings_json": jdump({"auto_assign_speakers": True})})
    P.start_run(ctx, b["id"])
    run_until_idle(engine)
    ov = ctx.db.one("SELECT * FROM source_overrides WHERE book_id=? AND segment_id=?", (b["id"], who["segment_id"]))
    cur = P.current(ctx, b["id"])
    assert ov["origin"] == "auto" and ov["note"] == "auto_zone" and cur[who["segment_id"]]["speaker_id"] == ov["speaker_id"]
    # zone requests carry only the zone lines + a short sheet, never the whole book
    req = [c["user"] for c in fake_groq.calls if c["purpose"] == "performance"][0]
    assert {"scene", "chars", "zones"} <= set(req) and all(len(c.get("d", "")) <= 80 for c in req["chars"])


def test_rerun_respects_user_locks_and_suggests_instead_of_overwriting(ctx, engine, fake_groq, book):
    b = book
    first = _seg(ctx, b, '"그래, 네 말이')
    laugh = _seg(ctx, b, '"하하, 정말')
    chars = {c["name"]: c["id"] for c in S2.registry(ctx, b["id"])}
    # user: speaker of the laugh line decided in S3 (lock), acting of the first line edited (lock)
    S3.set_annotation(ctx, b["id"], laugh["segment_id"], {"speaker_id": chars["지아"]})
    edited = P.edit(ctx, b["id"], first["segment_id"], {"e": "hurt", "d": "떨리는 목소리로", "bounds": [4]})
    assert edited["locked"] and [first["preprocessed_text"][s["a"]:s["b"]] for s in edited["spans"]][0] == "\"그래,"

    def contrary(user):   # the model now claims the other speaker everywhere, with high confidence
        z = _default(fake_groq, user)
        for zz in z["z"]:
            for u in zz["u"]:
                u["sp"] = chars["민수"] if u["sp"] == chars["지아"] else chars["지아"]
                u["c"] = 0.9
            zz["p"] = [chars["민수"], chars["지아"]]
        return z
    fake_groq.performance_answer = contrary
    run = P.start_run(ctx, b["id"])
    assert run["actor"] == "user"
    run_until_idle(engine)
    cur = P.current(ctx, b["id"])
    # locked speaker stays, the disagreement is only flagged
    eff = {r["segment_id"]: r for r in P.source_rows(ctx, ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],)))}
    assert eff[laugh["segment_id"]]["speaker_id"] == chars["지아"]
    assert cur[laugh["segment_id"]]["review_reason"] == "locked_speaker_disagree"
    # locked acting values stay; the model-decided first line gets a suggestion, not a silent change
    assert cur[first["segment_id"]]["e"] == "hurt" and cur[first["segment_id"]]["d"] == "떨리는 목소리로"
    assert cur[first["segment_id"]]["suggested_speaker"] == chars["지아"]
    assert eff[first["segment_id"]]["speaker_id"] == chars["민수"]
    S3_before = S3.pending_count(ctx, b["id"])
    P.accept_speaker(ctx, b["id"], first["segment_id"])
    eff = {r["segment_id"]: r for r in P.source_rows(ctx, ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],)))}
    assert eff[first["segment_id"]]["speaker_id"] == chars["지아"] and eff[first["segment_id"]]["locked"]
    assert S3.pending_count(ctx, b["id"]) <= S3_before


def test_doubtful_zone_is_rechecked_once_then_flagged(ctx, engine, fake_groq, book):
    b = book
    n0 = fake_groq.count("performance")

    def unsure(user):
        z = _default(fake_groq, user)
        for zz in z["z"]:
            for u in zz["u"]:
                u["c"] = 0.3
        return z
    fake_groq.performance_answer = unsure
    P.start_run(ctx, b["id"])
    run_until_idle(engine)
    run = ctx.db.one("SELECT * FROM performance_runs WHERE book_id=? ORDER BY created_at DESC", (b["id"],))
    st = jload(run["stats"])
    zones = ctx.db.all("SELECT * FROM dialogue_zones WHERE run_id=?", (run["id"],))
    multi = [z for z in zones if sum(1 for _ in jload(z["segment_ids"])) >= 3]
    assert st["rechecks"] >= 1 and fake_groq.count("performance") - n0 == st["requests"]
    rq = [c["user"] for c in fake_groq.calls if c["purpose"] == "performance"][-1]
    assert any("recheck" in z for z in rq["zones"])   # only the doubtful zones, with the reasons
    assert all(z["review_reason"] == "low_confidence" for z in multi)


def test_quota_wait_then_resume_without_losing_done_zones(ctx, engine, fake_groq, book, clock):
    b = book
    P.start_run(ctx, b["id"])
    fake_groq.forced.extend([(429, {"error": {"message": "Rate limit reached for model on tokens per day (TPD): "
                                                         "Limit 100000, Used 99999", "code": "rate_limit_exceeded"}},
                              {"retry-after": "7200"})] * 3)
    run_until_idle(engine)
    run = P.active_run(ctx, b["id"])
    assert run["status"] == "waiting_quota" and run["next_retry_at"] > clock.now()
    with ctx.db.tx():
        ctx.db.update("performance_runs", {"id": run["id"]}, {"next_retry_at": 0})
    fake_groq.forced.clear()
    clock.offset += 7300   # the daily quota resets (the client itself remembers the Retry-After)
    run_until_idle(engine)
    run = ctx.db.one("SELECT * FROM performance_runs WHERE id=?", (run["id"],))
    assert run["status"] == "done"
    assert not ctx.db.one("SELECT 1 FROM dialogue_zones WHERE run_id=? AND status!='done'", (run["id"],))


def test_pause_cancel_and_estimate(ctx, engine, fake_groq, book):
    b = book
    est = P.estimate(ctx, b["id"])
    assert est["available"] and est["zones"] >= 2 and est["requests"] >= 1 and est["total_tokens_est"] > 0
    P.start_run(ctx, b["id"])
    assert P.control(ctx, b["id"], "pause")["status"] == "paused"
    n = fake_groq.count("performance")
    run_until_idle(engine)
    assert fake_groq.count("performance") == n   # a paused run is not worked on
    assert P.control(ctx, b["id"], "resume")["status"] == "queued"
    assert P.control(ctx, b["id"], "cancel")["status"] == "cancelled"
    run_until_idle(engine)
    assert fake_groq.count("performance") == n and P.active_run(ctx, b["id"]) is None


def test_api_listing_edit_split_merge_and_controls(ctx, engine, fake_groq, book):
    from fastapi.testclient import TestClient
    from app.api.main import app
    api = TestClient(app, headers={"X-NTS-Client": "1"})
    b = book
    r = api.get(f"/api/books/{b['id']}/performance", params={"filter": "multi"}).json()
    assert r["summary"]["run"]["status"] == "done" and r["total"] == 1
    it = r["items"][0]
    assert "".join(s["text"] for s in it["spans"]) == it["text"] and it["spans"][1]["e"] == "determined"
    # merge the two spans back into one (no '|') and change the emotion → locked
    x = api.post(f"/api/books/{b['id']}/performance/segments/{it['segment_id']}", json={"bounds": [], "e": "hurt"})
    x = x.json()
    assert x["locked"] and len(x["spans"]) == 1 and x["e"] == "hurt"
    # split at two places; bad codes are refused
    x = api.post(f"/api/books/{b['id']}/performance/segments/{it['segment_id']}", json={"bounds": [4, 15]}).json()
    assert [s["b"] for s in x["spans"]][:2] == [4, 15]
    assert api.post(f"/api/books/{b['id']}/performance/segments/{it['segment_id']}", json={"e": "joyful"}).status_code == 400
    est = api.get(f"/api/books/{b['id']}/performance/estimate").json()
    assert est["available"] and est["requests"] >= 1
    assert api.post(f"/api/books/{b['id']}/performance/run").json()["status"] == "queued"
    assert api.post(f"/api/books/{b['id']}/performance/control", json={"action": "pause"}).json()["status"] == "paused"
    assert api.post(f"/api/books/{b['id']}/performance/control", json={"action": "nope"}).status_code == 400
    assert api.post(f"/api/books/{b['id']}/performance/control", json={"action": "cancel"}).json()["status"] == "cancelled"
