"""TASK-079: NVIDIA build.nvidia.com as a text-AI provider, the per-purpose provider order with logical on/off, model
changes without stale stages, and the on/off switch of every worker – all against fake servers (no real NVIDIA /
Groq / Cloudflare / Alibaba call).

Covered: NVIDIA success (ledger with actual usage, worker attribution-free in-process call), a reasoning block before
the JSON removed, JSON mode refused → the same request once more without it (one stored answer), 429 / 404 (model
gone) / 401 / 5xx mapping, the local per-account RPM and rolling-24 h request caps; router fallback (switched off,
no worker with LLM_WORKERS=on, daily limit, 404 → model marked unusable and skipped afterwards, nothing left →
waiting_resource "켜진 … 워커가 없습니다", a single provider behaves as before); a provider switch in the middle of S2
keeps the draft and every finished chunk (no repeat request) and records who made each chunk; an S2 draft made before
TASK-079 (provider+model in its key) keeps its chunks after the update; a model change on the settings screen
applies to the next call and marks nothing stale; worker switches – text AI (worker-<provider> claims nothing while
off, a call it already runs is finished, a queued call goes to the next provider, all off → the job waits), the
Alibaba cloud worker and an nts-worker (claim nothing while off, the queue goes to the other one, all off → the job
waits with the reason), kept across a restart (DB), WORKERS_DISABLED start value, X-NTS-Client protection; the usage
dashboard's NVIDIA block. UI (Playwright) is in tests/test_nvidia_ui.py."""
from __future__ import annotations

import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from app import worker_toggles as WT
from app.api.main import app
from app.processing import chunkplan as CP
from app.providers import base as B
from app.providers import llm_queue as LQ
from app.providers import text_router as TR
from app.providers.nvidia_client import NvidiaClient, strip_reasoning
from app.providers.text_ai import make_client
from app.scheduler import jobs as J
from app.scheduler.engine import Engine, Providers
from app.storage.db import jload
from app.storage.files import stable_hash
from tests.conftest import drop_key, ensure_conn, run_until_idle, set_key, set_limits, upload, use_route
from tests.fakes import FakeQwenRuntime
from tests.fakes_nvidia import NV_KEY, NV_MODEL, NV_MODEL2, FakeNvidia
from tests.test_pipeline_e2e import drive_source

H = {"X-NTS-Client": "1"}


def _nv(s, analysis=("nvidia",), translation=None):
    """TASK-092: the `nvidia` connection (NV_KEY) in the DB and the stages' routes over these connections."""
    ensure_conn(s, "nvidia", key=NV_KEY)
    use_route(s, "analysis", analysis)
    if translation:
        for p in ("translation", "alignment"):
            use_route(s, p, translation)


@pytest.fixture
def fake_nv():
    return FakeNvidia()


@pytest.fixture
def nv_engine(ctx, fake_groq, fake_nv, clock):
    p = Providers(ctx, groq_transport=fake_groq.transport(), nvidia_transport=fake_nv.transport(),
                  qwen_runtime=FakeQwenRuntime(ctx.settings, ctx.log))
    for name in ("groq", "nvidia"):
        p.client(name).now, p.client(name).sleep = clock.now, clock.sleep
    app.state.nvidia_transport = fake_nv.transport()
    app.state.groq_transport = fake_groq.transport()
    yield Engine(ctx, role="all", worker_id="test-worker", providers=p)
    app.state.nvidia_transport = None
    app.state.groq_transport = None


def _client(ctx, fake, clock=None) -> NvidiaClient:
    c = NvidiaClient(ctx.settings, ctx.db, ctx.log, transport=fake.transport())
    if clock is not None:
        c.now, c.sleep = clock.now, clock.sleep
    return c


def _call(c, model=NV_MODEL, unit_id=None, **kw):
    return c.chat_json(stage="S2", purpose="analysis", model=model, book_id="b1", unit_id=unit_id, snapshot_id=None,
                       messages=[{"role": "system", "content": "You annotate a novel. Return JSON."},
                                 {"role": "user", "content": json.dumps({"character_registry": [], "segments": []})}],
                       max_tokens=2048, **kw)


def _long_text(n_chapters=6, lines=14) -> str:
    out = []
    for c in range(1, n_chapters + 1):
        out.append(f"Chapter {c}: Part {c}\n")
        for i in range(lines):
            out.append(f'"Line {i} of chapter {c} is spoken here," Alice said to Bob in the garden near the old wall.')
            out.append(f"Bob nodded slowly and looked at the sky for a long while, thinking about the day number {i}.")
        out.append("")
    return "\n".join(out) + "\n"


