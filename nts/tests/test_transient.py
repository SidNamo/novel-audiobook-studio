"""TASK-084: transient text-AI errors (network error, ReadTimeout, 408, 5xx) are retried without a limit at a fixed
interval and never fail the job – fake servers only (no real NVIDIA / Groq / Cloudflare call).

Covered: 12 ReadTimeouts in a row on S2 → never failed, every wait the same 15 s, attempts not counted, progress text;
the same call timing out 3 times → the S2 chunk is split (reason response_timeout) and every chunk completes; the
router's in-place retry (fixed interval, a non-timeout error resets the timeout count, single-unit / non-splittable
calls are never split, no wait hook → the error goes to the caller as before); the 60-minute notification once per
episode; the engine hand-off path (queued + wait_scope transient, no attempts, fixed interval, wait label);
unchanged paths: 401 → waiting_credential, 404 → model unusable, format errors and TTS transient errors keep their
limit, unexpected program exceptions keep MAX_UNEXPECTED_ATTEMPTS; a job that already failed on a transient error
shows the [▶ 진행] hint and resumes from its checkpoint. UI (Playwright) is in tests/test_transient_ui.py."""
from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from app.api import services
from app.api.main import app
from app.processing import chunkplan as CP
from app.processing.waits import transient_failure, wait_info
from app.providers import base as B
from app.providers import text_router as TRT
from app.providers import transient as TR
from app.scheduler import jobs as J
from app.scheduler.engine import MAX_TRANSIENT_ATTEMPTS, MAX_UNEXPECTED_ATTEMPTS
from tests.conftest import run_until_idle, upload
from tests.fakes_nvidia import NV_MODEL, FakeNvidia
from tests.test_nvidia import _long_text, _s2_draft
from tests.test_overload import _call, _client, _nv, _s2_job, nv_engine  # noqa: F401  (fixture)

H = {"X-NTS-Client": "1"}


@pytest.fixture
def fake_nv():
    return FakeNvidia()


def _log(ctx, name):
    import json
    p = ctx.settings.logs_dir / f"{name}.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def _timeouts_on_analysis(fake_nv, n: int, exc=httpx.ReadTimeout):
    """The first `n` S2 analysis calls get no answer in time (httpx ReadTimeout, as NVIDIA_TIMEOUT_S on the server)."""
    import json
    left = {"n": n, "seen": 0, "segments": []}

    def on_call(body):
        if fake_nv.purpose(body["messages"][0]["content"]) != "analysis":
            return
        left["seen"] += 1
        if left["n"] > 0:
            left["n"] -= 1
            left["segments"].append(len(json.loads(body["messages"][1]["content"]).get("segments") or []))
            raise exc("timed out")
    fake_nv.on_call = on_call
    return left


def _record_waits(monkeypatch):
    waits = []
    real = TR.record

    def rec(*a, **kw):
        st = real(*a, **kw)
        waits.append((st["streak"], st["wait_s"], st["kind"]))
        return st
    monkeypatch.setattr(TR, "record", rec)
    return waits


def _final_counts(ctx, book_id):
    d, b = _s2_draft(ctx, book_id)
    final = ctx.db.one("SELECT * FROM stage_snapshots WHERE id=?", (b["s2_snapshot_id"] or "",)) or d
    return CP.counts(ctx, final["id"])


