"""S8 on a small CPU host (TASK-065, server report: tts-cpu worker SIGKILLed in a loop, no progress shown).

Fake Qwen3-TTS only (tests/fakes.py) – real CPU memory use, real speed and the real OOM killer are NOT exercised:
batch 1 by default on the CPU, generation cap (max_new_tokens) with '길이 이상' review, inference_mode / threads,
VoiceDesign and Base never resident together, voice-clone prompt LRU, free-RAM check before a load, detection of a
previous worker that died without service_stopped (errors.jsonl with last unit + RSS), skip / stop after repeated
deaths on the same unit (no endless restart), progress fields (phase, done/total, RTF, ETA) and the heartbeat."""
from __future__ import annotations

import json
import os
import socket
import time

import pytest

from app.processing import s6_voice as S6
from app.processing import s8_tts as S8
from app.scheduler import jobs as J
from app.scheduler.engine import Engine
from app.storage.db import jdump, jload, utcnow
from tests.fakes import FakeQwenModel, FakeTorch
from tests.test_editions_audio import _source_done

DEAD_PID = 2 ** 22 + 4321  # above Linux pid_max: never a live process


def _ed(ctx, b):
    return ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))


def _at_s8(ctx, engine, fake_groq):
    """Book whose voices are approved: the edition job is queued at S8 (nothing synthesized yet)."""
    b = _source_done(ctx, engine, fake_groq)
    ed = _ed(ctx, b)
    r = S6.approve_all(ctx, ed["id"])
    assert not r["missing"] and r["s8_queued"], r
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["stage"] == "S8", j
    return b, ed


def _spoken(ctx, ed):
    return ctx.db.all("SELECT * FROM localized_segments WHERE snapshot_id=? AND spoken=1 ORDER BY sequence",
                      (ed["s5_snapshot_id"],))


def _log(ctx, kind):
    p = ctx.settings.logs_dir / f"{kind}.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def _draft(ctx, ed):
    return ctx.db.one("SELECT * FROM stage_snapshots WHERE edition_id=? AND stage='S8' ORDER BY version DESC LIMIT 1",
                      (ed["id"],))


# ------------------------------------------------------------------ batch, cap, memory hygiene, progress
def test_cpu_default_batch_one_progress_rtf_eta_and_heartbeat(ctx, engine, fake_groq):
    b, ed = _at_s8(ctx, engine, fake_groq)
    spoken = _spoken(ctx, ed)
    assert len(spoken) >= 6
    seen_at_load = []

    def at_load(model_id):  # what the screens show while the Base model is loading
        if "Base" in model_id:
            j = J.job_for(ctx, b["id"], ed["id"])
            seen_at_load.append((j["stage"], j["total_units"], (jload(j["activity"], {}) or {}).get("phase")))
    FakeQwenModel.load_hook = at_load
    FakeQwenModel.clone_kwargs.clear()
    FakeTorch.threads.clear()
    snaps = []
    for _ in range(200):
        j = J.job_for(ctx, b["id"], ed["id"])
        if j["stage"] != "S8":
            break
        engine.run_once()
        j = J.job_for(ctx, b["id"], ed["id"])
        if j["stage"] == "S8" and j["activity"]:
            snaps.append((j["completed_units"], j["total_units"], jload(j["activity"], {}), j["eta_at"]))
    # total_units = spoken segments, known before the model was even loaded (phase model_loading at that moment)
    assert ("S8", len(spoken), "model_loading") in seen_at_load, seen_at_load
    # CPU default: one sentence per model call, every call capped and run under inference_mode
    calls = FakeQwenModel.clone_kwargs
    assert calls and all(c["n"] == 1 for c in calls), calls
    assert all(c["max_new_tokens"] and c["max_new_tokens"] < 2048 for c in calls), calls
    assert FakeQwenModel.in_inference and all(FakeQwenModel.in_inference)
    assert FakeTorch.threads and FakeTorch.threads[-1] >= 1          # TTS_CPU_THREADS=0 → number of cores
    # progress advanced one segment per step, with phase/speaker/sentence head, measured RTF and an ETA once ≥3
    done = [s[0] for s in snaps]
    assert done == sorted(done) and len(set(done)) >= len(spoken) - 1, done
    a_last = snaps[-1][2]
    assert a_last["total"] == len(spoken) and a_last["synth_total"] == len(spoken) and a_last["reused"] == 0
    assert a_last["rtf"] is not None and a_last["rtf"] > 0 and a_last["audio_ms"] > 0
    synth = [s[2] for s in snaps if s[2].get("phase") == "synth"]
    assert synth and synth[0]["seg"]["head"] and synth[0]["seg"]["speaker_name"]
    early = [s for s in snaps if (s[2].get("samples") or 0) < 3]
    late = [s for s in snaps if (s[2].get("samples") or 0) >= 3]
    assert early and all(s[2].get("eta_at") is None and s[3] is None for s in early)   # '계산 중'
    assert late and all(s[2].get("eta_at") and s[3] for s in late[:-1]), late[:3]
    # stage_progress events still follow the 30 s / 1 %p rule (one per ≥1 %p step here), tts_memory in app.jsonl
    sp = [e for e in _log(ctx, "progress") if e["event_type"] == "stage_progress" and e.get("stage_id") == "S8"]
    assert sp and all(e.get("total_units") == len(spoken) for e in sp)
    mem = [e for e in _log(ctx, "app") if e["event_type"] == "tts_memory"]
    assert mem and all("rss_mb" in (e.get("counts") or {}) for e in mem)
    assert len(mem) < 3 * len(spoken)  # aggregated, not one line per tensor
    # each audio row records the measured wall time → the settings screen shows a measured RTF only
    sp_rows = S8.measured_speed(ctx)
    assert sp_rows and sp_rows[0]["segments"] >= len(spoken) and sp_rows[0]["rtf"] > 0
    # stage done → activity cleared; worker heartbeat carries RSS
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["stage"] in ("S9",) or j["state"] == "completed", j
    assert j["activity"] is None


