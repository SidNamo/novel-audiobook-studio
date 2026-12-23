"""Groq adapter + scheduler reactions: 429/5xx/401/404, missing key, usage ledger (AT-15, AT-24, AT-31, AT-43)."""
from __future__ import annotations

import json
import time

import httpx
import pytest

from app.providers.base import CredentialInvalid, CredentialMissing, PermanentError, QuotaExceeded, TransientError
from app.providers.groq_client import GroqClient, parse_reset
from app.scheduler import jobs as J
from app.storage.db import jload
from tests.conftest import GROQ_KEY, SAMPLE_EN, confirm_import, drop_key, run_until_idle, set_key, set_limits, set_route, upload
from tests.test_pipeline_e2e import drive_source


def _client(ctx, fake):
    return GroqClient(ctx.settings, ctx.db, ctx.log, transport=fake.transport())


def _call(c, model="openai/gpt-oss-120b"):
    return c.chat_json(stage="S2", purpose="analysis", model=model, book_id="b1",
                       messages=[{"role": "system", "content": "You annotate a novel"},
                                 {"role": "user", "content": json.dumps({"character_registry": [], "segments": []})}])


def test_parse_reset():
    assert parse_reset("2m59.56s") == pytest.approx(179.56)
    assert parse_reset("7.66s") == pytest.approx(7.66)
    assert parse_reset("120ms") == pytest.approx(0.12)
    assert parse_reset("1h2m3s") == pytest.approx(3723)
    assert parse_reset("30") == 30


def test_usage_and_rate_headers_recorded(ctx, fake_groq):
    c = _client(ctx, fake_groq)
    data, info = _call(c)
    assert info["usage_known"]
    r = ctx.db.one("SELECT * FROM api_requests")
    assert r["status"] == "ok" and r["usage_known"] == 1 and r["prompt_tokens"] > 0 and r["model"] == "openai/gpt-oss-120b"
    lim = ctx.db.one("SELECT * FROM rate_limits")
    assert lim["remaining_requests"] == 999 and lim["reset_tokens_at"] > time.time()


def test_429_retry_after(ctx, fake_groq):
    fake_groq.forced.append((429, {"error": {"message": "Rate limit reached", "code": "rate_limit_exceeded"}},
                             {"retry-after": "42"}))
    c = _client(ctx, fake_groq)
    with pytest.raises(QuotaExceeded) as e:
        _call(c)
    assert 40 <= e.value.retry_after_s <= 43 and e.value.wait_state == "waiting_quota"
    # the next call is refused locally until the retry time (no request sent)
    n = len(fake_groq.calls)
    with pytest.raises(QuotaExceeded):
        _call(c)
    assert len(fake_groq.calls) == n
    r = ctx.db.all("SELECT * FROM api_requests")
    assert r[0]["status"] == "http_429" and r[0]["usage_known"] == 0  # unknown, not 0 tokens


def test_rpd_exhausted_waits_for_reset(ctx, fake_groq):
    c = _client(ctx, fake_groq)
    fake_groq.forced.append((200, {"choices": [{"message": {"content": "{}"}}], "usage": {"prompt_tokens": 1,
                             "completion_tokens": 1, "total_tokens": 2}},
                             {"x-ratelimit-remaining-requests": "0", "x-ratelimit-reset-requests": "3h0m0s"}))
    _call(c)
    with pytest.raises(QuotaExceeded) as e:
        _call(c)
    assert e.value.retry_after_s > 3 * 3600 - 60


@pytest.mark.parametrize("status,body,exc", [
    (401, {"error": {"message": "Invalid API Key"}}, CredentialInvalid),
    (404, {"error": {"message": "The model does not exist", "code": "model_not_found"}}, PermanentError),
    (403, {"error": {"message": "forbidden"}}, PermanentError),
    (500, {"error": {"message": "boom"}}, TransientError),
    (503, {"error": {"message": "unavailable"}}, TransientError),
])
def test_error_classes(ctx, fake_groq, status, body, exc):
    fake_groq.forced.append((status, body, {}))
    with pytest.raises(exc):
        _call(_client(ctx, fake_groq))


