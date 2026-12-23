"""Text-AI calls through independent provider workers (TASK-077 stage 4, LLM_WORKERS=on).

    engine (S1/S2/S2P/S4 steps)                 llm_tasks (DB)                 worker-llm (a thread per connection)
    QueuedChatClient.chat_json ── submit ──▶ queued ── claim (lease, execution_id) ──▶ real ChatClient.chat_json
            ◀── parsed answer / error ── done | failed ◀── store result (first execution wins) ──┘

The split is at the network boundary: the worker runs the ordinary ChatClient (local RPM/TPM pacing, daily limits,
the answer store `groq_responses`, the usage ledger `api_requests` – now with worker_id / execution_id / task_id) and
returns the parsed JSON; the engine validates it. A validation failure marks the stored answer invalid exactly as the
in-process client does, so the caller's retry re-sends once and never more (MAX_SENDS). Per-minute limits are
waited out on the engine side with the same pacing rules (the job's pause / cancel hook keeps working); daily limits
come back as QuotaExceeded → the job waits as before.

Recovery / duplicates: a row is keyed by the exact call (task_key); a worker that dies loses its lease and the row
goes back to the queue; a late result of an expired lease is discarded (execution_id mismatch); an engine that
restarts finds its finished row (not yet consumed) instead of paying twice; the answer store makes a repeated HTTP
call impossible for unit-scoped requests anyway. Workers connect to the DB of this server (they run as compose
services next to `worker`) – no inbound port. Running them on other machines is out of scope (see design §7).
"""
from __future__ import annotations

import json
import os
import socket
import threading
import time

from app.providers import base as B
from app.storage.db import jdump, jload, new_id, utcnow
from app.storage.files import stable_hash

POLL_S = 0.1
HEARTBEAT_S = 5.0
ROLE = "llm"

_ERRORS = {c.__name__: c for c in (B.QuotaExceeded, B.ProviderOverloaded, B.CredentialMissing, B.CredentialInvalid, B.OutputTruncated,
                                    B.RequestTooLarge, B.TransientError, B.PermanentError, B.ResourceUnavailable,
                                    B.ValidationFailed)}


def worker_status_id(provider: str, name: str) -> str:
    return f"llm:{provider}:{name}"


def error_dict(e: BaseException) -> dict:
    return {"type": type(e).__name__, "message": str(e)[:2000], "retry_after_s": getattr(e, "retry_after_s", None),
            "scope": getattr(e, "scope", None), "code": getattr(e, "code", None),
            "completion_tokens": getattr(e, "completion_tokens", None),
            "max_completion_tokens": getattr(e, "max_completion_tokens", None),
            "provider": getattr(e, "provider", None), "model": getattr(e, "model", None),
            "streak": getattr(e, "streak", None), "sent": getattr(e, "sent", None), "why": getattr(e, "why", None),
            "format_error": getattr(e, "format_error", None)}


def rebuild_error(d: dict) -> Exception:
    t, msg = d.get("type"), d.get("message") or "text-AI worker error"
    if t == "QuotaExceeded":
        return B.QuotaExceeded(msg, d.get("retry_after_s"), d.get("scope"))
    if t == "OutputTruncated":
        return B.OutputTruncated(msg, completion_tokens=d.get("completion_tokens"),
                                 max_completion_tokens=d.get("max_completion_tokens"))
    if t == "ProviderOverloaded":
        return B.ProviderOverloaded(msg, d.get("retry_after_s"), provider=d.get("provider"), model=d.get("model"),
                                    streak=int(d.get("streak") or 0), sent=bool(d.get("sent")), why=d.get("why"))
    if t == "ValidationFailed":
        return B.ValidationFailed(msg, format_error=bool(d.get("format_error")))
    if t in ("CredentialMissing", "CredentialInvalid", "RequestTooLarge"):
        return _ERRORS[t](msg)
    if t == "TransientError":
        return B.TransientError(msg, d.get("retry_after_s"), code=d.get("code") or "transient")
    if t == "PermanentError":
        return B.PermanentError(msg, code=d.get("code") or "permanent")
    if t == "ResourceUnavailable":
        return B.ResourceUnavailable(msg, d.get("retry_after_s") or 300, code=d.get("code") or "resource_unavailable")
    return B.TransientError(f"text-AI worker: {t}: {msg}", 30, code="llm_worker_error")


