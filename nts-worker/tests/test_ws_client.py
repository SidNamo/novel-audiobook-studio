"""The WebSocket channel of nts-worker without a server (TASK-068): reconnect timing (2 s doubling to 30 s with
jitter), the hello of a reconnect listing the tasks still in hand, logging only when the situation changes,
`ready` sent once per state, assignments not started dropped on a disconnect, WORKER_TRANSPORT / reconnect keys.
(Against the real server and a cut network: nts/tests/test_worker_ws.py.)"""
from __future__ import annotations

import json
import queue
import time

from nts_worker import config
from nts_worker.client import PROTOCOL, ServerClient, ServerRefused, ServerUnavailable
from nts_worker.config import Config
from nts_worker.worker import Worker
from nts_worker.ws_client import Disconnected, WsClient, backoff, ws_url


def cfg(tmp_path=None, **kw) -> Config:
    base = dict(server_url="http://10.0.0.5:8000", token="tok", reconnect_min_s=0.05, reconnect_max_s=0.2)
    if tmp_path is not None:
        base["data_dir"] = tmp_path / "data"
    return Config(**{**base, **kw})


class FakeSock:
    """A connected socket whose 'server' answers hello / rpc and can push or drop."""

    def __init__(self, server):
        self.server, self.inq, self.dead = server, queue.Queue(), False

    def send(self, text):
        if self.dead:
            raise OSError("closed")
        msg = json.loads(text)
        self.server.sent.append(msg)
        if msg["type"] == "hello":
            self.server.hellos.append(msg)
            if self.server.refuse:
                self.inq.put({"type": "reply", "rid": msg["rid"], "ok": False, "status": self.server.refuse,
                              "message": "nope"})
            else:
                self.inq.put({"type": "reply", "rid": msg["rid"], "ok": True,
                              "body": {"kept": msg.get("held", []), "requeued": 0, "models": {"tts": "m"}}})
        elif "rid" in msg:
            self.inq.put({"type": "reply", "rid": msg["rid"], "ok": True, "body": {"echo": msg["type"]}})

    def recv(self, timeout):
        if self.dead:
            raise Disconnected("connection lost")
        try:
            m = self.inq.get(timeout=min(timeout, 0.05))
        except queue.Empty:
            return None
        if m == "CUT":
            self.dead = True
            raise Disconnected("connection lost")
        return json.dumps(m)

    def close(self, code=1000):
        self.dead = True


class FakeServer:
    def __init__(self):
        self.sent, self.hellos, self.socks = [], [], []
        self.fail_next: list = []
        self.refuse = 0

    def connect(self, url, headers):
        assert headers["Authorization"] == "Bearer tok" and "tok" not in url
        if self.fail_next:
            raise self.fail_next.pop(0)
        s = FakeSock(self)
        self.socks.append(s)
        return s