def test_heartbeat_has_activity_and_memory(ctx, engine, fake_groq):
    b, ed = _at_s8(ctx, engine, fake_groq)
    engine.run_once()  # first S8 step: model load + first segment
    w = ctx.db.one("SELECT * FROM worker_status WHERE worker_id=?", (engine.worker_id,))
    info = jload(w["info"], {})
    assert info["activity"]["stage"] == "S8" and info["activity"]["job_id"]
    assert info["activity"]["phase"] in ("synth", "model_loaded", "voice_prompt")
    assert "rss_mb" in info and info["last_activity_at"]
    # the S8 API (job bar, S8 screen) exposes the activity with server-side ages
    from fastapi.testclient import TestClient

    from app.api.main import app
    r = TestClient(app).get(f"/api/editions/{ed['id']}/s8").json()
    a = r["job"]["activity"]
    assert a["phase"] and a["alive_age_s"] is not None and a["total"] == len(_spoken(ctx, ed))
    assert r["tts"]["plan"]["synth"] == len(_spoken(ctx, ed))
    bd = TestClient(app).get(f"/api/books/{b['id']}").json()
    assert bd["current"]["activity"]["phase"] == a["phase"]
    jobs = TestClient(app).get("/api/jobs").json()
    assert any(x.get("activity") for x in jobs) and all("crash_info" not in x for x in jobs)


def test_gpu_keeps_group_batches_and_explicit_batch_size(ctx):
    class T:
        device = "cuda:0"
    assert S8.batch_size(ctx, T()) is None           # GPU: previous behaviour (8 segments, a speaker's pieces at once)
    T.device = "cpu"
    assert S8.batch_size(ctx, T()) == 1
    ctx.settings.tts_batch_size = 4
    T.device = "cuda:0"
    assert S8.batch_size(ctx, T()) == 4


