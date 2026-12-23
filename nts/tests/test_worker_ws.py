"""nts-worker over the WebSocket channel (TASK-068): a real uvicorn server (real WebSocket stack, the `websockets`
library on both ends), the real nts_worker package (WsClient, reconnects) with the fake Qwen model, and a small TCP
proxy between them to cut the network.

Covered: handshake auth (no / wrong token → 401, no WORKER_TOKEN on the server → 503, token never in the URL),
protocol mismatch (426 + close), work pushed as soon as a task is queued (no HTTP claim at all), a network cut in the
middle of a synthesis (worker shown 'disconnected' at once, task stays leased, reconnect continues it – attempts 1,
nothing requeued, synthesized once), a server restart (results finished meanwhile wait in the spool, uploaded after
the reconnect; rows marked disconnected at API start-up), a worker that never comes back (lease runs out → another
worker gets it pushed), a silent connection closed after REMOTE_WORKER_TIMEOUT_S, hello `held` over HTTP, and the
worker screen fields (transport, reconnects, last disconnect).
NOT covered: real networks between machines, corporate HTTP proxies, real Qwen3-TTS."""
from __future__ import annotations

import json
import socket
import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect as ws_connect

from app.api import worker_ws
from app.api.main import app
from app.api.workers_view import overview
from app.providers.tts.remote import TaskQueue, online_workers
from app.storage.db import jload
from tests.fakes import FakeQwenModel, FakeTorch

NTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(NTS.parent / "nts-worker"))

from nts_worker.config import Config  # noqa: E402
from nts_worker.runtime import Runtime  # noqa: E402
from nts_worker.worker import Worker  # noqa: E402
from nts_worker.ws_client import WsClient, ws_url  # noqa: E402

TOKEN = "test-worker-token-ws-0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}", "X-NTS-Client": "1"}


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Server:
    """uvicorn in a thread on a fixed port, stoppable and restartable (graceful stop = close code 1012)."""

    def __init__(self):
        self.port = _free_port()
        self.srv = self.th = None

    def start(self):
        self.srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning",
                                                 lifespan="on", ws_ping_interval=5, ws_ping_timeout=5))
        self.th = threading.Thread(target=self.srv.run, daemon=True)
        self.th.start()
        t0 = time.time()
        while not self.srv.started and time.time() - t0 < 10:
            time.sleep(0.02)
        assert self.srv.started

    def stop(self):
        self.srv.should_exit = True
        self.th.join(15)
        assert not self.th.is_alive()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"


class Proxy:
    """TCP forwarder: cut() drops every open connection like a broken network, blocked=True refuses new ones."""

    def __init__(self, target_port: int):
        self.target = target_port
        self.ls = socket.socket()
        self.ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.ls.bind(("127.0.0.1", 0))
        self.ls.listen(16)
        self.port = self.ls.getsockname()[1]
        self.blocked = False
        self.pairs: list = []
        self._closed = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self._closed:
            try:
                c, _ = self.ls.accept()
            except OSError:
                return
            if self.blocked:
                c.close()
                continue
            try:
                u = socket.create_connection(("127.0.0.1", self.target), timeout=5)
                u.settimeout(None)
            except OSError:
                c.close()
                continue
            self.pairs.append((c, u))
            for a, b in ((c, u), (u, c)):
                threading.Thread(target=self._pump, args=(a, b), daemon=True).start()

    @staticmethod
    def _pump(a, b):
        try:
            while True:
                d = a.recv(65536)
                if not d:
                    break
                b.sendall(d)
        except OSError:
            pass
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def cut(self):
        pairs, self.pairs = self.pairs, []
        for c, u in pairs:
            for s in (c, u):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                s.close()

    def close(self):
        self._closed = True
        self.cut()
        self.ls.close()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"


@pytest.fixture
def remote(ctx, monkeypatch):
    s = ctx.settings
    s.tts_backend, s.worker_token = "remote", TOKEN
    s.remote_no_worker_wait_s, s.remote_task_lease_s, s.remote_worker_timeout_s = 8.0, 30, 30.0
    s.worker_ws_check_s = 0.1
    for k in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(k, "127.0.0.1,localhost")
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(k, raising=False)
    yield s


