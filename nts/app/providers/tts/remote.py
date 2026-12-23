"""Qwen3-TTS on separate nts-worker processes (TTS_BACKEND=remote, TASK-066).

Every model call S6/S8 makes – VoiceDesign samples, one VoiceClone sentence, a capability probe – becomes one row of
`tts_tasks`. nts-worker processes (any machine, CPU or GPU) lease rows over HTTP (app/api/worker_api.py), keep the
lease alive with heartbeats and upload float32 clips. The provider classes below have the interface of the local
ones (app/providers/tts/qwen.py), so s6_step / s8_step do not know where the model runs.

Resume rules (a container that stops in the middle loses at most the call it was running):
* the same call is the same row (`task_key` = hash of model, texts, voice reference, language, seed, token cap): a
  dispatcher that restarts – server container recreated, user pause → resume – asks again and gets the finished
  result, or keeps waiting on the row a worker is still processing. Nothing is synthesized twice;
* a worker that dies stops heart-beating → its lease runs out (REMOTE_TASK_LEASE_S) → the row goes back to the queue
  for any worker; a worker that restarts with the same id hands its rows back at once (`hello`);
* a row that keeps losing its worker fails with `worker_lost` after REMOTE_TASK_MAX_ATTEMPTS (S8 then skips that
  sentence for review, exactly like a sentence that keeps killing a local TTS worker).
"""
from __future__ import annotations

import hashlib
import time

import numpy as np

from app.domain import languages
from app.providers.base import (Interrupted, PermanentError, ProviderCapabilities, ProviderMeta, ResourceUnavailable,
                                TransientError, VoiceCandidate)
from app.providers.tts.qwen import LICENSE_NOTE, language_arg
from app.storage.db import jdump, jload, new_id, utcnow
from app.storage.files import stable_hash

RESULTS_DIR = "tts_tasks"
CAPS_STATE = "remote_qwen_caps"          # {model_id: {model_type, languages, device, worker, at}}
REMOTE_ROLE = "remote"                   # worker_status.role of nts-worker rows
STUCK_PHASES = ("waiting_resource", "server_refused", "stopping")   # online, but takes no work now
ACTIVE_JOB_STATES = ("queued", "running", "waiting_quota", "waiting_resource", "waiting_storage",
                     "waiting_credential")
# worker failure codes that will not get better by trying again with the same settings
PERMANENT_CODES = {"model_incompatible", "model_load_failed", "model_not_configured", "bad_dtype", "empty_audio",
                   "tts_language_unsupported", "bad_task", "ref_audio_mismatch"}


class WorkerLost(PermanentError):
    """The task lost its worker REMOTE_TASK_MAX_ATTEMPTS times (worker killed / container stopped each time)."""

    def __init__(self, message: str, task_ids: list[str]):
        super().__init__(message, code="worker_lost")
        self.task_ids = task_ids


def worker_status_id(worker_id: str) -> str:
    return f"{REMOTE_ROLE}:{worker_id}"


def online_workers(ctx, max_age_s: float | None = None) -> list[dict]:
    """nts-worker processes whose last heartbeat is younger than REMOTE_WORKER_TIMEOUT_S."""
    import datetime as dt
    limit = max_age_s if max_age_s is not None else ctx.settings.remote_worker_timeout_s
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=limit)).isoformat(timespec="milliseconds")
    out = []
    for w in ctx.db.all("SELECT * FROM worker_status WHERE role=? AND heartbeat_at >= ?", (REMOTE_ROLE, cutoff)):
        info = jload(w["info"], {}) or {}
        if info.get("stopping") or info.get("ws_connected") is False:   # bye / WebSocket closed (TASK-068)
            continue
        out.append({**w, "info": info})
    return out


def user_disabled(ctx, w: dict, ui: dict | None = None) -> bool:
    """Switched off on the worker screen (TASK-079): the Alibaba cloud worker (tts:alibaba) or an nts-worker
    (tts:<worker id>). It stays connected and finishes what it holds, but takes nothing new."""
    from app import worker_toggles as WT
    if (w.get("info") or {}).get("cloud"):
        return not WT.enabled(ctx, WT.ALIBABA, ui=ui)
    wid = (w.get("worker_id") or "").split(":", 1)[-1]
    return not WT.enabled(ctx, WT.tts_key(wid), ui=ui)