def test_generation_cap_flags_runaway_segment(ctx, engine, fake_groq):
    b, ed = _at_s8(ctx, engine, fake_groq)
    row = _spoken(ctx, ed)[2]
    with ctx.db.tx():  # this sentence makes the fake model "never stop"
        ctx.db.execute("UPDATE localized_segments SET localized_text=? WHERE snapshot_id=? AND localized_segment_id=?",
                       ("끝나지 않는 문장 ∞ 입니다", ed["s5_snapshot_id"], row["localized_segment_id"]))
    t0 = time.monotonic()
    for _ in range(300):
        j = J.job_for(ctx, b["id"], ed["id"])
        if j["stage"] != "S8" or j["state"] == "waiting_review":
            break
        engine.run_once()
    assert time.monotonic() - t0 < 60
    a = ctx.db.one("SELECT * FROM audio_segments WHERE edition_id=? AND localized_segment_id=? ORDER BY created_at DESC",
                   (ed["id"], row["localized_segment_id"]))
    cap = S8.token_cap("끝나지 않는 문장 ∞ 입니다", "ko", ctx.settings.tts_max_tokens_factor)
    assert a["duration_ms"] <= cap / S8.FRAME_HZ * 1000 + 50 and a["duration_ms"] < 60_000  # not ~5 minutes
    assert "length_cap_reached" in jload(a["diagnostics"], {})["issues"] and a["status"] == "flagged"
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["stage"] == "S8" and j["waiting_reason"] == "waiting_audio_review", j
    items = S8.review_items(ctx, ed["id"])
    assert any(it["localized_segment_id"] == row["localized_segment_id"] for it in items)
    assert any(e["event_type"] == "tts_length_cap" for e in _log(ctx, "app"))
    # expected length grows with the text: a long line gets a proportionally larger (but finite) cap
    assert S8.token_cap("가" * 200, "ko", 2.5) > S8.token_cap("가" * 20, "ko", 2.5) > 0


def test_voicedesign_and_base_never_resident_together(ctx, engine, fake_groq):
    b, ed = _at_s8(ctx, engine, fake_groq)
    from tests.conftest import run_until_idle
    run_until_idle(engine)
    loads = FakeQwenModel.alive_at_load
    kinds = {m for m, _ in loads}
    assert any("VoiceDesign" in m for m in kinds) and any("Base" in m for m in kinds), loads
    assert all(alive == [] for _, alive in loads), loads  # the old model was released before the next load


def test_prompt_cache_is_bounded_and_dropped_on_reload(ctx):
    from app.providers.tts.qwen import QwenTTSProvider
    from tests.fakes import FakeQwenRuntime
    ctx.settings.tts_prompt_cache = 2
    rt = FakeQwenRuntime(ctx.settings, ctx.log)
    p = QwenTTSProvider(rt, ctx.settings.qwen_tts_model)
    for i in range(3):
        p.prepare({"id": f"v{i}", "ref_audio_abs": "/nonexistent.wav", "ref_text": "안녕"})
    assert list(p._prompts) == ["v1", "v2"] and p.has_prompt("v2") and not p.has_prompt("v0")
    rt.unload()
    rt.get(ctx.settings.qwen_voice_design_model, "voice_design")  # switch model …
    assert not p.has_prompt("v2")                                 # … prompts of the old Base load are invalid
    p.prepare({"id": "v9", "ref_audio_abs": "/nonexistent.wav", "ref_text": "안녕"})
    assert list(p._prompts) == ["v9"]


def test_low_memory_refuses_cpu_load_before_it_starts(ctx, engine, fake_groq):
    b, ed = _at_s8(ctx, engine, fake_groq)
    ctx.settings.tts_min_free_mb = -1  # estimate from the model id
    rt = engine.p.qwen
    rt.unload()
    rt._caps.clear()
    rt.available_mb = lambda: 2000
    n_loads = len(FakeQwenModel.alive_at_load)
    engine.run_once()
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["state"] == "waiting_resource" and "메모리 부족" in j["detail"] and "0.6B" in j["detail"], j
    assert "7.3GB" in j["detail"] or "GB 필요" in j["detail"]
    assert len(FakeQwenModel.alive_at_load) == n_loads             # from_pretrained never called
    assert j["next_retry_at"] and j["next_retry_at"] - time.time() > 300
    assert any(e["event_type"] == "tts_memory_insufficient" for e in _log(ctx, "app"))
    rt.available_mb = lambda: 64_000                               # memory freed: the retry loads and continues
    with ctx.db.tx():
        ctx.db.update("jobs", {"id": j["id"]}, {"next_retry_at": time.time() - 1})
    engine.run_once()
    assert J.job_for(ctx, b["id"], ed["id"])["state"] == "running"


# ------------------------------------------------------------------ abnormal worker exits
def _dead_row(ctx, role, activity, rss=7012, stopping=False):
    wid = f"{socket.gethostname()}-{role}-{DEAD_PID}-dead"
    info = {"role": role, "pid": DEAD_PID, "rss_mb": rss, "avail_mb": 310, "activity": activity,
            "last_activity_at": utcnow(), **({"stopping": True} if stopping else {})}
    with ctx.db.tx():
        ctx.db.execute("INSERT OR REPLACE INTO worker_status(worker_id,role,heartbeat_at,info) VALUES(?,?,?,?)",
                       (wid, role, utcnow(), jdump(info)))
    return wid