# =================================================================== NVIDIA client
def test_strip_reasoning():
    assert strip_reasoning('<think>a {"x":1}</think>\n{"ok": true}') == '{"ok": true}'
    assert strip_reasoning('<THINK>abc</THINK>{"a":1}') == '{"a":1}'
    assert strip_reasoning('<think>never closed {"a":1}') == '{"a":1}'
    assert strip_reasoning('{"plain": 1}') == '{"plain": 1}'


def test_nvidia_success_think_and_json_mode_fallback(ctx, fake_nv):
    _nv(ctx.settings)
    fake_nv.think = True
    c = _client(ctx, fake_nv)
    data, info = _call(c, unit_id="u1")
    assert isinstance(data, dict) and info["usage_known"] and not info["cached"]
    assert fake_nv.bodies[-1]["response_format"] == {"type": "json_object"} and fake_nv.bodies[-1]["max_tokens"] >= 512
    r = ctx.db.one("SELECT * FROM api_requests WHERE provider='nvidia'")
    assert r["status"] == "ok" and r["usage_source"] == "actual" and r["total_tokens"] and r["model"] == NV_MODEL
    # a model without JSON mode: 400 → the same request again without response_format, one stored answer
    fake_nv.no_json_mode.add(NV_MODEL2)
    data2, info2 = _call(c, model=NV_MODEL2, unit_id="u2")
    assert isinstance(data2, dict)
    assert "response_format" in fake_nv.bodies[-2] and "response_format" not in fake_nv.bodies[-1]
    rows = ctx.db.all("SELECT status, http_status FROM api_requests WHERE model=? ORDER BY started_at", (NV_MODEL2,))
    assert [r["http_status"] for r in rows] == [400, 200]
    assert ctx.db.scalar("SELECT COUNT(*) FROM groq_responses WHERE provider='nvidia' AND model=?", (NV_MODEL2,)) == 1
    assert "nvidia_request_rebuilt" in (ctx.settings.logs_dir / "app.jsonl").read_text()
    # no usage in the answer → never 0: estimated
    fake_nv.no_usage = True
    _call(c, unit_id="u3")
    last = ctx.db.one("SELECT * FROM api_requests WHERE unit_id='u3'")
    assert last["usage_known"] == 0 and last["total_tokens"] is None and last["estimated_tokens"]
    # the key never reaches DB or logs
    dump = json.dumps(ctx.db.all("SELECT * FROM api_requests"), default=str)
    logs = "".join(p.read_text(errors="replace") for p in ctx.settings.logs_dir.rglob("*") if p.is_file())
    assert NV_KEY not in dump and NV_KEY not in logs


def test_nvidia_error_mapping_and_local_caps(ctx, fake_nv, clock):
    _nv(ctx.settings)
    c = _client(ctx, fake_nv, clock)
    fake_nv.forced.append((429, {"status": 429, "detail": "Too Many Requests"}, {"retry-after": "20"}))
    with pytest.raises(B.QuotaExceeded) as q:
        _call(c)
    assert q.value.scope == "nvidia_rpm" and not q.value.daily and q.value.retry_after_s == 20
    clock.sleep(21)                                     # the Retry-After window passes
    fake_nv.unavailable.add(NV_MODEL2)
    with pytest.raises(B.PermanentError) as p:
        _call(c, model=NV_MODEL2)
    assert p.value.code == "model_not_found"
    fake_nv.forced.append((500, {"detail": "upstream"}, None))
    with pytest.raises(B.TransientError):
        _call(c)
    fake_nv.bad_key = True
    with pytest.raises(B.CredentialInvalid):
        _call(c)
    fake_nv.bad_key = False
    drop_key(ctx, "nvidia")
    with pytest.raises(B.CredentialMissing):
        _call(c)
    set_key(ctx, "nvidia", NV_KEY)
    # per-account minute window (all models together) and the rolling 24 h request cap
    with ctx.db.tx():
        ctx.db.execute("DELETE FROM api_requests")
    set_limits(ctx, "nvidia", rpm_limit=1)
    _call(c, unit_id="a")
    with pytest.raises(B.QuotaExceeded) as q:
        _call(c, model="openai/gpt-oss-20b", unit_id="b")
    assert q.value.scope == "local_rpm"
    set_limits(ctx, "nvidia", rpm_limit=0, daily_request_limit=2)
    _call(c, unit_id="c")
    with pytest.raises(B.QuotaExceeded) as q:
        _call(c, unit_id="d")
    assert q.value.scope == "nvidia_daily" and q.value.daily and q.value.retry_after_s > 3600