def test_network_error_usage_unknown(ctx):
    def boom(req):
        raise httpx.ConnectError("down")
    c = GroqClient(ctx.settings, ctx.db, ctx.log, transport=httpx.MockTransport(boom))
    with pytest.raises(TransientError):
        _call(c)
    r = ctx.db.one("SELECT * FROM api_requests")
    assert r["status"] == "network_error" and r["usage_known"] == 0 and r["prompt_tokens"] is None


def test_missing_key(ctx, fake_groq, monkeypatch):
    drop_key(ctx)   # the connection has no key
    with pytest.raises(CredentialMissing):
        _call(_client(ctx, fake_groq))
    assert fake_groq.calls == []


def test_engine_waiting_credential_then_resume(ctx, engine, fake_groq):
    book = upload(ctx, SAMPLE_EN, target="ko")
    run_until_idle(engine)
    confirm_import(ctx, book["id"])
    run_until_idle(engine)
    from app.processing import s1_preprocess as S1
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],))
    S1.bulk_approve_safe(ctx, b["s1_draft_id"])
    S1.commit_s1(ctx, book["id"])
    drop_key(ctx)   # the connection has no key
    J.ensure_job(ctx, book["id"], None, "S2")
    run_until_idle(engine)
    j = J.job_for(ctx, book["id"])
    assert j["state"] == "waiting_credential" and j["stage"] == "S2"
    assert ctx.db.scalar("SELECT COUNT(*) FROM jobs WHERE state='failed'") == 0
    # key entered again on the screen → recovery clears the wait and work resumes from S2
    set_key(ctx, "groq", GROQ_KEY)
    engine.recover()
    run_until_idle(engine)
    j = J.job_for(ctx, book["id"])
    assert j["stage"] == "S3" and j["waiting_reason"] == "waiting_speaker_review"
    # key never reaches DB or logs (AT-24)
    for table in ("api_requests", "jobs", "app_state", "stage_snapshots"):
        rows = ctx.db.all(f"SELECT * FROM {table}")
        assert GROQ_KEY not in json.dumps(rows, default=str)
    for p in ctx.settings.logs_dir.glob("*.jsonl"):
        assert GROQ_KEY not in p.read_text()


def test_engine_429_waiting_quota_and_other_book_proceeds(ctx, engine, fake_groq):
    b1 = drive_source(ctx, engine, fake_groq)
    assert J.job_for(ctx, b1["id"])["stage"] == "S3"
    # second book: analysis gets 429 → waiting_quota, unrelated book still processed
    book2 = upload(ctx, SAMPLE_EN.replace("Alice", "Carol"), target="ko")
    run_until_idle(engine)
    confirm_import(ctx, book2["id"])
    run_until_idle(engine)
    from app.processing import s1_preprocess as S1
    b2 = ctx.db.one("SELECT * FROM books WHERE id=?", (book2["id"],))
    S1.bulk_approve_safe(ctx, b2["s1_draft_id"])
    S1.commit_s1(ctx, book2["id"])
    fake_groq.forced.append((429, {"error": {"message": "slow down"}}, {"retry-after": "3600"}))
    J.ensure_job(ctx, book2["id"], None, "S2")
    run_until_idle(engine)
    j2 = J.job_for(ctx, book2["id"])
    assert j2["state"] == "waiting_quota" and j2["next_retry_at"] > time.time() + 3000
    ev = [json.loads(l) for l in (ctx.settings.logs_dir / "progress.jsonl").read_text().splitlines()]
    assert any(e["event_type"] == "stage_waiting" and e.get("waiting_reason") == "waiting_quota" for e in ev)
    err = [json.loads(l) for l in (ctx.settings.logs_dir / "errors.jsonl").read_text().splitlines()]
    assert any(e.get("error_code") == "rate_limited" and e.get("error_id") for e in err)


