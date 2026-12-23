"""API for nts-worker processes (TTS_BACKEND=remote, TASK-066; WebSocket channel TASK-068). Mounted at /api/worker/v1.

Two transports share the functions below (do_hello, do_heartbeat, do_claim, do_fail, do_release, do_bye):
  * WebSocket `/ws` (nts-worker WORKER_TRANSPORT=ws, default; app/api/worker_ws.py): one long-lived connection –
    the server pushes task assignments as soon as a task is queued, plus cancel/lost and model changes;
  * HTTP polling (WORKER_TRANSPORT=http – for networks whose proxy blocks WebSocket): the endpoints below.
Result upload (PUT …/result, float32 body) and the reference clip (GET …/ref) stay plain HTTP in both modes.

Every call needs `Authorization: Bearer <WORKER_TOKEN>` (the server's .env; compared in constant time) and the
`X-NTS-Client: 1` header the app's request guard asks of every state-changing request. Without WORKER_TOKEN on the
server every call is refused (503), so the endpoints are closed unless the operator opted in.

Lease protocol (app/providers/tts/remote.py has the dispatcher side):
  hello      → a (re)started worker introduces itself; rows of its id that are not in its `held` list are queued
               again at once (a fresh process holds nothing → all; a reconnect after a network cut keeps the rows it is
               still synthesizing – their lease is renewed)
  claim      → lease the next task(s): urgent first, the model the worker already has loaded next, then book priority;
               a GPU worker can take several VoiceClone sentences of one voice for one batched call
  heartbeat  → renew the leases of the rows it is working on (every REMOTE_TASK_LEASE_S / 3); answers which rows it
               lost (taken over after a long silence) and which are no longer wanted (job paused / superseded)
  result     → float32 clips (+ sha256, lengths) – the first result of a row wins, later ones are duplicates
  fail       → retryable failures go back to the queue (another worker / device may succeed), others fail the row
  release / bye → give rows back without counting an attempt (graceful stop, rows not started)
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import ipaddress
import json
import re
import time

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from app.api import hw_fields as HF
from app.context import get_ctx
from app.providers.tts import qwen_calls as QC
from app.providers.tts.remote import (ACTIVE_JOB_STATES, REMOTE_ROLE, RESULTS_DIR, expire_leases, store_remote_caps,
                                      sweep, worker_status_id)
from app.storage.db import jdump, jload, utcnow

PROTOCOL = 2          # 2 = TASK-068: hello carries `held` / `resume`, WebSocket channel
MAX_RESULT_BYTES = 256 * 1024 * 1024
SWEEP_EVERY_S = 600
_ID = re.compile(r"^[A-Za-z0-9._:-]{1,80}$")
GONE_KEEP_S = 24 * 3600     # rows of stopped / silent nts-workers stay this long (grey on the worker screen)
_last_sweep = [0.0]

router = APIRouter(prefix="/api/worker/v1")


def ctx():
    return get_ctx()


def check_token(c, authorization: str | None) -> None:
    """`Authorization: Bearer <WORKER_TOKEN>`, compared in constant time (HTTP and the WebSocket handshake)."""
    tok = c.settings.worker_token
    if not tok:
        raise HTTPException(503, "WORKER_TOKEN is not set on the nts server (.env) – remote workers are disabled")
    h = authorization or ""
    given = h[7:].strip() if h.lower().startswith("bearer ") else ""
    if not given or not hmac.compare_digest(given.encode(), tok.encode()):
        raise HTTPException(401, "invalid worker token")


def _auth(request: Request):
    c = ctx()
    check_token(c, request.headers.get("authorization"))
    return c


def _wid(v) -> str:
    v = str(v or "")
    if not _ID.match(v):
        raise HTTPException(400, "invalid worker_id")
    return v


def client_ip(request: Request, trust_forwarded: bool = False) -> str | None:
    """The worker's address as this server sees it: the TCP peer (behind docker's userland-proxy that can be the
    docker gateway, e.g. 172.17.0.1). X-Forwarded-For only with WORKER_TRUST_X_FORWARDED_FOR=true, and then its last
    entry – the one the trusted proxy in front of us appended (earlier entries are whatever the client sent)."""
    cand = []
    if trust_forwarded:
        xff = request.headers.get("x-forwarded-for") or ""
        if xff.strip():
            cand.append(xff.split(",")[-1].strip())
    if request.client and request.client.host:
        cand.append(request.client.host)
    for v in cand:
        try:
            return str(ipaddress.ip_address(v.strip("[]")))
        except ValueError:
            continue
    return None


def _ip_fields(prev: dict, ip: str | None, now: str, *, new_connection: bool = False) -> dict:
    """ip = last seen address; ip_first(_at) = address of this connection's hello; ip_prev / ip_changed_at = the
    address before the last change and when it changed."""
    if not ip:
        return {}
    out: dict = {"ip": ip}
    if new_connection or not prev.get("ip_first"):
        out.update(ip_first=ip, ip_first_at=now)
    if prev.get("ip") and prev["ip"] != ip:
        out.update(ip_prev=prev["ip"], ip_changed_at=now)
    return out


def request_ip(c, request: Request | None) -> str | None:
    return client_ip(request, c.settings.worker_trust_forwarded_for) if request is not None else None


def _seen(c, wid: str, info: dict, ip: str | None = None, *, new_connection: bool = False,
          only_conn: str | None = None) -> bool:
    """Upsert the worker's row in worker_status (role 'remote'): the dashboard's worker card, the worker screen and
    the dispatcher's "is any worker online" check read it. `ip` is recorded when given. With `only_conn` the row is
    changed only while it still belongs to that WebSocket connection (a newer connection of the same worker wins)."""
    sid = worker_status_id(wid)
    with c.db.tx():  # read-modify-write in one write transaction: claim and heartbeat run concurrently
        prev = c.db.one("SELECT info, heartbeat_at FROM worker_status WHERE worker_id=?", (sid,))
        old = jload(prev["info"], {}) if prev else {}
        if only_conn is not None and old.get("ws_conn") != only_conn:
            return False
        now = utcnow()
        merged = {**old, **info, **_ip_fields(old, ip, now, new_connection=new_connection), "remote": True}
        # a disconnect notice is not a sign of life: the row keeps its last heartbeat time
        beat = prev["heartbeat_at"] if (prev and only_conn is not None) else now
        c.db.execute("INSERT INTO worker_status(worker_id,role,heartbeat_at,info) VALUES(?,?,?,?) "
                     "ON CONFLICT(worker_id) DO UPDATE SET role=excluded.role, heartbeat_at=excluded.heartbeat_at, "
                     "info=excluded.info", (sid, REMOTE_ROLE, beat, jdump(merged)))
    return True


def _status_info(status: dict | None) -> dict:
    """Only numbers / short ids from the worker's status (display data; never text of the novel)."""
    st = status or {}
    keep = ("name", "version", "device", "device_mode", "device_reason", "dtype", "gpu", "gpu_total_mb", "gpu_free_mb",
            "avail_mb", "total_mb", "rss_mb", "cpu_threads", "phase", "phase_since", "model", "max_batch", "busy",
            "waiting_reason", "rtf", "done_total", "started_at", "host", "pid", "stopping", "transport")  # + hw, hw_live
    out = {k: st.get(k) for k in keep if k in st}
    for k in ("name", "device", "device_reason", "gpu", "phase", "model", "waiting_reason", "host"):
        if isinstance(out.get(k), str):
            out[k] = out[k][:200]
    if out.get("transport") not in (None, "ws", "http"):
        out.pop("transport")
    # hardware / performance (TASK-070): `hw` fixed (hello), `hw_live` changing (heartbeat) – whitelisted per key
    for k, fn in (("hw", HF.clean_static), ("hw_live", HF.clean_live)):
        if k in st:
            v = fn(st.get(k))
            if v:
                out[k] = v
    return out


