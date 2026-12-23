"""S6/S8 on nts-worker (TTS_BACKEND=remote, TASK-066): the real worker API (TestClient), the real dispatcher (engine)
and the real nts_worker package (../nts-worker) with the fake Qwen model / torch of tests/fakes.py.

Covered: the full S6 → S7 → S8 → S9 run through remote tasks (capability probe, VoiceDesign, batched VoiceClone,
prefetch), a worker that dies holding a task (lease runs out → another worker finishes it), a worker that restarts
with the same id (its tasks are queued again at once), a result finished before a crash (uploaded from the spool at
the next start), heartbeats keeping a long call's lease, pause while waiting (nothing lost, nothing synthesized
twice), no worker online (waiting_resource with the reason), a sentence that keeps losing its worker (skipped for
review), auth, and the shared qwen_calls.py being byte-identical in both projects.
NOT covered: real Qwen3-TTS, real GPUs, real networks between machines."""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.processing import s6_voice as S6
from app.providers.base import ResourceUnavailable
from app.providers.tts.remote import TaskQueue, online_workers, store_remote_caps
from app.scheduler import jobs as J
from app.storage.db import jload
from tests.conftest import run_until_idle
from tests.fakes import FakeQwenModel, FakeTorch
from tests.test_editions_audio import _source_done

NTS = Path(__file__).resolve().parent.parent
WORKER_DIR = NTS.parent / "nts-worker"
sys.path.insert(0, str(WORKER_DIR))

from nts_worker.client import ServerClient, ServerUnavailable  # noqa: E402
from nts_worker.config import Config  # noqa: E402
from nts_worker.runtime import Runtime  # noqa: E402
from nts_worker.worker import Worker  # noqa: E402

TOKEN = "test-worker-token-0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}", "X-NTS-Client": "1"}


@pytest.fixture
def remote(ctx):
    s = ctx.settings
    s.tts_backend, s.worker_token = "remote", TOKEN
    s.remote_no_worker_wait_s, s.remote_task_lease_s, s.remote_worker_timeout_s = 8.0, 30, 30.0
    yield s


def _quiet(event, level="INFO", **fields):
    if level in ("ERROR",):
        print("WORKER", event, fields)


def _cfg(tmp_path, name="w1", **kw) -> Config:
    base = dict(server_url="http://testserver", token=TOKEN, name=name, device="cpu", poll_s=0.02, min_free_mb=0,
                data_dir=tmp_path / f"worker-{name}")
    return Config(**{**base, **kw})


def _worker(tmp_path, name="w1", client=None, **kw) -> Worker:
    cfg = _cfg(tmp_path, name, **kw)
    return Worker(cfg, client=client or ServerClient(cfg, http=TestClient(app)),
                  runtime=Runtime(cfg, torch=FakeTorch, model_cls=FakeQwenModel), logger=_quiet)


_RUNNING: list = []


@pytest.fixture(autouse=True)
def _stop_leftover_workers():
    yield
    while _RUNNING:
        w, t = _RUNNING.pop()
        w.stop()
        t.join(timeout=10)


def _start(w: Worker) -> threading.Thread:
    t = threading.Thread(target=w.run, daemon=True)
    t.start()
    _RUNNING.append((w, t))
    return t


def _until(cond, timeout=15.0, what="condition"):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = cond()
        if v:
            return v
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def _stop(w: Worker, t: threading.Thread) -> None:
    w.stop()
    t.join(timeout=10)
    assert not t.is_alive()


def _ed(ctx, b):
    return ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))


def _spoken(ctx, ed):
    return ctx.db.all("SELECT * FROM localized_segments WHERE snapshot_id=? AND spoken=1 ORDER BY sequence",
                      (ed["s5_snapshot_id"],))


def _at_s8_local_voices(ctx, engine, fake_groq):
    """S0–S7 with the in-process fake model (voices approved), then S8 runs remote."""
    ctx.settings.tts_backend = "local"
    b = _source_done(ctx, engine, fake_groq)
    ed = _ed(ctx, b)
    r = S6.approve_all(ctx, ed["id"])
    assert not r["missing"] and r["s8_queued"], r
    ctx.settings.tts_backend = "remote"
    engine.p._cache.pop("tts", None)
    return b, ed


