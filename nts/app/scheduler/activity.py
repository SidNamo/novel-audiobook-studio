"""What the TTS worker is doing right now (TASK-065, reported issue "작동하고 있는 건지도 잘 모르겠어").

One `Activity` per S6/S8 unit run. It keeps a small JSON state – phase (model_loading → voice_prompt → synth →
finalize), the unit (model id / speaker / segment id), k/N, the head of the sentence being synthesized and its
speaker, measured speed (RTF) and ETA – and writes it

* to `jobs.activity` (the change trigger pushes it to every open screen: job bar, overview, S8, 작업 현황);
* into this worker's heartbeat row (`worker_status.info.activity`), together with the process RSS and free memory,
  right before each unit starts – so if the kernel kills the worker mid-unit, the next start knows which unit it was
  (Engine.detect_previous_exit);
* RSS / free memory around segments into app.jsonl (`tts_memory`), at most every TTS_MEM_LOG_S seconds unless the
  RSS jumped by ≥ 256 MB (aggregation period, §9.4).

Display text is built by the screens; only numbers, ids and the first 60 characters of the current sentence are
stored (the sentence head is shown on the S8 screen anyway; logs never get text)."""
from __future__ import annotations

import time

from app import sysmem
from app.storage.db import jdump, jload, utcnow

PHASE_KEYS = ("seg", "voice_k", "voice_n", "voice_name", "units", "unit", "model", "device", "dtype", "remote")
KEEP_KEYS = ("snapshot_id", "total", "done", "synth_total", "synth_done", "reused", "audio_ms", "failed", "rtf",
             "eta_at", "eta_s", "samples", "last_segment_id")


class Activity:
    def __init__(self, ctx, engine, job: dict):
        self.ctx, self.engine, self.job = ctx, engine, job
        prev = jload(job.get("activity"), {}) or {}
        self.state: dict = {"job_id": job["id"], "book_id": job["book_id"], "edition_id": job["edition_id"],
                            "stage": job["stage"], "worker_id": engine.worker_id if engine else None}
        if prev.get("stage") == job["stage"]:  # keep the progress numbers while the next unit starts
            self.state.update({k: prev[k] for k in KEEP_KEYS if k in prev})
        self._mem_t = 0.0
        self._mem_rss: int | None = None

    # ------------------------------------------------------------- writes
    def phase(self, name: str, **fields) -> None:
        for k in PHASE_KEYS:
            self.state.pop(k, None)
        self.state.update(phase=name, since=utcnow(), **fields)
        self.write()

    def update(self, **fields) -> None:
        self.state.update(fields)
        self.write()

    def runtime_hook(self, phase: str, **fields) -> None:
        """QwenRuntime callback around a model load (any stage that loads Qwen)."""
        if phase == "model_loading":
            self.phase("model_loading", unit=fields.get("model"), **fields)
            self.mem("before_model_load", force=True)
        elif phase == "model_loaded":
            loading_since = self.state.get("since")
            self.phase("model_loaded", unit=fields.get("model"), load_started_at=loading_since, **fields)
            self.mem("after_model_load", force=True)

    def progress(self, done: int, total: int, unit_id: str | None = None) -> None:
        """Job counters right away (e.g. total_units known before the model even loads)."""
        vals = {"completed_units": done, "total_units": total, "unit_type": "segment"}
        if unit_id:
            vals["last_completed_unit_id"] = unit_id
        with self.ctx.db.tx():
            self.ctx.db.update("jobs", {"id": self.job["id"]}, vals)

    def write(self) -> None:
        mem = sysmem.snapshot()
        now = utcnow()
        self.state.update(updated_at=now, alive_at=now, rss_mb=mem["rss_mb"], avail_mb=mem["avail_mb"])
        with self.ctx.db.tx():
            self.ctx.db.execute("UPDATE jobs SET activity=? WHERE id=?", (jdump(self.state), self.job["id"]))
        if self.engine is not None:
            self.engine.note_activity(self.state, mem)

    def mem(self, when: str, force: bool = False, **fields) -> None:
        mem = sysmem.snapshot()
        t = time.monotonic()
        jump = self._mem_rss is not None and mem["rss_mb"] is not None and abs(mem["rss_mb"] - self._mem_rss) >= 256
        if not force and not jump and t - self._mem_t < self.ctx.settings.tts_mem_log_s:
            return
        self._mem_t, self._mem_rss = t, mem["rss_mb"]
        self.ctx.log.app("tts_memory", book_id=self.job["book_id"], edition_id=self.job["edition_id"],
                         stage_id=self.job["stage"], job_id=self.job["id"], unit_id=self.state.get("unit"),
                         message=when, counts={k: v for k, v in mem.items() if v is not None}, **fields)
