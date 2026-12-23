"""nts-worker main loop (TASK-066): lease Qwen3-TTS tasks from the nts server, run them on the device chosen from
WORKER_DEVICE and the free resources, upload the clips.

    start ─ previous run crashed? (state/current.json) ─ upload spooled results ─ hello (server queues our old tasks
            again) ─┬─ claim ─ load model (device.choose) ─ synthesize ─ spool ─ upload ─┐
                    └──────────────────────────────── repeat ──────────────────────────────┘
    heartbeat thread: every ~20 s renews the leases of the tasks in hand and reports status (dashboard)
    SIGTERM: finish the current call, give unstarted tasks back, `bye`

Transport (WORKER_TRANSPORT, TASK-068): `ws` (default) keeps one WebSocket open (ws_client.WsClient) – `claim`
tells the server once that this worker is ready and waits for the task the server pushes; the channel reconnects by
itself and its hello lists the tasks still in hand (`held`), so a network cut or a server restart does not make the
server queue them again. `http` (client.ServerClient) polls claim every POLL_S – for networks whose proxy blocks
WebSocket. Results and reference clips are HTTP in both.

If this container dies, its tasks go back to the server's queue when the lease runs out (REMOTE_TASK_LEASE_S) – any
other worker continues – or at once when this worker starts again with the same DATA_DIR (same worker id).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import logging.handlers
import os
import socket
import sys
import threading
import time
from pathlib import Path

import numpy as np

from nts_worker import __version__, hwinfo
from nts_worker.client import ServerClient, ServerRefused, ServerUnavailable
from nts_worker.device import Choice, Perf, choose, device_key
from nts_worker.sysinfo import cpu_count as sysinfo_cpu_count
from nts_worker.runtime import Runtime, WorkerError
from nts_worker.spool import Journal, Spool, _atomic_write, identity
from nts_worker.ws_client import WsClient, backoff

KINDS = ["design", "clone", "caps"]
PUSH_WAIT_S = 5.0        # ws: how long one claim waits for a pushed task before re-checking devices / resources
MODEL_KINDS = (("voice_design", "voice_design"), ("tts", "base"))


def utcnow() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def make_logger(cfg, echo: bool = True):
    """JSON lines to stdout (docker logs) and DATA_DIR/logs/worker.jsonl (5 MB × 3). Never the token or any text."""
    lg = logging.getLogger(f"nts_worker.{id(cfg)}")
    lg.setLevel(logging.INFO)
    lg.propagate = False
    if not lg.handlers:
        try:
            cfg.logs_dir.mkdir(parents=True, exist_ok=True)
            fh = logging.handlers.RotatingFileHandler(cfg.logs_dir / "worker.jsonl", maxBytes=5 * 2**20, backupCount=3,
                                                      encoding="utf-8")
            fh.setFormatter(logging.Formatter("%(message)s"))
            lg.addHandler(fh)
        except OSError:
            pass
        if echo:
            sh = logging.StreamHandler(sys.stdout)
            sh.setFormatter(logging.Formatter("%(message)s"))
            lg.addHandler(sh)

    def log(event: str, level: str = "INFO", **fields) -> None:
        rec = {"ts": utcnow(), "level": level, "event": event, **fields}
        lg.log(getattr(logging, level, logging.INFO), json.dumps(rec, ensure_ascii=False, default=str))
    return log


class Worker:
    def __init__(self, cfg, *, client: ServerClient | None = None, runtime: Runtime | None = None, logger=None):
        cfg.ensure_dirs()
        self.cfg = cfg
        self.log = logger or make_logger(cfg)
        self.id, self.slot, self._id_lock = identity(cfg.state_dir, cfg.worker_id)
        if client is None:
            client = WsClient(cfg, log=self.log) if cfg.transport == "ws" else ServerClient(cfg)
        self.client = client
        self.pushes = bool(getattr(client, "pushes", False))   # ws: the server pushes work, nothing is polled
        self.transport = "ws" if self.pushes else "http"
        self._hellos = 0
        self._claim_waited = False
        self._backend_warned: str | None = None
        self.rt = runtime or Runtime(cfg, log=self.log)
        self.spool = Spool(cfg.spool_dir)
        self.journal = Journal(cfg.state_dir, self.slot)
        self.perf = Perf(cfg.state_dir / "perf.json")
        self._stop = threading.Event()
        self._poke = threading.Event()           # phase changed: send a heartbeat soon (dashboard stays current)
        self._lock = threading.Lock()
        self.held: dict[str, dict] = {}          # tasks leased to this worker right now
        self.dropped: set[str] = set()           # held tasks the server no longer wants from us (cancel / lost)
        self.server: dict = {}
        self.cooldown: dict[str, float] = {}     # device → time until which `auto` avoids it (GPU OOM / crash)
        self.status: dict = {"phase": "starting", "phase_since": utcnow()}
        self.started_at = utcnow()
        self.done_total = 0
        self.last_probe: dict = {}
        self.choices: dict[str, Choice] = {}
        self._last_upgrade_check = time.monotonic()
        self._hb: threading.Thread | None = None
        self._last_wait_reason: str | None = None
        self._hw_base: dict | None = None        # fixed hardware facts (TASK-070), collected once
        self._hw_sent: str | None = None         # what the server last got as `hw` (sent again only when it changes)
        self.hw_live = hwinfo.Live()

    # ------------------------------------------------------------- control
    def stop(self) -> None:
        self._stop.set()

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def _phase(self, phase: str, **fields) -> None:
        changed = phase != self.status.get("phase")
        self.status = {"phase": phase, "phase_since": utcnow(), **fields}
        if changed:
            self._poke.set()

    def _journal(self, **state) -> None:
        self.journal.write({"at": utcnow(), "pid": os.getpid(), **state})

    # ---------------------------------------------------------------- run
    def run(self) -> None:
        c = self.cfg
        self.log("worker_starting", worker_id=self.id, name=c.name, version=__version__, server=c.server_url,
                 device_mode=c.device, data_dir=str(c.data_dir))
        for e in c.errors:
            self.log("config_warning", level="WARNING", message=e)
        self._after_crash(self.journal.previous())
        if not self._connect():
            return
        self._hb = threading.Thread(target=self._hb_loop, name="heartbeat", daemon=True)
        self._hb.start()
        try:
            while not self._stop.is_set():
                did = False
                try:
                    if self.spool.ids():
                        self._flush_spool()
                    did = self.step()
                except ServerUnavailable as e:
                    if self.pushes:
                        # the channel reconnects by itself (and logs it); results stay in the spool meanwhile
                        if self.client.connected:          # WS up but an HTTP upload failed: do not spin
                            self._stop.wait(self.cfg.reconnect_min_s)
                        else:
                            self._phase("server_unreachable", waiting_reason=str(e)[:200])
                        self._connect()
                        continue
                    self._phase("server_unreachable", waiting_reason=str(e)[:200])
                    self.log("server_unreachable", level="WARNING", message=str(e)[:300],
                             next_action="results stay in the spool; reconnecting")
                    self._stop.wait(min(30.0, self.cfg.poll_s * 5))
                    self._connect()
                    continue
                except ServerRefused as e:
                    self.log("server_refused", level="ERROR", status=e.status, message=str(e))
                    self._stop.wait(30.0 if e.status in (401, 403, 426, 503) else self.cfg.poll_s)
                    continue
                except Exception as e:  # noqa: BLE001 – the loop never dies
                    self.log("worker_loop_error", level="ERROR", error=f"{type(e).__name__}: {e}"[:500])
                if not did:
                    if self.status.get("phase") not in ("waiting_resource",):
                        self._phase("idle")
                    if not self._claim_waited:   # ws: claim already waited for a pushed task
                        self._stop.wait(self.cfg.poll_s)
        finally:
            self._shutdown()

    def _held_ids(self) -> list[str]:
        """Tasks this process still works on (in hand, or finished and waiting in the spool for upload)."""
        with self._lock:
            ids = list(self.held)
        return list(dict.fromkeys(ids + self.spool.ids()))

    def _hello_extra(self, resume: bool) -> dict:
        self._hellos += 1
        last = getattr(self.client, "last_disconnect", None)
        return {"held": self._held_ids(), "resume": resume, **({"last_disconnect": last} if last and resume else {})}

    def _welcome(self, r: dict) -> None:
        """The server's answer to a hello (first connect or reconnect)."""
        self.server = r
        bad = set(r.get("lost") or []) | set(r.get("cancel") or [])
        if bad:
            with self._lock:
                self.dropped |= bad & set(self.held)
        self.log("connected", server=self.cfg.server_url, transport=self.transport, models=r.get("models"),
                 requeued=r.get("requeued"), kept=len(r.get("kept") or []), tts_backend=r.get("tts_backend"),
                 lease_s=r.get("lease_s"))
        if r.get("tts_backend") != "remote" and self._backend_warned != r.get("tts_backend"):
            self.log("server_not_remote", level="WARNING",
                     message="the nts server runs TTS locally (TTS_BACKEND=local) – it will not send tasks. "
                             "Set TTS_BACKEND=remote in the server's .env and recreate its containers.")
        self._backend_warned = r.get("tts_backend")
        if self.status.get("phase") in ("starting", "server_unreachable", "server_refused"):
            self._phase("idle")
        self._poke.set()

    def _push(self, msg: dict) -> None:
        """Pushed by the server over the WebSocket: drop (cancel / lost) or a model change."""
        if msg.get("type") == "drop":
            bad = set(msg.get("lost") or []) | set(msg.get("cancel") or [])
            with self._lock:
                self.dropped |= bad & set(self.held)
            self.log("tasks_dropped", lost=len(msg.get("lost") or []), cancel=len(msg.get("cancel") or []))
        elif msg.get("type") == "models":
            if msg.get("models") and msg["models"] != self.server.get("models"):
                self.log("server_models_changed", old=self.server.get("models"), new=msg["models"])
                self.server["models"] = msg["models"]
            if msg.get("tts_backend"):
                self.server["tts_backend"] = msg["tts_backend"]

    def _connect(self) -> bool:
        """Upload results finished before a crash, then introduce ourselves (the server queues the tasks our
        previous run still held again – this worker or another continues them). Retries until it works or stop."""
        if self.pushes:
            return self._connect_ws()
        attempt = 0
        last_msg = None
        while not self._stop.is_set():
            delay = backoff(attempt, self.cfg.reconnect_min_s, self.cfg.reconnect_max_s)
            try:
                self._flush_spool()
                resume = self._hellos > 0
                self.server = self.client.hello(self.id, self._status(hello=True), **self._hello_extra(resume))
                self._welcome(self.server)
                return True
            except ServerUnavailable as e:
                self._phase("server_unreachable", waiting_reason=str(e)[:200])
                if str(e) != last_msg:   # log when the situation changes, not every retry
                    self.log("server_unreachable", level="WARNING", message=str(e)[:300], retry_in_s=round(delay, 1))
                last_msg = str(e)
                attempt += 1
            except ServerRefused as e:
                self._phase("server_refused", waiting_reason=str(e)[:200])
                if str(e) != last_msg:
                    self.log("server_refused", level="ERROR", status=e.status, message=str(e),
                             next_action={401: "WORKER_TOKEN differs from the server's",
                                          503: "set WORKER_TOKEN on the server",
                                          426: "update nts-worker and the server to the same version"}.get(e.status))
                last_msg = str(e)
                delay = self.cfg.reconnect_max_s
            self._stop.wait(delay)
        return False

    def _connect_ws(self) -> bool:
        """Start the WebSocket channel (it reconnects by itself) and wait until it is connected or we stop."""
        try:
            self._flush_spool()            # HTTP; fine if the server is not reachable yet (kept in `held`)
        except (ServerUnavailable, ServerRefused):
            pass
        self.client.start(hello_body=lambda resume: {"worker_id": self.id, "status": self._status(hello=True),
                                                     **self._hello_extra(resume)},
                          on_welcome=self._welcome, on_push=self._push, stop=self._stop)
        while not self._stop.is_set():
            if self.client.wait_connected(1.0):
                return True
            st = getattr(self.client, "state", "")
            err = getattr(self.client, "last_error", None)
            if st == "refused" and self.status.get("phase") != "server_refused":
                self._phase("server_refused", waiting_reason=str(err)[:200])
            elif st in ("unreachable", "reconnecting") and self.status.get("phase") not in ("server_unreachable",):
                self._phase("server_unreachable", waiting_reason=str(err or "reconnecting")[:200])
        return False

    def _after_crash(self, prev: dict | None) -> None:
        if not prev:
            return
        self.log("previous_run_crashed", level="WARNING", phase=prev.get("phase"), model=prev.get("model"),
                 device=prev.get("device"), tasks=prev.get("tasks"), at=prev.get("at"),
                 message="the previous run ended without a clean stop (killed / out of memory / power); its tasks are "
                         "queued again by the server and continued")
        dev = str(prev.get("device") or "")
        # a kill while loading onto a GPU is most likely memory (weights pass through RAM / VRAM full); a kill in the
        # middle of synthesis may just be `docker kill` or a power cut – that does not make the GPU a bad choice
        if prev.get("phase") == "model_loading" and dev.startswith("cuda") and self.cfg.device == "auto":
            self.cooldown[dev] = time.time() + self.cfg.oom_cooldown_s
            self.log("device_cooldown", level="WARNING", device=dev, seconds=self.cfg.oom_cooldown_s,
                     message="auto avoids this GPU for a while after the crash (CPU if it fits)")

    def _shutdown(self) -> None:
        self._phase("stopping", stopping=True)
        with self._lock:
            ids = list(self.held)
        try:
            if ids:
                self.client.release(self.id, ids)
            self.client.bye(self.id)
        except (ServerUnavailable, ServerRefused):
            pass  # the leases run out on the server instead
        close = getattr(self.client, "close", None)
        if close is not None:
            close()
        self.journal.clear()
        self.log("worker_stopped", worker_id=self.id, done_total=self.done_total, spooled=len(self.spool.ids()))
        self.release_identity()

    def release_identity(self) -> None:
        if self._id_lock is not None:
            try:
                self._id_lock.close()
            except OSError:
                pass
            self._id_lock = None

    # ---------------------------------------------------------- heartbeat
    def _hb_loop(self) -> None:
        """Every heartbeat_s (the server's lease / 3), or soon after a phase change – at most every 2 s."""
        last = time.monotonic()
        while not self._stop.is_set():
            every = float(self.server.get("heartbeat_s") or 20.0)
            self._poke.wait(timeout=max(0.0, every - (time.monotonic() - last)))
            if self._stop.is_set():
                break
            gap = time.monotonic() - last
            if gap < min(2.0, every) and self._stop.wait(min(2.0, every) - gap):
                break
            self._poke.clear()
            try:
                self.heartbeat()
            except Exception as e:  # noqa: BLE001 – the lease keeper never dies
                self.log("heartbeat_error", level="ERROR", error=f"{type(e).__name__}: {e}"[:500])
            last = time.monotonic()

    def heartbeat(self) -> None:
        with self._lock:
            ids = list(self.held)
        try:
            r = self.client.heartbeat(self.id, ids, self._status())
        except (ServerUnavailable, ServerRefused):
            return
        bad = set(r.get("cancel") or []) | set(r.get("lost") or [])
        if bad:
            with self._lock:
                self.dropped |= bad & set(self.held)

    def hw_static(self) -> dict:
        """Fixed hardware facts (CPU, OS / environment, RAM type and speed, GPU) – the slow part (WMI on Windows,
        dmidecode) once per process; the GPU part follows the latest probe (torch is imported only for models)."""
        if self._hw_base is None:
            self._hw_base = hwinfo.static(gpus=[])
        p = self.last_probe or {}
        torch = sys.modules.get("torch")
        cuda = getattr(getattr(torch, "version", None), "cuda", None) if torch is not None else None
        hw = {**self._hw_base, "cpu": {**(self._hw_base.get("cpu") or {}),
                                        "use_threads": self.cfg.cpu_threads or sysinfo_cpu_count(),
                                        "use_threads_set": self.cfg.cpu_threads}}
        g = dict(self._hw_base.get("gpu") or {})
        if p.get("gpus"):
            g["nvidia"] = hwinfo.gpu_static(p["gpus"], None, [])["nvidia"]
        if cuda:
            g["cuda"] = str(cuda)[:20]
        hw["gpu"] = g
        return hw

    def _status(self, hello: bool = False) -> dict:
        p = self.last_probe or {}
        tts = (self.server.get("models") or {}).get("tts")
        ch = self.choices.get(tts or "")
        dev = self.rt.device or (ch.device if ch else None)
        st = {**self.status, "name": self.cfg.name, "version": __version__, "device_mode": self.cfg.device,
              "device": dev, "device_reason": ch.reason if ch else None, "dtype": self.rt.dtype, "model": self.rt.model_id,
              "max_batch": self._max_batch(dev), "avail_mb": p.get("avail_mb"), "total_mb": p.get("total_mb"),
              "rss_mb": p.get("rss_mb"), "cpu_threads": self.cfg.cpu_threads or p.get("cpu_count"),
              "done_total": self.done_total, "started_at": self.started_at, "host": socket.gethostname(),
              "pid": os.getpid(), "busy": bool(self.held), "transport": self.transport}
        gpus = p.get("gpus") or []
        g = next((x for x in gpus if dev and dev == f"cuda:{x['index']}"), gpus[0] if gpus else None)
        if g:
            st.update(gpu=g["name"], gpu_total_mb=g["total_mb"], gpu_free_mb=g["free_mb"])
        if dev and self.rt.model_id:
            st["rtf"] = self.perf.rtf(device_key(dev, p), self.rt.model_id)
        try:   # TASK-070: fixed facts with hello (and again only if they change), changing values every heartbeat
            hw = self.hw_static()
            sig = json.dumps(hw, sort_keys=True, default=str)
            if hello or sig != self._hw_sent:
                st["hw"] = hw
                self._hw_sent = sig
            st["hw_live"] = self.hw_live.sample()
        except Exception as e:  # noqa: BLE001 – display data never stops the worker
            self.log("hwinfo_error", level="WARNING", error=f"{type(e).__name__}: {e}"[:300])
        return st

    # ---------------------------------------------------------------- step
    def _max_batch(self, device: str | None) -> int:
        if self.cfg.max_batch:
            return self.cfg.max_batch
        return 8 if device and device.startswith("cuda") else 1

    def runnable(self) -> dict[str, tuple[str, Choice]]:
        """Server models this machine can run right now → (model type, where)."""
        self.last_probe = self.rt.probe()
        out, why = {}, []
        for kind, mtype in MODEL_KINDS:
            m = (self.server.get("models") or {}).get(kind)
            if not m:
                continue
            if self.rt.loaded(m):
                out[m] = (mtype, Choice(self.rt.device, self.rt.dtype, "loaded"))
                continue
            ch = choose(self.cfg.device, self.last_probe, m, self.cfg, perf=self.perf, cooldown=self.cooldown,
                        resident=self.rt.resident())
            self.choices[m] = ch
            if ch.device:
                out[m] = (mtype, ch)
            else:
                why.append(f"{m}: {ch.reason}")
        if not out and why:
            reason = " / ".join(why)
            self._phase("waiting_resource", waiting_reason=reason[:400])
            if reason != self._last_wait_reason:
                self.log("waiting_resource", level="WARNING", message=reason[:600])
            self._last_wait_reason = reason
        else:
            self._last_wait_reason = None
        return out

    def _maybe_upgrade(self) -> None:
        """auto: a model resident on the CPU moves to a GPU that became free (checked every RESOURCE_RECHECK_S)."""
        if self.cfg.device != "auto" or self.rt.device != "cpu" or not self.rt.model_id:
            return
        if time.monotonic() - self._last_upgrade_check < self.cfg.recheck_s:
            return
        self._last_upgrade_check = time.monotonic()
        probe = self.rt.probe()
        ch = choose("auto", probe, self.rt.model_id, self.cfg, perf=self.perf, cooldown=self.cooldown)
        if ch.device and ch.device.startswith("cuda"):
            self.log("device_upgrade", model=self.rt.model_id, to=ch.device, reason=ch.reason)
            self.rt.unload()

    def step(self) -> bool:
        """Claim and run one batch of tasks. False when there was nothing to do."""
        if self._stop.is_set():
            return False
        self._claim_waited = False
        self._maybe_upgrade()
        models = self.runnable()
        if not models:
            if self.pushes:
                self.client.not_ready()
            return False
        tts = (self.server.get("models") or {}).get("tts")
        dev = models.get(tts, (None, None))[1].device if tts in models else None
        kw = {"wait_s": PUSH_WAIT_S} if self.pushes else {}
        r = self.client.claim(self.id, kinds=KINDS, models=list(models), loaded_model=self.rt.model_id,
                              max_batch=self._max_batch(dev), **kw)
        self._claim_waited = self.pushes
        if r.get("models") and r["models"] != self.server.get("models"):
            self.log("server_models_changed", old=self.server.get("models"), new=r["models"])
            self.server["models"] = r["models"]
        tasks = r.get("tasks") or []
        if not tasks:
            return False
        with self._lock:
            for t in tasks:
                self.held[t["id"]] = t
        try:
            self._execute(tasks, models)
        except (ServerUnavailable, ServerRefused):
            raise
        except Exception as e:  # noqa: BLE001 – unexpected: give the tasks back for another try
            self.log("task_error", level="ERROR", error=f"{type(e).__name__}: {e}"[:500], tasks=[t["id"] for t in tasks])
            for t in tasks:
                self._fail(t, WorkerError("worker_error", f"{type(e).__name__}: {e}", retryable=True))
        finally:
            with self._lock:
                for t in tasks:
                    self.held.pop(t["id"], None)
                    self.dropped.discard(t["id"])
            self._journal(phase="idle")
        return True

    def _execute(self, tasks: list[dict], models: dict) -> None:
        t0 = tasks[0]
        model, mtype = t0["model"], t0["model_type"]
        if model not in models:
            self.client.release(self.id, [t["id"] for t in tasks])
            return
        ch = models[model][1]
        dev, dtype = (self.rt.device, self.rt.dtype) if ch.reason == "loaded" else (ch.device, ch.dtype)
        ids = [t["id"] for t in tasks]
        if not self.rt.loaded(model, dev):
            self._journal(phase="model_loading", model=model, device=dev, tasks=ids)
        try:
            self.rt.ensure(model, mtype, dev, dtype, on_phase=lambda ph, **f: self._phase(ph, **f))
        except WorkerError as e:
            self._device_trouble(dev, e)
            for t in tasks:
                self._fail(t, e)
            return
        if ch.reason != "loaded":
            self.log("device_chosen", model=model, device=dev, dtype=dtype, reason=ch.reason)
        if t0["kind"] == "caps":
            self._finish(t0, [], 24000, 0, 1)
            return
        if t0["kind"] == "design":
            for t in tasks:
                self._design(t)
            return
        self._clone(tasks)

    def _device_trouble(self, dev: str | None, e: WorkerError) -> None:
        if e.code == "gpu_oom" and dev and dev.startswith("cuda") and self.cfg.device == "auto":
            self.cooldown[dev] = time.time() + self.cfg.oom_cooldown_s
            self.log("device_cooldown", level="WARNING", device=dev, seconds=self.cfg.oom_cooldown_s,
                     message="GPU ran out of memory – auto uses the CPU (if it fits) for a while")

    def _design(self, t: dict) -> None:
        p = t["payload"]
        self._phase("voice_design", model=t["model"], texts=len(p["texts"]))
        self._journal(phase="synth", model=t["model"], device=self.rt.device, tasks=[t["id"]])
        t1 = time.monotonic()
        try:
            wavs, sr = self.rt.design(p["texts"], p["instruct"], t["language"], p.get("seed"))
        except WorkerError as e:
            self._device_trouble(self.rt.device, e)
            self._fail(t, e)
            return
        self._finish(t, wavs, sr, (time.monotonic() - t1) * 1000, 1)

    def _ref(self, t: dict) -> Path:
        """The voice's reference clip, downloaded once and kept by content hash."""
        v = t["payload"]["voice"]
        sha = str(v["ref_sha256"])
        p = self.cfg.refs_dir / f"{sha}.wav"
        if p.exists():
            return p
        data = self.client.ref(t["ref_url"])
        if hashlib.sha256(data).hexdigest() != sha:
            raise WorkerError("ref_audio_mismatch", "reference clip changed on the server", retryable=True)
        _atomic_write(p, data)
        return p

    def _clone(self, tasks: list[dict]) -> None:
        t0 = tasks[0]
        v = t0["payload"]["voice"]
        key = (v["id"], v["ref_sha256"])
        try:
            if not self.rt.has_prompt(key):
                self._phase("voice_prompt", model=t0["model"], voice=v["id"])
                self._journal(phase="voice_prompt", model=t0["model"], device=self.rt.device, tasks=[t0["id"]])
            prompt = self.rt.prompt(key, str(self._ref(t0)), v["ref_text"])
        except WorkerError as e:
            self._device_trouble(self.rt.device, e)
            for t in tasks:
                self._fail(t, e)
            return
        with self._lock:
            drop = [t for t in tasks if t["id"] in self.dropped]
        if drop:
            self.client.release(self.id, [t["id"] for t in drop])
        live = [t for t in tasks if t not in drop]
        # plain one-sentence calls share one batched model call; a seeded call (gender re-check) runs alone
        plain = [t for t in live if t["payload"].get("seed") is None and len(t["payload"]["texts"]) == 1]
        groups = ([plain] if plain else []) + [[t] for t in live if t not in plain]
        for g in groups:
            if self._stop.is_set() and g is not groups[0]:
                self.client.release(self.id, [t["id"] for t in g])
                continue
            self._clone_call(g, prompt)

    def _clone_call(self, group: list[dict], prompt) -> None:
        texts = [x for t in group for x in t["payload"]["texts"]]
        caps = [t["payload"].get("max_new_tokens") for t in group]
        mnt = max(caps) if all(caps) else None
        seed = group[0]["payload"].get("seed") if len(group) == 1 else None
        self._phase("synth", model=group[0]["model"], tasks=len(group), texts=len(texts))
        self._journal(phase="synth", model=group[0]["model"], device=self.rt.device, tasks=[t["id"] for t in group])
        t1 = time.monotonic()
        try:
            wavs, sr = self.rt.clone(texts, group[0]["language"], prompt, seed, mnt)
        except WorkerError as e:
            self._device_trouble(self.rt.device, e)
            for t in group:
                self._fail(t, e)
            return
        if len(wavs) != len(texts):
            for t in group:
                self._fail(t, WorkerError("worker_error", "model returned a different number of clips", retryable=True))
            return
        wall = (time.monotonic() - t1) * 1000
        total = sum(len(w) for w in wavs) or 1
        pos = 0
        for t in group:
            n = len(t["payload"]["texts"])
            part = wavs[pos:pos + n]
            pos += n
            self._finish(t, part, sr, wall * sum(len(w) for w in part) / total, len(group))

    # ------------------------------------------------------------- results
    def _finish(self, t: dict, wavs: list, sr: int, wall_ms: float, batch: int) -> None:
        arrs = [np.ascontiguousarray(np.asarray(w, dtype=np.float32).reshape(-1), dtype="<f4") for w in wavs]
        data = b"".join(a.tobytes() for a in arrs)
        lengths = [int(len(a)) for a in arrs]
        meta = {"sha256": hashlib.sha256(data).hexdigest(), "lengths": lengths, "sample_rate": int(sr),
                "wall_ms": int(wall_ms), "device": self.rt.device, "dtype": self.rt.dtype,
                "model_type": self.rt.model_type, "languages": self.rt.languages, "worker_name": self.cfg.name,
                "batch": batch}
        self.spool.put(t["id"], meta, data)   # from here on the result survives a crash
        self.done_total += 1
        audio_ms = int(sum(lengths) * 1000 / max(1, sr))
        if lengths and self.rt.device:
            self.perf.add(device_key(self.rt.device, self.last_probe), t["model"], int(wall_ms), audio_ms)
        self._upload(t["id"])

    def _upload(self, task_id: str, *, raise_unavailable: bool = False) -> bool:
        try:
            meta, data = self.spool.load(task_id)
        except (OSError, ValueError):
            self.spool.drop(task_id)
            return False
        try:
            r = self.client.result(task_id, self.id, meta, data)
        except ServerUnavailable as e:
            self.log("result_spooled", level="WARNING", task=task_id, message=f"upload failed, kept for later: {e}"[:300])
            if raise_unavailable:
                raise
            return False
        except ServerRefused as e:
            if e.status in (400, 404, 409, 410):
                self.log("result_dropped", level="WARNING", task=task_id, status=e.status, message=str(e)[:300])
                self.spool.drop(task_id)
                return False
            raise
        self.spool.drop(task_id)
        if r.get("duplicate"):
            self.log("result_duplicate", task=task_id, message="another worker delivered it first")
        return True

    def _flush_spool(self) -> int:
        n = 0
        for tid in self.spool.ids():
            if self._upload(tid, raise_unavailable=True):
                n += 1
        if n:
            self.log("spool_flushed", uploaded=n)
        return n

    def _fail(self, t: dict, e: WorkerError) -> None:
        self.log("task_failed", level="WARNING", task=t["id"], kind=t["kind"], code=e.code, retryable=e.retryable,
                 message=str(e)[:300])
        try:
            self.client.fail(t["id"], self.id, e.code, str(e), e.retryable)
        except (ServerUnavailable, ServerRefused):
            pass  # the lease runs out and the server queues it again


def check(cfg, runtime: Runtime | None = None, client: ServerClient | None = None) -> dict:
    """`python -m nts_worker --check`: what this machine has and where each server model would run now."""
    rt = runtime or Runtime(cfg)
    probe = rt.probe()
    models = {}
    try:
        cl = client or ServerClient(cfg)
        models = cl._call("GET", "info").json().get("models") or {}
        server = "ok"
    except Exception as e:  # noqa: BLE001
        server = f"unreachable: {e}"[:200]
    if not models:
        models = {"voice_design": "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign", "tts": "Qwen/Qwen3-TTS-12Hz-1.7B-Base"}
    perf = Perf(cfg.state_dir / "perf.json")
    return {"server": server, "device_mode": cfg.device, "probe": probe,
            "hardware": hwinfo.static(gpus=probe.get("gpus")),
            "choices": {k: choose(cfg.device, probe, m, cfg, perf=perf).as_dict() | {"model": m}
                        for k, m in models.items() if m},
            "config_warnings": cfg.errors}
