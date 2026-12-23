"""Worker monitor (TASK-067): worker IP recorded on hello / heartbeat / claim (TCP peer; X-Forwarded-For only when
WORKER_TRUST_X_FORWARDED_FOR is on – then its last entry), GET /api/workers response shape (workers with device /
model / IP / connection time / current tasks, local workers with their job, queue by book and kind, recent
done/failed), state classification (online / late / gone; bye → gone at once, kept 24 h), no novel text / token /
error message in the response, the dashboard skipping gone remote rows, Korean labels for every nts-worker phase.
NOT covered: real network / docker userland-proxy addresses, a real reverse proxy."""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api import workers_view as WV
from app.api.main import app
from app.providers.tts.remote import TaskQueue, online_workers
from app.storage.db import jdump, jload, utcnow

TOKEN = "monitor-token-0123456789abcdef-secret"
AUTH = {"Authorization": f"Bearer {TOKEN}", "X-NTS-Client": "1"}
NOVEL = "비밀문장 – 이 소설 본문은 화면에 나오면 안 된다"
ROOT = Path(__file__).resolve().parent.parent


def _from(ip: str) -> TestClient:
    """TestClient whose requests come from `ip` (rewrites the ASGI scope's client address)."""
    async def asgi(scope, receive, send):
        if scope["type"] == "http":
            scope = {**scope, "client": (ip, 40000)}
        await app(scope, receive, send)
    return TestClient(asgi)


def _ago(s: float) -> str:
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=s)).isoformat(timespec="milliseconds")


@pytest.fixture
def remote(ctx):
    s = ctx.settings
    s.tts_backend, s.worker_token = "remote", TOKEN
    s.remote_task_lease_s, s.remote_worker_timeout_s = 90, 60.0
    yield s


def _post(c: TestClient, path: str, body: dict, headers: dict | None = None) -> dict:
    r = c.post(f"/api/worker/v1/{path}", json=body, headers={**AUTH, **(headers or {})})
    assert r.status_code == 200, r.text
    return r.json()


def _info(ctx, wid: str) -> dict:
    return jload(ctx.db.one("SELECT info FROM worker_status WHERE worker_id=?", (f"remote:{wid}",))["info"], {})


def _book(ctx, title="모니터 테스트 책") -> tuple[str, str]:
    now = utcnow()
    with ctx.db.tx():
        ctx.db.insert("books", {"id": "bk_mon", "title": title, "upload_kind": "txt", "original_path": "x",
                                "original_sha256": "0", "original_size": 1, "uploaded_at": now,
                                "requested_target_language": "ko", "priority": 1, "created_at": now,
                                "updated_at": now})
        ctx.db.insert("editions", {"id": "ed_mon", "book_id": "bk_mon", "target_language": "ko", "status": "active",
                                   "created_at": now, "updated_at": now})
    return "bk_mon", "ed_mon"


def _queue(ctx, n: int, kind="clone", urgent=True) -> list[str]:
    q = TaskQueue(ctx)
    q.job = {"id": None, "book_id": "bk_mon", "edition_id": "ed_mon", "stage": "S8"}
    q._snapshot_id = lambda: None
    ids = []
    for i in range(n):
        p = {"texts": [f"{NOVEL} {kind} {i}"], "voice": {"ref_path": "voices/secret_ref.wav", "ref_text": NOVEL},
             "seed": i}
        ids.append(q.submit(kind, ctx.settings.qwen_tts_model, "base", p, key_fields=p, voice_id="v1",
                            language="Korean", urgent=urgent))
    return ids


STATUS = {"name": "gpu-box", "version": "0.9.1", "device": "cuda:0", "device_mode": "auto", "dtype": "bfloat16",
          "gpu": "NVIDIA RTX 4090", "gpu_total_mb": 24564, "gpu_free_mb": 20000, "rss_mb": 3100, "avail_mb": 50000,
          "total_mb": 64000, "cpu_threads": 16, "phase": "synth", "phase_since": None, "model": "Qwen/Qwen3-TTS-Base",
          "max_batch": 8, "done_total": 42, "rtf": 0.31, "started_at": None, "host": "gpu-box.lan", "pid": 4242,
          "busy": True}