# =================================================================== S2 end to end (engine + router + fake NVIDIA)
def test_many_read_timeouts_never_fail_s2_and_keep_a_fixed_interval(ctx, nv_engine, fake_nv, clock, monkeypatch):
    s = ctx.settings
    s.analysis_chunk_chars = 600
    s.text_timeout_split_after = 0                              # this test: no split, only the endless retry
    _nv(s)
    waits = _record_waits(monkeypatch)
    seen_detail = []
    book = upload(ctx, _long_text(3, 8), auto_speakers=True)
    left = _timeouts_on_analysis(fake_nv, MAX_TRANSIENT_ATTEMPTS * 2)     # 12 in a row (old rule: failed at 6)
    real_on_call = fake_nv.on_call

    def on_call(body):
        if left["seen"] == 7 and fake_nv.purpose(body["messages"][0]["content"]) == "analysis":
            seen_detail.append(_s2_job(ctx, book["id"]))
        real_on_call(body)
    fake_nv.on_call = on_call
    run_until_idle(nv_engine)
    j = _s2_job(ctx, book["id"])
    assert j["state"] != "failed" and left["n"] == 0, j
    assert len(waits) == 12 and {w[1] for w in waits} == {15.0} and [w[0] for w in waits] == list(range(1, 13))
    assert {w[2] for w in waits} == {"timeout"}
    net = ctx.db.scalar("SELECT COUNT(*) FROM api_requests WHERE provider='nvidia' AND status='network_error'")
    assert net == 12
    # the progress line showed the text while it waited (the 8th call sees the 7th wait's text)
    row = seen_detail[0]
    assert row["state"] == "running" and (row["attempts"] or 0) == 0, row
    assert "일시 오류(NVIDIA 응답 시간 초과) – 15초 뒤 다시 시도(연속 7번째, 1분째)" in row["detail"], row["detail"]
    c = _final_counts(ctx, book["id"])
    assert c["done"] == c["total"] and c["failed"] == 0, c
    assert TR.get(ctx.db, "nvidia", NV_MODEL) is None             # the first 200 answer ended the episode
    assert not [e for e in _log(ctx, "app") if e.get("event_type") == "text_timeout_split"]


def test_same_chunk_timing_out_three_times_is_split(ctx, nv_engine, fake_nv, clock):
    s = ctx.settings
    s.analysis_chunk_chars = 600
    _nv(s)
    book = upload(ctx, _long_text(3, 8), auto_speakers=True)
    left = _timeouts_on_analysis(fake_nv, 3)
    run_until_idle(nv_engine)
    assert _s2_job(ctx, book["id"])["state"] != "failed"
    app_log = _log(ctx, "app")
    sp = [e for e in app_log if e.get("event_type") == "text_timeout_split"]
    assert len(sp) == 1 and sp[0]["timeouts"] == 3 and sp[0]["n_units"] > 1, sp
    assert any(e.get("event_type") == "s2_request_split" and e.get("reason") == "response_timeout" for e in app_log)
    c = _final_counts(ctx, book["id"])
    assert c["done"] == c["total"] and c["failed"] == 0, c
    # the same whole chunk timed out 3 times, then its halves were asked (smaller requests)
    n = left["segments"]
    assert len(n) == 3 and len(set(n)) == 1 and n[0] > 1, n
    halves = [x for x in fake_nv.calls if x["purpose"] == "analysis"][:2]
    assert len(halves) == 2 and all(0 < len(h["user"]["segments"]) < n[0] for h in halves), (n, halves)


# =================================================================== router: in-place retry rules
class _Hook:
    def __init__(self, clock):
        self.clock = clock
        self.starts = []
        self.stop_after = None

    def __call__(self, event, scope, until, message):
        if event == "start":
            self.starts.append((scope, round(until - self.clock.now(), 1), message))
            if self.stop_after is not None and len(self.starts) > self.stop_after:
                return False
        return True


def _router(ctx, fake, clock, hook=None):
    c = _client(ctx, fake, clock)
    c.wait_hook = hook
    return TRT.RoutedChatClient(ctx, "analysis", lambda p: c), c


def _routed_call(r, n_units=1, stage="S2", purpose="analysis"):
    return r.chat_json(stage=stage, purpose=purpose, model="ignored", book_id="b1", unit_id=None, snapshot_id=None,
                       messages=[{"role": "system", "content": "Return JSON."},
                                 {"role": "user", "content": '{"x": 1}'}], max_tokens=512, n_units=n_units)