def able_workers(ctx, online: list[dict]) -> list[dict]:
    """Online workers that can take work now (not stuck, not switched off)."""
    from app import worker_toggles as WT
    ui = WT.ui_state(ctx)
    return [w for w in online if w["info"].get("phase") not in STUCK_PHASES and not user_disabled(ctx, w, ui)]


def expire_leases(ctx, ids: list[str] | None = None) -> int:
    """Rows whose worker stopped renewing the lease go back to the queue (attempts + 1), or fail as `worker_lost`
    after REMOTE_TASK_MAX_ATTEMPTS. Called by claim and by every waiting dispatcher, so a dead worker is noticed even
    when no other worker is asking for work."""
    now = time.time()
    where = "state='running' AND IFNULL(lease_until,0) < ?"
    params: list = [now]
    if ids:
        where += f" AND id IN ({','.join('?' * len(ids))})"
        params += list(ids)
    rows = ctx.db.all(f"SELECT id, worker_id, attempts, job_id, book_id, edition_id, stage FROM tts_tasks WHERE {where}",
                      params)
    if not rows:
        return 0
    limit = ctx.settings.remote_task_max_attempts
    with ctx.db.tx():
        for r in rows:
            att = int(r["attempts"] or 0)
            if att >= limit:
                ctx.db.execute("UPDATE tts_tasks SET state='failed', error_code='worker_lost', error=?, worker_id=NULL, "
                               "lease_until=NULL, updated_at=? WHERE id=? AND state='running'",
                               (f"worker lost {att} times (last: {r['worker_id']})", utcnow(), r["id"]))
            else:
                ctx.db.execute("UPDATE tts_tasks SET state='queued', worker_id=NULL, lease_until=NULL, updated_at=? "
                               "WHERE id=? AND state='running'", (utcnow(), r["id"]))
    for r in rows:
        ctx.log.app("remote_task_lease_expired", level="WARNING", job_id=r["job_id"], book_id=r["book_id"],
                    edition_id=r["edition_id"], stage_id=r["stage"], unit_id=r["id"],
                    message=f"worker {r['worker_id']} went silent; task "
                            + ("failed (worker_lost)" if int(r["attempts"] or 0) >= limit else "queued again"),
                    counts={"attempts": int(r["attempts"] or 0)})
    return len(rows)


def store_remote_caps(ctx, model: str, model_type: str, langs, device: str | None, worker: str | None) -> None:
    allc = ctx.db.get_state(CAPS_STATE, {}) or {}
    allc[model] = {"model_type": model_type, "languages": list(langs) if langs is not None else None,
                   "device": device, "worker": worker, "at": utcnow()}
    ctx.db.set_state(CAPS_STATE, allc)