@pytest.fixture
def server(remote):
    srv = Server()
    srv.start()
    yield srv
    if srv.th.is_alive():
        srv.stop()


_RUNNING: list = []


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    FakeQwenModel.generate_hook = None
    while _RUNNING:
        x = _RUNNING.pop()
        if isinstance(x, Proxy):
            x.close()
        else:
            w, t = x
            w.stop()
            t.join(timeout=20)


def _worker(tmp_path, url: str, name="w1", **kw):
    cfg = Config(server_url=url, token=TOKEN, name=name, device="cpu", poll_s=0.05, min_free_mb=0,
                 data_dir=tmp_path / f"worker-{name}", transport="ws", reconnect_min_s=0.2, reconnect_max_s=1.0,
                 ws_ping_s=5.0, request_timeout_s=10.0, **kw)
    logs: list = []
    w = Worker(cfg, runtime=Runtime(cfg, torch=FakeTorch, model_cls=FakeQwenModel),
               logger=lambda ev, level="INFO", **f: logs.append((ev, level, f)))
    return w, logs


def _start(w):
    t = threading.Thread(target=w.run, daemon=True)
    t.start()
    _RUNNING.append((w, t))
    return t


def _proxy(port):
    p = Proxy(port)
    _RUNNING.append(p)
    return p


def _until(cond, timeout=15.0, what="condition"):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = cond()
        if v:
            return v
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def _submit(ctx, text="안녕하세요.", seed=1):
    payload = {"texts": [text], "instruct": "A calm voice.", "seed": seed}
    return TaskQueue(ctx).submit("design", ctx.settings.qwen_voice_design_model, "voice_design", payload,
                                 key_fields=payload, language="Korean")


def _row(ctx, tid):
    return ctx.db.one("SELECT * FROM tts_tasks WHERE id=?", (tid,))


def _info(ctx, wid):
    r = ctx.db.one("SELECT info FROM worker_status WHERE worker_id=?", (f"remote:{wid}",))
    return jload(r["info"], {}) if r else {}


def _card(ctx, wid):
    return next(w for w in overview(ctx)["workers"] if w["worker_id"] == wid)


def _events(logs, ev):
    return [f for e, _, f in logs if e == ev]


class Gate:
    """generate_hook that holds a synthesis until released (and says when one started)."""

    def __init__(self):
        self.started, self.go = threading.Event(), threading.Event()

    def __call__(self, kind):
        self.started.set()
        assert self.go.wait(30)


# ------------------------------------------------------------------ handshake
def test_handshake_auth_and_protocol(ctx, server, remote):
    url = ws_url(server.url)
    assert url == f"ws://127.0.0.1:{server.port}/api/worker/v1/ws" and TOKEN not in url
    for headers in ({}, {"Authorization": "Bearer nope"}):
        with pytest.raises(InvalidStatus) as e:
            ws_connect(url, additional_headers=headers, proxy=None, open_timeout=5)
        assert e.value.response.status_code == 401
    remote.worker_token = ""
    with pytest.raises(InvalidStatus) as e:
        ws_connect(url, additional_headers={"Authorization": f"Bearer {TOKEN}"}, proxy=None, open_timeout=5)
    assert e.value.response.status_code == 503 and b"WORKER_TOKEN" in e.value.response.body
    remote.worker_token = TOKEN
    with ws_connect(url, additional_headers={"Authorization": f"Bearer {TOKEN}"}, proxy=None, open_timeout=5) as ws:
        ws.send(json.dumps({"type": "hello", "rid": 1, "worker_id": "old", "protocol": 1, "status": {}}))
        r = json.loads(ws.recv(timeout=5))
        assert r == {"type": "reply", "rid": 1, "ok": False, "status": 426, "message": r["message"]}
        assert "protocol" in r["message"]
        with pytest.raises(Exception):
            ws.recv(timeout=5)
        assert ws.close_code == 4426
    assert ctx.db.one("SELECT 1 FROM worker_status WHERE worker_id='remote:old'") is None