def test_router_retries_single_unit_for_ever_at_a_fixed_interval(ctx, fake_nv, clock):
    _nv(ctx.settings)
    hook = _Hook(clock)
    r, _c = _router(ctx, fake_nv, clock, hook)
    for _ in range(11):
        fake_nv.forced.append((408, {"error": {"message": "Request Timeout"}}, None))
    fake_nv.forced.append((502, {"error": {"message": "Bad gateway"}}, None))
    fake_nv.forced.append((500, {"error": {"message": "boom"}}, {"retry-after": "7"}))
    data, info = _routed_call(r, n_units=1)                    # one unit: never split, only retried
    assert data == {"ok": True}
    assert len(hook.starts) == 13 and {x[0] for x in hook.starts} == {"transient"}
    assert {x[1] for x in hook.starts[:11]} == {15.0} and hook.starts[11][1] == 30.0 and hook.starts[12][1] == 7.0
    assert "일시 오류(NVIDIA 응답 시간 초과) – 15초 뒤 다시 시도(연속 11번째, 2분째)" in hook.starts[10][2]
    assert "일시 오류(NVIDIA 서버 오류)" in hook.starts[11][2]
    assert TR.get(ctx.db, "nvidia", NV_MODEL) is None


def test_router_fixed_setting_and_split_rules(ctx, fake_nv, clock):
    s = ctx.settings
    _nv(s)
    s.text_transient_retry_s = 4
    hook = _Hook(clock)
    r, _c = _router(ctx, fake_nv, clock, hook)
    # timeout, timeout, 500 (resets the count), timeout, timeout → still no split; the 3rd timeout in a row splits
    for st in (408, 408, 500, 408, 408, 408):
        fake_nv.forced.append((st, {"error": {"message": "x"}}, None))
    with pytest.raises(B.ResponseTimeout) as ei:
        _routed_call(r, n_units=6)
    assert ei.value.code == "response_timeout" and isinstance(ei.value, B.RequestTooLarge) and ei.value.timeouts == 3
    assert {x[1] for x in hook.starts} == {4.0} and len(hook.starts) == 5
    # not splittable: S2 consolidation (its split drops entries) and S2P keep being retried
    for st in (408, 408, 408, 408):
        fake_nv.forced.append((st, {"error": {"message": "x"}}, None))
    assert _routed_call(r, n_units=6, purpose="consolidation")[0] == {"ok": True}
    for st in (408, 408, 408, 408):
        fake_nv.forced.append((st, {"error": {"message": "x"}}, None))
    assert _routed_call(r, n_units=6, stage="S2P", purpose="performance")[0] == {"ok": True}
    # TEXT_TIMEOUT_SPLIT_AFTER=0: never split
    s.text_timeout_split_after = 0
    for _ in range(5):
        fake_nv.forced.append((408, {"error": {"message": "x"}}, None))
    assert _routed_call(r, n_units=6)[0] == {"ok": True}


def test_router_without_hook_and_pause(ctx, fake_nv, clock):
    _nv(ctx.settings)
    r, _c = _router(ctx, fake_nv, clock, None)                 # screen request: no job around it
    fake_nv.forced.append((504, {"error": {"message": "gateway timeout"}}, None))
    with pytest.raises(B.TransientError) as ei:
        _routed_call(r)
    assert ei.value.code == "http_504" and TR.is_timeout(ei.value)
    hook = _Hook(clock)
    hook.stop_after = 1                                        # the user pauses during the 2nd wait
    r, _c = _router(ctx, fake_nv, clock, hook)
    fake_nv.forced.extend([(500, {"error": {"message": "x"}}, None)] * 3)
    with pytest.raises(B.Interrupted):
        _routed_call(r)