def test_nvidia_check_and_test_call_api(ctx, nv_engine, fake_nv):
    _nv(ctx.settings)
    api = TestClient(app)
    assert api.post("/api/settings/check-nvidia").status_code == 403          # X-NTS-Client protection
    r = api.post("/api/settings/check-nvidia", headers=H).json()
    assert r["ok"] and NV_MODEL in r["models"] and r["configured"]["analysis"]["available"]
    fake_nv.unavailable.add(NV_MODEL2)
    t = api.post("/api/text-ai/test-call", json={"provider": "nvidia", "model": NV_MODEL2}, headers=H).json()
    assert not t["ok"] and t["code"] == "model_not_found"
    assert f"nvidia|{NV_MODEL2}" in TR.unavailable(ctx.db)                   # shown as '사용 불가'
    t = api.post("/api/text-ai/test-call", json={"provider": "nvidia", "model": NV_MODEL}, headers=H).json()
    assert t["ok"] and t["answer"] == {"ok": True}
    s = api.get("/api/settings").json()
    assert s["nvidia"]["key_configured"] and s["nvidia"]["key_fingerprint"] and NV_KEY not in json.dumps(s)
    fake_nv.bad_key = True
    r = api.post("/api/settings/check-nvidia", headers=H).json()
    assert not r["ok"] and r["state"] == "credential_invalid"


# =================================================================== router
def _router(ctx, fake_groq, fake_nv, purpose="analysis"):
    clients = {"groq": make_client("groq", ctx.settings, ctx.db, ctx.log, transport=fake_groq.transport()),
               "nvidia": make_client("nvidia", ctx.settings, ctx.db, ctx.log, transport=fake_nv.transport())}
    return TR.RoutedChatClient(ctx, purpose, lambda p: clients[p])


def test_router_order_switches_limits_and_missing_models(ctx, fake_groq, fake_nv):
    _nv(ctx.settings, analysis=("nvidia", "groq"))
    r = _router(ctx, fake_groq, fake_nv)
    _, info = _call(r, unit_id="1")
    assert info["provider"] == "nvidia" and info["model"] == NV_MODEL and len(fake_nv.calls) == 1
    # switched off → the next provider of the list, no NVIDIA call
    WT.set_enabled(ctx, "llm:nvidia", False)
    _, info = _call(r, unit_id="2")
    assert info["provider"] == "groq" and len(fake_nv.calls) == 1 and fake_groq.calls[-1]["model"] == "openai/gpt-oss-120b"
    WT.set_enabled(ctx, "llm:nvidia", True)
    # the model left the free list (404) → marked unusable, the call goes on at Groq; later calls skip it at once
    fake_nv.unavailable.add(NV_MODEL)
    _, info = _call(r, unit_id="3")
    assert info["provider"] == "groq" and f"nvidia|{NV_MODEL}" in TR.unavailable(ctx.db)
    n = len(fake_nv.calls)
    _call(r, unit_id="4")
    assert len(fake_nv.calls) == n
    # another model chosen on the settings screen → used from the next call (and starts as usable)
    api = TestClient(app)
    api.post("/api/text-ai/models", json={"provider": "nvidia", "purpose": "analysis", "model": NV_MODEL2}, headers=H)
    assert ctx.settings.text_model("analysis", "nvidia") == NV_MODEL2
    _, info = _call(r, unit_id="5")
    assert info["provider"] == "nvidia" and info["model"] == NV_MODEL2
    # daily limit → the provider is held until it ends, calls go to Groq meanwhile
    set_limits(ctx, "nvidia", daily_request_limit=1)
    with ctx.db.tx():
        ctx.db.execute("DELETE FROM api_requests WHERE provider='nvidia' AND unit_id!='5'")
    _, info = _call(r, unit_id="6")
    assert info["provider"] == "groq"
    b = TR.blocks(ctx.db)[f"nvidia|{NV_MODEL2}"]
    assert b["scope"] == "nvidia_daily" and b["until"] > time.time() + 3600
    # everything switched off → waiting_resource "켜진 텍스트 AI 워커가 없습니다", never another provider
    WT.set_enabled(ctx, "llm:nvidia", False)
    WT.set_enabled(ctx, "llm:groq", False)
    g = len(fake_groq.calls)
    with pytest.raises(B.ResourceUnavailable) as e:
        _call(r, unit_id="7")
    assert e.value.code == "no_enabled_worker" and "켜진 텍스트 AI 워커가 없습니다" in str(e.value)
    assert len(fake_groq.calls) == g
    # only quota left → waiting_quota with the earliest end
    WT.set_enabled(ctx, "llm:groq", True)
    fake_groq.forced.append((429, {"error": {"message": "Rate limit reached ... tokens per day (TPD)"}},
                             {"retry-after": "7200"}))
    with pytest.raises(B.QuotaExceeded) as q:
        _call(r, unit_id="8")
    assert q.value.daily


