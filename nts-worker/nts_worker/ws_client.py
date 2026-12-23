"""WebSocket control channel to the nts server (WORKER_TRANSPORT=ws, the default – TASK-068).

One long-lived connection to `/api/worker/v1/ws` (nts/app/api/worker_ws.py has the server side and the message
list). The server pushes work as soon as there is some – this worker does not poll over the network:

    connect (Authorization header) ─ hello {held, resume} ─ welcome ─┬─ ready → … assign (pushed) → run → ready …
                                                                     ├─ heartbeat every lease/3 (renews leases)
                                                                     └─ drop / models (pushed)
    connection lost (server restart, network cut, a proxy that closes idle sockets) → retry forever after
    RECONNECT_MIN_S, doubling with jitter up to RECONNECT_MAX_S; the hello of a reconnect lists the tasks this
    process still works on (`held`), so the server keeps them leased instead of queueing them again.

The supervisor thread owns the socket (connect, hello, read loop, reconnect); the worker's threads call heartbeat /
fail / release / bye (request → reply by `rid`) and claim (send `ready` once, then wait for a pushed `assign`).
Result upload and the reference clip go over plain HTTP (client.ServerClient) – large binary bodies, and results
that cannot be delivered stay in the spool until the server is reachable again.
"""
from __future__ import annotations

import datetime as dt
import itertools
import json
import queue
import random
import threading
import time

from nts_worker import __version__
from nts_worker.client import PROTOCOL, ServerClient, ServerRefused, ServerUnavailable

PATH = "/api/worker/v1/ws"
HANDSHAKE_TIMEOUT_S = 30.0
RPC_TIMEOUT_S = 20.0
CLOSE_REASONS = {1000: "closed", 1001: "server going away", 1006: "connection lost", 1011: "server error",
                 1012: "server restart", 4400: "protocol error", 4408: "no heartbeat", 4409: "replaced by a newer "
                 "connection of this worker", 4426: "protocol mismatch"}


def utcnow() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def ws_url(server_url: str) -> str:
    u = server_url.rstrip("/")
    if u.startswith("https://"):
        u = "wss://" + u[8:]
    elif u.startswith("http://"):
        u = "ws://" + u[7:]
    elif not u.startswith(("ws://", "wss://")):
        u = "ws://" + u
    return u + PATH


def backoff(attempt: int, lo: float, hi: float, rnd=random.random) -> float:
    """lo, 2·lo, 4·lo … capped at hi, each ±25 % (many workers do not all knock at the same second)."""
    base = min(hi, lo * (2 ** max(0, attempt)))
    return max(0.1, min(hi, base * (0.75 + 0.5 * rnd())))


class Disconnected(Exception):
    """The socket closed (str = reason for the log and the worker screen)."""


class _Socket:
    """websockets' threading client behind the small interface the supervisor uses (tests plug in another)."""

    def __init__(self, ws):
        self.ws = ws

    def send(self, text: str) -> None:
        self.ws.send(text)

    def recv(self, timeout: float) -> str | None:
        from websockets.exceptions import ConnectionClosed
        try:
            m = self.ws.recv(timeout=timeout)
        except TimeoutError:
            return None
        except ConnectionClosed as e:
            raise Disconnected(close_reason(e.rcvd.code if e.rcvd else 1006)) from None
        except OSError as e:
            raise Disconnected(f"connection lost ({type(e).__name__})") from None
        return m if isinstance(m, str) else m.decode("utf-8", "replace")

    def close(self, code: int = 1000) -> None:
        try:
            self.ws.close(code=code)
        except Exception:  # noqa: BLE001
            pass


def close_reason(code: int | None) -> str:
    return CLOSE_REASONS.get(code or 1006, f"closed (code {code})")