def online(ctx, provider: str) -> list[dict]:
    """Live workers of a provider (heartbeat within 3 × HEARTBEAT_S, not stopped)."""
    import datetime as dt
    now = dt.datetime.now(dt.timezone.utc)
    out = []
    for r in ctx.db.all("SELECT * FROM worker_status WHERE role=? AND worker_id LIKE ?", (ROLE, f"llm:{provider}:%")):
        info = jload(r["info"], {}) or {}
        try:
            hb = dt.datetime.fromisoformat(r["heartbeat_at"])
        except (TypeError, ValueError):
            continue
        if hb.tzinfo is None:
            hb = hb.replace(tzinfo=dt.timezone.utc)
        if (now - hb).total_seconds() <= max(15.0, 3 * HEARTBEAT_S) and not info.get("stopped_at"):
            out.append({**r, "info": info})
    return out


class QueuedChatClient:
    """Engine-side stand-in for a ChatClient: same chat_json signature; sizing helpers (completion_room, budgets…)
    are answered by the wrapped client from the shared DB."""

    def __init__(self, real, ctx, stop_event: threading.Event | None = None):
        object.__setattr__(self, "_real", real)
        object.__setattr__(self, "_ctx", ctx)
        object.__setattr__(self, "_stop", stop_event)

    def __getattr__(self, name):
        return getattr(self._real, name)

    def __setattr__(self, name, value):   # wait_hook / now / sleep set by the engine belong to the real client
        setattr(self._real, name, value)

    def chat_json(self, *, validate=None, **kw):
        real = self._real
        meta = {k: kw.get(k) for k in ("stage", "purpose", "model", "book_id", "edition_id", "unit_id")}
        paced = {"rounds": 0, "total": 0.0}
        while True:
            try:
                data, info = self._remote(kw)
                break
            except B.QuotaExceeded as q:   # per-minute limit: same in-place pacing as in-process (job hook)
                if not real._pace(q, paced, meta):
                    raise
        if validate is None:
            return data, info
        try:
            return validate(data, info), info
        except B.ValidationFailed as e:
            partial = isinstance(e.details, dict) and bool(e.details.get("partial"))
            if info.get("rhash"):
                real._set_answer_status(info["rhash"], "partial" if partial else "invalid")
            if getattr(e, "format_error", False) and not info.get("cached"):
                real.mark_format_error(info.get("request_id"))
            self._ctx.log.error("validation_failed", None, str(e)[:500], error_code="validation_failed", retryable=True,
                                book_id=meta["book_id"], edition_id=meta["edition_id"], stage_id=meta["stage"],
                                purpose=meta["purpose"], provider=real.PROVIDER, model=meta["model"],
                                unit_id=meta["unit_id"], request_id=info.get("request_id"), partial=partial,
                                via="llm_worker")
            raise

    def _key(self, kw: dict) -> str:
        return stable_hash({"provider": self._real.PROVIDER, "kw": kw})

    def _remote(self, kw: dict):
        ctx, prov = self._ctx, self._real.PROVIDER
        spec = json.loads(json.dumps(kw, ensure_ascii=False, default=str))
        key = self._key(spec)
        now = utcnow()
        with ctx.db.tx():
            row = ctx.db.one("SELECT * FROM llm_tasks WHERE task_key=?", (key,))
            if row is None:
                tid = new_id("lt")
                ctx.db.insert("llm_tasks", {"id": tid, "task_key": key, "provider": prov, "model": kw.get("model"),
                                            "stage": kw.get("stage"), "purpose": kw.get("purpose"),
                                            "book_id": kw.get("book_id"), "edition_id": kw.get("edition_id"),
                                            "unit_id": kw.get("unit_id"), "spec": jdump(spec), "state": "queued",
                                            "created_at": now, "updated_at": now})
            else:
                tid = row["id"]
                # a finished answer that was already handed out is asked again (e.g. re-send after an invalid
                # answer): run it again – the worker's client decides from the answer store whether to re-send
                if row["state"] == "failed" or (row["state"] == "done" and row["consumed_at"]):
                    ctx.db.update("llm_tasks", {"id": tid}, {"state": "queued", "result": None, "error": None,
                                                             "worker_id": None, "lease_until": None,
                                                             "consumed_at": None, "done_at": None, "updated_at": now})
        no_worker_since = None
        wait_s = float(getattr(ctx.settings, "llm_no_worker_wait_s", 60.0))
        while True:
            r = ctx.db.one("SELECT * FROM llm_tasks WHERE id=?", (tid,))
            if r["state"] in ("done", "failed"):
                with ctx.db.tx():
                    ctx.db.update("llm_tasks", {"id": tid}, {"consumed_at": utcnow()})
                if r["state"] == "failed":
                    raise rebuild_error(jload(r["error"], {}) or {})
                res = jload(r["result"], {}) or {}
                return res.get("data"), res.get("info") or {}
            if self._stop is not None and self._stop.is_set():
                raise B.Interrupted("worker stopping while waiting for the text-AI worker")
            if r["state"] == "queued" and not _enabled(ctx, prov):
                # switched off while waiting (TASK-079): take the call back so the router sends it elsewhere; a call
                # a worker already runs is finished by that worker
                with ctx.db.tx():
                    gone = ctx.db.execute("DELETE FROM llm_tasks WHERE id=? AND state='queued'", (tid,)).rowcount
                if gone:
                    raise B.ResourceUnavailable(f"{prov} 텍스트 AI 워커를 사용자가 껐습니다 – 다음 업체로 보냅니다",
                                                retry_after_s=60, code="provider_disabled")
                continue
            if r["state"] == "queued" and not online(ctx, prov):
                no_worker_since = no_worker_since or time.monotonic()
                if time.monotonic() - no_worker_since > wait_s:
                    raise B.ResourceUnavailable(
                        f"{prov} 텍스트 AI 워커가 실행 중이 아닙니다(LLM_WORKERS=on) – docker compose 의 worker-llm "
                        f"서비스를 시작하세요(연결마다 스레드 하나)", retry_after_s=120, code="llm_worker_missing")
            else:
                no_worker_since = None
            _expire(ctx, prov)
            time.sleep(POLL_S)