class TaskQueue:
    """Submit / wait / read results of tts_tasks rows for the job the engine is running (bind())."""

    POLL_MIN_S = 0.05
    POLL_MAX_S = 1.0

    def __init__(self, ctx, stop_event=None):
        self.ctx = ctx
        self.job: dict | None = None
        self.act = None
        self._stop = stop_event
        self._sha: dict[tuple, str] = {}

    def bind(self, job: dict | None, act=None) -> None:
        self.job, self.act = job, act

    # ------------------------------------------------------------ submit
    def _snapshot_id(self) -> str | None:
        st = getattr(self.act, "state", None)
        return st.get("snapshot_id") if isinstance(st, dict) else None

    @staticmethod
    def key(kind: str, model: str, model_type: str, language: str | None, key_fields: dict) -> str:
        return stable_hash({"kind": kind, "model": model, "type": model_type, "lang": language, **key_fields})

    def existing(self, keys: list[str]) -> set[str]:
        """Keys already queued/running/done for the current job and S8 draft (rows of an older draft are re-pointed
        by submit())."""
        out: set[str] = set()
        snap, job = self._snapshot_id() or "", (self.job or {}).get("id") or ""
        for i in range(0, len(keys), 200):
            part = keys[i:i + 200]
            out |= {r["task_key"] for r in self.ctx.db.all(
                f"SELECT task_key FROM tts_tasks WHERE task_key IN ({','.join('?' * len(part))}) AND state!='failed' "
                "AND IFNULL(snapshot_id,'')=? AND IFNULL(job_id,'')=?", (*part, snap, job))}
        return out

    def submit(self, kind: str, model: str, model_type: str, payload: dict, *, key_fields: dict,
               voice_id: str | None = None, language: str | None = None, urgent: bool = True,
               prefer: str | None = None) -> str:
        """Queue one model call (idempotent: the same call returns the existing row). A failed row asked for again
        is queued again with a fresh attempt count – the step that asks again is a retry (user resume / auto retry)."""
        key = self.key(kind, model, model_type, language, key_fields)
        job = self.job or {}
        snap = self._snapshot_id() if kind == "clone" else None
        now = utcnow()
        with self.ctx.db.tx():
            row = self.ctx.db.one("SELECT id, state, result_path, urgent, job_id, snapshot_id FROM tts_tasks "
                                  "WHERE task_key=?", (key,))
            if row is None:
                tid = new_id("tt")
                self.ctx.db.insert("tts_tasks", {
                    "id": tid, "task_key": key, "kind": kind, "model": model, "model_type": model_type,
                    "voice_id": voice_id, "language": language, "payload": jdump(payload), "state": "queued",
                    "urgent": 1 if urgent else 0, "job_id": job.get("id"), "book_id": job.get("book_id"),
                    "edition_id": job.get("edition_id"), "stage": job.get("stage"), "snapshot_id": snap,
                    "attempts": 0, "created_at": now, "updated_at": now, **({"prefer": prefer} if prefer else {})})
                return tid
            vals: dict = {}
            if row["state"] == "failed" or (row["state"] == "done" and kind != "caps"
                                            and not self.ctx.files.exists(row["result_path"])):
                vals.update(state="queued", attempts=0, error=None, error_code=None, worker_id=None, lease_until=None,
                            result_path=None, result_meta=None, done_at=None, consumed_at=None)
            if urgent and not row["urgent"]:
                vals["urgent"] = 1
            # a row made for an earlier job / S8 draft now serves this one (the claim filter follows the live job)
            if job.get("id") and row["job_id"] != job.get("id"):
                vals.update(job_id=job["id"], book_id=job.get("book_id"), edition_id=job.get("edition_id"),
                            stage=job.get("stage"))
            if snap and row["snapshot_id"] != snap:
                vals["snapshot_id"] = snap
            if vals:
                vals["updated_at"] = now
                self.ctx.db.update("tts_tasks", {"id": row["id"]}, vals)
            return row["id"]

    # -------------------------------------------------------------- wait
    def wait(self, ids: list[str]) -> dict[str, dict]:
        """Block until every row is done (returns them), a row failed (raises), the user paused/cancelled the job or
        the worker process is stopping (Interrupted – rows stay queued and are re-used on resume), or no nts-worker
        has been online for REMOTE_NO_WORKER_WAIT_S (ResourceUnavailable → `waiting_resource`, auto-retry)."""
        ctx, s = self.ctx, self.ctx.settings
        delay = self.POLL_MIN_S
        no_worker_since: float | None = None
        last_act = 0.0
        qs = ",".join("?" * len(ids))
        while True:
            expire_leases(ctx, ids)
            rows = {r["id"]: r for r in ctx.db.all(f"SELECT * FROM tts_tasks WHERE id IN ({qs})", ids)}
            if len(rows) != len(ids):
                raise TransientError("a remote TTS task disappeared (deleted by a sweep?) – retrying", code="task_lost")
            failed = [r for r in rows.values() if r["state"] == "failed"]
            if failed:
                raise self._error(failed[0], [r["id"] for r in failed])
            if all(r["state"] == "done" for r in rows.values()):
                missing = [r for r in rows.values() if r["kind"] != "caps" and not ctx.files.exists(r["result_path"])]
                if not missing:
                    return rows
                with ctx.db.tx():  # result swept meanwhile: synthesize again
                    for r in missing:
                        ctx.db.update("tts_tasks", {"id": r["id"]}, {"state": "queued", "result_path": None,
                                                                    "updated_at": utcnow()})
                continue
            if self.job:
                cur = ctx.db.one("SELECT state FROM jobs WHERE id=?", (self.job["id"],))
                if cur is None or cur["state"] in ("paused", "cancelled", "completed", "failed"):
                    raise Interrupted()
            if self._stop is not None and self._stop.is_set():
                raise Interrupted()
            online = online_workers(ctx)
            now = time.monotonic()
            able = able_workers(ctx, online)
            if able or any(r["state"] == "running" for r in rows.values()):
                no_worker_since = None
            else:
                no_worker_since = no_worker_since or now
                if now - no_worker_since >= s.remote_no_worker_wait_s:
                    raise ResourceUnavailable(no_worker_reason(ctx, online), retry_after_s=30, code="no_remote_worker")
            if self.act is not None and now - last_act >= 2.0:
                last_act = now
                self._show(rows, online)
            if self._stop is not None:
                self._stop.wait(delay)
            else:
                time.sleep(delay)
            delay = min(self.POLL_MAX_S, delay * 1.5)

    def _show(self, rows: dict, online: list[dict]) -> None:
        """What the remote side is doing for the waiting call (S8 / S6 screens: `activity.remote`)."""
        running = [r for r in rows.values() if r["state"] == "running"]
        stuck = [w for w in online if w["info"].get("phase") in STUCK_PHASES]
        info = {"workers": len(online) - len(stuck), "state": "running" if running else "queued",
                **({"stuck": len(stuck), "stuck_reason": (stuck[0]["info"].get("waiting_reason") or "")[:200]}
                   if stuck else {}),
                "queued_ahead": int(self.ctx.db.scalar("SELECT COUNT(*) FROM tts_tasks WHERE state='queued' AND "
                                                       "urgent=1") or 0)}
        if running:
            r = running[0]
            w = next((x for x in online if x["worker_id"] == worker_status_id(r["worker_id"] or "")), None)
            wi = (w or {}).get("info") or {}
            info.update(worker=wi.get("name") or r["worker_id"], device=wi.get("device"), phase=wi.get("phase"),
                        phase_since=wi.get("phase_since"), claimed_at=r["claimed_at"], attempt=r["attempts"],
                        cloud=bool(wi.get("cloud")))
        try:
            self.act.update(remote=info)
        except Exception:  # noqa: BLE001 – display only
            pass

    def _error(self, row: dict, ids: list[str]) -> Exception:
        code = row["error_code"] or "remote_failed"
        msg = f"원격 TTS 워커 오류({code}): {row['error'] or ''}".strip()
        if code == "worker_lost":
            return WorkerLost(f"원격 TTS 워커가 이 문장 처리 중 {row['attempts']}번 연속 끊겼습니다(메모리 부족 의심) – "
                              f"{row['error'] or ''}", ids)
        if code in PERMANENT_CODES:
            return PermanentError(msg, code=code)
        return ResourceUnavailable(msg, retry_after_s=60, code=code)

    # ------------------------------------------------------------ results
    def result(self, row: dict) -> tuple[list[np.ndarray], int]:
        meta = jload(row["result_meta"], {}) or {}
        data = self.ctx.files.read_bytes(row["result_path"])
        lengths = [int(n) for n in meta.get("lengths") or []]
        if hashlib.sha256(data).hexdigest() != meta.get("sha256") or sum(lengths) * 4 != len(data):
            with self.ctx.db.tx():  # damaged on disk: queue it again instead of re-reading the same file
                self.ctx.db.update("tts_tasks", {"id": row["id"]}, {"state": "queued", "result_path": None,
                                                                   "worker_id": None, "updated_at": utcnow()})
            raise TransientError("remote TTS result failed its checksum – synthesizing again", code="bad_result")
        arr = np.frombuffer(data, dtype="<f4")
        out, pos = [], 0
        for n in lengths:
            out.append(np.array(arr[pos:pos + n], dtype=np.float32))
            pos += n
        return out, int(meta.get("sample_rate") or 24000)

    def consumed(self, ids: list[str]) -> None:
        with self.ctx.db.tx():
            self.ctx.db.execute(f"UPDATE tts_tasks SET consumed_at=? WHERE id IN ({','.join('?' * len(ids))}) "
                                "AND consumed_at IS NULL", (utcnow(), *ids))

    def ref_sha256(self, rel_path: str) -> str:
        """sha256 of a reference clip (cached by path + mtime + size)."""
        p = self.ctx.files.abs(rel_path)
        st = p.stat()
        k = (rel_path, st.st_mtime_ns, st.st_size)
        if k not in self._sha:
            self._sha[k] = self.ctx.files.sha256(rel_path)
        return self._sha[k]

    # -------------------------------------------------------- capabilities
    def caps(self, model: str, expected_type: str) -> ProviderCapabilities:
        if not model:
            return ProviderCapabilities(provider="qwen3-tts", model=model, available=False,
                                        reason="Qwen model not configured in .env")
        if not online_workers(self.ctx):
            raise ResourceUnavailable(no_worker_reason(self.ctx), retry_after_s=30, code="no_remote_worker")
        rec = (self.ctx.db.get_state(CAPS_STATE, {}) or {}).get(model)
        if rec is None:
            tid = self.submit("caps", model, expected_type, {}, key_fields={"probe": 1})
            try:
                self.wait([tid])
            except PermanentError as e:
                return ProviderCapabilities(provider="qwen3-tts", model=model, available=False, reason=str(e))
            self.consumed([tid])
            rec = (self.ctx.db.get_state(CAPS_STATE, {}) or {}).get(model)
            if rec is None:
                raise TransientError("the worker answered the capability probe without capabilities", code="bad_result")
        if rec.get("model_type") != expected_type:
            return ProviderCapabilities(provider="qwen3-tts", model=model, available=False,
                                        reason=f"checkpoint '{model}' is tts_model_type={rec.get('model_type')!r}, "
                                               f"expected {expected_type!r}")
        return ProviderCapabilities(provider="qwen3-tts", model=model, available=True, languages=rec.get("languages"),
                                    voice_design=expected_type == "voice_design", voice_clone=expected_type == "base",
                                    emotion_control=expected_type == "voice_design",
                                    reference_audio_required=expected_type == "base",
                                    ref_text_required=expected_type == "base", usage_reported=False,
                                    extra={"tts_model_type": expected_type, "license": LICENSE_NOTE, "remote": True,
                                           "device": rec.get("device"), "worker": rec.get("worker")})