def test_wrong_token_worker_keeps_retrying_and_logs_once(ctx, server, tmp_path):
    w, logs = _worker(tmp_path, server.url)
    w.cfg.token = "wrong"
    w.client = WsClient(w.cfg, log=w.log)
    w.pushes = True
    _start(w)
    _until(lambda: w.status.get("phase") == "server_refused", what="refused")
    time.sleep(2.5)                                   # several retries (max 1 s apart here)
    refused = _events(logs, "server_refused")
    assert len(refused) == 1 and refused[0]["status"] == 401, refused   # logged once, not per retry
    assert w.client.state == "refused"


# --------------------------------------------------------------------- push
def test_queued_task_is_pushed_at_once_without_http_claim(ctx, server, tmp_path):
    w, logs = _worker(tmp_path, server.url)
    w.client.http.claim = lambda *a, **k: pytest.fail("the ws transport must not poll claim over HTTP")
    _start(w)
    _until(lambda: _info(ctx, w.id).get("ws_connected") is True, what="connected")
    info = _info(ctx, w.id)
    assert info["transport"] == "ws" and info["reconnects"] == 0
    assert [x["worker_id"] for x in online_workers(ctx)] == [f"remote:{w.id}"]
    time.sleep(0.5)                                   # idle and ready: nothing to do yet
    t0 = time.time()
    tid = _submit(ctx)
    _until(lambda: _row(ctx, tid)["state"] in ("running", "done"), 5, "pushed")
    assert time.time() - t0 < 2.0                     # pushed within a few server checks (0.1 s), not a poll interval
    _until(lambda: _row(ctx, tid)["state"] == "done", 15, "done")
    row = _row(ctx, tid)
    assert row["attempts"] == 1 and jload(row["result_meta"], {})["worker_id"] == w.id
    card = _card(ctx, w.id)
    assert card["state"] == "online" and card["transport"] == "ws" and card["ws_connected"] is True
    assert card["reconnects"] == 0 and card["connected_s"] is not None


# ------------------------------------------------------------- network cut
def test_network_cut_mid_synthesis_keeps_the_task_and_reconnect_continues(ctx, server, tmp_path):
    proxy = _proxy(server.port)
    w, logs = _worker(tmp_path, proxy.url)
    gate = Gate()
    FakeQwenModel.generate_hook = gate
    _start(w)
    _until(lambda: _info(ctx, w.id).get("ws_connected") is True, what="connected")
    tid = _submit(ctx)
    assert gate.started.wait(10)                       # synthesizing now
    assert _row(ctx, tid)["state"] == "running"
    proxy.blocked = True
    proxy.cut()                                        # network gone (no close frame)
    _until(lambda: _info(ctx, w.id).get("ws_connected") is False, 10, "server notices the cut")
    card = _card(ctx, w.id)
    assert card["state"] == "gone" and card["gone_reason"] == "disconnected"
    assert card["disconnect_reason"] == "connection_lost" and card["tasks_held"] == 1
    assert [x["worker_id"] for x in overview(ctx)["orphan_tasks"]] == [w.id]
    row = _row(ctx, tid)
    assert row["state"] == "running" and row["worker_id"] == w.id      # kept for the lease, not requeued
    _until(lambda: _events(logs, "ws_disconnected"), 10, "worker notices")
    time.sleep(1.5)                                    # a few failed reconnects (proxy refuses)
    assert len(_events(logs, "ws_disconnected")) == 1
    proxy.blocked = False
    _until(lambda: _info(ctx, w.id).get("ws_connected") is True, 15, "reconnected")
    gate.go.set()
    _until(lambda: _row(ctx, tid)["state"] == "done", 15, "done")
    row = _row(ctx, tid)
    assert row["attempts"] == 1 and jload(row["result_meta"], {})["worker_id"] == w.id
    assert len([c for c in FakeQwenModel.calls if c[0] == "design"]) == 1   # synthesized once
    hellos = [json.loads(x) for x in (ctx.settings.logs_dir / "app.jsonl").read_text().splitlines()
              if '"remote_worker_hello"' in x]
    assert hellos[-1]["counts"]["requeued"] == 0 and hellos[-1]["counts"]["kept"] == 1
    card = _card(ctx, w.id)
    assert card["state"] == "online" and card["reconnects"] == 1 and card["disconnect_reason"] == "connection_lost"
    assert card["disconnected_at"] and card["worker_disconnect_reason"]
    rec = _events(logs, "ws_reconnected")
    assert rec and rec[-1]["kept"] == 1 and rec[-1]["reconnects"] == 1


