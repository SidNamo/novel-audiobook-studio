"""WebSocket control channel of nts-worker (TASK-068): `/api/worker/v1/ws`.

One long-lived connection per worker process (nts-worker WORKER_TRANSPORT=ws, the default). The work itself is the
same as over HTTP (app/api/worker_api.py: do_hello / do_heartbeat / do_claim / do_fail / do_release / do_bye share
the lease rules); what changes is who speaks first:

  handshake  `Authorization: Bearer <WORKER_TOKEN>` header (constant-time compare, never in the URL). Wrong or
             missing token → HTTP 401 (no WORKER_TOKEN on the server → 503) before the WebSocket is opened.
  worker →   {"type":"hello","rid":1,"worker_id","protocol","status","held":[ids],"resume":bool}   (first message)
             {"type":"heartbeat","rid","tasks":[ids],"status"}   – renews the leases (every REMOTE lease / 3)
             {"type":"ready","kinds","models","loaded_model","max_batch"}  – idle and able to run these models;
                                                                  {"models": []} = not ready (waiting for memory)
             {"type":"fail","rid","task_id","code","error","retryable"} · {"type":"release","rid","tasks"}
             {"type":"bye","rid"}
  server →   {"type":"reply","rid","ok":true,"body":{…}} | {"type":"reply","rid","ok":false,"status","message"}
             {"type":"assign","tasks":[…],"models","tts_backend"}  – pushed as soon as a task the ready worker can
                                                                  run is queued (the worker then sends `ready` again)
             {"type":"drop","lost":[ids],"cancel":[ids]}         – tasks it holds that are no longer its / wanted
             {"type":"models","models","tts_backend"}           – the server's models changed

New queued tasks are written by the separate `worker` container process (S6/S8 dispatcher); this API process notices
them by reading its own SQLite file every WORKER_WS_CHECK_S (one shared, cached query for all connections – local
disk, nothing goes over the network until there is work to push). Liveness: uvicorn pings every 20 s at the
WebSocket level (a dead peer closes the socket), and a connection that sends nothing for REMOTE_WORKER_TIMEOUT_S is
closed here. A closed connection marks the worker 'disconnected' at once on the worker screen; the tasks it holds
keep their lease (REMOTE_TASK_LEASE_S), so a worker that reconnects within it continues them (`held` in its hello).
Result upload and the reference clip stay HTTP (PUT …/result, GET …/ref): large binary bodies, and the spool retry
logic of nts-worker is built on them.
"""
from __future__ import annotations

import asyncio
import json
import secrets
import threading
import time

from fastapi import HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app.api import worker_api as W
from app.providers.tts.remote import REMOTE_ROLE, expire_leases
from app.storage.db import jdump, jload, utcnow

HELLO_TIMEOUT_S = 15.0
DROP_CHECK_S = 5.0        # how often the tasks a connected worker holds are checked for cancel / lost (push `drop`)
CLAIM_RETRY_S = 5.0       # queued tasks a ready worker could not take (other models) are tried again at most this often
EXPIRE_EVERY_S = 2.0
MAX_MESSAGE = 1 << 20

CLOSE_REASONS = {1000: "worker_closed", 1001: "going_away", 1005: "connection_lost", 1006: "connection_lost",
                 1011: "server_error", 1012: "server_restart", 4400: "protocol_error", 4408: "no_heartbeat",
                 4409: "replaced", 4426: "protocol_mismatch"}

_conns: dict[str, "Conn"] = {}     # worker id → its current connection (this process)


