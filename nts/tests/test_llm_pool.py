"""TASK-091 step 4: one text-AI worker service for every connection (`python -m app.llm_worker --all`): a thread per
connection, a connection added on the settings screen gets its thread on the next rescan, a deleted one's thread
stops; calls of two NVIDIA accounts go through the queue to their own thread and key; worker screen: one card per
connection with switch, state and usage. Fake servers only."""
from __future__ import annotations

import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from app import worker_toggles as WT
from app.api.main import app
from app.providers import connections as C
from app.providers import llm_queue as LQ
from app.providers import routes as RT
from app.providers.text_ai import client_for, make_client
from tests.fakes_nvidia import NV_KEY, NV_MODEL, FakeNvidia
from tests.conftest import add_conn, drop_key, ensure_conn

KEY_B = "nvapi-ACCOUNT-B-9876543210zyxwvuSECRET"


def _until(fn, timeout=20.0, what="condition"):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.05)
    raise AssertionError(f"timeout waiting for {what}")


@pytest.fixture
def pool(ctx):
    fake = FakeNvidia()
    fake.keys.add(KEY_B)
    s = ctx.settings
    ensure_conn(ctx, "nvidia", key=NV_KEY)            # TASK-092: connections in the DB (no .env connection)
    add_conn(ctx, "cloudflare", "cloudflare")
    drop_key(ctx, "cloudflare")                       # a connection without a key
    s.llm_workers, s.llm_no_worker_wait_s = "on", 2.0
    stop = threading.Event()
    p = LQ.LLMWorkerPool(ctx, name="pool1", stop_event=stop,
                         client_factory=lambda cid: make_client(cid, s, ctx.db, ctx.log, transport=fake.transport()))
    p.RESCAN_S = 0.2
    t = threading.Thread(target=p.run_forever, daemon=True)
    t.start()
    yield p, fake
    stop.set()
    t.join(timeout=30)


def _queued_router(ctx, purpose="analysis"):
    from app.providers.text_router import RoutedChatClient
    cache = {}

    def factory(cid):
        if cid not in cache:
            cache[cid] = LQ.QueuedChatClient(make_client(cid, ctx.settings, ctx.db, ctx.log), ctx)
        return cache[cid]
    return RoutedChatClient(ctx, purpose, factory)


def _ask(r, unit):
    return r.chat_json(stage="S2", purpose="analysis", model="x", book_id="b1", unit_id=unit,
                       messages=[{"role": "system", "content": "You annotate a novel. Return JSON."},
                                 {"role": "user", "content": json.dumps({"character_registry": [], "segments": []})}],
                       max_tokens=1024)


def test_pool_threads_follow_connections_and_accounts_stay_separate(ctx, pool):
    p, fake = pool
    s = ctx.settings
    _until(lambda: {"groq", "cloudflare", "nvidia"} <= set(p.workers), what="threads for the connections")
    _until(lambda: LQ.online(ctx, "nvidia"), what="nvidia thread online")
    # a connection added on the screen gets its own thread without restarting anything
    C.create(ctx.db, s, ctx.log, kind="nvidia", name="계정 B", api_key=KEY_B, limits={"daily_request_limit": 50})
    _until(lambda: "nvidia-2" in p.workers and LQ.online(ctx, "nvidia-2"), what="thread for nvidia-2")
    C.update(ctx.db, s, ctx.log, "nvidia", limits={"daily_request_limit": 1})
    RT.save(ctx.db, "analysis", [{"conn": "nvidia", "model": NV_MODEL}, {"conn": "nvidia-2", "model": NV_MODEL}])
    r = _queued_router(ctx)
    for i in range(3):
        _ask(r, f"u{i}")
    rows = ctx.db.all("SELECT provider, worker_id FROM api_requests ORDER BY started_at")
    assert [x["provider"] for x in rows] == ["nvidia", "nvidia-2", "nvidia-2"], rows   # A's cap → B
    assert {x["worker_id"] for x in rows} == {"llm:nvidia:pool1", "llm:nvidia-2:pool1"}
    assert fake.used_keys == [NV_KEY, KEY_B, KEY_B]
    info = json.loads(ctx.db.one("SELECT info FROM worker_status WHERE worker_id='llm:nvidia-2:pool1'")["info"])
    assert info["conn_name"] == "계정 B" and info["conn_kind"] == "nvidia" and info["pool"] == "pool1"
    # worker screen: one card per connection with switch, state, usage – never a key
    WT.set_enabled(ctx, "llm:groq", False)
    ov = TestClient(app).get("/api/workers").json()
    cards = {x["id"]: x for x in ov["text_connections"]}
    assert set(cards) == {"groq", "cloudflare", "nvidia", "nvidia-2"}
    assert cards["groq"]["state"] == "user_disabled" and cards["cloudflare"]["state"] == "no_key"
    assert cards["nvidia"]["state"] == "quota" and cards["nvidia"]["held"][0]["model"] == NV_MODEL
    assert cards["nvidia-2"]["state"] == "ready" and cards["nvidia-2"]["usage"]["requests_24h"] == 2
    assert cards["nvidia-2"]["thread"][0]["state"] == "online" and cards["nvidia-2"]["key_hint"] == "nvap…CRET"
    sw = {x["key"]: x for x in ov["switches"]}
    assert sw["llm:nvidia-2"]["name"] == "계정 B" and sw["llm:nvidia-2"]["conn_kind"] == "nvidia"
    blob = json.dumps(ov)
    assert KEY_B not in blob and NV_KEY not in blob
    # deleting the connection stops its thread (its history stays)
    C.delete(ctx.db, s, ctx.log, "nvidia-2")
    _until(lambda: "nvidia-2" not in p.workers, what="thread of the deleted connection stopped")
    _until(lambda: not LQ.online(ctx, "nvidia-2"), what="nvidia-2 offline")
    assert ctx.db.scalar("SELECT COUNT(*) FROM api_requests WHERE provider='nvidia-2'") == 2


def test_llm_worker_cli_accepts_connection_ids(ctx):
    import subprocess
    import sys
    r = subprocess.run([sys.executable, "-m", "app.llm_worker", "--help"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "--all" in r.stdout and "--provider" in r.stdout