def test_server_restart_spooled_result_uploaded_after_reconnect(ctx, server, tmp_path):
    w, logs = _worker(tmp_path, server.url)
    gate = Gate()
    FakeQwenModel.generate_hook = gate
    _start(w)
    _until(lambda: _info(ctx, w.id).get("ws_connected") is True, what="connected")
    tid = _submit(ctx)
    assert gate.started.wait(10)
    server.stop()                                      # graceful: close code 1012 to the worker
    assert _info(ctx, w.id)["disconnect_reason"] == "server_restart"
    gate.go.set()                                      # finishes while the server is down → spool
    _until(lambda: w.spool.ids() == [tid], 10, "spooled")
    assert _events(logs, "ws_disconnected")[0]["reason"] == "server restart"
    tid2 = _submit(ctx, "두 번째 문장.", seed=2)        # queued while the server is down
    # rows that still said "connected" are reset when the API starts (no socket can be open yet)
    with ctx.db.tx():
        ctx.db.execute("UPDATE worker_status SET info=json_set(info,'$.ws_connected',json('true')) WHERE worker_id=?",
                       (f"remote:{w.id}",))
    server.start()
    _until(lambda: _row(ctx, tid)["state"] == "done", 20, "spooled result uploaded")
    _until(lambda: _row(ctx, tid2)["state"] == "done", 20, "new task pushed after the reconnect")
    assert _row(ctx, tid)["attempts"] == 1 and w.spool.ids() == []
    assert len([c for c in FakeQwenModel.calls if c[0] == "design"]) == 2
    assert _info(ctx, w.id)["reconnects"] >= 1


def test_api_start_marks_stale_connections_disconnected(ctx, remote):
    api = TestClient(app)
    api.post("/api/worker/v1/hello", json={"worker_id": "a", "protocol": 2, "status": {}}, headers=AUTH)
    with ctx.db.tx():
        ctx.db.execute("UPDATE worker_status SET info=json_set(info,'$.transport','ws','$.ws_connected',json('true'))")
    assert worker_ws.reset_connections(ctx) == 1
    i = _info(ctx, "a")
    assert i["ws_connected"] is False and i["disconnect_reason"] == "server_restart"
    assert online_workers(ctx) == [] and _card(ctx, "a")["gone_reason"] == "disconnected"


# ---------------------------------------------------------- lease expiry
def test_worker_that_does_not_come_back_loses_the_task_to_another(ctx, server, remote, tmp_path):
    remote.remote_task_lease_s = 1
    proxy = _proxy(server.port)
    a, _ = _worker(tmp_path, proxy.url, name="a")
    gate = Gate()
    FakeQwenModel.generate_hook = gate
    _start(a)
    _until(lambda: _info(ctx, a.id).get("ws_connected") is True, what="a connected")
    tid = _submit(ctx)
    assert gate.started.wait(10)
    proxy.blocked = True
    proxy.cut()                                        # a is gone for good
    FakeQwenModel.generate_hook = None
    b, _ = _worker(tmp_path, server.url, name="b")
    _start(b)
    _until(lambda: _row(ctx, tid)["state"] == "done", 20, "b finishes it after a's lease ran out")
    row = _row(ctx, tid)
    assert jload(row["result_meta"], {})["worker_id"] == b.id and row["attempts"] == 2
    gate.go.set()