def _enabled(ctx, provider: str) -> bool:
    from app import worker_toggles as WT
    return WT.enabled(ctx, WT.llm_key(provider))


def _expire(ctx, provider: str) -> int:
    """Rows whose lease ran out go back to the queue (the worker died or lost the DB)."""
    with ctx.db.tx():
        return ctx.db.execute("UPDATE llm_tasks SET state='queued', worker_id=NULL, execution_id=NULL, lease_until=NULL, "
                              "updated_at=? WHERE provider=? AND state='running' AND lease_until<?",
                              (utcnow(), provider, time.time())).rowcount


class LLMWorker:
    """One provider's text-AI worker: `python -m app.llm_worker --provider groq|cloudflare|nvidia` (compose service
    before TASK-091; now a thread of worker-llm's LLMWorkerPool). Its own status row, counters and
    log lines; a crash only returns its leased row to the queue."""

    def __init__(self, ctx, provider: str, client=None, name: str | None = None, stop_event=None):
        from app.providers.text_ai import make_client
        self.ctx, self.provider = ctx, provider
        self.client = client or make_client(provider, ctx.settings, ctx.db, ctx.log)
        self.name = name or os.environ.get("HOSTNAME") or socket.gethostname()
        self.id = worker_status_id(provider, self.name)
        self._stop = stop_event or threading.Event()
        self.lease_s = float(getattr(ctx.settings, "llm_task_lease_s", 600.0))
        self.current: dict | None = None
        self.counts = {"done": 0, "failed": 0, "discarded": 0}
        self.started_at = utcnow()
        self._last_hb = 0.0

    # ---------------------------------------------------------------- status
    def models(self) -> list[str]:
        s = self.ctx.settings
        from app.config import TEXT_PURPOSES
        return sorted({m for p in TEXT_PURPOSES if self.provider in s.text_providers(p)
                       for m in s.text_models(p, self.provider)})

    def heartbeat(self, stopped: bool = False) -> None:
        s = self.ctx.settings
        from app.config import TEXT_PURPOSES
        conn = s.connection(self.provider) if hasattr(s, "connection") else None
        info = {"name": self.name, "provider": self.provider, "kind": "llm", "pid": os.getpid(),
                "conn_kind": conn.kind if conn is not None else self.provider,
                "conn_name": conn.label() if conn is not None else self.provider,
                **({"pool": self.pool} if getattr(self, "pool", None) else {}),
                "host": socket.gethostname(), "started_at": self.started_at, "models": self.models(),
                "purposes": [p for p in TEXT_PURPOSES if self.provider in s.text_providers(p)] +
                            (["performance", "consolidation"] if self.provider in s.text_providers("analysis") else []),
                "key_configured": bool(s.provider_key_configured(self.provider)),
                "phase": "requesting" if self.current else ("user_disabled" if not _enabled(self.ctx, self.provider)
                                                            else "idle"),
                "user_disabled": not _enabled(self.ctx, self.provider),
                "current": self.current, "counts": self.counts,
                **({"stopped_at": utcnow()} if stopped else {})}
        with self.ctx.db.tx():
            self.ctx.db.execute("INSERT INTO worker_status(worker_id, role, heartbeat_at, info) VALUES(?,?,?,?) "
                                "ON CONFLICT(worker_id) DO UPDATE SET role=excluded.role, heartbeat_at=excluded.heartbeat_at, "
                                "info=excluded.info", (self.id, ROLE, utcnow(), jdump(info)))
            if self.current:
                self.ctx.db.execute("UPDATE llm_tasks SET lease_until=? WHERE id=? AND execution_id=? AND state='running'",
                                    (time.time() + self.lease_s, self.current["task_id"], self.current["execution_id"]))
        self._last_hb = time.monotonic()

    def _hb_loop(self) -> None:
        while not self._stop.wait(HEARTBEAT_S):
            try:
                self.heartbeat()
            except Exception as e:  # noqa: BLE001
                self.ctx.log.error("llm_worker_heartbeat_failed", e, retryable=True)

    # ---------------------------------------------------------------- work
    def claim(self) -> dict | None:
        _expire(self.ctx, self.provider)
        if not _enabled(self.ctx, self.provider):   # switched off (TASK-079): stay connected, take nothing new
            return None
        for r in self.ctx.db.all("SELECT * FROM llm_tasks WHERE provider=? AND state='queued' ORDER BY created_at LIMIT 5",
                                 (self.provider,)):
            ex = new_id("ex")
            with self.ctx.db.tx():
                n = self.ctx.db.execute("UPDATE llm_tasks SET state='running', worker_id=?, execution_id=?, lease_until=?, "
                                        "attempts=attempts+1, claimed_at=?, updated_at=? WHERE id=? AND state='queued'",
                                        (self.id, ex, time.time() + self.lease_s, utcnow(), utcnow(), r["id"])).rowcount
            if n == 1:
                return {**r, "execution_id": ex}
        return None

    def step(self) -> bool:
        t = self.claim()
        if t is None:
            return False
        self.current = {"task_id": t["id"], "execution_id": t["execution_id"], "stage": t["stage"],
                        "purpose": t["purpose"], "book_id": t["book_id"], "unit_id": t["unit_id"], "model": t["model"],
                        "since": utcnow()}
        try:
            self.heartbeat()
        except Exception:  # noqa: BLE001
            pass
        spec = jload(t["spec"], {}) or {}
        self.client.set_attribution(worker_id=self.id, execution_id=t["execution_id"], task_id=t["id"])
        try:
            data, info = self.client.chat_json(**spec)
            result, error, state = jdump({"data": data, "info": info}), None, "done"
        except B.Interrupted:
            raise
        except Exception as e:  # noqa: BLE001 – every error goes back to the engine as data
            result, error, state = None, jdump(error_dict(e)), "failed"
        finally:
            self.client.set_attribution()
            self.current = None
        with self.ctx.db.tx():
            n = self.ctx.db.execute("UPDATE llm_tasks SET state=?, result=?, error=?, done_at=?, updated_at=?, "
                                    "lease_until=NULL WHERE id=? AND execution_id=? AND state='running'",
                                    (state, result, error, utcnow(), utcnow(), t["id"], t["execution_id"])).rowcount
        key = "done" if state == "done" else "failed"
        if n == 1:
            self.counts[key] += 1
        else:   # the lease ran out meanwhile and another execution owns the row: this result is not used twice
            self.counts["discarded"] += 1
            self.ctx.log.app("llm_task_result_discarded", provider=self.provider, unit_id=t["unit_id"], task_id=t["id"],
                             message="late result of an expired lease discarded (usage stays recorded once)")
        return True

    def run_forever(self) -> None:
        self.ctx.log.app("llm_worker_started", provider=self.provider, message=f"text-AI worker {self.id} started")
        self.heartbeat()
        hb = threading.Thread(target=self._hb_loop, daemon=True)
        hb.start()
        while not self._stop.is_set():
            try:
                did = self.step()
            except B.Interrupted:
                break
            except Exception as e:  # noqa: BLE001 – the loop never dies
                self.ctx.log.error("llm_worker_loop_error", e, retryable=True)
                did = False
            if not did:
                self._stop.wait(0.5)
        try:
            self.heartbeat(stopped=True)
        except Exception:  # noqa: BLE001
            pass
        self.ctx.log.app("llm_worker_stopped", provider=self.provider, message=f"text-AI worker {self.id} stopped")

    def stop(self) -> None:
        self._stop.set()