def no_worker_reason(ctx, online: list[dict] | None = None) -> str:
    off = [w for w in (online or []) if user_disabled(ctx, w)]
    if online and len(off) == len(online):
        names = ", ".join((w["info"].get("name") or w["worker_id"].split(":", 1)[-1])[:40] for w in off[:5])
        return (f"켜진 TTS 워커가 없습니다 – 연결된 워커 {len(off)}대({names})를 모두 사용자가 껐습니다. 워커 화면(#/workers)에서 "
                "하나 이상을 [사용 중]으로 켜면 자동으로 이어 갑니다.")
    online = [w for w in (online or []) if w not in off]
    stuck = [w for w in (online or []) if w["info"].get("phase") in STUCK_PHASES]
    cloud = [w for w in stuck if w["info"].get("cloud")]
    if cloud and len(cloud) == len(stuck):   # only the Alibaba cloud worker is connected and it is paused (TASK-072)
        return ("클라우드 TTS(Alibaba)가 쉬는 중이고 연결된 nts-worker가 없습니다 – "
                f"{(cloud[0]['info'].get('waiting_reason') or '')[:300]} 원인이 풀리거나 nts-worker가 연결되면 자동으로 "
                "이어갑니다.")
    if stuck:
        w = stuck[0]["info"]
        return (f"원격 TTS 워커 {len(stuck)}대가 연결돼 있지만 지금 작업을 받을 수 없습니다 – {w.get('name') or ''}: "
                f"{(w.get('waiting_reason') or w.get('phase') or '')[:300]}. 워커 PC의 메모리/VRAM을 비우거나 더 작은 모델"
                "(QWEN_TTS_MODEL=…0.6B-Base)을 쓰세요. 워커가 작업을 받을 수 있게 되면 자동으로 이어갑니다.")
    if not ctx.settings.worker_token:
        return ("원격 TTS 워커(nts-worker)를 기다립니다 – 서버 .env에 WORKER_TOKEN이 없어 워커가 접속할 수 없습니다. 서버와 "
                "nts-worker/.env에 같은 WORKER_TOKEN을 넣고 다시 시작하세요.")
    return ("원격 TTS 워커(nts-worker)를 기다립니다 – 연결된 워커가 없습니다. TTS를 돌릴 PC에서 nts-worker를 시작하세요"
            "(nts-worker/README.md). 워커가 연결되면 자동으로 이어서 진행합니다.")


