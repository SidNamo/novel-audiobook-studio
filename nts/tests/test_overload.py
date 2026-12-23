"""TASK-080: provider overload (503 / 529 "Overloaded") handling and tolerant parsing of reasoning-model answers –
fake servers only (no real NVIDIA / Groq / Cloudflare call).

Covered: the two 503 bodies seen on build.nvidia.com (queue max_wait_ms, "temporarily overloaded") → ProviderOverloaded
with code provider_overloaded in the ledger, the model's backoff gate (no request sent while it lasts); backoff +
jitter ranges; adaptive pacing per model (rate halves per overload, one request in flight across clients, interval,
slow recovery back to normal); many overloads in a row never fail the S2 job (no MAX_TRANSIENT_ATTEMPTS, in-place
waits and the queued hand-off with the congestion text on the progress line) and the long-episode notification once;
the same-provider backup model (off: first model only; on: after 3 overloads the next model for the cool-down, then
the first one again; made_by records the backup); Groq / Cloudflare 503 / 529 the same way; the worker-queue error
round trip; tolerant JSON (code fence with text, reasoning tags, reasoning_content, a top-level list as annotations),
the one format re-request with the reminder and the per-model format-error count; settings / worker / usage views.
UI (Playwright) is in tests/test_overload_ui.py."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.processing import chunkplan as CP
from app.processing import usage as U
from app.processing.waits import wait_info
from app.providers import base as B
from app.providers import llm_queue as LQ
from app.providers import overload as OV
from app.providers.analysis.groq_analysis import normalize_shape
from app.providers.chat_client import FORMAT_REMINDER, extract_json
from app.providers.cloudflare_client import CloudflareClient
from app.providers.groq_client import GroqClient
from app.providers.nvidia_client import NvidiaClient
from app.providers.text_router import RoutedChatClient
from app.scheduler.engine import MAX_TRANSIENT_ATTEMPTS, Engine, Providers
from tests.conftest import ensure_conn, run_until_idle, set_limits, upload, use_route
from tests.fakes import FakeQwenRuntime
from tests.fakes_nvidia import NV_KEY, NV_MODEL, NV_MODEL2, FakeNvidia
from tests.test_nvidia import _long_text, _s2_draft

H = {"X-NTS-Client": "1"}
Q_WAIT = {"message": 'router policy class "default" queue max_wait_ms limit reached (current=15001, limit=15000)',
          "type": "Overloaded", "code": 503,
          "details": {"policy_class": "default", "limit_kind": "max_wait_ms", "current": 15001, "limit": 15000}}
BUSY = {"message": "Service temporarily overloaded", "type": "Overloaded", "code": 503}


def _nv(s, models=None):
    """TASK-092: the `nvidia` connection (NV_KEY) in the DB; the analysis route = nvidia with `models` ("a,b" = model
    + same-connection backup)."""
    ensure_conn(s, "nvidia", key=NV_KEY)
    use_route(s, "analysis", ("nvidia",), models={"nvidia": models} if models else None)


@pytest.fixture
def fake_nv():
    return FakeNvidia()


@pytest.fixture
def nv_engine(ctx, fake_groq, fake_nv, clock):
    p = Providers(ctx, groq_transport=fake_groq.transport(), nvidia_transport=fake_nv.transport(),
                  qwen_runtime=FakeQwenRuntime(ctx.settings, ctx.log))
    for name in ("groq", "nvidia"):
        p.client(name).now, p.client(name).sleep = clock.now, clock.sleep
    yield Engine(ctx, role="all", worker_id="test-worker", providers=p)


def _client(ctx, fake, clock, cls=NvidiaClient):
    c = cls(ctx.settings, ctx.db, ctx.log, transport=fake.transport())
    c.now, c.sleep = clock.now, clock.sleep
    return c


def _call(c, model=NV_MODEL, unit_id=None, **kw):
    return c.chat_json(stage="S2", purpose="analysis", model=model, book_id="b1", unit_id=unit_id, snapshot_id=None,
                       messages=[{"role": "system", "content": "You annotate a novel. Return JSON."},
                                 {"role": "user", "content": json.dumps({"character_registry": [], "segments": []})}],
                       max_tokens=2048, **kw)


# =================================================================== detection, backoff, adaptive pacing
def test_both_503_bodies_are_overload_and_gate_the_model(ctx, fake_nv, clock):
    _nv(ctx.settings)
    c = _client(ctx, fake_nv, clock)
    for i, body in enumerate((Q_WAIT, BUSY), start=1):
        fake_nv.forced.append((503, body, None))
        with pytest.raises(B.ProviderOverloaded) as e:
            _call(c)
        o = e.value
        assert isinstance(o, B.TransientError) and o.code == "provider_overloaded" and o.sent and o.streak == i
        assert "NVIDIA 혼잡(deepseek-v4.1-flash) – 5초 뒤 다시 시도" in str(o) and f"연속 {i}번째" in str(o), str(o)
        sent = len(fake_nv.calls)
        with pytest.raises(B.ProviderOverloaded) as g:          # still in the backoff: nothing is sent
            _call(c)
        assert not g.value.sent and g.value.why == "retry_interval" and len(fake_nv.calls) == sent
        clock.sleep(g.value.retry_after_s + 0.1)
    rows = ctx.db.all("SELECT http_status, error_code FROM api_requests ORDER BY started_at")
    assert [(r["http_status"], r["error_code"]) for r in rows] == [(503, "provider_overloaded")] * 2
    assert OV.is_overload(503, None, "") and OV.is_overload(529, None, "")
    assert OV.is_overload(500, {"error": {"type": "overloaded_error"}}, "") and OV.is_overload(502, None, "Overloaded")
    assert not OV.is_overload(500, {"detail": "upstream"}, "upstream") and not OV.is_overload(429, None, "overloaded")
    # a plain 500 stays an ordinary transient error (counted towards MAX_TRANSIENT_ATTEMPTS as before)
    OV.clear(ctx.db)
    fake_nv.forced.append((500, {"detail": "upstream"}, None))
    with pytest.raises(B.TransientError) as t:
        _call(c)
    assert not isinstance(t.value, B.ProviderOverloaded)


def test_fixed_retry_interval_no_growth_and_retry_after(ctx):
    s = ctx.settings
    assert s.text_overload_retry_s == 5.0 and s.text_overload_inplace_max_s == 0.0
    t = 1000.0
    for k in range(1, 40):                                    # never grows, however long the streak
        st = OV.record_overload(ctx.db, ctx.log, s, "nvidia", "moonshotai/kimi-k3.1-pro", t + k * 5, "x")
        assert st["wait_s"] == 5.0 and st["next_at"] == t + k * 5 + 5 and st["streak"] == k
        assert "rate" not in st and "inflight" not in st      # no AIMD slow-down (product decision)
    txt = OV.status_text("nvidia", "moonshotai/kimi-k3.1-pro", {**st, "first_at": t + 39 * 5 - 15 * 60 - 1},
                         t + 39 * 5)
    assert txt == "NVIDIA 혼잡(kimi-k3.1-pro) – 5초 뒤 다시 시도(연속 39번째, 15분째)", txt
    st = OV.record_overload(ctx.db, ctx.log, s, "nvidia", "m", 2000.0, "x", retry_after=12)
    assert st["wait_s"] == 12 and st["next_at"] == 2012.0          # Retry-After wins when sent
    OV.record_success(ctx.db, s, "nvidia", "m", 2020.0)
    assert OV.get(ctx.db, "nvidia", "m") is None


def test_overload_rejections_not_in_daily_cap_but_in_minute_window(ctx, fake_nv, clock):
    s = ctx.settings
    _nv(s)
    c = _client(ctx, fake_nv, clock)
    for _ in range(3):
        fake_nv.forced.append((503, BUSY, None))
        with pytest.raises(B.ProviderOverloaded):
            _call(c)
        clock.sleep(5.1)
    d = c.requests_last_day()
    assert d["requests"] == 0 and d["overload_rejected"] == 3
    set_limits(s, "nvidia", rpm_limit=3)                       # but they count for the per-minute pacing
    with pytest.raises(B.QuotaExceeded) as q:
        _call(c)
    assert q.value.scope == "local_rpm"
    lim = next(x for x in TestClient(app).get("/api/usage").json()["limits"] if x["provider"] == "nvidia")
    assert lim["requests_24h"] == 0 and lim["overload_rejected_24h"] == 3


def test_long_overload_notifies_once_and_keeps_waiting(ctx):
    s = ctx.settings
    t = 50_000.0
    for i in range(30):                                       # every 5 minutes for 2.5 hours
        OV.record_overload(ctx.db, ctx.log, s, "nvidia", NV_MODEL, t + i * 300, "busy")
    rows = ctx.db.all("SELECT * FROM notifications WHERE dedupe_key LIKE 'overload:%'")
    assert len(rows) == 1 and "혼잡이 60분째" in rows[0]["title"] and "실패로 넘어가지 않고" in rows[0]["message"]
    OV.record_success(ctx.db, s, "nvidia", NV_MODEL, t + 9000)
    for i in range(14):                                       # a new episode notifies again (once)
        OV.record_overload(ctx.db, ctx.log, s, "nvidia", NV_MODEL, t + 10_000 + i * 300, "busy")
    assert ctx.db.scalar("SELECT COUNT(*) FROM notifications WHERE dedupe_key LIKE 'overload:%'") == 2


# =================================================================== engine: overload never fails the job
def _s2_job(ctx, book_id):
    return ctx.db.one("SELECT * FROM jobs WHERE book_id=? AND scope_type='book'", (book_id,))


def test_many_overloads_never_fail_s2_and_show_congestion(ctx, nv_engine, fake_groq, fake_nv, clock):
    s = ctx.settings
    s.analysis_chunk_chars = 600
    _nv(s)
    book = upload(ctx, _long_text(3, 8), auto_speakers=True)
    # S0 / S1 (Groq) run; the first NVIDIA analysis call meets a long overload episode
    for i in range(MAX_TRANSIENT_ATTEMPTS * 2 + 2):
        fake_nv.forced.append((503, Q_WAIT if i % 2 else BUSY, None))
    states, waits = set(), []
    s.text_overload_inplace_max_s = 30                       # a few in-place waits, then the job itself waits
    for _ in range(60):
        run_until_idle(nv_engine)
        j = _s2_job(ctx, book["id"])
        states.add(j["state"])
        if j["state"] == "queued" and j["wait_scope"] == "overloaded":
            w = wait_info(j)
            waits.append(w)
            assert w and w["scope"] == "overloaded" and "NVIDIA 혼잡(deepseek-v4.1-flash)" in w["label"] and "연속" in w["label"], w
            assert j["attempts"] in (0, None), j            # never counted towards MAX_TRANSIENT_ATTEMPTS
            st = OV.get(ctx.db, "nvidia", NV_MODEL)
            clock.sleep(max(1.0, st["next_at"] - clock.now() + 1))
            with ctx.db.tx():
                ctx.db.execute("UPDATE jobs SET next_retry_at=NULL WHERE id=?", (j["id"],))
            continue
        if not fake_nv.forced:
            break
    assert "failed" not in states and waits, states
    assert not fake_nv.forced                                  # every overload answer was consumed
    over = ctx.db.scalar("SELECT COUNT(*) FROM api_requests WHERE provider='nvidia' AND "
                         "error_code='provider_overloaded'")
    assert over == MAX_TRANSIENT_ATTEMPTS * 2 + 2
    run_until_idle(nv_engine)
    d, b = _s2_draft(ctx, book["id"])
    final = ctx.db.one("SELECT * FROM stage_snapshots WHERE id=?", (b["s2_snapshot_id"] or "",)) or d
    c = CP.counts(ctx, final["id"])
    assert c["done"] == c["total"] and c["failed"] == 0, c
    assert _s2_job(ctx, book["id"])["state"] != "failed"
    # the in-place wait (job stays running) was used too: the overload scope reached the job as pace_until
    assert any(sl > 0 for sl in clock.slept)
    # usage screen: overloads per model
    d = TestClient(app).get("/api/usage?period=today&group=model").json()
    row = next(r for r in d["text"] if NV_MODEL in r["key"])
    assert row["overloaded"] == over and any(o["model"] == NV_MODEL and o["count"] == over for o in d["overloads"])


def test_overload_does_not_repeat_finished_chunks(ctx, nv_engine, fake_groq, fake_nv, clock):
    s = ctx.settings
    s.analysis_chunk_chars = 600
    _nv(s)
    s.text_overload_inplace_max_s = 1                          # hand every overload to the job
    book = upload(ctx, _long_text(3, 8), auto_speakers=True)
    seen = {"n": 0}

    def burst(body):                                           # the 4th analysis call meets three 503s in a row
        seen["n"] += 1
        if seen["n"] == 4:
            fake_nv.forced.extend([(503, BUSY, None)] * 3)
    fake_nv.on_call = burst
    queued = 0
    for _ in range(200):
        run_until_idle(nv_engine)
        j = _s2_job(ctx, book["id"])
        if j["state"] == "queued" and j["wait_scope"] == "overloaded":
            queued += 1
            st = OV.get(ctx.db, "nvidia", NV_MODEL) or {}
            clock.sleep(max(5.0, (st.get("next_at") or 0) - clock.now() + 1))
            with ctx.db.tx():
                ctx.db.execute("UPDATE jobs SET next_retry_at=NULL WHERE id=?", (j["id"],))
            continue
        break
    assert queued >= 3 and not fake_nv.forced and j["state"] != "failed"
    assert ctx.db.scalar("SELECT COUNT(*) FROM api_requests WHERE error_code='provider_overloaded'") == 3
    first = ctx.db.scalar("SELECT MIN(started_at) FROM api_requests WHERE error_code='provider_overloaded'")
    before = {r["unit_id"] for r in ctx.db.all("SELECT unit_id FROM api_requests WHERE provider='nvidia' AND "
                                               "status='ok' AND started_at<?", (first,))}
    after = {r["unit_id"] for r in ctx.db.all("SELECT unit_id FROM api_requests WHERE provider='nvidia' AND "
                                              "status='ok' AND started_at>?", (first,))}
    assert len(before) == 3 and after and not (before & after), (before, after)   # finished chunks not asked again
    d, b = _s2_draft(ctx, book["id"])
    final = ctx.db.one("SELECT * FROM stage_snapshots WHERE id=?", (b["s2_snapshot_id"] or "",)) or d
    c = CP.counts(ctx, final["id"])
    assert c["done"] == c["total"] and c["failed"] == 0, c


# =================================================================== same-provider backup model
def _router(ctx, client):
    return RoutedChatClient(ctx, "analysis", lambda p: client)


def _rcall(r, unit_id=None):
    return r.chat_json(stage="S2", purpose="analysis", model="ignored", book_id="b1", unit_id=unit_id,
                       snapshot_id=None, max_tokens=2048,
                       messages=[{"role": "system", "content": "You annotate a novel. Return JSON."},
                                 {"role": "user", "content": json.dumps({"character_registry": [], "segments": []})}])


def _three_overloads(r, fake_nv, clock):
    for _ in range(3):
        fake_nv.forced.append((503, BUSY, None))
        with pytest.raises(B.ProviderOverloaded):
            _rcall(r)
        st = OV.get(r._ctx.db, "nvidia", NV_MODEL)
        clock.sleep(st["next_at"] - clock.now() + 0.5)


def test_backup_model_off_by_default(ctx, fake_nv, clock):
    _nv(ctx.settings, models=f"{NV_MODEL},{NV_MODEL2}")
    assert ctx.settings.text_model("analysis", "nvidia") == NV_MODEL
    assert ctx.settings.text_models("analysis", "nvidia") == [NV_MODEL, NV_MODEL2]
    r = _router(ctx, _client(ctx, fake_nv, clock))
    _three_overloads(r, fake_nv, clock)
    assert r.model_for("nvidia") == NV_MODEL
    _rcall(r, unit_id="u1")
    assert {c["model"] for c in fake_nv.calls} == {NV_MODEL}


def test_backup_model_on_switches_then_returns(ctx, fake_nv, clock):
    s = ctx.settings
    _nv(s, models=f"{NV_MODEL},{NV_MODEL2}")
    api = TestClient(app)
    view = api.post("/api/text-ai/fallback", json={"enabled": True}, headers=H).json()
    assert view["fallback"]["enabled"] is True and view["fallback"]["after"] == 3
    r = _router(ctx, _client(ctx, fake_nv, clock))
    fake_nv.forced.append((503, BUSY, None))
    with pytest.raises(B.ProviderOverloaded):
        _rcall(r)
    assert r.model_for("nvidia") == NV_MODEL                   # one overload: not yet
    clock.sleep(OV.get(ctx.db, "nvidia", NV_MODEL)["next_at"] - clock.now() + 0.5)
    fake_nv.forced.extend([(503, BUSY, None)] * 2)
    for _ in range(2):
        with pytest.raises(B.ProviderOverloaded):
            _rcall(r)
        clock.sleep(OV.get(ctx.db, "nvidia", NV_MODEL)["next_at"] - clock.now() + 0.5)
    assert r.model_for("nvidia") == NV_MODEL2
    _rcall(r, unit_id="u2")
    assert fake_nv.calls[-1]["model"] == NV_MODEL2
    assert r.last_route == ("nvidia", NV_MODEL2)
    row = next(x for x in api.get("/api/text-ai/models").json()["purposes"] if x["purpose"] == "analysis")["providers"][0]
    assert row["models"] == [NV_MODEL, NV_MODEL2] and row["model"] == NV_MODEL2
    assert row["model_states"][0]["overload"]["cool_left_s"] > 0
    clock.sleep(s.text_model_fallback_cooldown_s + 1)          # the cool-down ends: the first model again
    assert r.model_for("nvidia") == NV_MODEL
    _rcall(r, unit_id="u3")
    assert fake_nv.calls[-1]["model"] == NV_MODEL
    api.post("/api/text-ai/fallback", json={"enabled": False}, headers=H)
    assert not OV.fallback_enabled(ctx.db, s)


def test_backup_model_in_s2_is_recorded_in_made_by(ctx, nv_engine, fake_groq, fake_nv, clock):
    s = ctx.settings
    s.analysis_chunk_chars = 600
    _nv(s, models=f"{NV_MODEL},{NV_MODEL2}")
    OV.set_fallback(ctx.db, True)
    book = upload(ctx, _long_text(3, 8), auto_speakers=True)
    hits = {"n": 0}

    def overloaded_first_model(body):          # the first model is overloaded for the first three tries
        if body["model"] == NV_MODEL and hits["n"] < 3:
            hits["n"] += 1
            fake_nv.forced.append((503, Q_WAIT, None))
    fake_nv.on_call = overloaded_first_model
    run_until_idle(nv_engine)
    d, b = _s2_draft(ctx, book["id"])
    final = ctx.db.one("SELECT * FROM stage_snapshots WHERE id=?", (b["s2_snapshot_id"] or "",)) or d
    made = {(m["provider"], m["model"]) for m in CP.made_by_summary(ctx, final["id"])}
    assert ("nvidia", NV_MODEL2) in made, made
    assert hits["n"] == 3 and _s2_job(ctx, book["id"])["state"] != "failed"


# =================================================================== Groq / Cloudflare, worker queue
def test_groq_and_cloudflare_overload_same_handling(ctx, fake_groq, clock):
    from tests.fakes import FakeCloudflare
    from tests.test_cloudflare import CF_120B, _cf_settings
    g = _client(ctx, fake_groq, clock, GroqClient)
    fake_groq.forced.append((529, {"error": {"message": "Overloaded", "type": "overloaded_error"}}, {}))
    with pytest.raises(B.ProviderOverloaded) as e:
        g.chat_json(stage="S2", purpose="analysis", model="openai/gpt-oss-120b", book_id="b1",
                    messages=[{"role": "system", "content": "You annotate a novel"},
                              {"role": "user", "content": json.dumps({"character_registry": [], "segments": []})}])
    assert e.value.provider == "groq" and "Groq 혼잡" in str(e.value)
    fake_cf = FakeCloudflare()
    _cf_settings(ctx.settings)
    cf = _client(ctx, fake_cf, clock, CloudflareClient)
    fake_cf.forced.append((503, {"success": False, "errors": [{"code": 3040, "message": "Server is overloaded"}]}, {}))
    with pytest.raises(B.ProviderOverloaded) as e2:
        _call(cf, model=CF_120B)
    assert e2.value.provider == "cloudflare" and OV.get(ctx.db, "cloudflare", CF_120B)["streak"] == 1
    assert {r["error_code"] for r in ctx.db.all("SELECT error_code FROM api_requests")} == {"provider_overloaded"}


def test_worker_queue_round_trip_keeps_overload_and_format_flags():
    o = B.ProviderOverloaded("NVIDIA 혼잡(모델 m) – 40초 뒤 다시 시도(연속 2번째)", 40, provider="nvidia", model="m",
                             streak=2, sent=False, why="backoff")
    r = LQ.rebuild_error(json.loads(json.dumps(LQ.error_dict(o))))
    assert isinstance(r, B.ProviderOverloaded) and (r.provider, r.model, r.streak, r.sent, r.why, r.retry_after_s) == \
        ("nvidia", "m", 2, False, "backoff", 40)
    v = LQ.rebuild_error(LQ.error_dict(B.ValidationFailed("x", format_error=True)))
    assert isinstance(v, B.ValidationFailed) and v.format_error


def test_engine_queues_overload_without_counting_attempts(ctx, nv_engine):
    from app.scheduler import jobs as J
    book = upload(ctx, "Chapter 1\nHello.\n")
    j = _s2_job(ctx, book["id"])
    with ctx.db.tx():
        ctx.db.update("jobs", {"id": j["id"]}, {"attempts": MAX_TRANSIENT_ATTEMPTS - 1})
    j = _s2_job(ctx, book["id"])
    for _ in range(MAX_TRANSIENT_ATTEMPTS + 3):
        nv_engine._provider_error(j, B.ProviderOverloaded("NVIDIA 혼잡(모델 m) – 20초 뒤 다시 시도(연속 1번째)", 20,
                                                          provider="nvidia", model="m", streak=1))
        j = _s2_job(ctx, book["id"])
        assert j["state"] == "queued" and j["attempts"] == MAX_TRANSIENT_ATTEMPTS - 1 and j["wait_scope"] == "overloaded"
    w = wait_info(j)
    assert w["mode"] == "waiting" and w["label"] == "NVIDIA 혼잡(모델 m) – 다시 시도(연속 1번째)" and 0 < w["seconds"] <= 20
    J.set_state(ctx, j["id"], "paused")
    assert wait_info(_s2_job(ctx, book["id"])) is None


# =================================================================== tolerant JSON, format re-request
def test_extract_json_tolerates_reasoning_and_chatter():
    ok = {"annotations": [{"segment_id": "s1"}]}
    js = json.dumps(ok)
    assert extract_json(js) == ok
    assert extract_json(f"Here is the analysis:\n```json\n{js}\n```\nHope this helps!") == ok
    assert extract_json(f"<think>maybe {{\"a\": 1}} or not</think>\n{js}") == ok
    assert extract_json(f"<reasoning>steps…</reasoning>Sure. {js} Done.") == ok
    assert extract_json(f"thinking without the opening tag</think>{js}") == ok
    assert extract_json(f"<think>never closed, the JSON follows {js}") == ok
    assert extract_json(f'Note {{"x": 1}} then the answer {js} – end') == ok          # the larger object wins
    assert extract_json('[{"segment_id": "s1"}]') == [{"segment_id": "s1"}]
    for bad in ("I cannot do that.", '{"annotations": [', "<think>only thoughts</think>"):
        with pytest.raises(B.ValidationFailed) as e:
            extract_json(bad)
        assert e.value.format_error


def test_normalize_shape_safe_repairs_only():
    a = [{"segment_id": "s1", "kind": "narration"}]
    assert normalize_shape(a) == {"annotations": a}
    assert normalize_shape({"result": {"annotations": a, "new_characters": []}}) == {"annotations": a,
                                                                                    "new_characters": []}
    assert normalize_shape({"segments": a, "new_characters": [1]}) == {"new_characters": [1], "annotations": a}
    amb = {"x": a, "y": a}
    assert normalize_shape(amb) is amb                       # two candidate lists: not guessed
    assert normalize_shape([1, 2]) == [1, 2] and normalize_shape({"foo": "bar"}) == {"foo": "bar"}


def test_reasoning_content_field_is_read(ctx, fake_nv, clock):
    _nv(ctx.settings)
    c = _client(ctx, fake_nv, clock)
    fake_nv.forced.append((200, {"choices": [{"message": {"content": None, "reasoning_content":
                                                          'Let me see… final: {"ok": true}'},
                                              "finish_reason": "stop"}],
                                 "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10}}, None))
    data, _info = _call(c)
    assert data == {"ok": True}


def test_format_rerequest_once_with_reminder_and_counts(ctx, fake_nv, clock):
    _nv(ctx.settings)
    c = _client(ctx, fake_nv, clock)
    seen = []
    fake_nv.on_call = lambda body: seen.append(body["messages"])
    answers = iter(["Sure! The speakers are Alice and Bob.", '{"annotations": []}'])
    fake_nv.content_fn = lambda purpose, user: next(answers)
    with pytest.raises(B.ValidationFailed) as e:
        _call(c, unit_id="u1")
    assert e.value.format_error and FORMAT_REMINDER not in json.dumps(seen[0], ensure_ascii=False)
    data, _ = _call(c, unit_id="u1")                          # the one re-send, with the short format reminder
    assert data == {"annotations": []} and seen[1][-1] == {"role": "user", "content": FORMAT_REMINDER}
    _call(c, unit_id="u1")                                    # answered from the store: no third request
    assert len(seen) == 2
    assert U.format_stats(ctx.db, "nvidia", NV_MODEL) == {"errors": 1, "of": 2}
    row = next(x for x in TestClient(app).get("/api/text-ai/models").json()["purposes"]
               if x["purpose"] == "analysis")["providers"][0]
    assert row["model_states"][0]["format"] == {"errors": 1, "of": 2}
    d = TestClient(app).get("/api/usage?period=today&group=model").json()
    assert next(r for r in d["text"] if NV_MODEL in r["key"])["format_errors"] == 1


def test_s2_analysis_answer_as_top_level_list_is_accepted(ctx, nv_engine, fake_groq, fake_nv):
    s = ctx.settings
    _nv(s)
    book = upload(ctx, _long_text(1, 3), auto_speakers=True)
    orig = fake_nv._analysis

    def as_list(user, system):
        return json.dumps(json.loads(orig(user, system))["annotations"])
    fake_nv.content_fn = lambda purpose, user: as_list(user, "") if purpose == "analysis" else None
    run_until_idle(nv_engine)
    d, b = _s2_draft(ctx, book["id"])
    final = ctx.db.one("SELECT * FROM stage_snapshots WHERE id=?", (b["s2_snapshot_id"] or "",)) or d
    c = CP.counts(ctx, final["id"])
    assert c["done"] == c["total"] and c["failed"] == 0, c
    assert ctx.db.scalar("SELECT COUNT(*) FROM api_requests WHERE error_code='format_invalid'") == 0


# =================================================================== views
def test_worker_card_and_settings_show_congestion(ctx, fake_nv, clock):
    from app.api import workers_view as WV
    s = ctx.settings
    _nv(s, models=f"{NV_MODEL},{NV_MODEL2}")
    import time as _t
    OV.record_overload(ctx.db, ctx.log, s, "nvidia", NV_MODEL, _t.time(), "busy")
    rows = WV._overload(ctx, "nvidia")
    assert rows and rows[0]["model"] == NV_MODEL and rows[0]["streak"] == 1 and rows[0]["retry_s"] == 5.0
    assert rows[0]["next_in_s"] > 0 and "NVIDIA 혼잡(deepseek-v4.1-flash)" in rows[0]["text"]
    v = TestClient(app).get("/api/text-ai/models").json()
    assert v["overload"][0]["model"] == NV_MODEL and v["fallback"]["enabled"] is False
    row = next(x for x in v["purposes"] if x["purpose"] == "analysis")["providers"][0]
    assert row["list_value"] == f"{NV_MODEL},{NV_MODEL2}" and row["model_states"][0]["overload"]["streak"] == 1
    # the model list can be saved from the screen ("a, b" normalised)
    r = TestClient(app).post("/api/text-ai/models", json={"provider": "nvidia", "purpose": "analysis",
                                                          "model": f"{NV_MODEL2}, {NV_MODEL}"}, headers=H)
    assert r.status_code == 200 and s.text_models("analysis", "nvidia") == [NV_MODEL2, NV_MODEL]
    assert TestClient(app).post("/api/text-ai/overload/clear", json={"provider": "nvidia"}, headers=H).status_code == 200
    assert OV.view(ctx.db, s) == []


# =================================================================== reasoning models: cut answers, budget, thinking
def test_content_none_with_length_is_a_cut_answer_not_a_shape_error(ctx, fake_nv, clock):
    _nv(ctx.settings)
    c = _client(ctx, fake_nv, clock)
    fake_nv.forced.append((200, {"choices": [{"message": {"content": None, "reasoning_content": "x" * 900},
                                              "finish_reason": "length"}],
                                 "usage": {"prompt_tokens": 10017, "completion_tokens": 5978, "total_tokens": 15995,
                                           "completion_tokens_details": {"reasoning_tokens": 5978}}}, None))
    with pytest.raises(B.OutputTruncated):
        _call(c, unit_id="cut1")
    r = ctx.db.one("SELECT status FROM groq_responses")
    assert r["status"] == "truncated"                          # never re-sent as is: the caller splits
    with pytest.raises(B.OutputTruncated):                     # the stored cut answer → split again, no new call
        _call(c, unit_id="cut1")
    assert len(fake_nv.calls) == 1
    import pathlib
    logs = (pathlib.Path(ctx.settings.logs_dir) / "app.jsonl").read_text(encoding="utf-8")
    line = next(json.loads(x) for x in logs.splitlines() if '"nvidia_request"' in x)
    assert line["usage"]["reasoning_tokens"] == 5978 and line["reasoning_chars"] == 900 and line["finish_reason"] == "length"


def test_reasoning_reserve_and_thinking_switch(ctx, fake_nv, clock):
    s = ctx.settings
    _nv(s)
    c = _client(ctx, fake_nv, clock)
    assert c.s.nvidia_max_request_tokens == 32000 and c.s.nvidia_reasoning_reserve_tokens == 8000   # kind defaults
    _call(c, unit_id="r1")                                     # asks 2048 for the answer + 8000 for thinking
    assert fake_nv.bodies[-1]["max_tokens"] == 2048 + 8000 and "chat_template_kwargs" not in fake_nv.bodies[-1]
    msgs = [{"role": "user", "content": "x" * 3500}]
    from app.providers.chat_client import estimate_tokens
    assert c.completion_room(msgs, 10 ** 9, NV_MODEL) == 32000 - 8000 - estimate_tokens("x" * 3500)
    set_limits(s, "nvidia", thinking="off")                    # no reserve; ask the model not to think
    _call(c, unit_id="r2")
    assert fake_nv.bodies[-1]["max_tokens"] == 2048
    assert fake_nv.bodies[-1]["chat_template_kwargs"] == {"thinking": False, "enable_thinking": False}
    fake_nv.forced.append((400, {"error": {"message": "chat_template_kwargs: unexpected keyword 'thinking'"}}, None))
    _call(c, unit_id="r3")                                     # rejected → once more without it
    assert "chat_template_kwargs" not in fake_nv.bodies[-1] and fake_nv.bodies[-2].get("chat_template_kwargs")


def test_s2_chunk_with_repeated_format_errors_is_split(ctx, nv_engine, fake_groq, fake_nv):
    s = ctx.settings
    s.analysis_chunk_chars = 600
    _nv(s)
    book = upload(ctx, _long_text(2, 6), auto_speakers=True)

    def chatty_on_big_requests(purpose, user):     # a request with more than 3 segments always breaks the format
        if purpose == "analysis" and len(user.get("segments") or []) > 3:
            return "Sure! Here are the speakers: Alice, then Bob."
        return None
    fake_nv.content_fn = chatty_on_big_requests
    run_until_idle(nv_engine)
    d, b = _s2_draft(ctx, book["id"])
    final = ctx.db.one("SELECT * FROM stage_snapshots WHERE id=?", (b["s2_snapshot_id"] or "",)) or d
    c = CP.counts(ctx, final["id"])
    assert c["done"] == c["total"] and c["failed"] == 0, c
    import pathlib
    logs = (pathlib.Path(s.logs_dir) / "app.jsonl").read_text(encoding="utf-8")
    assert '"reason": "format_error"' in logs
    assert ctx.db.scalar("SELECT COUNT(*) FROM api_requests WHERE error_code='format_invalid'") >= 2