def _prune_gone(c) -> None:
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=GONE_KEEP_S)).isoformat(timespec="milliseconds")
    with c.db.tx():
        c.db.execute("DELETE FROM worker_status WHERE role=? AND heartbeat_at < ?", (REMOTE_ROLE, cutoff))


def _requeue_worker(c, wid: str, *, count_attempt: bool, keep: list[str] | None = None) -> int:
    """Rows this worker id holds go back to the queue – except `keep` (rows the worker says it is still working on)."""
    dec = "" if count_attempt else ", attempts=MAX(0, attempts-1)"
    keep = list(keep or [])
    not_in = f" AND id NOT IN ({','.join('?' * len(keep))})" if keep else ""
    with c.db.tx():
        n = c.db.execute(f"UPDATE tts_tasks SET state='queued', worker_id=NULL, lease_until=NULL, updated_at=?{dec} "
                         f"WHERE worker_id=? AND state='running'{not_in}", (utcnow(), wid, *keep)).rowcount
    return n


def _ids(v, n: int = 256) -> list[str]:
    return [str(t) for t in (v or []) if _ID.match(str(t))][:n]


def held_state(c, wid: str, ids: list[str]) -> tuple[set[str], list[str]]:
    """Of the rows a worker says it holds: which are still leased to it (kept) and which of those nobody wants any
    more (job paused / cancelled, snapshot no longer a draft → cancel)."""
    kept: set[str] = set()
    cancel: list[str] = []
    if not ids:
        return kept, cancel
    qs = ",".join("?" * len(ids))
    rows = c.db.all(f"SELECT t.id, t.state, t.worker_id, j.state AS job_state, s.status AS snap_status "
                    f"FROM tts_tasks t LEFT JOIN jobs j ON j.id=t.job_id "
                    f"LEFT JOIN stage_snapshots s ON s.id=t.snapshot_id WHERE t.id IN ({qs})", ids)
    for r in rows:
        if r["state"] == "running" and r["worker_id"] == wid:
            kept.add(r["id"])
            if (r["job_state"] is not None and r["job_state"] not in ACTIVE_JOB_STATES) or \
                    (r["snap_status"] is not None and r["snap_status"] != "draft"):
                cancel.append(r["id"])
    return kept, cancel