def test_single_provider_behaves_as_before(ctx, fake_groq, fake_nv):
    _nv(ctx.settings, analysis=("nvidia",))
    r = _router(ctx, fake_groq, fake_nv)
    fake_nv.unavailable.add(NV_MODEL)
    with pytest.raises(B.PermanentError) as p:           # the original error, as without the router
        _call(r, unit_id="1")
    assert p.value.code == "model_not_found"
    drop_key(ctx, "nvidia")
    TR.clear_unavailable(ctx.db, "nvidia")
    with pytest.raises(B.CredentialMissing):
        _call(r, unit_id="2")
    assert not fake_groq.calls


def test_router_skips_provider_without_worker_and_switched_off_queued_call(ctx, fake_groq, fake_nv, clock):
    """LLM_WORKERS=on: no worker-nvidia → straight to Groq (no 60 s wait); a call queued for a provider that is then
    switched off is taken back and sent to the next one; a call the worker already runs is finished."""
    _nv(ctx.settings, analysis=("nvidia", "groq"))
    ctx.settings.llm_workers, ctx.settings.llm_no_worker_wait_s = "on", 30.0
    real = {p: make_client(p, ctx.settings, ctx.db, ctx.log, transport=t)
            for p, t in (("groq", fake_groq.transport()), ("nvidia", fake_nv.transport()))}
    queued = {p: LQ.QueuedChatClient(c, ctx) for p, c in real.items()}
    r = TR.RoutedChatClient(ctx, "analysis", lambda p: queued[p])
    gw = LQ.LLMWorker(ctx, "groq", client=make_client("groq", ctx.settings, ctx.db, ctx.log,
                                                      transport=fake_groq.transport()), name="g1")
    tg = threading.Thread(target=gw.run_forever, daemon=True)
    tg.start()
    try:
        t0 = time.time()
        _, info = _call(r, unit_id="1")
        assert info["provider"] == "groq" and time.time() - t0 < 10 and not fake_nv.calls
        # worker-nvidia appears, then the call queued for it is switched off before it is claimed
        nw = LQ.LLMWorker(ctx, "nvidia", client=real["nvidia"], name="n1")
        nw.heartbeat()                                      # online, but not running its loop yet
        res = {}

        def call():
            try:
                res["v"] = _call(r, unit_id="2")
            except Exception as e:  # noqa: BLE001
                res["e"] = e
        th = threading.Thread(target=call)
        th.start()
        deadline = time.time() + 10
        while time.time() < deadline and not ctx.db.one("SELECT 1 FROM llm_tasks WHERE provider='nvidia'"):
            time.sleep(0.02)
        WT.set_enabled(ctx, "llm:nvidia", False)
        th.join(15)
        assert res.get("v") and res["v"][1]["provider"] == "groq", res
        assert not ctx.db.one("SELECT 1 FROM llm_tasks WHERE provider='nvidia'") and not fake_nv.calls
        assert nw.claim() is None                           # switched off: claims nothing
        nw.heartbeat()
        info = jload(ctx.db.one("SELECT info FROM worker_status WHERE worker_id='llm:nvidia:n1'")["info"])
        assert info["user_disabled"] and info["phase"] == "user_disabled"
        # a call the worker is already making when it is switched off is finished
        WT.set_enabled(ctx, "llm:nvidia", True)
        fake_nv.on_call = lambda body: WT.set_enabled(ctx, "llm:nvidia", False)
        tn = threading.Thread(target=nw.run_forever, daemon=True)
        tn.start()
        _, info = _call(r, unit_id="3")
        assert info["provider"] == "nvidia" and len(fake_nv.calls) == 1
        assert ctx.db.one("SELECT state FROM llm_tasks WHERE provider='nvidia'")["state"] == "done"
        nw.stop()
        tn.join(10)
    finally:
        gw.stop()
        tg.join(10)


# =================================================================== S2 in progress
def _s2_draft(ctx, book_id):
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    return ctx.db.one("SELECT * FROM stage_snapshots WHERE id=?", (b["s2_draft_id"] or "",)), b


def _run_until_chunks(engine, ctx, book_id, n, max_steps=400):
    for _ in range(max_steps):
        d, _b = _s2_draft(ctx, book_id)
        if d and CP.counts(ctx, d["id"])["done"] >= n:
            return d
        assert engine.run_once(), "engine idle before the chunks were done"
    raise AssertionError("chunks not done")


def _analysed_units(fake) -> list[str]:
    return [c["user"].get("unit_id") or c["user"].get("scene_id") for c in fake.calls if c["purpose"] == "analysis"]