def test_silent_connection_is_closed_and_shown(ctx, server, remote):
    remote.remote_worker_timeout_s = 1.0               # (the server's floor is 5 s)
    with ws_connect(ws_url(server.url), additional_headers={"Authorization": f"Bearer {TOKEN}"}, proxy=None,
                    open_timeout=5) as ws:
        ws.send(json.dumps({"type": "hello", "rid": 1, "worker_id": "mute", "protocol": 2, "status": {}}))
        assert json.loads(ws.recv(timeout=5))["ok"] is True
        assert _info(ctx, "mute")["ws_connected"] is True
        t0 = time.time()
        with pytest.raises(Exception):
            while True:
                ws.recv(timeout=10)
        assert ws.close_code == 4408 and 4 < time.time() - t0 < 9
    _until(lambda: _info(ctx, "mute").get("disconnect_reason") == "no_heartbeat", 5, "recorded")


def test_messages_speak_only_for_the_hello_worker_and_bye(ctx, server, remote):
    tid = _submit(ctx)
    with ws_connect(ws_url(server.url), additional_headers={"Authorization": f"Bearer {TOKEN}"}, proxy=None,
                    open_timeout=5) as ws:
        ws.send(json.dumps({"type": "hello", "rid": 1, "worker_id": "m", "protocol": 2, "status": {}}))
        assert json.loads(ws.recv(timeout=5))["ok"]
        ws.send(json.dumps({"type": "ready", "kinds": ["design"], "models": [remote.qwen_voice_design_model],
                            "max_batch": 1}))
        m = json.loads(ws.recv(timeout=5))
        assert m["type"] == "assign" and [t["id"] for t in m["tasks"]] == [tid] and m["models"]["tts"]
        assert "ref_path" not in json.dumps(m)
        # a heartbeat for another worker id is answered for this connection's worker only
        ws.send(json.dumps({"type": "heartbeat", "rid": 2, "worker_id": "someone-else", "tasks": [tid], "status": {}}))
        r = json.loads(ws.recv(timeout=5))
        assert r["ok"] and r["body"]["lost"] == []
        ws.send(json.dumps({"type": "nonsense", "rid": 3}))
        assert json.loads(ws.recv(timeout=5))["status"] == 400
        ws.send(json.dumps({"type": "bye", "rid": 4}))
        assert json.loads(ws.recv(timeout=5))["body"]["requeued"] == 1
    assert _row(ctx, tid)["state"] == "queued" and _row(ctx, tid)["attempts"] == 0
    time.sleep(0.3)                                    # the server's close handling must not overwrite the bye
    i = _info(ctx, "m")
    assert i["stopped_at"] and i["disconnect_reason"] == "bye" and _card(ctx, "m")["gone_reason"] == "bye"


def test_cancel_is_pushed_while_holding(ctx, server, remote):
    tid = _submit(ctx)
    with ws_connect(ws_url(server.url), additional_headers={"Authorization": f"Bearer {TOKEN}"}, proxy=None,
                    open_timeout=5) as ws:
        ws.send(json.dumps({"type": "hello", "rid": 1, "worker_id": "h", "protocol": 2, "status": {}}))
        json.loads(ws.recv(timeout=5))
        ws.send(json.dumps({"type": "ready", "kinds": ["design"], "models": [remote.qwen_voice_design_model]}))
        assert json.loads(ws.recv(timeout=5))["type"] == "assign"
        with ctx.db.tx():                              # lease taken away (e.g. expired and re-queued)
            ctx.db.execute("UPDATE tts_tasks SET state='queued', worker_id=NULL WHERE id=?", (tid,))
        m = json.loads(ws.recv(timeout=10))
        assert m == {"type": "drop", "lost": [tid], "cancel": []}