def _renew(c, wid: str, ids: list[str]) -> None:
    if not ids:
        return
    qs = ",".join("?" * len(ids))
    with c.db.tx():
        c.db.execute(f"UPDATE tts_tasks SET lease_until=? WHERE id IN ({qs}) AND worker_id=? AND state='running'",
                     (time.time() + c.settings.remote_task_lease_s, *ids, wid))


def current_models(s) -> dict:
    return {"models": {"voice_design": s.qwen_voice_design_model, "tts": s.qwen_tts_model},
            "tts_backend": s.tts_backend}


# ------------------------------------------------------------------- info
@router.get("/info")
def info(request: Request):
    """What the server expects (models, backend) without registering a worker (`nts_worker --check`)."""
    c = _auth(request)
    s = c.settings
    return {"protocol": PROTOCOL, "tts_backend": s.tts_backend, "qwen_tts_version": QC.QWEN_TTS_VERSION,
            "transports": ["ws", "http"],
            "models": {"voice_design": s.qwen_voice_design_model, "tts": s.qwen_tts_model}}


# ------------------------------------------------------------------ hello
def check_protocol(v) -> None:
    try:
        n = int(v or 0)
    except (TypeError, ValueError):
        n = 0
    if n != PROTOCOL:
        raise HTTPException(426, f"worker protocol {v} – this server speaks {PROTOCOL}; "
                                 "update nts-worker and the server to the same version (git pull, rebuild both)")