def test_switch_provider_mid_s2_keeps_finished_chunks(ctx, nv_engine, fake_groq, fake_nv):
    s = ctx.settings
    s.analysis_chunk_chars = 600
    _nv(s, analysis=("groq", "nvidia"))
    book = upload(ctx, _long_text(), auto_speakers=True)
    draft = _run_until_chunks(nv_engine, ctx, book["id"], 2)
    total = CP.counts(ctx, draft["id"])["total"]
    assert total >= 5, total
    done_before = {r["unit_id"] for r in ctx.db.all("SELECT unit_id FROM chunk_plans WHERE snapshot_id=? AND "
                                                    "status='done'", (draft["id"],))}
    groq_analysis = fake_groq.count("analysis")
    # the user switches Groq off on the worker screen in the middle of S2 → the rest goes to NVIDIA
    TestClient(app).post("/api/workers/toggle", json={"key": "llm:groq", "enabled": False}, headers=H)
    run_until_idle(nv_engine)
    d2, b = _s2_draft(ctx, book["id"])
    final = ctx.db.one("SELECT * FROM stage_snapshots WHERE id=?", (b["s2_snapshot_id"] or "",)) or d2
    assert final["id"] == draft["id"], "the S2 draft must be kept (no new version on a provider switch)"
    assert fake_groq.count("analysis") == groq_analysis                 # nothing more to Groq
    assert fake_nv.count("analysis") >= total - len(done_before) - 1
    # each finished chunk was analysed once: NVIDIA never got a chunk Groq had finished
    nv_units = {r["unit_id"] for r in ctx.db.all("SELECT DISTINCT unit_id FROM api_requests WHERE provider='nvidia' "
                                                 "AND stage='S2' AND purpose='analysis'")}
    assert nv_units and not (nv_units & done_before)
    made = {(m["provider"], m["model"]) for m in CP.made_by_summary(ctx, draft["id"])}
    assert ("groq", "openai/gpt-oss-120b") in made and ("nvidia", NV_MODEL) in made, made
    view = TestClient(app).get(f"/api/books/{book['id']}/s2?limit=5").json()
    assert {m["provider"] for m in view["made_by"]} >= {"groq", "nvidia"}
    # nothing stale; a model change on the settings screen afterwards marks nothing stale either
    from app.api.services import book_progress
    TestClient(app).post("/api/text-ai/models", json={"provider": "nvidia", "purpose": "analysis", "model": NV_MODEL2},
                         headers=H)
    TestClient(app).post("/api/text-ai/models", json={"provider": "groq", "purpose": "all",
                                                       "model": "openai/gpt-oss-20b"}, headers=H)
    pr = book_progress(ctx, ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],)))
    assert all(x["status"] != "stale" for x in pr["stages"]), [(x["stage"], x["status"]) for x in pr["stages"]]
    n = len(fake_nv.calls) + len(fake_groq.calls)
    run_until_idle(nv_engine)
    assert len(fake_nv.calls) + len(fake_groq.calls) == n             # no automatic re-run


def test_legacy_s2_draft_keeps_its_chunks_after_the_update(ctx, nv_engine, fake_groq, fake_nv):
    """A book in the middle of S2 before TASK-079: its draft and chunk units carry the old key (provider + model).
    After the update it continues on the same draft; finished chunks are not requested again, even when the rest
    goes to another provider."""
    from app.providers.analysis.groq_analysis import legacy_config_hash, routed_config_hash
    s = ctx.settings
    s.analysis_chunk_chars = 600
    _nv(s, analysis=("groq", "nvidia"))
    book = upload(ctx, _long_text(), auto_speakers=True)
    draft = _run_until_chunks(nv_engine, ctx, book["id"], 2)
    # rewrite into the pre-TASK-079 shape: key = provider + model, nothing pinned on the draft
    legacy, routed = legacy_config_hash("groq", "openai/gpt-oss-120b"), routed_config_hash()
    st = jload(draft["stats_json"], {})
    st.pop("s2_cfg", None)
    with ctx.db.tx():
        ctx.db.execute("UPDATE job_units SET config_hash=? WHERE stage='S2' AND config_hash=?", (legacy, routed))
        ctx.db.update("stage_snapshots", {"id": draft["id"]},
                      {"config_hash": stable_hash({"config_hash": legacy, "language": "en"}),
                       "stats_json": json.dumps(st), "provider": "groq", "model": "openai/gpt-oss-120b"})
    done_before = {r["unit_id"] for r in ctx.db.all("SELECT unit_id FROM chunk_plans WHERE snapshot_id=? AND "
                                                    "status='done'", (draft["id"],))}
    calls_before = len(fake_groq.calls)
    WT.set_enabled(ctx, "llm:groq", False)                    # the rest goes to NVIDIA
    run_until_idle(nv_engine)
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],))
    assert b["s2_snapshot_id"] == draft["id"]
    assert ctx.db.scalar("SELECT COUNT(*) FROM stage_snapshots WHERE book_id=? AND stage='S2'", (book["id"],)) == 1
    assert len(fake_groq.calls) == calls_before
    nv_units = {r["unit_id"] for r in ctx.db.all("SELECT DISTINCT unit_id FROM api_requests WHERE provider='nvidia' "
                                                 "AND stage='S2' AND purpose='analysis'")}
    assert nv_units and not (nv_units & done_before)
    assert ctx.db.scalar("SELECT COUNT(*) FROM job_units WHERE stage='S2' AND config_hash=?", (routed,)) == 0
    assert ctx.db.scalar("SELECT COUNT(*) FROM job_units WHERE stage='S2' AND config_hash=? AND unit_id LIKE 's2_%'",
                         (legacy,)) >= len(done_before) + len(nv_units)