def until(cond, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return True
        time.sleep(0.01)
    raise AssertionError("timeout")


def test_backoff_doubles_with_jitter_and_caps():
    assert backoff(0, 2, 30, rnd=lambda: 0.5) == 2 and backoff(1, 2, 30, rnd=lambda: 0.5) == 4
    assert backoff(10, 2, 30, rnd=lambda: 0.5) == 30 and backoff(10, 2, 30, rnd=lambda: 1.0) == 30
    lo = [backoff(0, 2, 30, rnd=lambda: 0.0), backoff(0, 2, 30, rnd=lambda: 1.0)]
    assert lo == [1.5, 2.5]                               # ±25 % around the step
    assert ws_url("http://1.2.3.4:8000/") == "ws://1.2.3.4:8000/api/worker/v1/ws"
    assert ws_url("https://nts.example") == "wss://nts.example/api/worker/v1/ws"


def test_reconnect_lists_held_tasks_logs_changes_once_and_drops_unstarted_assignments():
    srv, logs, welcomes = FakeServer(), [], []
    held = {"ids": []}
    srv.fail_next = [ServerUnavailable("ConnectError: refused")] * 3      # server not up yet
    c = WsClient(cfg(), connect=srv.connect, log=lambda ev, level="INFO", **f: logs.append((ev, f)))
    c.start(hello_body=lambda resume: {"worker_id": "w", "held": list(held["ids"]), "resume": resume},
            on_welcome=welcomes.append)
    assert c.wait_connected(5)
    assert [e for e, _ in logs].count("server_unreachable") == 1          # three failures, one log line
    assert srv.hellos[0]["protocol"] == PROTOCOL and srv.hellos[0]["resume"] is False
    # idle: `ready` goes out once for the same state, an assignment is pushed
    assert c.claim("w", kinds=["clone"], models=["m"], loaded_model=None, max_batch=1, wait_s=0.1) == {"tasks": []}
    assert c.claim("w", kinds=["clone"], models=["m"], loaded_model=None, max_batch=1, wait_s=0.1) == {"tasks": []}
    assert [m["type"] for m in srv.sent].count("ready") == 1
    srv.socks[-1].inq.put({"type": "assign", "tasks": [{"id": "t1"}], "models": {"tts": "m"}})
    r = c.claim("w", kinds=["clone"], models=["m"], loaded_model=None, max_batch=1, wait_s=1)
    assert r["tasks"] == [{"id": "t1"}]
    held["ids"] = ["t1"]                                                  # synthesizing t1 now
    c.claim("w", kinds=["clone"], models=["m"], loaded_model=None, max_batch=1, wait_s=0.05)   # ready again
    srv.socks[-1].inq.put({"type": "assign", "tasks": [{"id": "t2"}]})    # arrives, but not started …
    until(lambda: not c._inbox.empty())
    srv.socks[-1].inq.put("CUT")                                          # … when the network goes away
    srv.fail_next = [ServerUnavailable("ConnectError: refused")] * 2
    until(lambda: len(srv.hellos) == 2)
    assert c.wait_connected(5)
    h = srv.hellos[1]
    assert h["resume"] is True and h["held"] == ["t1"]                    # the server keeps t1 leased
    assert c._inbox.empty()                                               # t2 is the server's again
    assert c.reconnects == 1 and c.last_disconnect["reason"] == "connection lost"
    ev = [e for e, _ in logs]
    assert ev.count("ws_disconnected") == 1 and ev.count("ws_reconnected") == 1
    assert ev.count("server_unreachable") == 2      # one per outage (the message changed after the cut)
    assert c.heartbeat("w", ["t1"], {}) == {"echo": "heartbeat"}
    assert len(welcomes) == 2
    c.bye("w")
    assert not c.connected and srv.sent[-1]["type"] == "bye"


def test_refused_token_is_retried_slowly_and_rpc_without_connection_fails_fast():
    srv, logs = FakeServer(), []
    srv.refuse = 401
    c = WsClient(cfg(), connect=srv.connect, log=lambda ev, level="INFO", **f: logs.append((ev, f)))
    c.start(hello_body=lambda resume: {"worker_id": "w"}, on_welcome=lambda r: None)
    until(lambda: len(srv.hellos) >= 3)
    assert c.state == "refused" and isinstance(c.last_error, ServerRefused) and c.last_error.status == 401
    assert [e for e, _ in logs].count("server_refused") == 1
    t0 = time.time()
    try:
        c.heartbeat("w", [], {})
        raise AssertionError("expected ServerUnavailable")
    except ServerUnavailable:
        assert time.time() - t0 < 0.5
    c.close()


def test_transport_keys_and_default_client(tmp_path, monkeypatch):
    for k in ("NTS_SERVER_URL", "WORKER_TOKEN", "WORKER_TRANSPORT", "RECONNECT_MIN_S", "RECONNECT_MAX_S", "DATA_DIR"):
        monkeypatch.delenv(k, raising=False)
    env = tmp_path / ".env"
    env.write_text(f"NTS_SERVER_URL=http://s:8000\nWORKER_TOKEN=t\nDATA_DIR={tmp_path / 'd'}\n")
    c = config.load(env)
    assert (c.transport, c.reconnect_min_s, c.reconnect_max_s, c.ws_ping_s) == ("ws", 2.0, 30.0, 20.0)
    monkeypatch.setenv("WORKER_TRANSPORT", "HTTP")
    monkeypatch.setenv("RECONNECT_MIN_S", "5")
    monkeypatch.setenv("RECONNECT_MAX_S", "3")
    c = config.load(env)
    assert c.transport == "http" and c.reconnect_min_s == 5 and c.reconnect_max_s == 5
    monkeypatch.setenv("WORKER_TRANSPORT", "carrier-pigeon")
    c = config.load(env)
    assert c.transport == "ws" and any("WORKER_TRANSPORT" in e for e in c.errors)
    w = Worker(cfg(tmp_path, transport="http"), runtime=object(), logger=lambda *a, **k: None)
    assert isinstance(w.client, ServerClient) and not w.pushes and w.transport == "http"
    w.release_identity()
    w = Worker(cfg(tmp_path, transport="ws"), runtime=object(), logger=lambda *a, **k: None)
    assert isinstance(w.client, WsClient) and w.pushes
    w.release_identity()
