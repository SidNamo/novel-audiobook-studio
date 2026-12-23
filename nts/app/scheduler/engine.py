"""Worker engine: claim → run one unit → persist → log (§9.1–9.4, AT-14/15/16/40/43/44).

The DB is the source of truth. A unit result is written (temp → fsync → rename)
and registered in the DB before the job checkpoint advances, so a crash at any
point resumes from the last verified unit without double counting.
"""
from __future__ import annotations

import datetime as dt
import os
import socket
import threading
import time
import uuid

from app.context import Ctx
from app.domain.model import AUTO_RETRY_WAITS
from app.processing.capabilities import store_qwen_caps
from app.providers.base import (Interrupted, PermanentError, ProviderError, ProviderOverloaded, QuotaExceeded,
                                TransientError)
from app.scheduler import jobs as J
from app.scheduler.steps import GateError, StepResult
from app.storage.db import jdump, jload, utcnow
from app.storage.files import StorageFullError

MAX_TRANSIENT_ATTEMPTS = 6       # TTS stages only (S6/S8); text-AI transient errors have no limit (TASK-084)
TTS_STAGES = ("S6", "S8")
MAX_UNEXPECTED_ATTEMPTS = 3
CRASH_STOP_RETRY_S = 10 * 365 * 86400   # a job stopped after repeated worker deaths waits for the user / new settings
PHASE_KO = {"model_loading": "모델 로딩", "model_loaded": "모델 로딩 직후", "voice_prompt": "음성 복제 준비",
            "synth": "본편 합성", "finalize": "합성 결과 검사", "voice_design": "목소리 샘플 생성"}


class Providers:
    """Lazily constructed real providers (text-AI clients per connection + Qwen3-TTS + FFmpeg). The connections of
    each purpose come from its route in the DB (settings screen '단계별 경로', TASK-091/092)."""

    def __init__(self, ctx: Ctx, groq_transport=None, qwen_runtime=None, cf_transport=None, stop_event=None,
                 nvidia_transport=None):
        self.ctx = ctx
        self._groq_transport = groq_transport
        self._cf_transport = cf_transport
        self._nvidia_transport = nvidia_transport
        self._qwen_runtime = qwen_runtime
        self._stop_event = stop_event
        self._cache: dict = {}

    @property
    def remote_tts(self) -> bool:
        """TTS_BACKEND=remote: S6/S8 model calls run on nts-worker processes (app/providers/tts/remote.py)."""
        return self.ctx.settings.remote_tts

    @property
    def tts_queue(self):
        if "tts_queue" not in self._cache:
            from app.providers.tts.remote import TaskQueue
            self._cache["tts_queue"] = TaskQueue(self.ctx, stop_event=self._stop_event)
        return self._cache["tts_queue"]

    def client(self, provider: str):
        """Chat client of a text provider (one per provider per worker)."""
        from app.providers.text_ai import make_client
        if provider not in self._cache:
            kind = self.ctx.settings.text_kind(provider)   # TASK-091: provider = connection id
            tr = {"cloudflare": self._cf_transport, "nvidia": self._nvidia_transport,
                  "openai": self._nvidia_transport}.get(kind, self._groq_transport)
            if isinstance(tr, dict):                        # tests: one fake per connection
                tr = tr.get(provider) or tr.get(kind)
            c = make_client(provider, self.ctx.settings, self.ctx.db, self.ctx.log, transport=tr)
            if self.ctx.settings.llm_workers == "on":   # TASK-077: the HTTP call runs in worker-<provider>
                from app.providers.llm_queue import QueuedChatClient
                c = QueuedChatClient(c, self.ctx, self._stop_event)
            self._cache[provider] = c
        return self._cache[provider]

    def text_clients(self) -> list:
        return [self._cache[k] for k in self.ctx.settings.known_text_connections() if k in self._cache]

    def for_purpose(self, purpose: str):
        """Router over the purpose's ordered provider list (TASK-079) – one per purpose per worker."""
        key = f"route:{purpose}"
        if key not in self._cache:
            from app.providers.text_router import RoutedChatClient
            self._cache[key] = RoutedChatClient(self.ctx, purpose, self.client)
        return self._cache[key]

    @property
    def groq(self):
        return self.client("groq")

    @property
    def cloudflare(self):
        return self.client("cloudflare")

    @property
    def preprocess_client(self):
        return self.for_purpose("preprocess")

    @property
    def analysis(self):
        from app.providers.analysis.groq_analysis import GroqAnalysisProvider
        return GroqAnalysisProvider(self.for_purpose("analysis"), self.ctx.settings.text_model("analysis"))

    @property
    def translation(self):
        from app.providers.translation.groq_translation import GroqTranslationProvider
        s = self.ctx.settings
        aligner = None
        if s.text_providers("alignment") != s.text_providers("translation") or \
                s.text_model("alignment") != s.text_model("translation"):
            aligner = GroqTranslationProvider(self.for_purpose("alignment"), s.text_model("alignment"))
        return GroqTranslationProvider(self.for_purpose("translation"), s.text_model("translation"), aligner=aligner)

    @property
    def qwen(self):
        if "qwen" not in self._cache:
            from app.providers.tts.qwen import QwenRuntime
            self._cache["qwen"] = self._qwen_runtime or QwenRuntime(self.ctx.settings, self.ctx.log)
        return self._cache["qwen"]

    @property
    def voice_design(self):
        from app.domain.languages import parse_extra_tags
        extra = parse_extra_tags(self.ctx.settings.qwen_extra_language_tags)
        if self.remote_tts:
            from app.providers.tts.remote import RemoteVoiceDesignProvider
            return RemoteVoiceDesignProvider(self.tts_queue, self.ctx.settings.qwen_voice_design_model, extra)
        from app.providers.tts.qwen import QwenVoiceDesignProvider
        return QwenVoiceDesignProvider(self.qwen, self.ctx.settings.qwen_voice_design_model, extra)

    @property
    def tts(self):
        if "tts" not in self._cache:
            from app.domain.languages import parse_extra_tags
            extra = parse_extra_tags(self.ctx.settings.qwen_extra_language_tags)
            if self.remote_tts:
                from app.providers.tts.remote import RemoteTTSProvider
                self._cache["tts"] = RemoteTTSProvider(self.tts_queue, self.ctx.settings.qwen_tts_model, extra)
            else:
                from app.providers.tts.qwen import QwenTTSProvider
                self._cache["tts"] = QwenTTSProvider(self.qwen, self.ctx.settings.qwen_tts_model, extra)
        return self._cache["tts"]