def test_new_s2_version_reuses_unchanged_chunks_of_a_legacy_version(ctx, nv_engine, fake_groq, fake_nv):
    """A new S2 draft after the update (e.g. a new S1 version) inherits the key of the previous version when that
    version has chunk results with the same re-run counter – unchanged chunks are not requested again, also when the
    previous version used the pre-TASK-079 key."""
    from app.providers.analysis.groq_analysis import legacy_config_hash, routed_config_hash
    s = ctx.settings
    s.analysis_chunk_chars = 600
    _nv(s, analysis=("groq", "nvidia"))
    book = upload(ctx, _long_text(), auto_speakers=True)
    draft = _run_until_chunks(nv_engine, ctx, book["id"], 3)
    legacy, routed = legacy_config_hash("groq", "openai/gpt-oss-120b"), routed_config_hash()
    st = jload(draft["stats_json"], {})
    st.pop("s2_cfg", None)
    with ctx.db.tx():
        ctx.db.execute("UPDATE job_units SET config_hash=? WHERE stage='S2' AND config_hash=?", (legacy, routed))
        ctx.db.update("stage_snapshots", {"id": draft["id"]},
                      {"config_hash": stable_hash({"config_hash": legacy, "language": "en"}), "status": "superseded",
                       "stats_json": json.dumps(st), "provider": "groq", "model": "openai/gpt-oss-120b"})
        ctx.db.update("books", {"id": book["id"]}, {"s2_draft_id": None})     # as after a new S1 version
    done_before = {r["unit_id"] for r in ctx.db.all("SELECT unit_id FROM chunk_plans WHERE snapshot_id=? AND "
                                                    "status='done'", (draft["id"],))}
    n_api = ctx.db.scalar("SELECT COUNT(*) FROM api_requests WHERE stage='S2' AND purpose='analysis'")
    run_until_idle(nv_engine)
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],))
    new = ctx.db.one("SELECT * FROM stage_snapshots WHERE id=?", (b["s2_snapshot_id"],))
    assert new["id"] != draft["id"] and jload(new["stats_json"])["s2_cfg"] == legacy
    again = {r["unit_id"] for r in ctx.db.all("SELECT unit_id FROM api_requests WHERE stage='S2' AND purpose='analysis' "
                                              "ORDER BY started_at LIMIT -1 OFFSET ?", (n_api,))}
    assert again and not (again & done_before), (again, done_before)
    assert jload(new["stats_json"]).get("cache_hits", 0) >= len(done_before)


def test_all_text_providers_off_job_waits_then_resumes(ctx, nv_engine, fake_groq, fake_nv):
    _nv(ctx.settings, analysis=("nvidia", "groq"))
    WT.set_enabled(ctx, "llm:nvidia", False)
    WT.set_enabled(ctx, "llm:groq", False)
    book = upload(ctx, _long_text(2, 4), auto_speakers=True)
    run_until_idle(nv_engine)
    j = J.job_for(ctx, book["id"])
    assert j["stage"] == "S2" and j["state"] == "waiting_resource" and "켜진 텍스트 AI 워커가 없습니다" in j["detail"], j
    assert not fake_nv.count("analysis") and not fake_groq.count("analysis")
    WT.set_enabled(ctx, "llm:nvidia", True)
    J.set_state(ctx, j["id"], "queued")
    run_until_idle(nv_engine)
    assert fake_nv.count("analysis") and not fake_groq.count("analysis")
    assert ctx.db.one("SELECT s2_snapshot_id FROM books WHERE id=?", (book["id"],))["s2_snapshot_id"]