class QueueWatch:
    """Process-wide view of the queue: (number of queued tasks, newest change), read at most every `max_age` s and
    shared by every connection. Lease expiry runs here too, so a dead worker's tasks are re-offered without any
    worker asking."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._at = 0.0
        self._expired_at = 0.0
        self._sig: tuple = (0, None)

    def state(self, c, max_age: float) -> tuple:
        with self._lock:
            now = time.monotonic()
            if now - self._expired_at >= EXPIRE_EVERY_S:
                self._expired_at = now
                try:
                    expire_leases(c)
                except Exception as e:  # noqa: BLE001 – housekeeping never blocks the channel
                    c.log.error("remote_task_expire_failed", e, retryable=True)
            if now - self._at >= max_age:
                r = c.db.one("SELECT COUNT(*) AS n, MAX(updated_at) AS at FROM tts_tasks WHERE state='queued'")
                self._sig = (int(r["n"] or 0), r["at"]) if r else (0, None)
                self._at = now
            return self._sig

    def invalidate(self) -> None:
        with self._lock:
            self._at = 0.0


WATCH = QueueWatch()


class Conn:
    def __init__(self, ws: WebSocket, c, ip: str | None):
        self.ws, self.c, self.ip = ws, c, ip
        self.id = secrets.token_hex(8)
        self.wid: str | None = None
        self.want: dict | None = None
        self.wake = asyncio.Event()
        self.send_lock = asyncio.Lock()
        self.held: list[str] = []
        self.dropped: set[str] = set()
        self.models_sent: dict | None = None
        self.tried: tuple | None = None
        self.tried_at = 0.0
        self.drop_at = time.monotonic()
        self.reason: str | None = None
        self.done = False

    async def send(self, msg: dict) -> None:
        async with self.send_lock:
            await self.ws.send_text(json.dumps(msg, separators=(",", ":"), ensure_ascii=False))

    async def close(self, code: int, reason: str | None = None) -> None:
        self.reason = self.reason or reason or CLOSE_REASONS.get(code)
        try:
            await self.ws.close(code=code)
        except Exception:  # noqa: BLE001 – already closed
            pass


def connected_ids() -> list[str]:
    return sorted(_conns)


def reset_connections(c) -> int:
    """API start-up: no WebSocket can be open yet, so rows that still say 'connected' (the previous API process was
    stopped or restarted) are marked disconnected – the worker screen must not show a connection that is gone."""
    n = 0
    with c.db.tx():
        for r in c.db.all("SELECT worker_id, info FROM worker_status WHERE role=?", (REMOTE_ROLE,)):
            info = jload(r["info"], {}) or {}
            if info.get("ws_connected"):
                info.update(ws_connected=False, ws_conn=None, disconnected_at=utcnow(),
                            disconnect_reason="server_restart")
                c.db.execute("UPDATE worker_status SET info=? WHERE worker_id=?", (jdump(info), r["worker_id"]))
                n += 1
    return n


async def _deny(ws: WebSocket, status: int, message: str) -> None:
    """Refuse the handshake with a real HTTP status (401 / 503) when the server supports it, else close."""
    if "websocket.http.response" in (ws.scope.get("extensions") or {}):
        await ws.send_denial_response(JSONResponse({"detail": message}, status_code=status))
    else:
        await ws.close(code=4000 + status)


async def _recv(conn: Conn) -> dict:
    text = await conn.ws.receive_text()
    if len(text) > MAX_MESSAGE:
        raise ValueError("message too large")
    msg = json.loads(text)
    if not isinstance(msg, dict):
        raise ValueError("message is not an object")
    return msg


async def _reply(conn: Conn, rid, body: dict | None = None, *, status: int | None = None, message: str = "") -> None:
    if status is None:
        await conn.send({"type": "reply", "rid": rid, "ok": True, "body": body or {}})
    else:
        await conn.send({"type": "reply", "rid": rid, "ok": False, "status": status, "message": str(message)[:500]})


async def serve(ws: WebSocket) -> None:
    c = W.ctx()
    try:
        W.check_token(c, ws.headers.get("authorization"))
    except HTTPException as e:
        c.log.app("remote_worker_refused", level="WARNING", message=f"WebSocket refused: {e.detail}",
                  error_code=f"http_{e.status_code}")
        await _deny(ws, e.status_code, str(e.detail))
        return
    ip = W.client_ip(ws, c.settings.worker_trust_forwarded_for)  # same rules as HTTP (headers / client)
    await ws.accept()
    conn = Conn(ws, c, ip)
    pusher: asyncio.Task | None = None
    try:
        try:
            first = await asyncio.wait_for(_recv(conn), HELLO_TIMEOUT_S)
        except asyncio.TimeoutError:
            await conn.close(4408, "no_hello")
            return
        if first.get("type") != "hello":
            await _reply(conn, first.get("rid"), status=400, message="the first message must be hello")
            await conn.close(4400)
            return
        try:
            body = await run_in_threadpool(lambda: W.do_hello(c, first, ip, transport="ws", conn=conn.id))
        except HTTPException as e:
            await _reply(conn, first.get("rid"), status=e.status_code, message=str(e.detail))
            c.log.app("remote_worker_refused", level="WARNING", message=f"WebSocket hello refused: {e.detail}",
                      error_code=f"http_{e.status_code}", worker_id=str(first.get("worker_id"))[:80])
            await conn.close(4426 if e.status_code == 426 else 4400)
            return
        conn.wid = str(first.get("worker_id"))
        old = _conns.get(conn.wid)
        _conns[conn.wid] = conn
        if old is not None and old is not conn:   # half-open old socket of the same worker: the new one wins
            await old.close(4409, "replaced")
        conn.held = list(body.get("kept") or [])
        conn.models_sent = W.current_models(c.settings)
        await _reply(conn, first.get("rid"), body)
        pusher = asyncio.create_task(_push_loop(conn))
        silence = max(5.0, float(c.settings.remote_worker_timeout_s))
        while not conn.done:
            try:
                msg = await asyncio.wait_for(_recv(conn), silence)
            except asyncio.TimeoutError:
                await conn.close(4408, "no_heartbeat")
                break
            await _handle(conn, msg)
    except WebSocketDisconnect as e:
        conn.reason = conn.reason or CLOSE_REASONS.get(e.code, f"closed_{e.code}")
    except (ValueError, KeyError, TypeError) as e:   # not JSON / not text: a client that does not speak this protocol
        conn.reason = conn.reason or "protocol_error"
        c.log.app("remote_worker_protocol_error", level="WARNING", message=f"{type(e).__name__}: {e}"[:300],
                  worker_id=conn.wid)
        await conn.close(4400)
    except asyncio.CancelledError:
        conn.reason = conn.reason or "server_restart"
        raise
    finally:
        if pusher is not None:
            pusher.cancel()
        _closed(conn)


def _closed(conn: Conn) -> None:
    if not conn.wid:
        return
    if _conns.get(conn.wid) is conn:
        del _conns[conn.wid]
    if conn.reason == "bye":
        return
    reason = conn.reason or "connection_lost"
    c = conn.c
    try:
        changed = W._seen(c, conn.wid, {"ws_connected": False, "disconnected_at": utcnow(),
                                        "disconnect_reason": reason}, None, only_conn=conn.id)
        if changed:
            held = int(c.db.scalar("SELECT COUNT(*) FROM tts_tasks WHERE worker_id=? AND state='running'",
                                   (conn.wid,)) or 0)
            c.log.app("remote_worker_disconnected", level="WARNING", worker_id=conn.wid, error_code=reason,
                      counts={"held": held},
                      message=f"nts-worker {conn.wid} disconnected ({reason})"
                              + (f"; its {held} task(s) keep their lease for {c.settings.remote_task_lease_s} s – "
                                 "a reconnect continues them" if held else ""))
    except Exception as e:  # noqa: BLE001 – the API may be shutting down
        try:
            c.log.error("remote_worker_disconnect_record_failed", e, retryable=True)
        except Exception:  # noqa: BLE001
            pass


async def _handle(conn: Conn, msg: dict) -> None:
    c, typ, rid = conn.c, msg.get("type"), msg.get("rid")
    body = {**msg, "worker_id": conn.wid}       # a connection speaks only for the worker that said hello on it
    try:
        if typ == "ready":
            models = [str(m) for m in (msg.get("models") or [])][:8]
            conn.want = ({"kinds": msg.get("kinds"), "models": models, "loaded_model": msg.get("loaded_model"),
                          "max_batch": msg.get("max_batch")} if models else None)
            conn.tried = None
            conn.wake.set()
        elif typ == "heartbeat":
            r = await run_in_threadpool(W.do_heartbeat, c, body, conn.ip)
            lost = set(r.get("lost") or [])
            conn.held = [i for i in W._ids(msg.get("tasks")) if i not in lost]
            conn.dropped |= lost | set(r.get("cancel") or [])
            await _reply(conn, rid, r)
        elif typ == "fail":
            r = await run_in_threadpool(W.do_fail, c, msg.get("task_id"), body)
            conn.held = [i for i in conn.held if i != msg.get("task_id")]
            await _reply(conn, rid, r)
        elif typ == "release":
            r = await run_in_threadpool(W.do_release, c, body)
            gone = set(W._ids(msg.get("tasks")))
            conn.held = [i for i in conn.held if i not in gone]
            WATCH.invalidate()
            await _reply(conn, rid, r)
        elif typ == "bye":
            r = await run_in_threadpool(lambda: W.do_bye(c, body, conn.ip, extra={
                "ws_connected": False, "ws_conn": None, "disconnected_at": utcnow(), "disconnect_reason": "bye"}))
            conn.reason, conn.done = "bye", True
            WATCH.invalidate()
            await _reply(conn, rid, r)
        else:
            await _reply(conn, rid, status=400, message=f"unknown message type {str(typ)[:40]}")
    except HTTPException as e:
        await _reply(conn, rid, status=e.status_code, message=str(e.detail))
    except (WebSocketDisconnect, asyncio.CancelledError):
        raise
    except Exception as e:  # noqa: BLE001 – one bad call does not drop the connection
        eid = c.log.error("remote_worker_ws_error", e, retryable=True, worker_id=conn.wid)
        await _reply(conn, rid, status=500, message=f"internal error {eid}")


async def _push_loop(conn: Conn) -> None:
    """Server → worker: assignments as soon as there is work for a ready worker, model changes, cancel / lost."""
    c = conn.c
    try:
        while not conn.done:
            every = float(c.settings.worker_ws_check_s)
            try:
                await asyncio.wait_for(conn.wake.wait(), every)
            except asyncio.TimeoutError:
                pass
            conn.wake.clear()
            if conn.done:
                return
            cur = W.current_models(c.settings)
            if cur != conn.models_sent:
                conn.models_sent = cur
                await conn.send({"type": "models", **cur})
            now = time.monotonic()
            if conn.want:
                sig = await run_in_threadpool(WATCH.state, c, every)
                if sig[0] > 0 and (sig != conn.tried or now - conn.tried_at >= CLAIM_RETRY_S):
                    conn.tried, conn.tried_at = sig, now
                    want = conn.want
                    r = await run_in_threadpool(W.do_claim, c, {**want, "worker_id": conn.wid}, conn.ip)
                    if r.get("tasks"):
                        if conn.want is want:
                            conn.want = None
                        conn.held += [t["id"] for t in r["tasks"]]
                        WATCH.invalidate()
                        await conn.send({"type": "assign", **r})
            if conn.held and now - conn.drop_at >= DROP_CHECK_S:
                conn.drop_at = now
                kept, cancel = await run_in_threadpool(W.held_state, c, conn.wid, list(conn.held))
                lost = [i for i in conn.held if i not in kept and i not in conn.dropped]
                cancel = [i for i in cancel if i not in conn.dropped]
                conn.held = [i for i in conn.held if i in kept]
                if lost or cancel:
                    conn.dropped |= set(lost) | set(cancel)
                    await conn.send({"type": "drop", "lost": lost, "cancel": cancel})
    except (asyncio.CancelledError, WebSocketDisconnect):
        pass
    except Exception as e:  # noqa: BLE001 – a send on a closing socket, a DB hiccup: the receiver notices the close
        try:
            c.log.error("remote_worker_push_failed", e, retryable=True, worker_id=conn.wid)
        except Exception:  # noqa: BLE001
            pass


@W.router.websocket("/ws")
async def worker_ws(websocket: WebSocket):
    await serve(websocket)