class LLMWorkerPool:
    """`python -m app.llm_worker --all` (compose service worker-llm, TASK-091): one LLMWorker thread per text-AI
    connection, the connection list read again every RESCAN_S – a connection added on the settings screen gets its
    thread without touching compose, a deleted one's thread stops after the call it holds. Per connection the same
    as before: one call at a time, its own status row `llm:<connection>:<name>`, heartbeat, counters. One process
    instead of one per provider (less memory); a crash of one thread's call only returns that call to the queue."""
    RESCAN_S = 10.0

    def __init__(self, ctx, name: str | None = None, stop_event=None, client_factory=None):
        self.ctx = ctx
        self.name = name or os.environ.get("HOSTNAME") or socket.gethostname()
        self._stop = stop_event or threading.Event()
        self._factory = client_factory            # tests: conn id → client with a fake transport
        self.workers: dict[str, tuple[LLMWorker, threading.Thread, threading.Event]] = {}

    def wanted(self) -> list[str]:
        from app.providers import connections as C
        return [c.id for c in C.all_connections(self.ctx.db, self.ctx.settings)]

    def sync(self) -> dict:
        want = set(self.wanted())
        started, stopped = [], []
        for cid in sorted(want - set(self.workers)):
            ev = threading.Event()
            client = self._factory(cid) if self._factory else None
            w = LLMWorker(self.ctx, cid, client=client, name=self.name, stop_event=ev)
            w.pool = self.name
            th = threading.Thread(target=w.run_forever, name=f"llm-{cid}", daemon=True)
            th.start()
            self.workers[cid] = (w, th, ev)
            started.append(cid)
        for cid in sorted(set(self.workers) - want):
            w, th, ev = self.workers.pop(cid)
            ev.set()
            stopped.append(cid)
        for cid, (w, th, ev) in list(self.workers.items()):   # a thread that died is started again next round
            if not th.is_alive() and not ev.is_set():
                self.workers.pop(cid)
        if started or stopped:
            self.ctx.log.app("llm_pool_changed", started=started, stopped=stopped, running=sorted(self.workers),
                             message=f"text-AI worker pool: +{started} -{stopped}")
        return {"started": started, "stopped": stopped}

    def run_forever(self) -> None:
        self.ctx.log.app("llm_pool_started", message=f"text-AI worker pool {self.name} started (one thread per "
                                                      "connection)")
        while not self._stop.is_set():
            try:
                self.sync()
            except Exception as e:  # noqa: BLE001 – the pool never dies
                self.ctx.log.error("llm_pool_sync_failed", e, retryable=True)
            self._stop.wait(self.RESCAN_S)
        self.stop_all()

    def stop_all(self, join_s: float = 30.0) -> None:
        for _, (w, th, ev) in list(self.workers.items()):
            ev.set()
        for _, (w, th, ev) in list(self.workers.items()):
            th.join(timeout=join_s)
        self.workers.clear()

    def stop(self) -> None:
        self._stop.set()