class _CachedCaps:
    def __init__(self):
        self._v: ProviderCapabilities | None = None
        self._t = 0.0

    def get(self, fn) -> ProviderCapabilities:
        if self._v is None or not self._v.available or time.monotonic() - self._t > 5.0:
            self._v, self._t = fn(), time.monotonic()
        return self._v


class RemoteVoiceDesignProvider:
    name = "qwen3-tts-voicedesign"
    remote = True

    def __init__(self, queue: TaskQueue, model_id: str, extra_tags: dict | None = None):
        self.q = queue
        self.model_id = model_id
        self.extra_tags = extra_tags or {}

    def capabilities(self) -> ProviderCapabilities:
        return self.q.caps(self.model_id, "voice_design")

    def design(self, localized_profile: dict, sample_texts: list[str], language: str, options: dict) -> list[VoiceCandidate]:
        caps = self.capabilities()
        if not caps.available:
            raise ResourceUnavailable(caps.reason or "VoiceDesign model unavailable")
        lang = language_arg(language, caps, self.extra_tags)
        instruct, seed = options["instruct"], options.get("seed")
        payload = {"texts": list(sample_texts), "instruct": instruct, "seed": seed}
        tid = self.q.submit("design", self.model_id, "voice_design", payload, key_fields=payload, language=lang)
        row = self.q.wait([tid])[tid]
        wavs, sr = self.q.result(row)
        self.q.consumed([tid])
        if len(wavs) != len(sample_texts):
            raise TransientError("remote VoiceDesign returned a different number of clips", code="bad_result")
        cfg = stable_hash({"model": self.model_id, "instruct": instruct, "seed": seed})
        rm = jload(row["result_meta"], {}) or {}
        # which engine made the sample (TASK-072: nts-worker VoiceDesign, or Alibaba system voice + instruction)
        eng = {"engine": rm.get("engine") or "nts-worker", "worker": rm.get("worker_name"), "device": rm.get("device"),
               **({"system_voice": rm.get("system_voice"), "tts_model": rm.get("tts_model")}
                  if rm.get("system_voice") else {})}
        return [VoiceCandidate(audio=w, sample_rate=sr, text=t,
                               meta=ProviderMeta(provider="qwen3-tts", model=self.model_id, config_hash=cfg,
                                                 input_snapshot_hash=None, schema_version=1,
                                                 unit_id=options.get("unit_id", ""), usage={"known": False},
                                                 diagnostics=[eng]))
                for w, t in zip(wavs, sample_texts)]