# ------------------------------------------------------------------ IP recording
def test_ip_recorded_on_hello_heartbeat_claim_and_change(ctx, remote):
    a = _from("203.0.113.7")
    _post(a, "hello", {"worker_id": "w1", "protocol": 2, "status": {"name": "w1"}})
    i = _info(ctx, "w1")
    assert i["ip"] == i["ip_first"] == "203.0.113.7" and i["ip_first_at"] and "ip_prev" not in i
    _post(a, "heartbeat", {"worker_id": "w1", "tasks": [], "status": {"name": "w1"}})
    assert _info(ctx, "w1")["ip"] == "203.0.113.7" and "ip_changed_at" not in _info(ctx, "w1")
    _book(ctx)
    _queue(ctx, 1)
    b = _from("198.51.100.9")                                      # the worker's address changed (DHCP / VPN)
    got = _post(b, "claim", {"worker_id": "w1", "kinds": ["clone"], "models": [ctx.settings.qwen_tts_model]})
    assert len(got["tasks"]) == 1
    i = _info(ctx, "w1")
    assert i["ip"] == "198.51.100.9" and i["ip_prev"] == "203.0.113.7" and i["ip_changed_at"]
    assert i["ip_first"] == "203.0.113.7"                         # first address of this connection kept
    _post(b, "heartbeat", {"worker_id": "w1", "tasks": [], "status": {}})
    assert _info(ctx, "w1")["ip_prev"] == "203.0.113.7"             # no new change
    _post(b, "hello", {"worker_id": "w1", "protocol": 2, "status": {}})   # a new connection starts from here
    assert _info(ctx, "w1")["ip_first"] == "198.51.100.9"


def test_x_forwarded_for_ignored_by_default_and_last_entry_when_trusted(ctx, remote):
    a = _from("172.17.0.1")                                        # docker gateway (userland-proxy)
    _post(a, "hello", {"worker_id": "w1", "protocol": 2, "status": {}},
          headers={"X-Forwarded-For": "6.6.6.6"})
    assert _info(ctx, "w1")["ip"] == "172.17.0.1"                  # a worker cannot fake its address
    remote.worker_trust_forwarded_for = True
    _post(a, "heartbeat", {"worker_id": "w1", "tasks": [], "status": {}},
          headers={"X-Forwarded-For": "6.6.6.6, 192.0.2.44"})      # the proxy appended the real peer last
    assert _info(ctx, "w1")["ip"] == "192.0.2.44"
    _post(a, "heartbeat", {"worker_id": "w1", "tasks": [], "status": {}}, headers={"X-Forwarded-For": "junk"})
    assert _info(ctx, "w1")["ip"] == "172.17.0.1"                  # not an address → TCP peer


def test_testclient_host_is_not_an_ip_and_is_skipped(ctx, remote):
    _post(TestClient(app), "hello", {"worker_id": "w1", "protocol": 2, "status": {}})
    assert "ip" not in _info(ctx, "w1")