def do_hello(c, body: dict, ip: str | None, *, transport: str = "http", conn: str | None = None) -> dict:
    wid = _wid(body.get("worker_id"))
    check_protocol(body.get("protocol"))
    held = _ids(body.get("held"))
    resume = bool(body.get("resume"))   # the same worker process reconnecting (network cut / server restart)
    # rows the previous incarnation of this worker (or this one, before the cut) held and no longer works on go back
    # to the queue right away (any worker – most likely this one, a moment later – continues them) instead of waiting
    # for the lease; rows it still holds (`held`, e.g. being synthesized during a network cut) stay leased to it
    requeued = _requeue_worker(c, wid, count_attempt=True, keep=held)
    kept, cancel = held_state(c, wid, held)
    _renew(c, wid, sorted(kept))
    info = _status_info(body.get("status"))
    prev = c.db.one("SELECT info FROM worker_status WHERE worker_id=?", (worker_status_id(wid),))
    old = jload(prev["info"], {}) if prev else {}
    # a row left by a graceful stop (bye) is not a restart after a crash; a reconnect of the running process neither
    restarts = int(old.get("restarts") or 0) + (1 if prev and not old.get("stopped_at") and not resume else 0)
    # reconnects of this worker process (a fresh process starts again at 0)
    reconnects = int(old.get("reconnects") or 0) + 1 if prev and resume else 0
    extra: dict = {"transport": transport, "reconnects": reconnects}
    if transport == "ws":
        extra.update(ws_connected=True, ws_conn=conn)
    else:
        extra.update(ws_connected=None, ws_conn=None)
    ld = body.get("last_disconnect") if isinstance(body.get("last_disconnect"), dict) else None
    if ld and resume:   # what the worker saw (its side of the cut), short text only
        extra.update(worker_disconnect_at=str(ld.get("at") or "")[:40] or None,
                     worker_disconnect_reason=str(ld.get("reason") or "")[:200] or None)
    _seen(c, wid, {**info, **extra, "restarts": restarts, "hello_at": utcnow(), "stopping": False, "stopped_at": None,
                   "tasks": len(kept)}, ip, new_connection=True)
    _prune_gone(c)
    what = "reconnected" if resume else "connected"
    c.log.app("remote_worker_hello", message=f"nts-worker {info.get('name') or wid} ({info.get('device')}) {what} "
              f"over {transport}" + (f"; {requeued} unfinished task(s) of its previous run queued again" if requeued
                                     else "") + (f"; kept {len(kept)} task(s) it is still working on" if kept else ""),
              counts={"requeued": requeued, "kept": len(kept), "restarts": restarts, "reconnects": reconnects},
              worker_id=wid, version=info.get("version"), transport=transport)
    s = c.settings
    return {"protocol": PROTOCOL, "server_time": utcnow(), "tts_backend": s.tts_backend, "requeued": requeued,
            "kept": sorted(kept), "lost": [i for i in held if i not in kept], "cancel": cancel,
            "lease_s": s.remote_task_lease_s,
            "heartbeat_s": max(1.0, min(s.remote_task_lease_s, s.remote_worker_timeout_s) / 3),
            "qwen_tts_version": QC.QWEN_TTS_VERSION,
            "models": {"voice_design": s.qwen_voice_design_model, "tts": s.qwen_tts_model},
            "attn_implementation": s.qwen_attn_implementation or None}


@router.post("/hello")
def hello(request: Request, body: dict = Body(...)):
    c = _auth(request)
    return do_hello(c, body, request_ip(c, request), transport="http")


# -------------------------------------------------------------- heartbeat
def do_heartbeat(c, body: dict, ip: str | None) -> dict:
    wid = _wid(body.get("worker_id"))
    ids = _ids(body.get("tasks"))
    _renew(c, wid, ids)
    kept, cancel = held_state(c, wid, ids)
    _seen(c, wid, {**_status_info(body.get("status")), "tasks": len(kept)}, ip)
    return {"lost": [i for i in ids if i not in kept], "cancel": cancel, "server_time": utcnow()}


@router.post("/heartbeat")
def heartbeat(request: Request, body: dict = Body(...)):
    c = _auth(request)
    return do_heartbeat(c, body, request_ip(c, request))