def test_kind_classification():
    T = B.TransientError
    assert TR.kind(T("NVIDIA network error: ReadTimeout", 15, code="network_error")) == "timeout"
    assert TR.kind(T("NVIDIA network error: RemoteProtocolError", 15, code="network_error")) == "timeout"
    assert TR.kind(T("NVIDIA network error: ConnectTimeout", 15, code="network_error")) == "network"
    assert TR.kind(T("NVIDIA network error: ConnectError", 15, code="network_error")) == "network"
    assert TR.kind(T("NVIDIA timeout: x", 15, code="timeout")) == "timeout"
    assert TR.kind(T("NVIDIA server error 502: x", 30, code="http_502")) == "server"
    assert TR.kind(T("text-AI worker: X: y", 30, code="llm_worker_error")) == "other"


# =================================================================== notification once per long episode
def test_long_transient_episode_notifies_once(ctx):
    s = ctx.settings
    e = B.TransientError("NVIDIA network error: ReadTimeout", 15, code="network_error")
    t = 1_000_000.0
    for i in range(14):                                       # 0 … 65 minutes
        TR.record(ctx.db, ctx.log, s, "nvidia", NV_MODEL, t + i * 300, e)
    rows = ctx.db.all("SELECT * FROM notifications WHERE dedupe_key LIKE 'transient:%'")
    assert len(rows) == 1 and "응답 시간 초과가 60분째" in rows[0]["title"] and "실패로 넘어가지 않고" in rows[0]["message"]
    st = TR.get(ctx.db, "nvidia", NV_MODEL)
    assert TR.status_text("nvidia", NV_MODEL, st, t + 13 * 300) == \
        "일시 오류(NVIDIA 응답 시간 초과) – 15초 뒤 다시 시도(연속 14번째, 65분째)"
    TR.record_success(ctx.db, "nvidia", NV_MODEL)
    for i in range(14):                                       # a new episode notifies again (once)
        TR.record(ctx.db, ctx.log, s, "nvidia", NV_MODEL, t + 10_000 + i * 300, e)
    assert ctx.db.scalar("SELECT COUNT(*) FROM notifications WHERE dedupe_key LIKE 'transient:%'") == 2


# =================================================================== engine hand-off and unchanged paths
def test_engine_hands_off_transient_without_limit(ctx, nv_engine):
    book = upload(ctx, "Chapter 1\nHello.\n")
    j = _s2_job(ctx, book["id"])
    with ctx.db.tx():
        ctx.db.update("jobs", {"id": j["id"]}, {"stage": "S2", "attempts": 0})
    j = _s2_job(ctx, book["id"])
    import time
    for k in range(1, 11):
        e = B.TransientError("NVIDIA network error: ReadTimeout", 15, code="network_error")
        e.provider, e.model = "nvidia", NV_MODEL
        nv_engine._provider_error(j, e)
        j = _s2_job(ctx, book["id"])
        assert j["state"] == "queued" and (j["attempts"] or 0) == 0 and j["wait_scope"] == "transient", j
        assert 14 <= j["next_retry_at"] - time.time() <= 15.5                       # fixed, never grows
    w = wait_info(j)
    assert w["mode"] == "waiting" and w["label"] == "일시 오류(NVIDIA 응답 시간 초과) – 다시 시도(연속 10번째)", w
    # unknown provider (e.g. raised outside the router): still no failure
    nv_engine._provider_error(j, B.TransientError("server error 500", 30, code="http_500"))
    j = _s2_job(ctx, book["id"])
    assert j["state"] == "queued" and "일시 오류(서버 오류) – 30초 뒤 다시 시도" in j["detail"]