class RemoteTTSProvider:
    """S8 VoiceClone on nts-worker. One call = one task; `prefetch` queues the next calls early so idle workers
    (several machines, or a GPU batching sentences of one speaker) start before S8 asks for them."""
    name = "qwen3-tts-base"
    remote = True

    def __init__(self, queue: TaskQueue, model_id: str, extra_tags: dict | None = None):
        self.q = queue
        self.model_id = model_id
        self.extra_tags = extra_tags or {}
        self.device: str | None = "remote"
        self._caps = _CachedCaps()

    def capabilities(self) -> ProviderCapabilities:
        return self._caps.get(lambda: self.q.caps(self.model_id, "base"))

    # TASK-077: per-sentence acting instructions travel with the call; only the Alibaba cloud worker uses them
    # (nts-worker ignores the key – Base voice clone has no instruction control). A call without any instruction
    # has exactly the payload / task key it had before, so finished rows are re-used.
    accepts_instructions = True

    def _call(self, texts: list[str], voice: dict, lang: str, seed: int | None, max_new_tokens: int | None,
              instructions: list | None = None) -> tuple:
        ref_rel = self.q.ctx.files.rel(voice["ref_audio_abs"]) if voice.get("ref_audio_abs") else voice["ref_audio_path"]
        ref = {"id": voice["id"], "ref_text": voice["ref_text"], "ref_sha256": self.q.ref_sha256(ref_rel)}
        ins = {"instructions": list(instructions)} if instructions and any(instructions) else {}
        payload = {"texts": list(texts), "seed": seed, "max_new_tokens": max_new_tokens, "voice": {**ref, "ref_path": ref_rel},
                   **ins}
        key = {"texts": list(texts), "seed": seed, "max_new_tokens": max_new_tokens, "voice": ref, **ins}
        return payload, key

    def synthesize_batch(self, texts: list[str], voice: dict, language: str, seed: int | None = None,
                         max_new_tokens: int | None = None, instructions: list | None = None
                         ) -> tuple[list[np.ndarray], int]:
        caps = self.capabilities()
        if not caps.available:
            raise ResourceUnavailable(caps.reason or "TTS model unavailable")
        lang = language_arg(language, caps, self.extra_tags)
        payload, key = self._call(texts, voice, lang, seed, max_new_tokens, instructions)
        tid = self.q.submit("clone", self.model_id, "base", payload, key_fields=key, voice_id=voice["id"], language=lang,
                            prefer="cloud" if "instructions" in payload else None)
        row = self.q.wait([tid])[tid]
        wavs, sr = self.q.result(row)
        self.q.consumed([tid])
        if len(wavs) != len(texts):
            raise TransientError("remote TTS returned a different number of clips than requested", code="bad_result")
        meta = jload(row["result_meta"], {}) or {}
        self.device = f"remote:{meta.get('device') or '?'}"
        return wavs, sr

    def prefetch(self, calls: list[dict]) -> int:
        """Queue (not urgent) calls S8 will make soon: [{texts, voice, language, max_new_tokens, seed}]."""
        if not calls:
            return 0
        try:
            caps = self.capabilities()
        except ResourceUnavailable:
            return 0
        if not caps.available:
            return 0
        prepared = []
        for c in calls:
            if not languages.qwen_language_name(c["language"], caps.languages, self.extra_tags):
                break
            lang = language_arg(c["language"], caps, self.extra_tags)
            payload, key = self._call(c["texts"], c["voice"], lang, c.get("seed"), c.get("max_new_tokens"),
                                      c.get("instructions"))
            prepared.append((c, lang, payload, key, self.q.key("clone", self.model_id, "base", lang, key)))
        # the window slides one sentence per step: only calls not queued yet are written
        have = self.q.existing([x[4] for x in prepared])
        n = 0
        for c, lang, payload, key, tkey in prepared:
            if tkey in have:
                continue
            self.q.submit("clone", self.model_id, "base", payload, key_fields=key, voice_id=c["voice"]["id"],
                          language=lang, urgent=False, prefer="cloud" if "instructions" in payload else None)
            have.add(tkey)
            n += 1
        return n