def test_s4_on_nvidia_and_settings_routes_view(ctx, nv_engine, fake_groq, fake_nv):
    from tests.test_cloudflare import _commit_s3
    _nv(ctx.settings, analysis=("groq",), translation=("nvidia", "groq"))
    b = drive_source(ctx, nv_engine, fake_groq)
    b = _commit_s3(ctx, nv_engine, b)
    assert fake_nv.count("translation") > 0 and fake_groq.count("translation") == 0
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    s4 = ctx.db.one("SELECT * FROM stage_snapshots WHERE id=?", (ed["s4_snapshot_id"],))
    assert jload(s4["stats_json"])["tcfg"] and "model" not in jload(s4["input_snapshot_ids"])
    v = TestClient(app).get(f"/api/editions/{ed['id']}/s4").json()
    assert {m["provider"] for m in v["made_by"]} == {"nvidia"}
    routes = TestClient(app).get("/api/text-ai/models").json()
    tr = next(p for p in routes["purposes"] if p["purpose"] == "translation")
    assert [x["provider"] for x in tr["providers"]] == ["nvidia", "groq"] and tr["providers"][0]["usable"]
    assert "env_var" not in tr["providers"][0] and tr["providers"][0]["models"] == [NV_MODEL]
    # the translation model changes on the settings screen → S4 is not marked stale, nothing is re-run
    TestClient(app).post("/api/text-ai/models", json={"provider": "nvidia", "purpose": "translation",
                                                       "model": NV_MODEL2}, headers=H)
    from app.api.services import book_progress
    pr = book_progress(ctx, ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],)))
    assert all(x["status"] != "stale" for x in pr["stages"])
    n = fake_nv.count("translation")
    run_until_idle(nv_engine)
    assert fake_nv.count("translation") == n


# =================================================================== worker switches
def test_switch_api_persistence_env_start_value_and_protection(ctx, tmp_path, monkeypatch):
    api = TestClient(app)
    assert api.post("/api/workers/toggle", json={"key": "llm:groq", "enabled": False}).status_code == 403
    assert api.post("/api/workers/toggle", json={"key": "", "enabled": False}, headers=H).status_code == 400
    r = api.post("/api/workers/toggle", json={"key": "groq", "enabled": False}, headers=H).json()
    assert r == {**r, "key": "llm:groq", "enabled": False, "source": "ui"}
    # kept across a restart: a new process (settings + ctx) on the same DB sees the switch
    from app.config import load_settings
    from app.context import build_ctx
    s2 = load_settings(ctx.settings.data_dir, dotenv=False)
    c2 = build_ctx(s2, service="test2", echo=False)
    assert not WT.enabled(c2, "llm:groq") and WT.enabled(c2, "llm:nvidia")
    c2.db.close()
    # .env start value (WORKERS_DISABLED) – TTS workers only since TASK-092 (a text-AI name in it is ignored), the
    # screen wins, reset → back to the start value
    ctx.settings.workers_disabled = ("cloudflare", "llm:nvidia", "alibaba", "office-pc")
    assert WT.enabled(ctx, "llm:cloudflare") and WT.enabled(ctx, "llm:nvidia") and not WT.enabled(ctx, WT.ALIBABA)
    assert not WT.enabled(ctx, "tts:office-pc") and WT.enabled(ctx, "tts:gpu1")
    api.post("/api/workers/toggle", json={"key": "llm:cloudflare", "enabled": False}, headers=H)
    assert not WT.enabled(ctx, "llm:cloudflare")
    r = api.post("/api/workers/toggle", json={"key": "llm:cloudflare", "reset": True}, headers=H).json()
    assert r["enabled"] is True and r["source"] == "default"
    api.post("/api/workers/toggle", json={"key": "tts:office-pc", "enabled": True}, headers=H)
    r = api.post("/api/workers/toggle", json={"key": "tts:office-pc", "reset": True}, headers=H).json()
    assert r["enabled"] is False and r["source"] == "env"
    sw = {x["key"]: x for x in api.get("/api/workers/toggles").json()}
    assert sw["llm:groq"]["enabled"] is False and "llm:nvidia" not in sw          # only connections in the DB
    assert sw["tts:office-pc"]["absent"] and sw["tts:office-pc"]["source"] == "env"
    assert any("worker_toggled" in ln for ln in (ctx.settings.logs_dir / "app.jsonl").read_text().splitlines())


def test_nts_worker_switch_claims_nothing_and_job_waits(ctx, engine, fake_groq, tmp_path):
    from tests.test_remote_tts import _api, _at_s8_local_voices, remote  # noqa: F401
    from tests.test_remote_tts import TOKEN
    s = ctx.settings
    s.tts_backend, s.worker_token = "remote", TOKEN
    s.remote_no_worker_wait_s, s.remote_task_lease_s, s.remote_worker_timeout_s = 0.3, 30, 30.0
    b, ed = _at_s8_local_voices(ctx, engine, fake_groq)
    api = TestClient(app)
    _api(api, "hello", {"worker_id": "pc1", "protocol": 2, "status": {"name": "pc1", "phase": "idle"}})
    WT.set_enabled(ctx, "tts:pc1", False)
    engine.run_once()
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["state"] == "waiting_resource" and "켜진 TTS 워커가 없습니다" in (j["detail"] or ""), j
    queued = ctx.db.scalar("SELECT COUNT(*) FROM tts_tasks WHERE state='queued'")
    assert queued
    r = _api(api, "claim", {"worker_id": "pc1", "kinds": ["clone", "caps", "design"], "models": [s.qwen_tts_model, s.qwen_voice_design_model], "max_batch": 4})
    assert r["tasks"] == [] and r.get("paused_by_user")
    card = next(w for w in api.get("/api/workers").json()["workers"] if w["worker_id"] == "pc1")
    assert card["user_disabled"] and card["switch"]["key"] == "tts:pc1" and card["state"] == "online"
    # back on → it claims again; a task it already holds when switched off is finished (lease kept, result accepted)
    WT.set_enabled(ctx, "tts:pc1", True)
    r = _api(api, "claim", {"worker_id": "pc1", "kinds": ["clone", "caps", "design"],
                            "models": [s.qwen_tts_model, s.qwen_voice_design_model], "max_batch": 1})
    assert len(r["tasks"]) == 1
    tid = r["tasks"][0]["id"]
    WT.set_enabled(ctx, "tts:pc1", False)
    hb = _api(api, "heartbeat", {"worker_id": "pc1", "tasks": [tid], "status": {"phase": "synth"}})
    assert tid not in (hb.get("lost") or []) and tid not in (hb.get("cancel") or [])
    assert ctx.db.one("SELECT state, worker_id FROM tts_tasks WHERE id=?", (tid,))["worker_id"] == "pc1"