# ------------------------------------------------------------------ API shape
def test_workers_api_shape_tasks_jobs_queue_and_no_secrets(ctx, remote, engine):
    _book(ctx)
    a = _from("203.0.113.7")
    _post(a, "hello", {"worker_id": "w1", "protocol": 2, "status": {**STATUS, "phase_since": _ago(30),
                                                                    "started_at": _ago(900)}})
    _queue(ctx, 3)
    _queue(ctx, 2, kind="design", urgent=False)
    with ctx.db.tx():
        ctx.db.execute("UPDATE tts_tasks SET kind='design' WHERE kind='design'")
    got = _post(a, "claim", {"worker_id": "w1", "kinds": ["clone"], "models": [ctx.settings.qwen_tts_model],
                             "max_batch": 8, "loaded_model": ctx.settings.qwen_tts_model})
    assert len(got["tasks"]) == 3
    with ctx.db.tx():  # one finished, one failed earlier (with an error message that must not be shown)
        ctx.db.execute("UPDATE tts_tasks SET state='failed', error=?, error_code='empty_audio' WHERE id IN "
                       "(SELECT id FROM tts_tasks WHERE kind='design' LIMIT 1)", (f"bad: {NOVEL}",))
    # a local text worker holding a job (activity with a sentence head must not leak either)
    now = utcnow()
    with ctx.db.tx():
        ctx.db.insert("jobs", {"id": "jb_mon", "book_id": "bk_mon", "edition_id": "ed_mon", "scope_type": "edition",
                               "stage": "S4", "state": "running", "lease_owner": engine.worker_id,
                               "lease_until": 9e12, "completed_units": 3, "total_units": 10, "unit_type": "chunk",
                               "stage_started_at": _ago(125), "created_at": now, "updated_at": now})
    engine._activity = {"job_id": "jb_mon", "stage": "S4", "phase": "synth", "since": _ago(5),
                        "seg": {"head": NOVEL}, "voice_name": "비밀인물"}
    engine.heartbeat(engine._worker_info())

    d = TestClient(app).get("/api/workers").json()
    assert set(d) >= {"server_time", "tts_backend", "thresholds", "summary", "workers", "queue", "orphan_tasks"}
    w = next(x for x in d["workers"] if x["kind"] == "remote")
    assert w["state"] == "online" and w["worker_id"] == "w1" and w["name"] == "gpu-box"
    assert w["ip"] == "203.0.113.7" and w["host"] == "gpu-box.lan" and w["version"] == "0.9.1"
    assert w["device"] == "cuda:0" and w["gpu"] == "NVIDIA RTX 4090" and w["gpu_total_mb"] == 24564
    assert w["model"] == "Qwen3-TTS-Base" and w["rtf"] == 0.31 and w["done_total"] == 42 and w["rss_mb"] == 3100
    assert w["restarts"] == 0 and w["connected_s"] is not None and w["connected_s"] < 60
    assert w["phase"] == "synth" and 25 <= w["phase_s"] <= 90 and w["heartbeat_s"] < 60
    [t] = w["tasks"]                                               # 3 sentences grouped into one row
    assert t["book_title"] == "모니터 테스트 책" and t["target_language"] == "ko" and t["stage"] == "S8"
    assert t["kind"] == "clone" and t["tasks"] == 3 and t["urgent"] == 3 and t["attempts_max"] == 1
    assert 0 < t["lease_left_s"] <= 90 and t["claimed_s"] < 60
    loc = next(x for x in d["workers"] if x["id"] == engine.worker_id)
    assert loc["kind"] == "tts_dispatch" and loc["dispatch"] and loc["state"] == "online" and loc["phase"] == "synth"
    [j] = loc["jobs"]
    assert j["stage"] == "S4" and j["completed_units"] == 3 and j["total_units"] == 10 and 120 <= j["stage_s"] < 200
    q = d["queue"]["tts"]
    assert q["queued"] == 1 and q["running"] == 3 and q["failed"] == 1 and q["urgent"] == 0
    assert q["by_kind"] == {"design": 1}
    [bb] = q["by_book"]
    assert bb["book_title"] == "모니터 테스트 책" and bb["kind"] == "design" and bb["queued"] == 1
    assert [r["error_code"] for r in q["recent"]] == ["empty_audio"] and "error" not in q["recent"][0]
    assert d["queue"]["jobs"] == {"running": 1}
    assert d["summary"]["online"] == 2
    raw = json.dumps(d, ensure_ascii=False)
    for secret in (TOKEN, NOVEL, "비밀문장", "secret_ref", "비밀인물", "payload", "ref_text"):
        assert secret not in raw, secret