def default_connect(url: str, headers: dict, cfg) -> _Socket:
    from websockets.exceptions import InvalidHandshake, InvalidStatus, WebSocketException
    from websockets.sync.client import connect
    try:
        ws = connect(url, additional_headers=headers, user_agent_header=headers.get("User-Agent"),
                     open_timeout=min(30.0, cfg.request_timeout_s), ping_interval=cfg.ws_ping_s,
                     ping_timeout=cfg.ws_ping_s, close_timeout=5, max_size=4 * 2**20)
    except InvalidStatus as e:
        st = int(e.response.status_code)
        try:
            msg = json.loads(e.response.body or b"{}").get("detail") or ""
        except (ValueError, AttributeError):
            msg = ""
        if st >= 500 or st == 429:
            raise ServerUnavailable(f"HTTP {st}: {msg}"[:300]) from None
        if st in (403, 404) and not msg:
            msg = ("this nts server has no WebSocket channel for workers (older server?) – update the server, or set "
                   "WORKER_TRANSPORT=http")
        raise ServerRefused(st, msg[:300] or "refused") from None
    except (OSError, TimeoutError, InvalidHandshake, WebSocketException) as e:
        raise ServerUnavailable(f"{type(e).__name__}: {e}"[:300]) from None
    return _Socket(ws)