def _api(client, path, body):
    r = client.post(f"/api/worker/v1/{path}", json=body, headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------------ full run
def test_full_s6_s8_s9_on_remote_worker_with_batching_and_prefetch(ctx, engine, fake_groq, remote, tmp_path):
    w = _worker(tmp_path, max_batch=4)
    t = _start(w)
    _until(lambda: online_workers(ctx), what="worker online")
    b = _source_done(ctx, engine, fake_groq)            # S6 VoiceDesign ran on the worker
    ed = _ed(ctx, b)
    kinds = {r["kind"]: r["n"] for r in ctx.db.all("SELECT kind, COUNT(*) AS n FROM tts_tasks WHERE state='done' "
                                                   "GROUP BY kind")}
    assert kinds.get("caps", 0) >= 2 and kinds.get("design", 0) >= 2, kinds
    caps = ctx.db.get_state("remote_qwen_caps")
    assert caps[ctx.settings.qwen_tts_model]["model_type"] == "base" and "korean" in caps[ctx.settings.qwen_tts_model]["languages"]
    cands = ctx.db.all("SELECT * FROM voice_candidates WHERE edition_id=?", (ed["id"],))
    assert cands and all(c["valid"] for c in cands if c["ref_audio_path"])
    FakeQwenModel.clone_kwargs.clear()
    assert not S6.approve_all(ctx, ed["id"])["missing"]
    run_until_idle(engine)
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["state"] == "completed", (j["stage"], j["state"], j["detail"])
    spoken = _spoken(ctx, ed)
    audio = ctx.db.all("SELECT * FROM audio_segments WHERE edition_id=? AND status IN ('ok','flagged','accepted')",
                       (ed["id"],))
    assert {a["localized_segment_id"] for a in audio} >= {s["localized_segment_id"] for s in spoken}
    assert all(jload(a["diagnostics"])["device"] == "remote:cpu" for a in audio)
    assert ctx.db.one("SELECT COUNT(*) AS n FROM audio_parts WHERE edition_id=?", (ed["id"],))["n"] >= 1
    # prefetch queued sentences ahead and the worker took several sentences of one voice in one model call
    assert max(k["n"] for k in FakeQwenModel.clone_kwargs) > 1, FakeQwenModel.clone_kwargs
    clone = ctx.db.all("SELECT * FROM tts_tasks WHERE kind='clone'")
    assert clone and all(r["state"] == "done" and r["attempts"] == 1 for r in clone)
    w.heartbeat()                                       # (the fake run is faster than the 2 s heartbeat pace)
    row = ctx.db.one("SELECT * FROM worker_status WHERE role='remote'")
    assert jload(row["info"])["name"] == "w1" and jload(row["info"])["device"] == "cpu", row
    _stop(w, t)
    gone = ctx.db.one("SELECT * FROM worker_status WHERE role='remote'")          # bye: kept, marked stopped
    assert jload(gone["info"])["stopped_at"] and not online_workers(ctx)          # (worker screen, TASK-067)
    assert not list(w.spool.ids())


# --------------------------------------------------------------- failover
def test_worker_killed_holding_a_task_another_worker_finishes_it(ctx, engine, fake_groq, remote, tmp_path):
    b, ed = _at_s8_local_voices(ctx, engine, fake_groq)
    ctx.settings.remote_task_lease_s = 1
    store_remote_caps(ctx, ctx.settings.qwen_tts_model, "base", FakeQwenModel.LANGS, "cuda:0", "A")
    api = TestClient(app)
    # worker A takes the first sentence and is killed (no heartbeat, no result, no bye)
    _api(api, "hello", {"worker_id": "dead-a", "protocol": 2, "status": {"name": "A", "device": "cuda:0"}})
    dispatcher = threading.Thread(target=run_until_idle, args=(engine,), daemon=True)
    dispatcher.start()
    got = _until(lambda: _api(api, "claim", {"worker_id": "dead-a", "kinds": ["clone"],
                                             "models": [ctx.settings.qwen_tts_model], "max_batch": 1})["tasks"],
                 what="A claims a task")
    lost_id = got[0]["id"]
    w = _worker(tmp_path, "b")
    t = _start(w)
    dispatcher.join(timeout=60)
    assert not dispatcher.is_alive()
    _stop(w, t)
    row = ctx.db.one("SELECT * FROM tts_tasks WHERE id=?", (lost_id,))
    assert row["state"] == "done" and row["attempts"] == 2 and jload(row["result_meta"])["worker_id"] == w.id, row
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["state"] == "completed", (j["stage"], j["state"], j["detail"])
    events = [json_line["event_type"] for json_line in _log(ctx, "app")]
    assert "remote_task_lease_expired" in events


def test_restart_with_same_worker_id_requeues_at_once(ctx, remote, tmp_path):
    q = TaskQueue(ctx)
    tid = q.submit("design", ctx.settings.qwen_voice_design_model, "voice_design",
                   {"texts": ["안녕하세요."], "instruct": "A calm voice.", "seed": 1},
                   key_fields={"texts": ["안녕하세요."], "instruct": "A calm voice.", "seed": 1}, language="Korean")
    api = TestClient(app)
    _api(api, "hello", {"worker_id": "w-same", "protocol": 2, "status": {}})
    tasks = _api(api, "claim", {"worker_id": "w-same", "models": [ctx.settings.qwen_voice_design_model]})["tasks"]
    assert [x["id"] for x in tasks] == [tid]
    assert ctx.db.one("SELECT state FROM tts_tasks WHERE id=?", (tid,))["state"] == "running"
    # the container restarts: same DATA_DIR → same worker id → hello gives the task back without waiting 90 s
    r = _api(api, "hello", {"worker_id": "w-same", "protocol": 2, "status": {}})
    assert r["requeued"] == 1
    row = ctx.db.one("SELECT * FROM tts_tasks WHERE id=?", (tid,))
    assert row["state"] == "queued" and row["worker_id"] is None and row["attempts"] == 1


def test_result_survives_crash_before_upload_via_spool(ctx, remote, tmp_path):
    q = TaskQueue(ctx)
    payload = {"texts": ["첫 문장입니다.", "두 번째."], "instruct": "A male voice.", "seed": 7}
    tid = q.submit("design", ctx.settings.qwen_voice_design_model, "voice_design", payload, key_fields=payload,
                   language="Korean")

    class FlakyClient(ServerClient):
        def result(self, *a, **k):
            raise ServerUnavailable("connection reset (server restarting)")

    cfg = _cfg(tmp_path, "s")
    w1 = Worker(cfg, client=FlakyClient(cfg, http=TestClient(app)),
                runtime=Runtime(cfg, torch=FakeTorch, model_cls=FakeQwenModel), logger=lambda *a, **k: None)
    w1.server = w1.client.hello(w1.id, {})
    assert w1.step()
    assert w1.spool.ids() == [tid]                                  # synthesized, kept on disk
    assert ctx.db.one("SELECT state FROM tts_tasks WHERE id=?", (tid,))["state"] == "running"
    n_calls = len(FakeQwenModel.calls)
    # "killed" here (the kernel drops its id lock); the next start uses the same data dir → same id, spool first
    w1.release_identity()
    w2 = _worker(tmp_path, "s")
    assert w2.id == w1.id
    assert w2._connect()
    row = ctx.db.one("SELECT * FROM tts_tasks WHERE id=?", (tid,))
    assert row["state"] == "done" and w2.spool.ids() == [] and len(FakeQwenModel.calls) == n_calls
    wavs, sr = q.result(row)
    assert len(wavs) == 2 and sr == 24000 and all(len(x) > 1000 for x in wavs)


def test_heartbeat_keeps_the_lease_of_a_long_call(ctx, remote, tmp_path):
    ctx.settings.remote_task_lease_s = 1
    q = TaskQueue(ctx)
    payload = {"texts": ["길게 걸리는 모델 로딩."], "instruct": "A calm voice.", "seed": 3}
    tid = q.submit("design", ctx.settings.qwen_voice_design_model, "voice_design", payload, key_fields=payload,
                   language="Korean")
    FakeQwenModel.load_hook = lambda model_id: time.sleep(2.5)     # 2.5 leases long
    w = _worker(tmp_path, "slow")
    t = _start(w)
    _until(lambda: ctx.db.one("SELECT state FROM tts_tasks WHERE id=?", (tid,))["state"] == "done", 20, "done")
    _stop(w, t)
    row = ctx.db.one("SELECT * FROM tts_tasks WHERE id=?", (tid,))
    assert row["attempts"] == 1, row                                  # never handed to anybody else


def test_pause_while_waiting_loses_nothing_and_resume_reuses_tasks(ctx, engine, fake_groq, remote, tmp_path):
    b, ed = _at_s8_local_voices(ctx, engine, fake_groq)
    store_remote_caps(ctx, ctx.settings.qwen_tts_model, "base", FakeQwenModel.LANGS, "cpu", "earlier")
    api = TestClient(app)
    _api(api, "hello", {"worker_id": "idle", "protocol": 2, "status": {}})   # online, but takes nothing yet
    dispatcher = threading.Thread(target=engine.run_once, daemon=True)
    dispatcher.start()                                                # waits on the first sentence
    _until(lambda: ctx.db.scalar("SELECT COUNT(*) FROM tts_tasks WHERE kind='clone'"), what="tasks queued")
    J.pause_book(ctx, b["id"])
    dispatcher.join(timeout=10)
    assert not dispatcher.is_alive() and J.job_for(ctx, b["id"], ed["id"])["state"] == "paused"
    queued = ctx.db.scalar("SELECT COUNT(*) FROM tts_tasks WHERE kind='clone' AND state='queued'")
    assert queued >= 2                                                # this sentence + prefetched ones stay queued
    assert _api(api, "claim", {"worker_id": "idle", "models": [ctx.settings.qwen_tts_model]})["tasks"] == []
    _api(api, "bye", {"worker_id": "idle"})
    w = _worker(tmp_path)
    t = _start(w)
    J.resume_book(ctx, b["id"])
    run_until_idle(engine)
    _stop(w, t)
    assert J.job_for(ctx, b["id"], ed["id"])["state"] == "completed"
    keys = ctx.db.all("SELECT task_key, COUNT(*) AS n FROM tts_tasks GROUP BY task_key HAVING n > 1")
    assert keys == []
    assert ctx.db.scalar("SELECT MAX(attempts) FROM tts_tasks WHERE kind='clone'") == 1


def test_no_worker_online_waits_for_resource_with_reason(ctx, engine, fake_groq, remote):
    ctx.settings.remote_no_worker_wait_s = 0.2
    b, ed = _at_s8_local_voices(ctx, engine, fake_groq)
    engine.run_once()
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["state"] == "waiting_resource" and "nts-worker" in (j["detail"] or ""), (j["state"], j["detail"])
    assert j["next_retry_at"] and j["next_retry_at"] - time.time() < 60
    ctx.settings.worker_token = ""
    with pytest.raises(ResourceUnavailable, match="WORKER_TOKEN"):
        TaskQueue(ctx).caps(ctx.settings.qwen_tts_model, "base")


def test_sentence_that_keeps_losing_its_worker_is_skipped_for_review(ctx, engine, fake_groq, remote, tmp_path):
    b, ed = _at_s8_local_voices(ctx, engine, fake_groq)
    s = ctx.settings
    s.remote_task_lease_s, s.remote_task_max_attempts = 1, 1
    store_remote_caps(ctx, s.qwen_tts_model, "base", FakeQwenModel.LANGS, "cpu", "killer")
    api = TestClient(app)
    _api(api, "hello", {"worker_id": "killer", "protocol": 2, "status": {}})
    dispatcher = threading.Thread(target=run_until_idle, args=(engine,), daemon=True)
    dispatcher.start()
    got = _until(lambda: _api(api, "claim", {"worker_id": "killer", "kinds": ["clone"], "models": [s.qwen_tts_model],
                                             "max_batch": 1})["tasks"], what="claim")
    w = _worker(tmp_path, "ok")
    t = _start(w)
    dispatcher.join(timeout=60)
    _stop(w, t)
    lost = ctx.db.one("SELECT * FROM tts_tasks WHERE id=?", (got[0]["id"],))
    assert lost["state"] == "failed" and lost["error_code"] == "worker_lost"
    snap = ctx.db.one("SELECT * FROM stage_snapshots WHERE edition_id=? AND stage='S8' ORDER BY version DESC LIMIT 1",
                      (ed["id"],))
    failed = jload(snap["stats_json"])["failed"]
    assert any(v.get("remote") and v["reason"] == "worker_crash" for v in failed.values()), failed
    items = ctx.db.all("SELECT * FROM tts_review_items WHERE edition_id=?", (ed["id"],))
    assert any("음성 생성 실패" in (i["reason"] or "") for i in items), items


# ---------------------------------------------------------------- the API
def test_worker_api_auth_protocol_and_bad_results(ctx, remote):
    api = TestClient(app)
    body = {"worker_id": "x", "protocol": 2, "status": {}}
    assert api.post("/api/worker/v1/hello", json=body, headers={"X-NTS-Client": "1"}).status_code == 401
    assert api.post("/api/worker/v1/hello", json=body, headers={**AUTH, "Authorization": "Bearer nope"}).status_code == 401
    assert api.post("/api/worker/v1/hello", json={**body, "protocol": 99}, headers=AUTH).status_code == 426
    assert api.post("/api/worker/v1/hello", json={**body, "worker_id": "../etc"}, headers=AUTH).status_code == 400
    q = TaskQueue(ctx)
    p = {"texts": ["하나."], "instruct": "x", "seed": 1}
    tid = q.submit("design", ctx.settings.qwen_voice_design_model, "voice_design", p, key_fields=p, language="Korean")
    assert q.submit("design", ctx.settings.qwen_voice_design_model, "voice_design", p, key_fields=p,
                    language="Korean") == tid                         # same call → same row
    r = api.put(f"/api/worker/v1/tasks/{tid}/result?worker_id=x", content=b"\0" * 8,
                headers={**AUTH, "X-NTS-Result": '{"sha256": "0", "lengths": [2]}'})
    assert r.status_code == 400                                       # checksum mismatch never lands
    ctx.settings.worker_token = ""
    assert api.post("/api/worker/v1/hello", json=body, headers=AUTH).status_code == 503


def test_qwen_calls_is_identical_in_server_and_worker():
    a = (NTS / "app" / "providers" / "tts" / "qwen_calls.py").read_bytes()
    b = (WORKER_DIR / "nts_worker" / "qwen_calls.py").read_bytes()
    assert a == b, "nts-worker/nts_worker/qwen_calls.py drifted from nts/app/providers/tts/qwen_calls.py – copy it"


def _log(ctx, kind):
    import json
    p = ctx.settings.logs_dir / f"{kind}.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def test_worker_follows_model_changes_of_the_server(ctx, remote, tmp_path):
    w = _worker(tmp_path, "m")
    w.server = w.client.hello(w.id, {})
    w.server["models"] = {"voice_design": "Qwen/old-VoiceDesign", "tts": "Qwen/old-Base"}   # started before a .env edit
    q = TaskQueue(ctx)
    p = {"texts": ["새 모델로."], "instruct": "A calm voice.", "seed": 2}
    tid = q.submit("design", ctx.settings.qwen_voice_design_model, "voice_design", p, key_fields=p, language="Korean")
    assert w.step() is False                                       # nothing for the old ids – but it learns the new ones
    assert w.server["models"]["voice_design"] == ctx.settings.qwen_voice_design_model
    assert w.step() is True
    assert ctx.db.one("SELECT state FROM tts_tasks WHERE id=?", (tid,))["state"] == "done"


def test_connected_workers_that_cannot_take_work_are_reported(ctx, remote):
    ctx.settings.remote_no_worker_wait_s = 0.2
    api = TestClient(app)
    _api(api, "hello", {"worker_id": "tiny", "protocol": 2,
                        "status": {"name": "laptop", "phase": "waiting_resource",
                                   "waiting_reason": "auto: GPU 없음 → CPU 가용 RAM 3000MB < 필요 7508MB"}})
    q = TaskQueue(ctx)
    p = {"texts": ["메모리가 모자람."], "instruct": "x", "seed": 1}
    tid = q.submit("design", ctx.settings.qwen_voice_design_model, "voice_design", p, key_fields=p, language="Korean")
    with pytest.raises(ResourceUnavailable, match="작업을 받을 수 없습니다.*laptop.*3000MB"):
        q.wait([tid])
