"""Truncated Groq answers, stored-answer re-use and loop caps (server report 2026-11-25: S2 chunk
s2_prep_v01_000001 bought 4210+2543 tokens every minute because the answer was cut at max_completion_tokens,
the same request was re-sent, the local TPM limit stopped it, and the chunk restarted from scratch)."""
from __future__ import annotations

import json
import re

import pytest

from app.providers import groq_client as GC
from app.providers.base import OutputTruncated, ValidationFailed
from app.providers.groq_client import GroqClient
from app.scheduler import jobs as J
from tests.conftest import run_until_idle, set_limits
from tests.test_pipeline_e2e import drive_source


def _client(ctx, fake):
    return GroqClient(ctx.settings, ctx.db, ctx.log, transport=fake.transport())


def _msgs(n=1):
    return [{"role": "system", "content": "You annotate a novel"},
            {"role": "user", "content": json.dumps({"character_registry": [], "segments": [
                {"segment_id": f"s{i}", "text": "x", "hint": None} for i in range(n)]})}]


def _log(ctx, name):
    p = ctx.settings.logs_dir / f"{name}.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


def _novel(n_lines: int) -> str:
    out = []
    for i in range(n_lines):
        out.append(f'"Line number {i} is here," Alice said.' if i % 3 == 0 else f"Bob walked {i} steps across the room.")
    return "\n".join(out) + "\n"


def _poisoned(user: dict) -> bool:
    """Requests that contain one of the first lines of the book (all inside S2 chunk 1)."""
    return any(re.search(r"\b[0-4]\b", s["text"]) for s in user.get("segments") or [])


def _segments_in(user: dict) -> int:
    return len(user.get("segments") or [])


def _patch_estimate(monkeypatch, base: int, per: int):
    """Deterministic prompt estimate: base + per × segments in the request (to replay exact server numbers)."""
    real = GC.estimate_tokens

    def est(text):
        i = text.find('{"character_registry"')
        if i < 0:
            return real(text)
        return base + per * len(json.loads(text[i:])["segments"])
    from app.providers import chat_client as CC   # the shared client (TASK-063) holds the estimate
    monkeypatch.setattr(CC, "estimate_tokens", est)


def _resume(ctx, engine):
    """Let the local TPM window pass: age every request by 61 s and release waiting jobs."""
    rows = ctx.db.all("SELECT id, started_at FROM api_requests")
    import datetime as dt
    with ctx.db.tx():
        for r in rows:
            t = dt.datetime.fromisoformat(r["started_at"]) - dt.timedelta(seconds=61)
            ctx.db.execute("UPDATE api_requests SET started_at=? WHERE id=?", (t.isoformat(timespec="milliseconds"), r["id"]))
        ctx.db.execute("UPDATE jobs SET next_retry_at=NULL WHERE state='waiting_quota'")
    return run_until_idle(engine)


# ------------------------------------------------------------------ client level
def test_truncated_answer_is_detected_stored_and_never_resent(ctx, fake_groq):
    c = _client(ctx, fake_groq)
    fake_groq.forced.append((200, {"choices": [{"message": {"content": '{"annotations": [{"segment_id"'},
                                                "finish_reason": "length"}],
                                   "usage": {"prompt_tokens": 4210, "completion_tokens": 2543, "total_tokens": 6753}}, {}))
    kw = dict(stage="S2", purpose="analysis", model="openai/gpt-oss-120b", book_id="b1", unit_id="u1",
              snapshot_id="snap1", messages=_msgs(3), n_units=3)
    with pytest.raises(OutputTruncated):
        c.chat_json(**kw)
    with pytest.raises(OutputTruncated):  # same request again → answered from the store, no Groq call
        c.chat_json(**kw)
    assert len(fake_groq.calls) == 1
    err = [e for e in _log(ctx, "errors") if e.get("error_code") == "output_truncated"]
    assert len(err) == 1 and err[0]["unit_id"] == "u1" and err[0]["finish_reason"] == "length"
    assert err[0]["completion_tokens"] == 2543 and err[0]["max_completion_tokens"] and err[0]["split"] is True
    req = [e for e in _log(ctx, "app") if e.get("event_type") == "groq_request"]
    assert req[0]["finish_reason"] == "length" and req[0]["max_completion_tokens"] == err[0]["max_completion_tokens"]
    assert any(e.get("event_type") == "groq_response_reused" and e.get("status") == "truncated" for e in _log(ctx, "app"))