# --------------------------------------------------------------- hello held
def test_hello_held_keeps_running_tasks_and_fresh_start_requeues(ctx, remote):
    api = TestClient(app)

    def post(path, body):
        r = api.post(f"/api/worker/v1/{path}", json=body, headers=AUTH)
        assert r.status_code == 200, r.text
        return r.json()

    t1, t2 = _submit(ctx, "하나."), _submit(ctx, "둘.", seed=2)
    post("hello", {"worker_id": "k", "protocol": 2, "status": {}})
    got = post("claim", {"worker_id": "k", "models": [remote.qwen_voice_design_model], "max_batch": 1})["tasks"]
    got += post("claim", {"worker_id": "k", "models": [remote.qwen_voice_design_model], "max_batch": 1})["tasks"]
    assert {t["id"] for t in got} == {t1, t2}
    r = post("hello", {"worker_id": "k", "protocol": 2, "status": {}, "held": [t1, "gone-task"], "resume": True,
                       "last_disconnect": {"at": "2026-11-26T00:00:00+00:00", "reason": "connection lost"}})
    assert r["kept"] == [t1] and r["lost"] == ["gone-task"] and r["requeued"] == 1
    assert _row(ctx, t1)["state"] == "running" and _row(ctx, t2)["state"] == "queued"
    i = _info(ctx, "k")
    assert i["reconnects"] == 1 and i["restarts"] == 0 and i["transport"] == "http"
    assert i["worker_disconnect_reason"] == "connection lost"
    r = post("hello", {"worker_id": "k", "protocol": 2, "status": {}})      # a new process: holds nothing
    assert r["requeued"] == 1 and _row(ctx, t1)["state"] == "queued"
    i = _info(ctx, "k")
    assert i["restarts"] == 1 and i["reconnects"] == 0


# ------------------------------------------------------------------ full run
def test_full_s6_s8_s9_over_websocket(ctx, engine, fake_groq, server, tmp_path):
    from app.processing import s6_voice as S6
    from app.scheduler import jobs as J
    from tests.conftest import run_until_idle
    from tests.test_editions_audio import _source_done
    w, logs = _worker(tmp_path, server.url, max_batch=4)
    w.client.http.claim = lambda *a, **k: pytest.fail("no HTTP claim with the ws transport")
    _start(w)
    _until(lambda: online_workers(ctx), what="worker online")
    b = _source_done(ctx, engine, fake_groq)            # S6 VoiceDesign ran on the worker
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    FakeQwenModel.clone_kwargs.clear()
    assert not S6.approve_all(ctx, ed["id"])["missing"]
    run_until_idle(engine)
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["state"] == "completed", (j["stage"], j["state"], j["detail"])
    assert ctx.db.one("SELECT COUNT(*) AS n FROM audio_parts WHERE edition_id=?", (ed["id"],))["n"] >= 1
    rows = ctx.db.all("SELECT * FROM tts_tasks")
    assert rows and all(r["state"] == "done" and r["attempts"] == 1 for r in rows)
    assert {r["kind"] for r in rows} >= {"caps", "design", "clone"}
    assert max(k["n"] for k in FakeQwenModel.clone_kwargs) > 1      # batched sentences of one voice
    assert not _events(logs, "ws_disconnected")


def test_every_disconnect_reason_and_transport_has_a_korean_label():
    import re
    src = (NTS / "app/web/static/labels.js").read_text(encoding="utf-8")
    labels = json.loads(re.search(r"/\*LABELS-JSON-BEGIN\*/(.*?)/\*LABELS-JSON-END\*/", src, re.S).group(1))
    reasons = set(worker_ws.CLOSE_REASONS.values()) | {"bye", "no_hello", "server_restart"}
    wsrc = (NTS / "app/api/worker_ws.py").read_text(encoding="utf-8")
    reasons |= set(re.findall(r'conn\.close\(\d+, "([a-z_]+)"\)', wsrc))
    missing = sorted(r for r in reasons if not re.search(r"[가-힣]", labels["ws_close"].get(r, "")))
    assert not missing, missing
    assert all(re.search(r"[가-힣]", labels["worker_transport"][k]) for k in ("ws", "http"))
    assert re.search(r"[가-힣]", labels["worker_gone"]["disconnected"])