def test_unchanged_paths(ctx, nv_engine):
    book = upload(ctx, "Chapter 1\nHello.\n")
    j = _s2_job(ctx, book["id"])
    with ctx.db.tx():
        ctx.db.update("jobs", {"id": j["id"]}, {"stage": "S2", "attempts": 0})
    j = _s2_job(ctx, book["id"])
    nv_engine._provider_error(j, B.CredentialInvalid("NVIDIA 401: API key rejected"))
    assert _s2_job(ctx, book["id"])["state"] == "waiting_credential"
    # format error that reached the job: still counted, failed at MAX_TRANSIENT_ATTEMPTS
    for _ in range(MAX_TRANSIENT_ATTEMPTS):
        nv_engine._provider_error(_s2_job(ctx, book["id"]), B.ValidationFailed("bad shape", format_error=True))
    assert _s2_job(ctx, book["id"])["state"] == "failed"
    # TTS stage: the old limit stays
    with ctx.db.tx():
        ctx.db.update("jobs", {"id": j["id"]}, {"stage": "S8", "attempts": 0, "state": "queued"})
    for _ in range(MAX_TRANSIENT_ATTEMPTS):
        nv_engine._provider_error(_s2_job(ctx, book["id"]), B.TransientError("tts worker gone", 5))
    assert _s2_job(ctx, book["id"])["state"] == "failed"


def test_router_404_marks_model_unusable(ctx, fake_nv, clock):
    _nv(ctx.settings)
    fake_nv.unavailable.add(NV_MODEL)
    r, _c = _router(ctx, fake_nv, clock, _Hook(clock))
    with pytest.raises(B.PermanentError) as ei:
        _routed_call(r)
    assert ei.value.code == "model_not_found"
    assert f"nvidia|{NV_MODEL}" in TRT.unavailable(ctx.db)


def test_unexpected_exception_keeps_its_limit(ctx, nv_engine, monkeypatch):
    book = upload(ctx, "Chapter 1\nHello.\n")
    j = _s2_job(ctx, book["id"])

    def boom(job):
        raise RuntimeError("a program bug")
    monkeypatch.setattr(nv_engine, "_dispatch", boom)
    for _ in range(MAX_UNEXPECTED_ATTEMPTS):
        nv_engine._execute(_s2_job(ctx, book["id"]))
    j = _s2_job(ctx, book["id"])
    assert j["state"] == "failed" and "RuntimeError" in j["detail"]


# =================================================================== failed job → [▶ 진행] continues
def test_failed_on_transient_resumes_with_hint(ctx, nv_engine, fake_nv, clock):
    s = ctx.settings
    s.analysis_chunk_chars = 600
    _nv(s)
    book = upload(ctx, _long_text(2, 6), auto_speakers=True)
    seen = {"n": 0}

    def fail_job(body):        # the 2nd analysis call: the job goes failed as an old build did after 6 timeouts
        if fake_nv.purpose(body["messages"][0]["content"]) == "analysis":
            seen["n"] += 1
            if seen["n"] == 2:
                jj = _s2_job(ctx, book["id"])
                J.set_state(ctx, jj["id"], "failed", detail="NVIDIA network error: ReadTimeout")
    fake_nv.on_call = fail_job
    run_until_idle(nv_engine)
    j = _s2_job(ctx, book["id"])
    assert j["state"] == "failed" and transient_failure(j)
    done_before = CP.counts(ctx, _s2_draft(ctx, book["id"])[0]["id"])["done"]
    assert done_before >= 1
    cl = TestClient(app)
    rows = cl.get("/api/jobs", headers=H).json()
    row = next(r for r in (rows if isinstance(rows, list) else rows.get("jobs", [])) if r["id"] == j["id"])
    assert row["transient_failed"] is True
    assert services.current_view(ctx, j)["transient_failed"] is True
    assert not transient_failure({**j, "detail": "KeyError: 'x'"})
    fake_nv.on_call = None
    calls_before = len(fake_nv.calls)
    r = cl.post("/api/books/actions", json={"action": "resume", "ids": [book["id"]]}, headers=H)
    assert r.status_code == 200 and r.json()[book["id"]] == 1
    run_until_idle(nv_engine)
    assert _s2_job(ctx, book["id"])["state"] != "failed"
    c = _final_counts(ctx, book["id"])
    assert c["done"] == c["total"] and c["failed"] == 0, c
    # finished chunks were not asked again (stored answers / chunk cache)
    assert len([x for x in fake_nv.calls[calls_before:] if x["purpose"] == "analysis"]) <= c["total"] - done_before + 1