class WsClient:
    """Same calls as client.ServerClient (heartbeat, claim, fail, release, bye, ref, result) over the channel."""

    pushes = True

    def __init__(self, cfg, *, http: ServerClient | None = None, connect=None, log=None, rnd=random.random):
        self.cfg = cfg
        self.http = http or ServerClient(cfg)
        self.url = ws_url(cfg.server_url)
        self.headers = {"Authorization": f"Bearer {cfg.token}", "User-Agent": f"nts-worker/{__version__}"}
        self._connect = connect or (lambda url, headers: default_connect(url, headers, cfg))
        self.log = log or (lambda *a, **k: None)
        self._rnd = rnd
        self._send_lock = threading.Lock()
        self._sock = None
        self._up = threading.Event()
        self._closing = threading.Event()
        self._pending: dict[int, tuple[threading.Event, list]] = {}
        self._rid = itertools.count(1)
        self._inbox: queue.Queue = queue.Queue()
        self._ready: dict | None = None
        self._thread: threading.Thread | None = None
        self._stop: threading.Event | None = None
        self.hello_body = None
        self.on_welcome = None
        self.on_push = None
        self.state = "connecting"
        self.connected_at: str | None = None
        self.reconnects = 0
        self.last_disconnect: dict | None = None
        self.last_error: Exception | None = None
        self._last_down: str | None = None
        self._down_since: float | None = None

    # --------------------------------------------------------------- life
    def start(self, hello_body, on_welcome, on_push=None, stop: threading.Event | None = None) -> None:
        self.hello_body, self.on_welcome, self.on_push, self._stop = hello_body, on_welcome, on_push, stop
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="ws-channel", daemon=True)
            self._thread.start()

    @property
    def connected(self) -> bool:
        return self._up.is_set()

    def wait_connected(self, timeout: float) -> bool:
        return self._up.wait(timeout)

    def close(self) -> None:
        self._closing.set()
        s = self._sock
        if s is not None:
            s.close(1000)
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=10)

    def drop_connection(self) -> None:
        """Close the current socket (tests; the supervisor reconnects)."""
        s = self._sock
        if s is not None:
            s.close(1000)

    def _sleep(self, s: float) -> None:
        self._closing.wait(s)

    def _down(self, state: str, e: Exception, retry_in: float) -> None:
        self.state, self.last_error = state, e
        msg = f"{state}: {e}"
        if msg != self._last_down:   # log only when the situation changes, not every retry
            self._last_down = msg
            lvl = "ERROR" if state == "refused" else "WARNING"
            fields = {"status": e.status} if isinstance(e, ServerRefused) else {}
            self.log("server_refused" if state == "refused" else "server_unreachable", level=lvl,
                     transport="ws", message=str(e)[:300], retry_in_s=round(retry_in, 1), **fields,
                     next_action={401: "WORKER_TOKEN differs from the server's", 503: "set WORKER_TOKEN on the server",
                                  426: "update nts-worker and the server to the same version",
                                  403: "update the server, or WORKER_TRANSPORT=http"}.get(getattr(e, "status", 0),
                                                                                           "retrying"))

    def _run(self) -> None:
        attempt, first = 0, True
        c = self.cfg
        while not self._closing.is_set():
            try:
                sock = self._connect(self.url, dict(self.headers))
                self._sock = sock
                reply = self._handshake(sock, resume=not first)
            except ServerRefused as e:
                self._drop_sock(4400)
                wait = backoff(10, c.reconnect_min_s, c.reconnect_max_s, self._rnd)
                self._down("refused", e, wait)
                self._sleep(wait)
                continue
            except Exception as e:  # noqa: BLE001 – unreachable, cut during the hello, garbage: retry
                self._drop_sock(1000)
                wait = backoff(attempt, c.reconnect_min_s, c.reconnect_max_s, self._rnd)
                attempt += 1
                self._down("unreachable", e if isinstance(e, ServerUnavailable) else
                           ServerUnavailable(f"{type(e).__name__}: {e}"[:300]), wait)
                self._sleep(wait)
                continue
            down_s = time.monotonic() - self._down_since if self._down_since is not None else None
            if not first:
                self.reconnects += 1
            self.state, self.connected_at, self._last_down, self._down_since = "connected", utcnow(), None, None
            self.log("ws_reconnected" if not first else "ws_connected", url=self.url, attempts=attempt + 1,
                     reconnects=self.reconnects, **({"down_s": round(down_s, 1)} if down_s is not None else {}),
                     kept=len(reply.get("kept") or []), requeued=reply.get("requeued"))
            first, attempt = False, 0
            self._up.set()
            try:
                if self.on_welcome:
                    self.on_welcome(reply)
            except Exception as e:  # noqa: BLE001
                self.log("ws_welcome_error", level="ERROR", error=f"{type(e).__name__}: {e}"[:300])
            reason = self._read_loop(sock)
            self._lost(reason)
            if self._closing.is_set():
                break
            wait = backoff(0, c.reconnect_min_s, c.reconnect_max_s, self._rnd)
            attempt = 1
            self._sleep(wait)
        self._up.clear()

    def _drop_sock(self, code: int) -> None:
        s, self._sock = self._sock, None
        if s is not None:
            s.close(code)

    def _lost(self, reason: str) -> None:
        self._up.clear()
        self._drop_sock(1000)
        self._ready = None
        while True:   # assignments not started yet: the server queues them again (they are not in our next `held`)
            try:
                self._inbox.get_nowait()
            except queue.Empty:
                break
        for ev, slot in list(self._pending.values()):
            slot.append(ServerUnavailable(f"connection to the server lost ({reason})"))
            ev.set()
        self._pending.clear()
        if self._closing.is_set():
            return
        self.state = "reconnecting"
        self._down_since = time.monotonic()
        self.last_disconnect = {"at": utcnow(), "reason": reason[:200]}
        self._last_down = f"disconnected: {reason}"
        self.log("ws_disconnected", level="WARNING", reason=reason[:200],
                 message="connection to the server lost – reconnecting; tasks in hand continue, finished results "
                         "wait in the spool")

    def _handshake(self, sock, *, resume: bool) -> dict:
        rid = next(self._rid)
        body = dict(self.hello_body(resume) if self.hello_body else {})
        sock.send(json.dumps({"type": "hello", "rid": rid, "protocol": PROTOCOL, **body}, separators=(",", ":")))
        t0 = time.monotonic()
        while time.monotonic() - t0 < HANDSHAKE_TIMEOUT_S:
            if self._closing.is_set():
                raise Disconnected("closing")
            text = sock.recv(timeout=1.0)
            if text is None:
                continue
            msg = json.loads(text)
            if msg.get("type") == "reply" and msg.get("rid") == rid:
                if not msg.get("ok"):
                    st = int(msg.get("status") or 400)
                    if st >= 500:
                        raise ServerUnavailable(f"hello: HTTP {st}: {msg.get('message')}")
                    raise ServerRefused(st, str(msg.get("message") or "refused"))
                return msg.get("body") or {}
        raise ServerUnavailable("no answer to hello")

    def _read_loop(self, sock) -> str:
        while not self._closing.is_set():
            try:
                text = sock.recv(timeout=1.0)
            except Disconnected as e:
                return str(e)
            if text is None:
                continue
            try:
                msg = json.loads(text)
            except ValueError:
                continue
            typ = msg.get("type")
            if typ == "reply":
                p = self._pending.pop(msg.get("rid"), None)
                if p is not None:
                    p[1].append(msg)
                    p[0].set()
            elif typ == "assign":
                self._ready = None          # the server answered our `ready`; claim sends it again when idle
                self._inbox.put(msg)
            elif typ in ("drop", "models"):
                try:
                    if self.on_push:
                        self.on_push(msg)
                except Exception as e:  # noqa: BLE001
                    self.log("ws_push_error", level="ERROR", error=f"{type(e).__name__}: {e}"[:300])
        return "closing"

    # -------------------------------------------------------------- calls
    def _send(self, msg: dict) -> None:
        s = self._sock
        if s is None or not self._up.is_set():
            raise ServerUnavailable("not connected to the server (reconnecting)")
        try:
            with self._send_lock:
                s.send(json.dumps(msg, separators=(",", ":")))
        except Exception as e:  # noqa: BLE001 – the supervisor notices the close and reconnects
            raise ServerUnavailable(f"send failed: {type(e).__name__}: {e}"[:300]) from None

    def rpc(self, typ: str, body: dict, timeout: float = RPC_TIMEOUT_S) -> dict:
        rid = next(self._rid)
        ev, slot = threading.Event(), []
        self._pending[rid] = (ev, slot)
        try:
            self._send({"type": typ, "rid": rid, **body})
            if not ev.wait(timeout):
                raise ServerUnavailable(f"no answer to {typ} within {timeout:.0f} s")
        finally:
            self._pending.pop(rid, None)
        res = slot[0]
        if isinstance(res, Exception):
            raise res
        if not res.get("ok"):
            st = int(res.get("status") or 400)
            if st >= 500:
                raise ServerUnavailable(f"HTTP {st}: {res.get('message')}")
            raise ServerRefused(st, str(res.get("message") or ""))
        return res.get("body") or {}

    def heartbeat(self, worker_id: str, tasks: list[str], status: dict) -> dict:
        return self.rpc("heartbeat", {"tasks": tasks, "status": status})

    def claim(self, worker_id: str, *, kinds: list[str], models: list[str], loaded_model: str | None,
              max_batch: int, wait_s: float = 5.0) -> dict:
        """Tell the server once that we are ready (and for what), then wait up to wait_s for a pushed assignment."""
        params = {"kinds": kinds, "models": models, "loaded_model": loaded_model, "max_batch": max_batch}
        try:
            msg = self._inbox.get_nowait()
        except queue.Empty:
            msg = None
        if msg is None:
            if self._ready != params:
                self._send({"type": "ready", **params})
                self._ready = params
            t0 = time.monotonic()
            while msg is None and time.monotonic() - t0 < wait_s:
                if self._closing.is_set() or (self._stop is not None and self._stop.is_set()):
                    break
                if not self._up.is_set():
                    raise ServerUnavailable("connection to the server lost (reconnecting)")
                try:
                    msg = self._inbox.get(timeout=0.25)
                except queue.Empty:
                    pass
        if msg is None:
            return {"tasks": []}
        return {k: msg[k] for k in ("tasks", "models", "tts_backend") if k in msg}

    def not_ready(self) -> None:
        """Nothing can run here now (memory, devices): the server stops offering work until the next claim."""
        if self._ready is not None and self._up.is_set():
            try:
                self._send({"type": "ready", "models": []})
            except ServerUnavailable:
                return
            self._ready = None

    def fail(self, task_id: str, worker_id: str, code: str, error: str, retryable: bool) -> dict:
        return self.rpc("fail", {"task_id": task_id, "code": code, "error": error[:1000], "retryable": retryable})

    def release(self, worker_id: str, tasks: list[str]) -> dict:
        return self.rpc("release", {"tasks": tasks})

    def bye(self, worker_id: str) -> dict:
        try:
            return self.rpc("bye", {}, timeout=10.0)
        finally:
            self.close()

    # ------------------------------------------------- HTTP (binary bodies)
    def ref(self, ref_url: str) -> bytes:
        return self.http.ref(ref_url)

    def result(self, task_id: str, worker_id: str, meta: dict, data: bytes) -> dict:
        return self.http.result(task_id, worker_id, meta, data)

    def _call(self, *a, **kw):
        return self.http._call(*a, **kw)