def test_alibaba_switch_pauses_cloud_and_nts_worker_takes_the_queue(ctx, tmp_path, monkeypatch):
    from tests.test_alibaba import _clone_task, _cw, _ref, _row
    from tests.fakes_alibaba import KEY, FakeDashScope
    from app.providers.tts import alibaba as AB
    from tests.test_remote_tts import TOKEN, _api
    s = ctx.settings
    monkeypatch.setattr(AB, "READY_POLL_S", 0.01)
    s.tts_backend, s.worker_token = "remote", TOKEN
    s.remote_no_worker_wait_s, s.remote_task_lease_s, s.remote_worker_timeout_s = 8.0, 30, 30.0
    s.alibaba_tts_enabled, s.alibaba_api_key, s.alibaba_tts_mode = True, KEY, "only"
    fake = FakeDashScope()
    cw = _cw(ctx, fake)
    cw._hello()
    rel, sha = _ref(ctx)
    tid = _clone_task(ctx, "클라우드를 끈 동안의 문장입니다.", rel, sha)
    api = TestClient(app)
    _api(api, "hello", {"worker_id": "pc", "protocol": 2, "status": {"name": "pc", "phase": "idle"}})
    # ALIBABA_TTS_MODE=only: while the cloud can work, nts-workers do not get clone rows …
    r = _api(api, "claim", {"worker_id": "pc", "kinds": ["clone"], "models": [s.qwen_tts_model], "max_batch": 1})
    assert r["tasks"] == []
    # … switched off on the screen → the cloud claims nothing, shows '사용자가 끔', and the nts-worker gets the row
    api.post("/api/workers/toggle", json={"key": "tts:alibaba", "enabled": False}, headers=H)
    assert cw.claim() is None and _row(ctx, tid)["state"] == "queued"
    cw.heartbeat()
    row = AB.cloud_status_row(ctx)
    assert row["info"]["phase"] == "waiting_resource" and "사용자가 끔" in row["info"]["waiting_reason"]
    r = _api(api, "claim", {"worker_id": "pc", "kinds": ["clone"], "models": [s.qwen_tts_model], "max_batch": 1})
    assert [t["id"] for t in r["tasks"]] == [tid] and not fake.calls
    card = next(w for w in api.get("/api/workers").json()["workers"] if w["kind"] == "cloud")
    assert card["user_disabled"] and card["switch"]["key"] == "tts:alibaba"
    sw = {x["key"]: x for x in api.get("/api/workers").json()["switches"]}
    assert sw["tts:alibaba"]["enabled"] is False and sw["tts:pc"]["enabled"] is True


# =================================================================== usage dashboard
def test_usage_dashboard_nvidia_block(ctx, fake_nv):
    _nv(ctx.settings)
    c = _client(ctx, fake_nv)
    _call(c, unit_id="x1")
    fake_nv.no_usage = True
    _call(c, unit_id="x2")
    d = TestClient(app).get("/api/usage?period=today&group=provider").json()
    lim = next(x for x in d["limits"] if x["provider"] == "nvidia")
    assert lim["source"] == "app_count" and lim["requests_24h"] == 2 and lim["daily_request_limit"] == 9000
    assert lim["requests_last_minute"] == 2 and lim["rpm_limit"] == 35 and lim["free_rpd"] == 10000
    assert lim["tokens_actual_24h"] > 0 and lim["calls_without_usage_24h"] == 1
    assert "잔여량을 주지 않음" in lim["note"] and "앱 기준 추정" in lim["note"]
    row = next(r for r in d["text"] if r["key"] == "nvidia")
    assert row["requests"] == 2 and row["usage_actual"] == 1