def _tts_engine(ctx, engine):
    return Engine(ctx, role="tts", worker_id=f"{socket.gethostname()}-tts-{os.getpid()}-new{time.time_ns() % 9999}",
                  providers=engine.p)


def test_dead_worker_is_reported_counted_then_segment_skipped(ctx, engine, fake_groq):
    b, ed = _at_s8(ctx, engine, fake_groq)
    engine.run_once()  # S8 draft + first segment done
    j = J.job_for(ctx, b["id"], ed["id"])
    nxt = _spoken(ctx, ed)[1]
    draft = _draft(ctx, ed)
    act = {"job_id": j["id"], "book_id": b["id"], "edition_id": ed["id"], "stage": "S8", "phase": "synth",
           "unit": nxt["localized_segment_id"], "units": [nxt["localized_segment_id"]], "snapshot_id": draft["id"]}
    # 1st death on this segment: errors.jsonl entry with last unit and RSS, counted, job continues
    wid = _dead_row(ctx, "tts", act)
    w = _tts_engine(ctx, engine)
    res = w.detect_previous_exit()
    assert [r["worker_id"] for r in res] == [wid] and res[0]["action"] == "counted"
    err = [e for e in _log(ctx, "errors") if e["event_type"] == "worker_crashed"][-1]
    assert "TTS 워커가 비정상 종료됨(메모리 부족 의심)" in err["message"] and err["rss_mb"] == 7012
    assert err["unit_id"] == nxt["localized_segment_id"] and err["job_id"] == j["id"]
    assert not ctx.db.one("SELECT 1 FROM worker_status WHERE worker_id=?", (wid,))
    ci = jload(J.job_for(ctx, b["id"], ed["id"])["crash_info"], {})
    assert ci["count"] == 1 and ci["unit"] == nxt["localized_segment_id"]
    # 2nd death on the same segment (TTS_CRASH_LIMIT=2): it is skipped, the job goes on with the next one
    _dead_row(ctx, "tts", act)
    res = _tts_engine(ctx, engine).detect_previous_exit()
    assert res[0]["action"] == "skipped"
    st = jload(_draft(ctx, ed)["stats_json"], {})
    assert nxt["localized_segment_id"] in st["failed"]
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["state"] in ("running", "queued"), j
    from tests.conftest import run_until_idle
    run_until_idle(engine)
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["stage"] == "S8" and j["waiting_reason"] == "waiting_audio_review", j
    items = [it for it in S8.review_items(ctx, ed["id"]) if it["status"] == "pending"]
    miss = [it for it in items if it["localized_segment_id"] == nxt["localized_segment_id"]]
    assert miss and miss[0]["audio_segment_id"] is None and "비정상 종료" in miss[0]["reason"]
    assert jload(J.job_for(ctx, b["id"], ed["id"])["crash_info"], {}).get("count") == 0  # streak ended by progress
    with pytest.raises(ValueError):
        S8.accept_audio(ctx, ed["id"], miss[0]["id"])
    # [재생성] gives it another try (e.g. after switching to the 0.6B model)
    S8.regenerate_audio(ctx, ed["id"], nxt["localized_segment_id"])
    for it in items:
        if it["audio_segment_id"]:
            S8.accept_audio(ctx, ed["id"], it["id"])
    run_until_idle(engine)
    assert S8.segment_audio(ctx, ed, nxt, S6.current_voice_map(ctx, ed["id"])) is not None