def test_completion_equal_to_cap_without_finish_reason_counts_as_truncated(ctx, fake_groq):
    c = _client(ctx, fake_groq)
    body_cap = {}

    def usage(purpose, user, body):
        body_cap["cap"] = body["max_completion_tokens"]
        return 100, body["max_completion_tokens"]
    fake_groq.usage_fn = usage
    fake_groq.content_fn = lambda p, u: '{"annotations": ['
    import httpx
    real = fake_groq.handle

    def no_finish(req):  # an OpenAI-compatible answer without finish_reason
        r = real(req)
        d = r.json()
        d["choices"][0].pop("finish_reason", None)
        return httpx.Response(200, json=d)
    c._transport = httpx.MockTransport(no_finish)
    with pytest.raises(OutputTruncated):
        c.chat_json(stage="S2", purpose="analysis", model="m", book_id="b1", unit_id="u", messages=_msgs())


def test_valid_answer_reused_and_invalid_resent_at_most_once(ctx, fake_groq):
    c = _client(ctx, fake_groq)
    kw = dict(stage="S2", purpose="analysis", model="openai/gpt-oss-120b", book_id="b1", unit_id="u1",
              snapshot_id="snap1", messages=_msgs(2))
    a, info = c.chat_json(**kw)
    b, info2 = c.chat_json(**kw)
    assert a == b and len(fake_groq.calls) == 1 and info2["cached"] is True
    assert ctx.db.scalar("SELECT COUNT(*) FROM api_requests") == 1  # re-use costs nothing (local TPM untouched)

    def bad(data, info):
        raise ValidationFailed("nope")
    kw2 = {**kw, "unit_id": "u2"}
    for _ in range(4):
        with pytest.raises(ValidationFailed):
            c.chat_json(**kw2, validate=bad)
    assert len(fake_groq.calls) == 3  # u2: first answer + one re-send, then the stored answer is re-used
    err = [e for e in _log(ctx, "errors") if e.get("error_code") == "validation_failed" and e.get("unit_id") == "u2"]
    assert err and err[0]["max_completion_tokens"] and "finish_reason" in err[0] and err[0]["split"] is False
    # unscoped calls (no unit/snapshot) and S5 user actions are never answered from the store
    c.chat_json(stage="S2", purpose="analysis", model="m", book_id="b1", messages=_msgs())
    c.chat_json(stage="S2", purpose="analysis", model="m", book_id="b1", messages=_msgs())
    assert len(fake_groq.calls) == 5


def test_local_tpm_wait_is_computed_from_the_window(ctx, fake_groq):
    set_limits(ctx, "groq", tpm_limit=8000)
    c = _client(ctx, fake_groq)
    fake_groq.usage_fn = lambda p, u, b: (4210, 2543)
    c.chat_json(stage="S2", purpose="analysis", model="m", book_id="b1", messages=_msgs())
    from app.providers.base import QuotaExceeded
    with pytest.raises(QuotaExceeded) as e:
        c.chat_json(stage="S2", purpose="analysis", model="m", book_id="b1", messages=_msgs(2))
    assert 55 <= e.value.retry_after_s <= 61  # until the 6753-token request leaves the 60 s window


# ------------------------------------------------------------------ parser defaults (token saving)
def test_omitted_defaults_are_restored(ctx, fake_groq):
    from app.providers.analysis.groq_analysis import GroqAnalysisProvider
    p = GroqAnalysisProvider(_client(ctx, fake_groq), "openai/gpt-oss-120b")
    segs = [{"segment_id": "a", "text": "Bob walked.", "hint": None},
            {"segment_id": "b", "text": '"Hi."', "hint": "dialogue"},
            {"segment_id": "c", "text": '"Ho."', "hint": "dialogue"},
            {"segment_id": "d", "text": "[Level up]", "hint": "system"}]
    info = {"usage_known": True, "usage": {}}
    out = p.validate({"annotations": [{"segment_id": "b", "kind": "dialogue", "speaker_id": "char_001",
                                       "evidence_segment_ids": ["a"]},
                                      {"segment_id": "c", "kind": "dialogue"},
                                      {"segment_id": "d", "kind": "system"}]},
                     segs, [{"id": "char_001", "name": "Bob"}], info, {})
    a, b, c, d = out.annotations
    assert (a["kind"], a["speaker_id"], a["emotion"], a["delivery"], a["needs_review"]) == \
        ("narration", "narrator", "neutral", "normal", False)  # left out entirely
    assert b["speaker_id"] == "char_001" and b["emotion"] == "neutral" and b["confidence"] == 0.9
    assert c["speaker_id"] == "unknown" and c["needs_review"]  # speech without speaker → unknown
    assert d["speaker_id"] == "system"
    with pytest.raises(ValidationFailed) as e:  # a hinted segment may never be left out
        p.validate({"annotations": []}, segs, [], info, {})
    assert set(e.value.details["missing"]) == {"b", "c", "d"}
    assert "OMIT every field that has its default value" in p._messages(segs, {}, [])[0]["content"]