# ------------------------------------------------------------------ states
def test_state_online_late_gone_and_bye(ctx, remote):
    a = _from("203.0.113.7")
    for wid in ("fresh", "slow", "dead", "old"):
        _post(a, "hello", {"worker_id": wid, "protocol": 2, "status": {"name": wid}})
    th = WV.thresholds(remote)
    assert th["remote_heartbeat_s"] == 20.0 and th["remote_late_s"] == 40.0 and th["remote_gone_s"] == 60.0
    with ctx.db.tx():
        ctx.db.execute("UPDATE worker_status SET heartbeat_at=? WHERE worker_id='remote:slow'", (_ago(45),))
        ctx.db.execute("UPDATE worker_status SET heartbeat_at=? WHERE worker_id='remote:dead'", (_ago(600),))
        ctx.db.execute("UPDATE worker_status SET heartbeat_at=? WHERE worker_id='remote:old'", (_ago(25 * 3600),))
        ctx.db.execute("INSERT INTO worker_status VALUES('h-text-1-a','text',?,'{}')", (_ago(70),))
    _post(a, "bye", {"worker_id": "fresh"})
    d = TestClient(app).get("/api/workers").json()
    st = {w["worker_id"]: (w["state"], w["gone_reason"]) for w in d["workers"]}
    assert st == {"fresh": ("gone", "bye"), "slow": ("late", None), "dead": ("gone", "timeout"),
                  "h-text-1-a": ("late", None)}, st                # 'old' (> 24 h) is not listed
    assert d["summary"] == {"online": 0, "late": 2, "gone": 2}
    assert [w["worker_id"] for w in d["workers"]][:2] == ["slow", "h-text-1-a"]   # live first, gone last
    # the dispatcher sees the stopped worker as offline, the dashboard does not list gone remote rows
    assert {w["worker_id"] for w in online_workers(ctx)} == {"remote:slow"}
    dash = TestClient(app).get("/api/dashboard").json()
    assert {w["worker_id"] for w in dash["workers"]} == {"h-text-1-a", "remote:slow"} and dash["stale_workers"] == 0
    # a graceful stop then start is not counted as a restart; a hello after a silent death is
    _post(a, "hello", {"worker_id": "fresh", "protocol": 2, "status": {}})
    _post(a, "hello", {"worker_id": "dead", "protocol": 2, "status": {}})
    assert _info(ctx, "fresh")["restarts"] == 0 and _info(ctx, "fresh")["stopped_at"] is None
    assert _info(ctx, "dead")["restarts"] == 1
    assert ctx.db.one("SELECT 1 FROM worker_status WHERE worker_id='remote:old'") is None   # pruned by hello


def test_classify_local_thresholds(ctx):
    th = WV.thresholds(ctx.settings)
    assert WV.classify("text", 10, {}, th) == "online"
    assert WV.classify("text", 60, {}, th) == "late"
    assert WV.classify("tts", 301, {}, th) == "gone"
    assert WV.classify("remote", 1, {"stopped_at": utcnow()}, th) == "gone"


def test_recover_keeps_remote_rows_for_a_day(ctx, engine):
    with ctx.db.tx():
        ctx.db.execute("INSERT INTO worker_status VALUES('remote:a','remote',?,?)", (_ago(3600), jdump({})))
        ctx.db.execute("INSERT INTO worker_status VALUES('remote:b','remote',?,?)", (_ago(25 * 3600), jdump({})))
        ctx.db.execute("INSERT INTO worker_status VALUES('x-text-1-a','text',?,'{}')", (_ago(3600),))
    engine.recover()
    left = {r["worker_id"] for r in ctx.db.all("SELECT worker_id FROM worker_status")}
    assert "remote:a" in left and "remote:b" not in left and "x-text-1-a" not in left


# ------------------------------------------------------------------ labels
def test_every_worker_phase_and_kind_has_a_korean_label():
    src = (ROOT / "app/web/static/labels.js").read_text(encoding="utf-8")
    labels = json.loads(re.search(r"/\*LABELS-JSON-BEGIN\*/(.*?)/\*LABELS-JSON-END\*/", src, re.S).group(1))
    wsrc = "".join(p.read_text(encoding="utf-8") for p in (ROOT.parent / "nts-worker" / "nts_worker").glob("*.py"))
    phases = set(re.findall(r'_phase\("([a-z_]+)"', wsrc)) | set(re.findall(r'phase="([a-z_]+)"', wsrc))
    phases |= set(re.findall(r'"phase": "([a-z_]+)"', wsrc)) | {"stopped", "model_loaded", "finalize"}
    assert phases >= {"idle", "synth", "model_loading", "waiting_resource"}, phases
    missing = sorted(p for p in phases if p not in labels["worker_phase"])
    assert not missing, missing
    for cat, codes in (("worker_state", ("online", "late", "gone")), ("worker_gone", ("bye", "timeout")),
                       ("worker_kind", ("remote", "tts_dispatch", "tts", "gpu", "cpu", "all", "text", "other")),
                       ("tts_task_kind", ("design", "clone", "caps")),
                       ("tts_task_state", ("queued", "running", "done", "failed"))):
        assert all(re.search(r"[가-힣]", labels[cat][c]) for c in codes), cat