def sweep(ctx, consumed_keep_s: float = 3600, done_keep_s: float = 2 * 86400, queued_keep_s: float = 7 * 86400) -> dict:
    """Remove result files nobody needs any more and rows no job can still ask for (run at worker start-up and by
    the claim endpoint now and then). A consumed result is kept for an hour: a dispatcher that died right after
    reading it finds it again instead of synthesizing twice."""
    import datetime as dt
    now = dt.datetime.now(dt.timezone.utc)

    def ago(s: float) -> str:
        return (now - dt.timedelta(seconds=s)).isoformat(timespec="milliseconds")
    removed = 0
    rows = ctx.db.all("SELECT id, result_path FROM tts_tasks WHERE state='done' AND ((consumed_at IS NOT NULL AND "
                      "consumed_at < ?) OR (consumed_at IS NULL AND done_at < ?))", (ago(consumed_keep_s), ago(done_keep_s)))
    for r in rows:
        if r["result_path"]:
            try:
                ctx.files.abs(r["result_path"]).unlink(missing_ok=True)
            except OSError:
                pass
        removed += 1
    with ctx.db.tx():
        for r in rows:
            ctx.db.execute("DELETE FROM tts_tasks WHERE id=?", (r["id"],))
        # queued rows of S8 drafts that were superseded/committed, and anything left untouched for a week
        n_stale = ctx.db.execute(
            "DELETE FROM tts_tasks WHERE state IN ('queued','failed') AND ((snapshot_id IS NOT NULL AND snapshot_id NOT IN "
            "(SELECT id FROM stage_snapshots WHERE status='draft')) OR updated_at < ?)", (ago(queued_keep_s),)).rowcount
    return {"results_removed": removed, "stale_rows_removed": n_stale}