class Engine:
    def __init__(self, ctx: Ctx, role: str = "all", worker_id: str | None = None, providers: Providers | None = None):
        self.ctx = ctx
        self.role = role
        self.worker_id = worker_id or f"{socket.gethostname()}-{role}-{os.getpid()}-{uuid.uuid4().hex[:4]}"
        self._stop = threading.Event()
        self.p = providers or Providers(ctx, stop_event=self._stop)
        if self.p._stop_event is None:
            self.p._stop_event = self._stop
        self._activity: dict | None = None   # what the current unit is doing (Activity.state), for the heartbeat
        self.started_at = utcnow()           # shown on the worker screen (TASK-067)
        self._mem: dict = {}
        self._hw: dict | None = None         # fixed hardware facts (TASK-070), collected once
        self._hw_live = None

    # ---------------------------------------------------- abnormal exits
    def _settings_sig(self) -> dict:
        s = self.ctx.settings
        return {"tts_model": s.qwen_tts_model, "vd_model": s.qwen_voice_design_model, "batch": s.tts_batch_size,
                "device": s.qwen_device, "min_free_mb": s.tts_min_free_mb}

    def detect_previous_exit(self) -> list[dict]:
        """A previous incarnation of this worker slot (same host + role) whose heartbeat row is still there did not
        reach service_stopped: it was killed (SIGKILL – on a TTS worker almost always the kernel's out-of-memory
        killer). Record it in errors.jsonl with its last unit and memory, count it on that unit (crash_info) and,
        after TTS_CRASH_LIMIT deaths on the same unit, skip the segment or stop the job instead of dying again."""
        ctx = self.ctx
        prefix = f"{socket.gethostname()}-{self.role}-"
        found = []
        for w in ctx.db.all("SELECT * FROM worker_status WHERE role=?", (self.role,)):
            wid = w["worker_id"] or ""
            if wid == self.worker_id or not wid.startswith(prefix) or not _dead_local_owner(wid):
                continue
            info = jload(w["info"], {}) or {}
            with ctx.db.tx():
                ctx.db.execute("DELETE FROM worker_status WHERE worker_id=?", (wid,))
            act = info.get("activity") or {}
            if info.get("stopping"):  # SIGTERM arrived but the unit outlived the stop timeout: not a crash
                ctx.log.app("worker_stop_interrupted", level="WARNING", job_id=act.get("job_id"),
                            stage_id=act.get("stage"), unit_id=act.get("unit"),
                            message=f"previous worker {wid} was stopping (SIGTERM) and ended before service_stopped "
                                    "– not counted as a crash")
                continue
            gpu_role = self.role in ("tts", "gpu", "all")
            msg = ("TTS 워커가 비정상 종료됨(메모리 부족 의심)" if gpu_role else "워커가 비정상 종료됨") +                 f" – 마지막 작업: {PHASE_KO.get(act.get('phase'), act.get('phase') or '대기')}" +                 (f" {act.get('unit')}" if act.get("unit") else "") +                 (f", 직전 메모리 RSS {info.get('rss_mb')}MB / 가용 {info.get('avail_mb')}MB" if info.get("rss_mb") else "")
            eid = ctx.log.error("worker_crashed", message=msg, error_code="worker_killed", retryable=True,
                                next_action="check `docker inspect -f '{{.State.OOMKilled}} {{.RestartCount}}' "
                                            "<container>` and, if OOMKilled=false (no container memory limit: the "
                                            "host OOM killer), `dmesg -T | grep -i 'out of memory'`; smaller TTS "
                                            "model / TTS_BATCH_SIZE=1 / TTS_MEM_LIMIT",
                                previous_worker_id=wid, last_heartbeat_at=w["heartbeat_at"],
                                book_id=act.get("book_id"), edition_id=act.get("edition_id"),
                                stage_id=act.get("stage"), job_id=act.get("job_id"), unit_id=act.get("unit"),
                                last_phase=act.get("phase"), last_activity_at=act.get("updated_at"),
                                rss_mb=info.get("rss_mb"), avail_mb=info.get("avail_mb"))
            res = {"worker_id": wid, "error_id": eid, "activity": act}
            # with TTS_BACKEND=remote this process only dispatches (no model in memory): its death says nothing
            # about the sentence – the remote task lease handles a dying nts-worker instead
            if act.get("job_id") and act.get("stage") in J.GPU_STAGES and not self.p.remote_tts:
                res["action"] = self._count_crash(act, info, eid)
            found.append(res)
        return found

    def _count_crash(self, act: dict, info: dict, eid: str) -> str:
        ctx = self.ctx
        job = ctx.db.one("SELECT * FROM jobs WHERE id=?", (act["job_id"],))
        if not job or job["state"] in ("completed", "cancelled", "paused", "failed"):
            return "none"
        key = f"{act.get('stage')}:{act.get('phase')}:{act.get('unit') or ''}"
        ci = jload(job.get("crash_info"), {}) or {}
        if ci.get("stopped") and job["state"] == "waiting_resource":
            return "already_stopped"  # one stop, one notification
        count = int(ci.get("count") or 0) + 1 if ci.get("unit_key") == key else 1
        ci.update(unit_key=key, phase=act.get("phase"), unit=act.get("unit"), count=count, last_at=utcnow(),
                  rss_mb=info.get("rss_mb"), avail_mb=info.get("avail_mb"), error_id=eid,
                  total=int(ci.get("total") or 0) + 1)
        limit = max(1, ctx.settings.tts_crash_limit)
        action = "counted"
        stop = False
        if count >= limit:
            units = [u for u in (act.get("units") or [act.get("unit")]) if u]
            if act.get("phase") == "synth" and units and act.get("snapshot_id"):
                from app.processing.snapshots import get_snapshot, update_stats
                snap = get_snapshot(ctx, act["snapshot_id"])
                if snap and snap["status"] == "draft":
                    failed = dict((jload(snap["stats_json"], {}) or {}).get("failed") or {})
                    for u in units:
                        failed[u] = {"reason": "worker_crash", "count": count, "error_id": eid, "at": utcnow()}
                    update_stats(ctx, snap["id"], failed=failed)
                ci.update(count=0, unit_key=None, skipped=int(ci.get("skipped") or 0) + len(units),
                          skipped_run=int(ci.get("skipped_run") or 0) + 1)
                ctx.log.error("tts_segment_skipped", message=f"S8 segment skipped after {count} worker deaths: "
                              + ", ".join(units[:5]), error_code="worker_killed_repeatedly", retryable=False,
                              next_action="S8 review lists it; regenerate after lowering memory use",
                              book_id=job["book_id"], edition_id=job["edition_id"], stage_id=job["stage"],
                              job_id=job["id"], unit_id=units[0])
                action = "skipped"
                stop = ci["skipped_run"] >= 2  # two different units in a row: the settings, not the text
            else:
                stop = True
        if stop:
            ci.update(stopped=True, settings=self._settings_sig(), count=0, unit_key=None, skipped_run=0)
            where = PHASE_KO.get(act.get("phase"), act.get("phase") or "")
            if act.get("phase") == "voice_prompt" and act.get("voice_name"):
                where += f"(인물 {act['voice_name']})"
            elif act.get("phase") == "synth":
                where += "(서로 다른 세그먼트에서 연속)"
            detail = (f"TTS 워커가 {where} 중 같은 지점에서 {count if count >= limit else limit}번 연속 비정상 종료되어 "
                      f"작업을 멈췄습니다(메모리 부족 의심"
                      + (f", 직전 RSS {info.get('rss_mb')}MB·가용 {info.get('avail_mb')}MB" if info.get("rss_mb") else "")
                      + "). 조치: ① .env QWEN_TTS_MODEL=Qwen/Qwen3-TTS-12Hz-0.6B-Base(CPU 권장) ② TTS_BATCH_SIZE=1 "
                      "③ 확인: free -h · docker stats · docker inspect -f '{{.State.OOMKilled}} {{.RestartCount}}' "
                      "<TTS 컨테이너>(false여도 sudo dmesg -T | grep -i 'out of memory' 확인) → docker compose up -d "
                      "--force-recreate 후 [▶ 진행]. 설정을 바꾸면 자동으로 다시 시도합니다.")
            with ctx.db.tx():
                ctx.db.update("jobs", {"id": job["id"]}, {"crash_info": jdump(ci)})
            J.set_state(ctx, job["id"], "waiting_resource", waiting_reason="waiting_resource", detail=detail,
                        next_retry_at=time.time() + CRASH_STOP_RETRY_S, error_id=eid)
            return "stopped"
        with ctx.db.tx():
            ctx.db.update("jobs", {"id": job["id"]}, {"crash_info": jdump(ci)})
        return action

    def _resume_crash_stopped(self) -> None:
        """A job stopped after repeated worker deaths retries by itself once the TTS settings changed."""
        ctx = self.ctx
        sig = self._settings_sig()
        for j in ctx.db.all("SELECT * FROM jobs WHERE state='waiting_resource' AND crash_info IS NOT NULL"):
            ci = jload(j["crash_info"], {}) or {}
            if ci.get("stopped") and ci.get("settings") and ci["settings"] != sig:
                ci.update(stopped=False, count=0, unit_key=None)
                with ctx.db.tx():
                    ctx.db.update("jobs", {"id": j["id"]}, {"crash_info": jdump(ci), "next_retry_at": None})
                ctx.log.progress("stage_resumed", book_id=j["book_id"], edition_id=j["edition_id"], stage_id=j["stage"],
                                 job_id=j["id"], message="TTS settings changed since the crash stop; retrying")

    def note_activity(self, state: dict, mem: dict) -> None:
        self._activity = state
        self._mem = mem
        try:
            self.heartbeat(self._worker_info())
        except Exception as e:  # noqa: BLE001 – display only
            self.ctx.log.error("heartbeat_failed", e, retryable=True)

    def _mark_stopping(self) -> None:
        try:
            info = {**self._worker_info(), "stopping": True}
            self.heartbeat(info)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ recovery
    def recover(self) -> dict:
        ctx = self.ctx
        ctx.log.progress("recovery_started", service=None, message=f"worker {self.worker_id} ({self.role}) starting recovery")
        now = time.time()
        # Leases of a previous incarnation of *this* worker slot (same host + role; one worker per container)
        # are dead for sure after a restart, so they are reclaimed immediately instead of waiting for expiry.
        self._resume_crash_stopped()
        prefix = f"{socket.gethostname()}-{self.role}-"
        stale = [j for j in ctx.db.all("SELECT * FROM jobs WHERE lease_owner IS NOT NULL")
                 if (j["lease_until"] is None or j["lease_until"] < now)
                 or (j["lease_owner"] != self.worker_id and j["lease_owner"].startswith(prefix)
                     and _dead_local_owner(j["lease_owner"]))]
        with ctx.db.tx():
            for j in stale:
                ctx.db.update("jobs", {"id": j["id"]}, {"lease_owner": None, "lease_until": None,
                                                        "pending_action": None, "pending_at": None})
            if any(ctx.settings.provider_key_configured(p) for p in ctx.settings.used_text_providers()):
                ctx.db.execute("UPDATE jobs SET next_retry_at=NULL WHERE state='waiting_credential'")
        for j in stale:
            ctx.log.progress("stage_resumed", book_id=j["book_id"], edition_id=j["edition_id"], stage_id=j["stage"],
                             job_id=j["id"], checkpoint_id=j["checkpoint_id"], last_completed_unit_id=j["last_completed_unit_id"],
                             completed_units=j["completed_units"], total_units=j["total_units"],
                             message="interrupted job resumes from last checkpoint")
        # heartbeat rows of containers that died long ago (each recreate gets a new container id); rows of nts-worker
        # processes stay 24 h (greyed out on the worker screen, TASK-067)
        now_dt = dt.datetime.now(dt.timezone.utc)
        cutoff = (now_dt - dt.timedelta(minutes=10)).isoformat(timespec="milliseconds")
        cutoff_remote = (now_dt - dt.timedelta(hours=24)).isoformat(timespec="milliseconds")
        with ctx.db.tx():
            ctx.db.execute("DELETE FROM worker_status WHERE heartbeat_at < ? AND (IFNULL(role,'') != 'remote' "
                           "OR heartbeat_at < ?)", (cutoff, cutoff_remote))
        tmp_removed = ctx.files.cleanup_tmp()
        if self.p.remote_tts:
            from app.providers.tts.remote import sweep
            try:
                sweep(ctx)
            except Exception as e:  # noqa: BLE001 – housekeeping
                ctx.log.error("remote_task_sweep_failed", e, retryable=True)
        missing_audio = 0
        for a in ctx.db.iter("SELECT id, rel_path FROM audio_segments WHERE status IN ('ok','accepted','flagged')"):
            if not ctx.files.exists(a["rel_path"]):
                missing_audio += 1
                with ctx.db.tx():
                    ctx.db.update("audio_segments", {"id": a["id"]}, {"status": "missing"})
        active = ctx.db.scalar("SELECT COUNT(*) FROM jobs WHERE state IN ('queued','running') OR state IN (%s)"
                               % ",".join("?" * len(AUTO_RETRY_WAITS)), tuple(AUTO_RETRY_WAITS))
        res = {"stale_leases": len(stale), "tmp_removed": tmp_removed, "missing_audio": missing_audio,
               "active_jobs": active}
        ctx.log.progress("recovery_completed", message="recovery done", **res)
        return res

    # ------------------------------------------------------------- loop
    def heartbeat(self, info: dict | None = None) -> None:
        with self.ctx.db.tx():
            self.ctx.db.execute("INSERT INTO worker_status(worker_id,role,heartbeat_at,info) VALUES(?,?,?,?) "
                                "ON CONFLICT(worker_id) DO UPDATE SET heartbeat_at=excluded.heartbeat_at, info=excluded.info",
                                (self.worker_id, self.role, utcnow(), jdump(info or {})))

    def run_forever(self) -> None:
        try:
            self.detect_previous_exit()
        except Exception as e:  # noqa: BLE001 – never block start-up
            self.ctx.log.error("crash_detection_failed", e, retryable=True)
        self.recover()
        self.ctx.log.app("service_started", message=f"worker {self.worker_id} role={self.role}")
        from app.config import settings_warnings
        for w in settings_warnings(self.ctx.settings):
            self.ctx.log.app("settings_warning", level="WARNING", message=w)
        last_hb = 0.0
        while not self._stop.is_set():
            if time.time() - last_hb > 10:
                self.heartbeat(self._worker_info())
                last_hb = time.time()
            try:
                did = self.run_once()
            except Exception as e:  # never let the loop die
                self.ctx.log.error("worker_loop_error", e, retryable=True, next_action="loop continues")
                did = False
            if not did:
                self._stop.wait(self.ctx.settings.worker_poll_s)
        with self.ctx.db.tx():  # graceful stop: this worker no longer exists
            self.ctx.db.execute("DELETE FROM worker_status WHERE worker_id=?", (self.worker_id,))
        self.ctx.log.app("service_stopped", message=f"worker {self.worker_id} stopped")

    def stop(self) -> None:
        self._stop.set()
        # say "stopping" in the heartbeat at once: if the unit outlives docker's stop timeout and the worker is
        # killed, the next start does not count it as a crash
        threading.Thread(target=self._mark_stopping, daemon=True).start()

    def _worker_info(self) -> dict:
        from app import sysmem
        mem = sysmem.snapshot()
        info = {"role": self.role, "pid": os.getpid(), "rss_mb": mem["rss_mb"], "avail_mb": mem["avail_mb"],
                "total_mb": mem["total_mb"], "started_at": self.started_at, "host": socket.gethostname()}
        a = self._activity
        if a:
            info["activity"] = {k: a.get(k) for k in ("job_id", "book_id", "edition_id", "stage", "phase", "unit",
                                                      "snapshot_id", "since", "updated_at", "voice_name")}
            info["activity"]["units"] = (a.get("units") or [])[:16]
            info["last_activity_at"] = a.get("updated_at")
        try:   # hardware / performance for the worker screen (TASK-070) – display only, never fatal
            from app import hwinfo
            if self._hw is None:
                self._hw = hwinfo.static()
                self._hw_live = hwinfo.Live()
            info["hw"] = self._hw
            info["hw_live"] = self._hw_live.sample()
        except Exception:  # noqa: BLE001
            pass
        if self.p.remote_tts and self.role in ("gpu", "tts", "all"):
            info["dispatch"] = "remote"   # this process only hands S6/S8 to nts-worker (no model here)
        if self.role in ("gpu", "tts", "all") and "qwen" in self.p._cache:
            info["qwen_device"] = getattr(self.p._cache["qwen"], "device", None)
            try:
                import torch
                if torch.cuda.is_available():
                    info["gpu"] = torch.cuda.get_device_name(0)
                    info["gpu_mem_allocated_mb"] = int(torch.cuda.memory_allocated(0) / 2**20)
            except Exception:
                pass
        return info

    def run_once(self) -> bool:
        from app.processing import rerun
        try:  # user "다시 진행" requests wait for a safe unit boundary (no live lease on the book)
            rerun.apply_pending(self.ctx)
        except Exception as e:
            self.ctx.log.error("rerun_apply_failed", e, retryable=True, next_action="retried on the next loop")
        job = J.claim_next(self.ctx, self.worker_id, self.role, self.ctx.settings.lease_seconds)
        if not job:
            if self.role in ("text", "all"):  # S2P acting analysis runs in idle time (TASK-077), never blocks jobs
                try:
                    from app.processing import performance
                    return performance.tick(self.ctx, self.p.analysis, self.worker_id)
                except Exception as e:  # noqa: BLE001
                    self.ctx.log.error("performance_tick_failed", e, retryable=True, next_action="loop continues")
            return False
        stop_hb = threading.Event()

        def hb():
            while not stop_hb.wait(max(5, self.ctx.settings.lease_seconds // 4)):
                J.renew_lease(self.ctx, job["id"], self.worker_id, self.ctx.settings.lease_seconds)
                try:  # "alive" signal of a long unit (one CPU sentence can take minutes) + worker heartbeat
                    with self.ctx.db.tx():
                        self.ctx.db.execute("UPDATE jobs SET activity=json_set(activity,'$.alive_at',?) WHERE id=? "
                                            "AND activity IS NOT NULL AND lease_owner=?", (utcnow(), job["id"],
                                                                                          self.worker_id))
                    self.heartbeat(self._worker_info())
                except Exception:  # noqa: BLE001
                    pass

        t = threading.Thread(target=hb, daemon=True)
        t.start()
        try:
            self._execute(job)
        finally:
            stop_hb.set()
            self._activity = None
            J.release(self.ctx, job["id"], self.worker_id)
        try:
            rerun.apply_pending(self.ctx, job["book_id"])
        except Exception as e:
            self.ctx.log.error("rerun_apply_failed", e, book_id=job["book_id"], retryable=True,
                               next_action="retried on the next loop")
        return True

    # ------------------------------------------------------------ execute
    def _execute(self, job: dict) -> None:
        ctx = self.ctx
        if job["stage_started_at"] and job["completed_units"] is None and job["state"] == "running":
            ctx.log.progress("stage_started", book_id=job["book_id"], edition_id=job["edition_id"], stage_id=job["stage"],
                             job_id=job["id"])
        t0 = time.monotonic()
        # every text client this job may use (the stage's provider is chosen inside the step)
        clients = [self.p.client(pv) for pv in sorted(ctx.settings.used_text_providers())]
        hook = self._wait_hook(job)
        for cl in clients:
            cl.wait_hook = hook
        try:
            res = self._dispatch(job)
        except Interrupted:  # paused/cancelled (or this worker stopping) during an in-place wait: nothing lost
            ctx.log.progress("stage_waiting", book_id=job["book_id"], edition_id=job["edition_id"], stage_id=job["stage"],
                             job_id=job["id"], message="in-place wait interrupted by pause/cancel/stop; resumes from "
                                                       "the same unit (stored Groq answers / remote TTS tasks are "
                                                       "re-used)")
            return
        except GateError as e:
            eid = ctx.log.error("stage_gate_blocked", e, book_id=job["book_id"], edition_id=job["edition_id"],
                                stage_id=job["stage"], job_id=job["id"], retryable=False,
                                next_action="finish upstream review/commit, then resume")
            J.set_state(ctx, job["id"], "waiting_review", waiting_reason="waiting_upstream", detail=str(e), error_id=eid)
            return
        except StorageFullError as e:
            eid = ctx.log.error("storage_full", e, book_id=job["book_id"], edition_id=job["edition_id"],
                                stage_id=job["stage"], job_id=job["id"], retryable=True,
                                next_action="free disk space; job resumes automatically")
            J.set_state(ctx, job["id"], "waiting_storage", waiting_reason="waiting_storage", detail=str(e),
                        next_retry_at=time.time() + 300, error_id=eid)
            return
        except ProviderError as e:
            self._provider_error(job, e)
            return
        except Exception as e:
            attempts = (job["attempts"] or 0) + 1
            eid = ctx.log.error("stage_unexpected_error", e, book_id=job["book_id"], edition_id=job["edition_id"],
                                stage_id=job["stage"], job_id=job["id"], attempt=attempts,
                                retryable=attempts < MAX_UNEXPECTED_ATTEMPTS,
                                next_action="automatic retry" if attempts < MAX_UNEXPECTED_ATTEMPTS else "inspect & fix, then resume")
            with ctx.db.tx():
                ctx.db.update("jobs", {"id": job["id"]}, {"attempts": attempts})
            if attempts >= MAX_UNEXPECTED_ATTEMPTS:
                J.set_state(ctx, job["id"], "failed", detail=f"{type(e).__name__}: {str(e)[:300]}", error_id=eid)
            else:
                J.set_state(ctx, job["id"], "queued", detail=f"오류 {eid} 후 재시도",
                            next_retry_at=time.time() + 10 * attempts, error_id=eid, event="stage_waiting")
            return
        finally:
            for cl in clients:
                cl.wait_hook = None
        self._apply(job, res, time.monotonic() - t0)

    def _wait_hook(self, job: dict):
        """In-place quota wait of the running job (Groq client pacing): the job stays `running`; `pace_until` and
        `wait_scope` let the screens show "분당 토큰 한도 조절 중 – 약 N초 후 자동 진행". Returns False when the user
        paused/cancelled meanwhile, which aborts the wait at once."""
        ctx = self.ctx

        def hook(event: str, scope: str, until: float, message: str) -> bool:
            cur = ctx.db.one("SELECT state FROM jobs WHERE id=?", (job["id"],))
            if cur is None or cur["state"] in ("paused", "cancelled", "completed", "failed"):
                if event == "end":
                    with ctx.db.tx():
                        ctx.db.update("jobs", {"id": job["id"]}, {"pace_until": None})
                return False
            if event == "start" and scope in ("overloaded", "transient"):   # TASK-080/084: text on the progress line
                with ctx.db.tx():
                    ctx.db.execute("UPDATE jobs SET pace_until=?, wait_scope=?, wait_since=COALESCE(wait_since, ?), "
                                   "detail=? WHERE id=?", (until, scope, utcnow(), message[:500], job["id"]))
            elif event == "start":
                with ctx.db.tx():
                    ctx.db.execute("UPDATE jobs SET pace_until=?, wait_scope=?, wait_since=COALESCE(wait_since, ?) "
                                   "WHERE id=?", (until, scope, utcnow(), job["id"]))
                    from app.processing.notify import quota_wait
                    # an in-place wait is short by construction (≤ GROQ_PACE_MAX_WAIT_S): only a long stall notifies
                    quota_wait(ctx, job["id"], scope, None)
            elif event == "end":
                with ctx.db.tx():
                    ctx.db.update("jobs", {"id": job["id"]}, {"pace_until": None})
            return True
        return hook

    def _dispatch(self, job: dict) -> StepResult:
        ctx, st = self.ctx, job["stage"]
        if st == "S0":
            from app.processing.s0_import import run_s0_analysis
            bk = ctx.db.one("SELECT upload_kind FROM books WHERE id=?", (job["book_id"],))
            if bk and bk["upload_kind"] in ("pdf", "images"):  # TASK-088: read the pages first (order → text/OCR)
                from app.processing.ocr_import import s0_ocr_step
                r = s0_ocr_step(ctx, job)
                if r is not None:
                    return r
            vols = ctx.db.all("SELECT * FROM volumes WHERE book_id=? AND decoded_path IS NULL", (job["book_id"],))
            book = ctx.db.one("SELECT * FROM books WHERE id=?", (job["book_id"],))
            if vols or not book["source_language_detail"]:
                run_s0_analysis(ctx, job["book_id"])
            from app.processing.s0_import import auto_confirm_check
            ok, why = auto_confirm_check(ctx, job["book_id"])
            if ok:  # nothing to decide → continue automatically (the user can still review S0 afterwards)
                from app.api.services import confirm_import
                confirm_import(ctx, job["book_id"], actor="auto", queue_next=False)
                return StepResult("stage_done", next_stage="S1",
                                  detail="권 순서·인코딩·언어가 명확해 S0 자동 확정")
            return StepResult("review", waiting_reason="waiting_import_review",
                              detail="권 순서·인코딩·원문 언어 확인 필요: " + "; ".join(why[:3]))
        if st == "S1":
            from app.processing.s1_preprocess import s1_step
            return s1_step(ctx, job, self.p.preprocess_client)
        if st == "S2":
            from app.processing.s2_analysis import s2_step
            return s2_step(ctx, job, self.p.analysis)
        if st == "S3":
            from app.processing.s3_review import pending_count, try_auto_commit_s3
            if pending_count(ctx, job["book_id"]) == 0:
                try_auto_commit_s3(ctx, job["book_id"])
                return StepResult("job_done")
            return StepResult("review", waiting_reason="waiting_speaker_review")
        if st == "S4":
            from app.processing.s4_translate import s4_step
            return s4_step(ctx, job, self.p.translation)
        if st == "S5":
            from app.processing.s5_review import s5_step
            return s5_step(ctx, job)
        if st in ("S6", "S8"):
            from app.scheduler.activity import Activity
            act = Activity(ctx, self, job)
            if self.p.remote_tts:  # the model runs on nts-worker: the queue waits on behalf of this job
                self.p.tts_queue.bind(job, act)
            else:
                self.p.qwen.activity = act.runtime_hook
            try:
                if st == "S6":
                    from app.processing.s6_voice import s6_step
                    return s6_step(ctx, job, self.p.voice_design, self._tts_caps_for_s6)
                from app.processing.s8_tts import s8_step
                return s8_step(ctx, job, self.p.tts, act)
            finally:
                if self.p.remote_tts:
                    self.p.tts_queue.bind(None, None)
                else:
                    self.p.qwen.activity = None
        if st == "S7":
            from app.processing.s6_voice import s7_step
            return s7_step(ctx, job)
        if st == "S9":
            from app.processing.s9_package import s9_step
            return s9_step(ctx, job)
        raise PermanentError(f"unknown stage {st}")

    def _tts_caps_for_s6(self):
        """S6 only needs the Base model's language list. Loading Base just for that (then VoiceDesign again) swaps
        two 1.7B checkpoints on every new worker – use the capabilities stored when Base was last loaded instead."""
        import dataclasses

        from app.processing.capabilities import qwen_caps
        from app.providers.base import ProviderCapabilities
        if self.p.remote_tts:
            return self.p.tts.capabilities()
        model = self.ctx.settings.qwen_tts_model
        rt = self.p.qwen
        if f"{model}:base" in rt._caps:
            return rt._caps[f"{model}:base"]
        st = qwen_caps(self.ctx).get("tts") or {}
        if st.get("model") == model and st.get("available") and (st.get("extra") or {}).get("tts_model_type") == "base":
            names = {f.name for f in dataclasses.fields(ProviderCapabilities)}
            return ProviderCapabilities(**{k: v for k, v in st.items() if k in names})
        return self.p.tts.capabilities()

    def _overloaded(self, job: dict, e: ProviderOverloaded) -> None:
        """Provider overload (503 / 529, TASK-080): never a failed attempt – the job waits and continues by itself
        from the same unit (finished chunks and stored answers stay). One notification after a long episode is
        made by the overload state (app/providers/overload.py), not here."""
        ctx = self.ctx
        wait = max(1.0, float(e.retry_after_s or 30.0))
        ctx.log.app("stage_overload_wait", book_id=job["book_id"], edition_id=job["edition_id"], stage_id=job["stage"],
                    job_id=job["id"], provider=e.provider, model=e.model, streak=e.streak, wait_s=round(wait, 1),
                    level="WARNING", message=str(e)[:300])
        J.set_state(ctx, job["id"], "queued", detail=str(e)[:500], next_retry_at=time.time() + wait,
                    event="stage_waiting")
        with ctx.db.tx():
            ctx.db.execute("UPDATE jobs SET wait_scope='overloaded', wait_since=COALESCE(wait_since, ?) WHERE id=?",
                           (utcnow(), job["id"]))

    def _text_transient(self, job: dict, e: TransientError, eid: str) -> None:
        """A transient text-AI error that reached the job (normally the router retries it in place; this is the path
        without a wait hook or another caller): never a failed attempt, no growing interval (TASK-084, user
        decision "6번 제한도 제거해줘. 그냥 계속"). The job waits the error's fixed interval and continues from the
        same unit."""
        from app.providers import transient as TR
        ctx = self.ctx
        prov, model = getattr(e, "provider", None), getattr(e, "model", None)
        if prov and model:
            st = TR.record(ctx.db, ctx.log, ctx.settings, prov, model, time.time(), e, stage_id=job["stage"],
                           book_id=job["book_id"], job_id=job["id"])
            wait, text = float(st["wait_s"]), TR.status_text(prov, model, st)
        else:
            wait = TR.retry_interval(ctx.settings, e)
            text = f"일시 오류({TR.KIND_KO[TR.kind(e)]}) – {int(wait)}초 뒤 다시 시도"
        J.set_state(ctx, job["id"], "queued", detail=f"{text} · {str(e)[:300]}", next_retry_at=time.time() + wait,
                    error_id=eid, event="stage_waiting")
        with ctx.db.tx():
            ctx.db.execute("UPDATE jobs SET wait_scope='transient', wait_since=COALESCE(wait_since, ?) WHERE id=?",
                           (utcnow(), job["id"]))

    def _provider_error(self, job: dict, e: ProviderError) -> None:
        ctx = self.ctx
        if isinstance(e, ProviderOverloaded):
            return self._overloaded(job, e)
        attempts = (job["attempts"] or 0) + 1
        eid = ctx.log.error("provider_error", e, book_id=job["book_id"], edition_id=job["edition_id"],
                            stage_id=job["stage"], job_id=job["id"], attempt=attempts, error_code=e.code,
                            retryable=e.retryable, provider=getattr(e, "provider", None),
                            next_action={"waiting_quota": "auto-resume after quota reset",
                                         "waiting_credential": "enter the connection's API key on the settings "
                                                               "screen ('공급자 연결')",
                                         "waiting_resource": "auto-retry; check GPU/model availability"}.get(
                                e.wait_state or "", "automatic retry" if e.retryable else "fix configuration, then resume"))
        if e.code in ("gpu_oom", "model_load_failed") and not self.p.remote_tts:
            try:
                self.p.qwen.unload()
            except Exception:
                pass
        if e.wait_state:
            nxt = time.time() + (e.retry_after_s if e.retry_after_s else (600 if e.wait_state == "waiting_credential" else 120))
            with ctx.db.tx():
                ctx.db.update("jobs", {"id": job["id"]}, {"attempts": 0 if e.wait_state == "waiting_quota" else attempts})
            J.set_state(ctx, job["id"], e.wait_state, waiting_reason=e.wait_state, detail=str(e)[:500],
                        next_retry_at=nxt, error_id=eid,
                        wait_scope=e.scope if isinstance(e, QuotaExceeded) else None)
            return
        if isinstance(e, TransientError) and job["stage"] not in TTS_STAGES:
            return self._text_transient(job, e, eid)
        if e.retryable and attempts < MAX_TRANSIENT_ATTEMPTS:
            with ctx.db.tx():
                ctx.db.update("jobs", {"id": job["id"]}, {"attempts": attempts})
            backoff = min(600, (e.retry_after_s or 5) * (2 ** (attempts - 1)))
            J.set_state(ctx, job["id"], "queued", detail=f"일시 오류 – {int(backoff)}초 후 {attempts}번째 재시도",
                        next_retry_at=time.time() + backoff, error_id=eid, event="stage_waiting")
            return
        J.set_state(ctx, job["id"], "failed", detail=str(e)[:500], error_id=eid)

    def _apply(self, job: dict, res: StepResult, elapsed: float) -> None:
        ctx = self.ctx
        cur = ctx.db.one("SELECT * FROM jobs WHERE id=?", (job["id"],))
        user_hold = cur["state"] in ("paused", "cancelled")
        now = utcnow()
        if res.status == "progress":
            vals = {"completed_units": res.completed, "total_units": res.total, "unit_type": res.unit_type,
                    "last_completed_unit_id": res.unit_id, "checkpoint_id": res.checkpoint_id or cur["checkpoint_id"],
                    "attempts": 0, "updated_at": now, "next_retry_at": None,
                    "eta_at": res.eta_at if res.own_eta else _eta(cur, res), "pace_until": None, "wait_scope": None,
                    "wait_since": None}
            ci = jload(cur.get("crash_info"), {}) or {}
            if ci.get("count") or ci.get("skipped_run") or ci.get("stopped"):  # a unit finished: the death streak ends
                ci.update(count=0, unit_key=None, skipped_run=0, stopped=False)
                vals["crash_info"] = jdump(ci)
            if not user_hold:
                vals["state"] = "running" if cur["state"] in ("running", "queued") or cur["state"] in AUTO_RETRY_WAITS else cur["state"]
                vals["waiting_reason"] = None
            with ctx.db.tx():
                ctx.db.update("jobs", {"id": job["id"]}, vals)
                from app.processing.notify import resolve_open
                resolve_open(ctx, job["id"], ("info", "warning"))
            pct = round(100 * res.completed / res.total, 1) if res.completed is not None and res.total else None
            ctx.log.progress_throttled(f"{job['id']}:{job['stage']}", pct, book_id=job["book_id"],
                                       edition_id=job["edition_id"], stage_id=job["stage"], job_id=job["id"],
                                       completed_units=res.completed, total_units=res.total if res.total else "unknown",
                                       unit_type=res.unit_type, last_completed_unit_id=res.unit_id,
                                       checkpoint_id=res.checkpoint_id, eta_at=vals["eta_at"],
                                       elapsed_ms=int(elapsed * 1000))
            return
        if res.status == "stage_done":
            ctx.log.progress("stage_completed", book_id=job["book_id"], edition_id=job["edition_id"], stage_id=job["stage"],
                             job_id=job["id"], message=res.detail, completed_units=res.completed, total_units=res.total)
            with ctx.db.tx():
                ctx.db.update("jobs", {"id": job["id"]}, {"stage": res.next_stage, "completed_units": None,
                                                          "total_units": None, "unit_type": None,
                                                          "last_completed_unit_id": None, "activity": None,
                                                          "crash_info": None,
                                                          "stage_started_at": now, "attempts": 0,
                                                          "updated_at": now, "eta_at": None, "pace_until": None,
                                                          "wait_scope": None, "wait_since": None,
                                                          **({} if user_hold else {"state": "queued", "waiting_reason": None})})
            if not user_hold:
                ctx.log.progress("stage_started", book_id=job["book_id"], edition_id=job["edition_id"],
                                 stage_id=res.next_stage, job_id=job["id"])
            return
        if res.status == "review":
            stage = res.next_stage or job["stage"]
            with ctx.db.tx():
                ctx.db.update("jobs", {"id": job["id"]}, {"stage": stage, "updated_at": now, "attempts": 0,
                                                          "completed_units": res.completed, "total_units": res.total,
                                                          "activity": None})
            cur2 = ctx.db.one("SELECT state FROM jobs WHERE id=?", (job["id"],))
            if cur2["state"] in ("paused", "cancelled", "completed"):
                return
            J.set_state(ctx, job["id"], "waiting_review", waiting_reason=res.waiting_reason, detail=res.detail, stage=stage)
            return
        if res.status == "wait":
            J.set_state(ctx, job["id"], res.waiting_reason, waiting_reason=res.waiting_reason, detail=res.detail,
                        next_retry_at=time.time() + res.retry_after_s if res.retry_after_s else None)
            return
        if res.status == "job_done":
            with ctx.db.tx():
                ctx.db.update("jobs", {"id": job["id"]}, {"activity": None})
            cur2 = ctx.db.one("SELECT state FROM jobs WHERE id=?", (job["id"],))
            if cur2["state"] != "completed":
                J.set_state(ctx, job["id"], "completed", detail=res.detail)
            return
        raise PermanentError(f"unknown step result {res.status}")


def _dead_local_owner(owner: str) -> bool:
    """Owner ids are `host-role-pid-rand`. On this host, a lease is dead if its pid is ours (previous incarnation
    after a container restart, pid reused) or no such process exists any more."""
    try:
        pid = int(owner.rsplit("-", 2)[-2])
    except (ValueError, IndexError):
        return False
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        return True
    except PermissionError:
        return False


def _eta(job: dict, res: StepResult) -> str | None:
    """Evidence-based ETA: observed unit rate in this stage; None when not estimable."""
    if not res.total or res.completed is None or res.completed < 3 or not job.get("stage_started_at"):
        return None
    try:
        started = dt.datetime.fromisoformat(job["stage_started_at"])
    except ValueError:
        return None
    elapsed = (dt.datetime.now(dt.timezone.utc) - started).total_seconds()
    if elapsed <= 0:
        return None
    rate = res.completed / elapsed
    remaining = max(0, res.total - res.completed)
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=remaining / rate)).isoformat(timespec="seconds")