# ------------------------------------------------------------------ claim
def _claimable_sql(n_kinds: int, n_models: int) -> str:
    return (f"""SELECT t.* FROM tts_tasks t LEFT JOIN jobs j ON j.id=t.job_id
            LEFT JOIN stage_snapshots s ON s.id=t.snapshot_id LEFT JOIN books b ON b.id=t.book_id
            WHERE t.state='queued' AND t.kind IN ({','.join('?' * n_kinds)}) AND t.model IN ({','.join('?' * n_models)})
              AND (t.job_id IS NULL OR j.state IN ({','.join('?' * len(ACTIVE_JOB_STATES))}))
              AND (t.snapshot_id IS NULL OR s.status='draft') AND IFNULL(b.deleted,0)=0""")


@router.post("/claim")
def claim(request: Request, body: dict = Body(...)):
    c = _auth(request)
    return do_claim(c, body, request_ip(c, request))


def do_claim(c, body: dict, ip: str | None) -> dict:
    wid = _wid(body.get("worker_id"))
    kinds = [k for k in (body.get("kinds") or ["design", "clone", "caps"]) if k in ("design", "clone", "caps")]
    models = [str(m) for m in (body.get("models") or [])][:8]
    st = c.settings
    # the models this server wants now (a worker started before a .env change follows them from here)
    current = current_models(st)
    if not kinds or not models:
        return {"tasks": [], **current}
    from app import worker_toggles as WT
    if not WT.enabled(c, WT.tts_key(wid)):   # TASK-079: switched off – stays connected, gets nothing new
        return {"tasks": [], **current, "paused_by_user": True}
    from app.providers.tts.alibaba import blocked_kinds
    blocked = blocked_kinds(c)    # ALIBABA_TTS_MODE=only (TASK-072): what the cloud worker does is not handed out
    kinds = [k for k in kinds if k not in blocked]
    if not kinds:
        return {"tasks": [], **current}
    loaded = str(body.get("loaded_model") or "")
    max_batch = max(1, min(32, int(body.get("max_batch") or 1)))
    expire_leases(c)
    if time.time() - _last_sweep[0] > SWEEP_EVERY_S:
        _last_sweep[0] = time.time()
        try:
            sweep(c)
        except Exception as e:  # noqa: BLE001 – housekeeping never blocks work
            c.log.error("remote_task_sweep_failed", e, retryable=True)
    base = _claimable_sql(len(kinds), len(models))
    params = (*kinds, *models, *ACTIVE_JOB_STATES)
    from app.providers.tts.alibaba import prefer_cutoff
    cut = prefer_cutoff(c)   # TASK-077: lines with an acting instruction wait for the cloud first
    if cut:
        base += " AND (IFNULL(t.prefer,'')!='cloud' OR t.created_at<?)"
        params = (*params, cut)
    first = c.db.one(base + " ORDER BY t.urgent DESC, (t.model=?) DESC, IFNULL(b.priority,0) ASC, t.created_at ASC "
                            "LIMIT 1", (*params, loaded))
    if first is None:
        return {"tasks": [], **current}
    picked = [first]
    if first["kind"] == "clone" and max_batch > 1:
        picked += c.db.all(base + " AND t.id!=? AND t.model=? AND t.voice_id=? AND t.language=? AND t.kind='clone' "
                                  "ORDER BY t.urgent DESC, t.created_at ASC LIMIT ?",
                           (*params, first["id"], first["model"], first["voice_id"], first["language"], max_batch - 1))
    lease = time.time() + c.settings.remote_task_lease_s
    out = []
    with c.db.tx():
        for t in picked:
            n = c.db.execute("UPDATE tts_tasks SET state='running', worker_id=?, lease_until=?, claimed_at=?, "
                             "attempts=attempts+1, updated_at=? WHERE id=? AND state='queued'",
                             (wid, lease, utcnow(), utcnow(), t["id"])).rowcount
            if n != 1:
                continue
            p = jload(t["payload"], {}) or {}
            if isinstance(p.get("voice"), dict):
                p["voice"] = {k: v for k, v in p["voice"].items() if k != "ref_path"}
            out.append({"id": t["id"], "kind": t["kind"], "model": t["model"], "model_type": t["model_type"],
                        "language": t["language"], "payload": p, "attempt": int(t["attempts"] or 0) + 1,
                        "lease_until": lease, "urgent": bool(t["urgent"]),
                        **({"ref_url": f"tasks/{t['id']}/ref"} if t["kind"] == "clone" else {})})
    if out:
        _seen(c, wid, {"busy": True, "tasks": len(out)}, ip)
    return {"tasks": out, **current}