def test_stage_models_are_used_per_purpose(ctx, engine, fake_groq):
    """AT-18/31: each AI purpose calls exactly its own .env model."""
    set_route(ctx, "analysis", ("groq", "openai/gpt-oss-120b"))
    set_route(ctx, "translation", ("groq", "openai/gpt-oss-20b"))
    b = drive_source(ctx, engine, fake_groq)
    from app.processing import s3_review as S3
    for it in ctx.db.all("SELECT * FROM source_review_items WHERE status='pending'"):
        S3.set_annotation(ctx, b["id"], it["segment_id"], {"speaker_id": "narrator", "kind": "narration"})
    S3.commit_s3(ctx, b["id"])
    run_until_idle(engine)
    models = {(c["purpose"], c["model"]) for c in fake_groq.calls}
    assert ("analysis", "openai/gpt-oss-120b") in models
    assert ("translation", "openai/gpt-oss-20b") in models
    assert all(m == "openai/gpt-oss-20b" for p, m in models if p == "translation")
    rows = ctx.db.all("SELECT DISTINCT stage, purpose, model FROM api_requests")
    assert {"stage": "S4", "purpose": "translation", "model": "openai/gpt-oss-20b"} in rows
    snap = ctx.db.one("SELECT * FROM stage_snapshots WHERE stage='S4' AND status='committed'")
    assert snap["model"] == "openai/gpt-oss-20b"


def test_request_budget_caps_tokens_and_sets_reasoning_effort(ctx, fake_groq):
    """Groq free tier (gpt-oss-120b: 8K TPM): prompt + reserved completion stays under GROQ_MAX_REQUEST_TOKENS."""
    from app.providers.base import RequestTooLarge
    c = _client(ctx, fake_groq)
    set_limits(ctx, "groq", max_request_tokens=7000)
    c.chat_json(stage="S4", purpose="translation", model="openai/gpt-oss-120b", book_id="b1", max_tokens=32768,
                messages=[{"role": "system", "content": "x"}, {"role": "user", "content": json.dumps({"segments": []})}])
    body = fake_groq.bodies[-1]
    assert body["max_completion_tokens"] <= 7000 and body["reasoning_effort"] == "low"
    n = len(fake_groq.calls)
    with pytest.raises(RequestTooLarge):
        c.chat_json(stage="S4", purpose="translation", model="openai/gpt-oss-120b", book_id="b1",
                    messages=[{"role": "system", "content": "x"}, {"role": "user", "content": "w " * 40000}])
    assert len(fake_groq.calls) == n  # refused locally, nothing sent
    c.chat_json(stage="S2", purpose="analysis", model="qwen/qwen3-32b", book_id="b1",
                messages=[{"role": "system", "content": "x"}, {"role": "user", "content": json.dumps({"segments": []})}])
    assert "reasoning_effort" not in fake_groq.bodies[-1]  # only for gpt-oss models


def test_http_413_splits_units_instead_of_failing(ctx, engine, fake_groq):
    """Groq 413 (request too large for TPM) → S2 and S4 split their chunks; no job fails."""
    from app.processing import s3_review as S3
    long_text = SAMPLE_EN + "".join(f'\nAlice walked {i} miles today. "Still tired," Alice said to Bob.\n' for i in range(40))
    fake_groq.max_user_chars = 1800
    b = drive_source(ctx, engine, fake_groq, text=long_text)
    assert J.job_for(ctx, b["id"])["stage"] == "S3"
    assert ctx.db.scalar("SELECT COUNT(*) FROM api_requests WHERE stage='S2' AND http_status=413") >= 1
    for it in ctx.db.all("SELECT * FROM source_review_items WHERE status='pending'"):
        S3.set_annotation(ctx, b["id"], it["segment_id"], {"speaker_id": "narrator"})
    S3.commit_s3(ctx, b["id"])
    run_until_idle(engine)
    ed = ctx.db.one("SELECT * FROM editions WHERE book_id=?", (b["id"],))
    assert ed["s5_snapshot_id"], J.job_for(ctx, b["id"], ed["id"])
    assert ctx.db.scalar("SELECT COUNT(*) FROM jobs WHERE state='failed'") == 0
    assert ctx.db.scalar("SELECT COUNT(*) FROM api_requests WHERE stage='S4' AND http_status=413") >= 1
    assert ctx.db.scalar("SELECT COUNT(*) FROM localized_segments WHERE snapshot_id=?", (ed["s5_snapshot_id"],)) == \
        ctx.db.scalar("SELECT COUNT(*) FROM segments WHERE snapshot_id=?", (b["s1_snapshot_id"],))
    chars = {c["name"] for c in S3.characters_with_stats(ctx, b["id"]) if c["role"] == "character" and not c["merged_into"]}
    assert "Alice" in chars and len([n for n in chars if n == "Alice"]) == 1  # split halves did not duplicate Alice