# ------------------------------------------------------------------ S2 end to end
@pytest.mark.parametrize("pace", [False, True], ids=["handoff_wait", "in_place_pacing"])
def test_server_case_truncated_chunk_splits_waits_and_reuses(ctx, engine, fake_groq, monkeypatch, clock, pace):
    """Replay of the server log: prompt 4210 tokens, max_completion_tokens 2543 (budget 7000 − estimate 4457),
    the model needs ~2846 completion tokens for the 40-segment chunk, local TPM 8000.
    handoff_wait: in-place pacing off (waiting_quota + stored-answer re-use); in_place_pacing (default since
    TASK-062): the job stays running and waits for the TPM window in place."""
    if not pace:
        set_limits(ctx, "groq", pace_max_wait_s=0)
    set_limits(ctx, "groq", max_request_tokens=7000)
    set_limits(ctx, "groq", tpm_limit=8000)
    _patch_estimate(monkeypatch, 2457, 50)                       # 40 segments → 4457 → cap 2543
    fake_groq.truncate = True
    fake_groq.usage_fn = lambda purpose, user, body: (
        (2210 + 50 * _segments_in(user), int(2846 * _segments_in(user) / 40)) if purpose == "analysis" else (300, 200))
    # measured history from the earlier, smaller prompt (~40 tokens/segment) → the full chunk looks like it fits,
    # so the first request goes out at full size exactly as on the server
    from app.storage.db import utcnow
    with ctx.db.tx():
        ctx.db.execute("INSERT INTO groq_responses(request_hash,purpose,model,n_units,usage_json,status,sends,created_at,"
                       "updated_at) VALUES('hist','analysis','openai/gpt-oss-120b',40,?,'ok',1,?,?)",
                       (json.dumps({"completion_tokens": 1600}), utcnow(), utcnow()))
    b = drive_source(ctx, engine, fake_groq, text=_novel(60))
    for _ in range(20):
        if J.job_for(ctx, b["id"])["stage"] != "S2":
            break
        assert J.job_for(ctx, b["id"])["state"] == "waiting_quota"
        _resume(ctx, engine)
    assert J.job_for(ctx, b["id"])["stage"] == "S3", J.job_for(ctx, b["id"])
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],))
    calls = [c for c in fake_groq.calls if c["purpose"] == "analysis"]
    full = [c for c in calls if _segments_in(c["user"]) == 40]
    assert len(full) == 1 and full[0]["finish_reason"] == "length"   # the cut request was never re-sent
    assert all(c["finish_reason"] == "stop" for c in calls[1:])
    first = ctx.db.one("SELECT * FROM api_requests WHERE stage='S2' ORDER BY started_at LIMIT 1")
    assert (first["prompt_tokens"], first["completion_tokens"], first["total_tokens"]) == (4210, 2543, 6753)
    n_chunks = ctx.db.scalar("SELECT COUNT(*) FROM chunk_plans WHERE snapshot_id=?", (b["s2_snapshot_id"],))
    assert n_chunks == 2
    # each 40-segment chunk = 2 halves; chunk 1 additionally the one cut full request; nothing bought twice
    assert len(calls) == 1 + 2 * n_chunks, [(_segments_in(c["user"]), c["finish_reason"]) for c in calls]
    hashes = ctx.db.all("SELECT request_hash, sends FROM groq_responses WHERE purpose='analysis' AND request_hash!='hist'")
    assert all(h["sends"] == 1 for h in hashes)
    app = _log(ctx, "app")
    if pace:
        assert clock.waited >= 55 and any(e.get("event_type") == "groq_pacing" for e in app)
        assert not any(e.get("error_code") == "rate_limited" for e in _log(ctx, "errors"))
        prog = [e for e in _log(ctx, "progress") if e.get("state_to") == "waiting_quota"]
        assert not prog  # never left `running` for a per-minute wait
    else:
        assert any(e.get("event_type") == "groq_response_reused" for e in app)  # half 1 re-used after the TPM wait
    assert any(e.get("event_type") == "s2_request_split" and e.get("reason") == "output_truncated" for e in app)
    req = [e for e in app if e.get("event_type") == "groq_request" and e.get("purpose") == "analysis"]
    assert req[0]["max_completion_tokens"] == 2543 and req[0]["finish_reason"] == "length"
    err = [e for e in _log(ctx, "errors") if e.get("error_code") == "output_truncated"]
    assert len(err) == 1 and err[0]["completion_tokens"] == 2543 and err[0]["max_completion_tokens"] == 2543
    assert err[0]["unit_id"].startswith("s2_")
    n_ann = ctx.db.scalar("SELECT COUNT(*) FROM source_annotations a JOIN segments s ON s.segment_id=a.segment_id "
                          "AND s.snapshot_id=? WHERE a.snapshot_id=?", (b["s1_snapshot_id"], b["s2_snapshot_id"]))
    assert n_ann == ctx.db.scalar("SELECT COUNT(*) FROM segments WHERE snapshot_id=?", (b["s1_snapshot_id"],))