def test_repeated_death_while_loading_stops_once_no_endless_restart(ctx, engine, fake_groq):
    b, ed = _at_s8(ctx, engine, fake_groq)
    j = J.job_for(ctx, b["id"], ed["id"])
    act = {"job_id": j["id"], "book_id": b["id"], "edition_id": ed["id"], "stage": "S8", "phase": "model_loading",
           "unit": ctx.settings.qwen_tts_model}
    claims = 0
    _dead_row(ctx, "tts", act)  # the first worker died loading the model
    for restart in range(6):  # the container restarts the worker again and again
        w = _tts_engine(ctx, engine)
        w.detect_previous_exit()
        w.recover()
        if J.claim_next(ctx, w.worker_id, "tts", 60):
            claims += 1
            J.release(ctx, j["id"], w.worker_id)
            _dead_row(ctx, "tts", act)  # … and it dies at the same point (the kernel's OOM killer)
    j = J.job_for(ctx, b["id"], ed["id"])
    assert claims == 1, claims  # only the restart before the limit picked the job up again
    assert j["state"] == "waiting_resource" and j["next_retry_at"] > time.time() + 86400 * 300, j
    ci = jload(j["crash_info"], {})
    assert ci["stopped"]
    assert "0.6B" in j["detail"] and "TTS_BATCH_SIZE=1" in j["detail"] and "OOMKilled" in j["detail"]
    notes = ctx.db.all("SELECT * FROM notifications WHERE job_id=? AND kind='warning'", (j["id"],))
    assert len(notes) == 1 and "비정상 종료" in notes[0]["message"], notes
    crashes = [e for e in _log(ctx, "errors") if e["event_type"] == "worker_crashed"]
    assert len(crashes) == 2  # once stopped, nothing loads (and dies) any more
    from app.api.services import control_info, current_view
    assert control_info(ctx, j)["mode"] == "failed"     # ▶ 진행 is enabled for a retry
    assert current_view(ctx, j)["crash_stop"] is True
    # the operator switches to the smaller model and recreates the container → the job retries by itself
    ctx.settings.qwen_tts_model = "Qwen/Qwen3-TTS-12Hz-0.6B-Base"
    _tts_engine(ctx, engine).recover()
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["next_retry_at"] is None
    assert J.claim_next(ctx, "x", "tts", 60)


def test_user_resume_after_crash_stop_and_sigterm_is_not_a_crash(ctx, engine, fake_groq):
    b, ed = _at_s8(ctx, engine, fake_groq)
    j = J.job_for(ctx, b["id"], ed["id"])
    act = {"job_id": j["id"], "book_id": b["id"], "edition_id": ed["id"], "stage": "S8", "phase": "voice_prompt",
           "unit": "narrator", "voice_name": "내레이터"}
    for _ in range(2):
        _dead_row(ctx, "tts", act)
        _tts_engine(ctx, engine).detect_previous_exit()
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["state"] == "waiting_resource" and "음성 복제 준비(인물 내레이터)" in j["detail"]
    J.resume_book(ctx, b["id"])
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["state"] == "queued" and j["crash_info"] is None
    # a worker that was told to stop (SIGTERM) and got killed by the stop timeout is not counted
    _dead_row(ctx, "tts", act, stopping=True)
    n = len([e for e in _log(ctx, "errors") if e["event_type"] == "worker_crashed"])
    _tts_engine(ctx, engine).detect_previous_exit()
    assert len([e for e in _log(ctx, "errors") if e["event_type"] == "worker_crashed"]) == n
    assert any(e["event_type"] == "worker_stop_interrupted" for e in _log(ctx, "app"))
    assert J.job_for(ctx, b["id"], ed["id"])["crash_info"] is None


def test_s6_uses_stored_base_caps_and_unload_logs_rss(ctx, engine, fake_groq):
    b, ed = _at_s8(ctx, engine, fake_groq)
    from tests.conftest import run_until_idle
    run_until_idle(engine)
    ev = [e for e in _log(ctx, "app") if e["event_type"] == "model_unloaded"]
    assert ev and all({"rss_before_mb", "rss_after_mb"} <= set(e["counts"]) for e in ev)
    # a new worker doing S6 (e.g. a gender change re-generation) no longer loads Base just for its language list
    from app.scheduler.engine import Providers
    from tests.fakes import FakeQwenRuntime
    w = Engine(ctx, role="tts", worker_id="w2", providers=Providers(ctx, qwen_runtime=FakeQwenRuntime(ctx.settings, ctx.log)))
    n = len(FakeQwenModel.alive_at_load)
    caps = w._tts_caps_for_s6()
    assert caps.available and caps.languages and caps.model == ctx.settings.qwen_tts_model
    assert len(FakeQwenModel.alive_at_load) == n
    ctx.settings.qwen_tts_model = "Qwen/Qwen3-TTS-12Hz-0.6B-Base"  # another model: stored caps do not apply
    assert w._tts_caps_for_s6().model == "Qwen/Qwen3-TTS-12Hz-0.6B-Base"
    assert len(FakeQwenModel.alive_at_load) == n + 1