# -------------------------------------------------------------- reference
@router.get("/tasks/{task_id}/ref")
def task_ref(request: Request, task_id: str):
    c = _auth(request)
    t = c.db.one("SELECT payload FROM tts_tasks WHERE id=? AND kind='clone'", (_wid(task_id),))
    if t is None:
        raise HTTPException(404, "unknown task")
    ref = (jload(t["payload"], {}) or {}).get("voice") or {}
    if not ref.get("ref_path") or not c.files.exists(ref["ref_path"]):
        raise HTTPException(410, "reference clip is gone")
    return FileResponse(c.files.abs(ref["ref_path"]), media_type="audio/wav")


# ----------------------------------------------------------------- result
@router.put("/tasks/{task_id}/result")
async def task_result(request: Request, task_id: str):
    c = _auth(request)
    task_id = _wid(task_id)
    wid = _wid(request.query_params.get("worker_id"))
    try:
        meta = json.loads(request.headers.get("x-nts-result") or "{}")
    except json.JSONDecodeError:
        raise HTTPException(400, "bad X-NTS-Result header") from None
    if int(request.headers.get("content-length") or 0) > MAX_RESULT_BYTES:
        raise HTTPException(413, "result too large")
    data = await request.body()
    return await run_in_threadpool(_store_result, c, task_id, wid, meta, data)


def _store_result(c, task_id: str, wid: str, meta: dict, data: bytes) -> dict:
    t = c.db.one("SELECT * FROM tts_tasks WHERE id=?", (task_id,))
    if t is None:
        raise HTTPException(404, "unknown task (swept or never existed) – drop it")
    if t["state"] == "done":
        return {"accepted": False, "duplicate": True}
    sha = hashlib.sha256(data).hexdigest()
    if sha != meta.get("sha256"):
        raise HTTPException(400, "checksum mismatch")
    lengths = [int(n) for n in (meta.get("lengths") or [])]
    if t["kind"] != "caps":
        if not lengths or sum(lengths) * 4 != len(data) or any(n <= 0 for n in lengths):
            raise HTTPException(400, "clip lengths do not match the body")
        n_texts = len((jload(t["payload"], {}) or {}).get("texts") or [])
        if n_texts and len(lengths) != n_texts:
            raise HTTPException(400, f"{len(lengths)} clips for {n_texts} texts")
    rel = None
    if t["kind"] != "caps":
        rel = f"{RESULTS_DIR}/{task_id}.f32"
        c.files.atomic_write_bytes(rel, data)
    keep = {k: meta.get(k) for k in ("sample_rate", "lengths", "sha256", "wall_ms", "device", "dtype", "model_type",
                                     "worker_name", "batch") if k in meta}
    for k in ("engine", "system_voice", "system_voice_gender", "tts_model"):   # which engine / voice (TASK-072)
        if isinstance(meta.get(k), str):
            keep[k] = meta[k][:80]
    keep["worker_id"] = wid
    if meta.get("model_type") and "languages" in meta:
        store_remote_caps(c, t["model"], str(meta["model_type"]), meta.get("languages"), meta.get("device"),
                          meta.get("worker_name") or wid)
    with c.db.tx():
        n = c.db.execute("UPDATE tts_tasks SET state='done', result_path=?, result_meta=?, done_at=?, updated_at=?, "
                         "worker_id=?, lease_until=NULL, error=NULL, error_code=NULL WHERE id=? AND state!='done'",
                         (rel, jdump(keep), utcnow(), utcnow(), wid, task_id)).rowcount
    if n != 1:
        return {"accepted": False, "duplicate": True}
    audio_ms = int(sum(lengths) * 1000 / max(1, int(meta.get("sample_rate") or 24000))) if lengths else 0
    c.log.app("remote_task_done", job_id=t["job_id"], book_id=t["book_id"], edition_id=t["edition_id"],
              stage_id=t["stage"], unit_id=task_id, provider="qwen3-tts", model=t["model"],
              counts={"wall_ms": meta.get("wall_ms"), "audio_ms": audio_ms, "attempt": t["attempts"]},
              message=f"{t['kind']} on {meta.get('worker_name') or wid} ({meta.get('device')})")
    return {"accepted": True}