def test_fresh_book_presplits_so_no_answer_is_cut(ctx, engine, fake_groq, monkeypatch):
    """Same numbers without history: the conservative per-segment estimate splits the chunk before sending."""
    set_limits(ctx, "groq", max_request_tokens=7000)
    _patch_estimate(monkeypatch, 2457, 50)
    fake_groq.truncate = True
    fake_groq.usage_fn = lambda purpose, user, body: (
        (2210 + 50 * _segments_in(user), int(2846 * _segments_in(user) / 40)) if purpose == "analysis" else (300, 200))
    b = drive_source(ctx, engine, fake_groq, text=_novel(60))
    assert J.job_for(ctx, b["id"])["stage"] == "S3"
    calls = [c for c in fake_groq.calls if c["purpose"] == "analysis"]
    assert all(c["finish_reason"] == "stop" for c in calls)
    assert all(_segments_in(c["user"]) == 20 for c in calls) and len(calls) == 4  # 2 chunks × 2 halves
    assert not [e for e in _log(ctx, "errors") if e.get("error_code") == "output_truncated"]


def test_repeated_invalid_answer_fails_chunk_and_next_chunk_proceeds(ctx, engine, fake_groq):
    fake_groq.content_fn = lambda purpose, user: "this is not json" if purpose == "analysis" and _poisoned(user) else None
    b = drive_source(ctx, engine, fake_groq, text=_novel(60))
    j = J.job_for(ctx, b["id"])
    assert j["stage"] == "S2" and j["waiting_reason"] == "waiting_analysis_review", j
    draft = ctx.db.one("SELECT * FROM stage_snapshots WHERE stage='S2' AND status='draft'")
    st = {r["unit_id"]: r["status"] for r in ctx.db.all("SELECT * FROM chunk_plans WHERE snapshot_id=?", (draft["id"],))}
    assert sorted(st.values()) == ["done", "failed"]
    bad = [c for c in fake_groq.calls if c["purpose"] == "analysis" and _poisoned(c["user"])]
    reqs = [json.dumps(c["user"], sort_keys=True) for c in bad]
    # first answer + one re-send of the same request; since TASK-080 a request that broke the JSON format twice is
    # split in halves (the poisoned half keeps failing down to one segment) – bounded by the per-chunk send cap
    from app.processing.s2_analysis import MAX_CHUNK_SENDS
    assert reqs[0] == reqs[1] and 2 < len(bad) <= MAX_CHUNK_SENDS
    err = _log(ctx, "errors")
    assert len([e for e in err if e.get("error_code") == "validation_failed"]) == len(bad)
    assert any(e.get("event_type") == "analysis_validation_failed" for e in err)
    assert not any(e.get("error_code") == "rate_limited" for e in err)
    # user retry asks Groq again (fresh resend budget); then mark unknown still works
    fake_groq.content_fn = None
    from app.processing import s2_analysis as S2
    assert S2.retry_failed_chunks(ctx, b["id"]) == 1
    run_until_idle(engine)
    assert J.job_for(ctx, b["id"])["stage"] == "S3"


def test_always_truncated_chunk_hits_send_cap_then_next_chunk(ctx, engine, fake_groq):
    from app.processing.s2_analysis import MAX_CHUNK_SENDS
    fake_groq.truncate = True

    def usage(purpose, user, body):
        if purpose == "analysis" and _poisoned(user):
            return 500, body["max_completion_tokens"] + 1   # cut, whatever the size
        return 500, 100
    fake_groq.usage_fn = usage
    b = drive_source(ctx, engine, fake_groq, text=_novel(60))
    j = J.job_for(ctx, b["id"])
    assert j["waiting_reason"] == "waiting_analysis_review", j
    bad = [c for c in fake_groq.calls if c["purpose"] == "analysis" and _poisoned(c["user"])]
    assert 2 <= len(bad) <= MAX_CHUNK_SENDS
    reqs = [json.dumps(c["user"], sort_keys=True) for c in bad]
    assert len(reqs) == len(set(reqs))  # no request was sent twice
    draft = ctx.db.one("SELECT * FROM stage_snapshots WHERE stage='S2' AND status='draft'")
    assert sorted(r["status"] for r in ctx.db.all("SELECT * FROM chunk_plans WHERE snapshot_id=?", (draft["id"],))) \
        == ["done", "failed"]
    assert ctx.db.scalar("SELECT COUNT(*) FROM jobs WHERE state='failed'") == 0