# ------------------------------------------------------------------- fail
@router.post("/tasks/{task_id}/fail")
def task_fail(request: Request, task_id: str, body: dict = Body(...)):
    c = _auth(request)
    return do_fail(c, task_id, body)


def do_fail(c, task_id, body: dict) -> dict:
    task_id = _wid(task_id)
    wid = _wid(body.get("worker_id"))
    t = c.db.one("SELECT * FROM tts_tasks WHERE id=?", (task_id,))
    if t is None or t["state"] != "running" or t["worker_id"] != wid:
        return {"ignored": True}
    code = re.sub(r"[^a-z0-9_]", "", str(body.get("code") or "worker_error").lower())[:40] or "worker_error"
    err = str(body.get("error") or "")[:1000]
    retry = bool(body.get("retryable")) and int(t["attempts"] or 0) < c.settings.remote_task_max_attempts
    with c.db.tx():
        c.db.execute("UPDATE tts_tasks SET state=?, worker_id=NULL, lease_until=NULL, error=?, error_code=?, "
                     "updated_at=? WHERE id=?", ("queued" if retry else "failed", err, code, utcnow(), task_id))
    c.log.error("remote_task_failed", message=f"{t['kind']} task failed on worker {wid}: {code}: {err[:300]}",
                error_code=code, retryable=retry, job_id=t["job_id"], book_id=t["book_id"],
                edition_id=t["edition_id"], stage_id=t["stage"], unit_id=task_id,
                next_action="queued again for any worker" if retry else "the S6/S8 step reports it")
    return {"requeued": retry}


# -------------------------------------------------------- release / bye
@router.post("/release")
def release(request: Request, body: dict = Body(...)):
    c = _auth(request)
    return do_release(c, body)


def do_release(c, body: dict) -> dict:
    wid = _wid(body.get("worker_id"))
    ids = _ids(body.get("tasks"))
    if not ids:
        return {"released": 0}
    qs = ",".join("?" * len(ids))
    with c.db.tx():
        n = c.db.execute(f"UPDATE tts_tasks SET state='queued', worker_id=NULL, lease_until=NULL, "
                         f"attempts=MAX(0, attempts-1), updated_at=? WHERE id IN ({qs}) AND worker_id=? AND "
                         f"state='running'", (utcnow(), *ids, wid)).rowcount
    return {"released": n}


@router.post("/bye")
def bye(request: Request, body: dict = Body(...)):
    """Graceful stop: rows still held go back to the queue without counting an attempt; the worker is offline now."""
    c = _auth(request)
    return do_bye(c, body, request_ip(c, request))


def do_bye(c, body: dict, ip: str | None, extra: dict | None = None) -> dict:
    wid = _wid(body.get("worker_id"))
    n = _requeue_worker(c, wid, count_attempt=False)
    # the row stays (stopping + stopped_at: offline for the dispatcher) so the worker screen shows it greyed out
    # for GONE_KEEP_S; the next hello of the same worker id reuses it
    _seen(c, wid, {"stopping": True, "stopped_at": utcnow(), "busy": False, "tasks": 0, "phase": "stopped",
                   "phase_since": utcnow(), **(extra or {})}, ip)
    c.log.app("remote_worker_bye", message=f"nts-worker {wid} stopped" + (f"; {n} task(s) queued again" if n else ""),
              worker_id=wid, counts={"requeued": n})
    return {"requeued": n}
