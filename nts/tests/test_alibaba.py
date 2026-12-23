"""Alibaba Cloud TTS engine next to nts-worker (TASK-072) – against the fake DashScope of tests/fakes_alibaba.py
(voice-enrollment over HTTP, qwen-audio-3.1-tts-plus synthesis over the WebSocket inference protocol).

Covered: S8 clone = the approved reference enrolled once per clip sha256 (the second sentence does not enroll again,
DEPLOYING → OK polled first) and synthesized over WebSocket (PCM frames → 24 kHz float32); caps from the language
list; S6 auto (nts-worker first; the cloud only when no worker could work for REMOTE_NO_WORKER_WAIT_S, with a system
voice of the character's gender + the VoiceDesign instruction, engine recorded on the candidate) and worker / cloud;
full S6 → S9 runs (cloud only; worker S6 + cloud S8); the cloud and a real nts-worker sharing one queue (every row
synthesized once); a cloud worker that dies holding a row (an nts-worker continues it after the lease); modes both /
fallback / only; daily / voice / monthly limits (cloud pauses or skips new voices, the nts-worker takes the row);
429 / InvalidApiKey / Arrearage / network errors; a refused or never-ready reference; a content refusal; unused-voice
cleanup; the settings key check (a free list call); the API-key-only configuration and the missing-key notice;
secrets never in logs / API answers; nothing changes when disabled.
NOT covered: the real Alibaba API (no key in this environment, by rule) – request fields follow the docs / SDK."""
from __future__ import annotations

import hashlib
import json
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.processing import s6_voice as S6
from app.providers.audio.wav import wav_bytes
from app.providers.tts import alibaba as AB
from app.providers.tts.remote import TaskQueue, online_workers, store_remote_caps
from app.scheduler import jobs as J
from app.storage.db import jload
from tests.conftest import run_until_idle
from tests.fakes import FakeQwenModel
from tests.fakes_alibaba import KEY, FakeDashScope, sine
from tests.test_editions_audio import _source_done
from tests.test_remote_tts import TOKEN, _api, _start, _stop, _until, _worker

VD = "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign"
BASEM = "Qwen/Qwen3-TTS-12Hz-1.7B-Base"
PLUS = "qwen-audio-3.1-tts-plus"


@pytest.fixture
def cloud(ctx, monkeypatch):
    monkeypatch.setattr(AB, "READY_POLL_S", 0.01)
    s = ctx.settings
    s.tts_backend, s.worker_token = "remote", TOKEN
    s.remote_no_worker_wait_s, s.remote_task_lease_s, s.remote_worker_timeout_s = 8.0, 30, 30.0
    s.alibaba_tts_enabled, s.alibaba_api_key, s.alibaba_tts_mode = True, KEY, "both"
    yield FakeDashScope()


_CW: list = []


@pytest.fixture(autouse=True)
def _stop_cloud_workers():
    yield
    while _CW:
        cw, ts = _CW.pop()
        cw.stop()
        for t in ts:
            t.join(timeout=10)


def _cw(ctx, fake) -> AB.CloudWorker:
    return AB.CloudWorker(ctx, transport=fake.transport(), ws_connect=fake.ws_connect)


def _run_cw(ctx, fake) -> AB.CloudWorker:
    cw = _cw(ctx, fake)
    ts = cw.start()
    _CW.append((cw, ts))
    return cw


def _design_task(ctx, texts=("안녕하세요, 반갑습니다. 오늘은 날씨가 좋네요.", "두 번째 문장입니다.", "세 번째 문장."),
                 instruct="A male, adult character voice speaking Korean. Calm and low.", seed=11, **extra):
    q = TaskQueue(ctx)
    payload = {"texts": list(texts), "instruct": instruct, "seed": seed, **extra}
    return q.submit("design", VD, "voice_design", payload, key_fields=payload, language="Korean")


def _ref(ctx, name="ref", f0=120.0):
    data = wav_bytes(sine("기준 음성 문장입니다.", 24000, f0), 24000)
    rel = f"refs/{name}.wav"
    sha, _ = ctx.files.atomic_write_bytes(rel, data)
    return rel, sha


def _clone_task(ctx, text, rel, sha, vid="vv_1"):
    q = TaskQueue(ctx)
    ref = {"id": vid, "ref_text": "기준 음성 문장입니다.", "ref_sha256": sha}
    payload = {"texts": [text], "seed": None, "max_new_tokens": 120, "voice": {**ref, "ref_path": rel}}
    key = {"texts": [text], "seed": None, "max_new_tokens": 120, "voice": ref}
    return q.submit("clone", BASEM, "base", payload, key_fields=key, voice_id=vid, language="Korean")


def _row(ctx, tid):
    return ctx.db.one("SELECT * FROM tts_tasks WHERE id=?", (tid,))


def _hello(api, wid="pc"):
    _api(api, "hello", {"worker_id": wid, "protocol": 2, "status": {"name": wid, "phase": "idle"}})


def _log(ctx, kind):
    p = ctx.settings.logs_dir / f"{kind}.jsonl"
    return p.read_text() if p.exists() else ""


# --------------------------------------------------------------------- S8
def test_clone_enrolled_once_then_synthesized_over_websocket(ctx, cloud):
    cw = _cw(ctx, cloud)
    cw._hello()
    rel, sha = _ref(ctx)
    t1 = _clone_task(ctx, "첫 번째 대사입니다.", rel, sha)
    t2 = _clone_task(ctx, "두 번째 대사입니다.", rel, sha)
    assert cw.step() and cw.step()
    for t in (t1, t2):
        row = _row(ctx, t)
        assert row["state"] == "done" and row["worker_id"] == AB.CLOUD_WORKER and row["attempts"] == 1, row
        wavs, sr = TaskQueue(ctx).result(row)
        assert sr == 24000 and len(wavs) == 1 and len(wavs[0]) > 9000 and np.max(np.abs(wavs[0])) > 0.15
        assert jload(row["result_meta"])["device"] == "alibaba-cloud"
    assert cloud.count("enroll") == 1, cloud.calls            # the second sentence reuses the registered voice
    enr = next(c for c in cloud.calls if c["endpoint"] == "enroll")
    assert enr["model"] == "voice-enrollment" and enr["target_model"] == PLUS and enr["language_hints"] == ["ko"]
    assert cloud.count("query") >= 2                          # DEPLOYING → polled until OK before the first use
    syn = [c for c in cloud.calls if c["endpoint"] == "synth"]
    assert len(syn) == 2 and {c["model"] for c in syn} == {PLUS} and syn[0]["voice"] == syn[1]["voice"]
    assert {c["format"] for c in syn} == {"pcm"} and syn[0]["language_hints"] == ["ko"] and not syn[0]["instruction"]
    assert {c["function"] for c in syn} == {"SpeechSynthesizer"} and {c["task_group"] for c in syn} == {"audio"}
    # API key only → the shared international gateway, HTTP and WebSocket
    assert set(cloud.urls) == {"https://dashscope-intl.aliyuncs.com/api/v1/services/audio/tts/customization",
                               "wss://dashscope-intl.aliyuncs.com/api-ws/v1/inference"}
    cv = ctx.db.all("SELECT * FROM cloud_voices")
    assert len(cv) == 1 and cv[0]["ref_sha256"] == sha and cv[0]["state"] == "active" and cv[0]["target_model"] == PLUS
    u = AB.Usage(ctx).today()
    assert u["clones"] == 1 and u["chars"] == len("첫 번째 대사입니다.") + len("두 번째 대사입니다.")
    assert u["cost_usd"] == pytest.approx(u["chars"] / 10000 * 0.30, abs=1e-4)


def test_caps_answered_without_requests(ctx, cloud):
    q = TaskQueue(ctx)
    tid = q.submit("caps", BASEM, "base", {}, key_fields={"probe": 1})
    cw = _cw(ctx, cloud)
    assert cw.step() and _row(ctx, tid)["state"] == "done"
    caps = ctx.db.get_state("remote_qwen_caps")[BASEM]
    assert caps["model_type"] == "base" and "korean" in caps["languages"] and caps["device"] == "alibaba-cloud"
    assert not cloud.calls


# --------------------------------------------------------------------- S6
def test_s6_auto_worker_first_then_cloud_system_voice_with_instruction(ctx, cloud):
    api = TestClient(app)
    cw = _cw(ctx, cloud)
    ctx.settings.remote_no_worker_wait_s = 0
    d_m = _design_task(ctx)
    d_f = _design_task(ctx, texts=("여자 목소리 첫 문장입니다.", "둘.", "셋."),
                       instruct="A female, young adult character voice speaking Korean. Bright.")
    caps_vd = TaskQueue(ctx).submit("caps", VD, "voice_design", {}, key_fields={"probe": 3})
    _hello(api)
    assert cw.claim() is None                                  # auto: an nts-worker is online → S6 is the worker's
    _api(api, "bye", {"worker_id": "pc"})
    assert cw.step() and cw.step() and cw.step()               # nobody else → the cloud does the S6 rows
    assert _row(ctx, caps_vd)["state"] == "done"
    for tid, voice, g in ((d_m, "xunanchuan_v3.1", "male"), (d_f, "longanhuan_v3.1", "female")):
        row = _row(ctx, tid)
        assert row["state"] == "done", row
        m = jload(row["result_meta"])
        assert m["engine"] == "alibaba" and m["system_voice"] == voice and m["system_voice_gender"] == g
        assert len(TaskQueue(ctx).result(row)[0]) == 3
    syn = [c for c in cloud.calls if c["endpoint"] == "synth"]
    assert len(syn) == 6 and all(c["instruction"] and c["instruction"].startswith("A ") for c in syn)
    assert cloud.count("enroll") == 0 and AB.Usage(ctx).today()["clones"] == 0     # no voice created for S6
    # ALIBABA_S6=worker: never; =cloud: even with a worker online
    ctx.settings.alibaba_s6 = "worker"
    t = _design_task(ctx, texts=("다른.", "둘.", "셋."))
    assert cw.claim() is None
    ctx.settings.alibaba_s6 = "cloud"
    _hello(api)
    got = cw.claim()
    assert got and got["id"] == t


def test_full_pipeline_cloud_only_without_any_nts_worker(ctx, engine, fake_groq, cloud):
    ctx.settings.alibaba_tts_mode, ctx.settings.remote_no_worker_wait_s = "only", 0.5
    _run_cw(ctx, cloud)
    _until(lambda: online_workers(ctx), what="cloud online")
    b = _source_done(ctx, engine, fake_groq)
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    cands = ctx.db.all("SELECT * FROM voice_candidates WHERE edition_id=?", (ed["id"],))
    assert cands and all(c["valid"] for c in cands if c["ref_audio_path"]), [c["invalid_reason"] for c in cands]
    eng = [jload(c["quality"]).get("engine") for c in cands if c["ref_audio_path"]]
    assert eng and all(e["engine"] == "alibaba" and e["system_voice"] for e in eng), eng
    assert not S6.approve_all(ctx, ed["id"])["missing"]
    run_until_idle(engine)
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["state"] == "completed", (j["stage"], j["state"], j["detail"])
    audio = ctx.db.all("SELECT diagnostics FROM audio_segments WHERE edition_id=?", (ed["id"],))
    assert audio and all(jload(a["diagnostics"])["device"] == "remote:alibaba-cloud" for a in audio)
    used = {jload(r["payload"])["voice"]["ref_sha256"] for r in ctx.db.all("SELECT payload FROM tts_tasks WHERE kind='clone'")}
    assert used and cloud.count("enroll") == len(used)        # one registration per reference clip, never more
    assert not FakeQwenModel.calls                            # no local / worker model at all


def test_default_s6_on_worker_s8_on_cloud_full_run(ctx, engine, fake_groq, cloud, tmp_path):
    ctx.settings.alibaba_tts_mode = "only"
    w = _worker(tmp_path, "pc")
    t = _start(w)
    _run_cw(ctx, cloud)
    _until(lambda: len(online_workers(ctx)) >= 2, what="both online")
    b = _source_done(ctx, engine, fake_groq)
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    eng = [jload(c["quality"]).get("engine") for c in ctx.db.all("SELECT quality FROM voice_candidates WHERE "
                                                                 "edition_id=? AND ref_audio_path IS NOT NULL", (ed["id"],))]
    assert eng and all(e["engine"] == "nts-worker" for e in eng), eng
    assert not S6.approve_all(ctx, ed["id"])["missing"]
    run_until_idle(engine)
    _stop(w, t)
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["state"] == "completed", (j["stage"], j["state"], j["detail"])
    who: dict = {}
    for r in ctx.db.all("SELECT kind, result_meta FROM tts_tasks WHERE state='done' AND kind IN ('design','clone')"):
        who.setdefault(r["kind"], set()).add(jload(r["result_meta"])["worker_id"])
    assert who["design"] == {w.id} and who["clone"] == {AB.CLOUD_WORKER}, who   # only: S8 on the cloud only
    assert not [c for c in cloud.calls if c["endpoint"] == "synth" and c["instruction"]]


def test_cloud_and_nts_worker_share_one_queue_without_duplicates(ctx, engine, fake_groq, cloud, tmp_path):
    from tests.test_remote_tts import _at_s8_local_voices
    ctx.settings.alibaba_tts_enabled = False                  # S0–S7 with the in-process fake model
    b, ed = _at_s8_local_voices(ctx, engine, fake_groq)
    ctx.settings.tts_backend, ctx.settings.alibaba_tts_enabled = "remote", True
    store_remote_caps(ctx, BASEM, "base", FakeQwenModel.LANGS, "cpu", "x")
    cloud.latency_s = 0.02
    FakeQwenModel.generate_hook = lambda kind: time.sleep(0.02)
    w = _worker(tmp_path, "pc", max_batch=1)
    t = _start(w)
    _run_cw(ctx, cloud)
    run_until_idle(engine)
    _stop(w, t)
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["state"] == "completed", (j["stage"], j["state"], j["detail"])
    by: dict = {}
    for r in ctx.db.all("SELECT * FROM tts_tasks WHERE kind='clone'"):
        assert r["state"] == "done" and r["attempts"] == 1, r
        wid = jload(r["result_meta"])["worker_id"]
        by[wid] = by.get(wid, 0) + 1
    assert by.get(AB.CLOUD_WORKER) and by.get(w.id), by       # both engines worked on the same queue
    assert cloud.count("synth") == by[AB.CLOUD_WORKER]        # every row synthesized exactly once
    assert sum(len(c[1]) for c in FakeQwenModel.calls if c[0] == "clone") == by[w.id]


def test_cloud_dies_holding_a_task_and_an_nts_worker_continues(ctx, cloud, tmp_path):
    ctx.settings.remote_task_lease_s = 1
    rel, sha = _ref(ctx)
    tid = _clone_task(ctx, "끊기기 전에 받은 문장.", rel, sha)
    cw = _cw(ctx, cloud)
    cw._hello()
    got = cw.claim()                                          # claimed … then the container is killed
    assert got and got["id"] == tid and _row(ctx, tid)["worker_id"] == AB.CLOUD_WORKER
    w = _worker(tmp_path, "rescue")
    t = _start(w)
    _until(lambda: _row(ctx, tid)["state"] == "done", 20, "worker takes over")
    _stop(w, t)
    row = _row(ctx, tid)
    assert row["attempts"] == 2 and jload(row["result_meta"])["worker_id"] == w.id
    tid2 = _clone_task(ctx, "다른 문장.", rel, sha)          # a restarted cloud worker hands back what it held at once
    assert _cw(ctx, cloud).claim()["id"] == tid2
    _cw(ctx, cloud)._hello()
    assert _row(ctx, tid2)["state"] == "queued"


# ------------------------------------------------------------------- modes
def test_mode_fallback_only_and_both(ctx, cloud):
    api = TestClient(app)
    cw = _cw(ctx, cloud)
    cw._hello()
    rel, sha = _ref(ctx)
    ctx.settings.alibaba_tts_mode = "fallback"
    assert cw.should_take_work()                              # no nts-worker online → cloud works
    _hello(api)
    ctx.settings.alibaba_fallback_after_s = 600
    c = _clone_task(ctx, "대사입니다.", rel, sha)
    d = _design_task(ctx)
    assert not cw.should_take_work() and cw.claim() is None    # worker online, queue fresh → stays for the worker
    ctx.settings.alibaba_fallback_after_s = 0
    assert cw.should_take_work()                              # queue waited too long → cloud helps
    ctx.settings.alibaba_tts_mode = "only"
    r = _api(api, "claim", {"worker_id": "pc", "models": [VD, BASEM], "kinds": ["design", "clone"], "max_batch": 4})
    assert [x["id"] for x in r["tasks"]] == [d]               # only: the worker still gets S6, never S8
    ctx.settings.alibaba_api_key = ""                         # … unless the cloud is paused (here: no key)
    cw.heartbeat()
    r = _api(api, "claim", {"worker_id": "pc", "models": [BASEM], "kinds": ["clone"]})
    assert [x["id"] for x in r["tasks"]] == [c]
    ctx.settings.alibaba_tts_mode, ctx.settings.alibaba_api_key = "both", KEY
    assert cw.should_take_work()


def test_disabled_changes_nothing(ctx):
    s = ctx.settings
    assert not s.alibaba_tts_enabled and s.tts_backend == "local" and not s.remote_tts
    assert not AB.blocks_nts_workers(ctx)
    r = TestClient(app).get("/api/settings").json()
    assert r["alibaba"]["enabled"] is False and r["public"]["alibaba"]["ALIBABA_TTS_ENABLED"] is False
    assert r["alibaba"]["key_missing_notice"] is None and not any("ALIBABA" in w for w in r["warnings"])
    wv = TestClient(app).get("/api/workers").json()
    assert wv["alibaba_enabled"] is False and not [w for w in wv["workers"] if w["kind"] == "cloud"]


def test_only_the_api_key_is_needed_and_a_missing_key_is_shown(tmp_path, env, monkeypatch):
    from app.config import load_settings, settings_warnings
    monkeypatch.setenv("ALIBABA_TTS_ENABLED", "true")
    monkeypatch.setenv("ALIBABA_TTS_MODE", "both")
    monkeypatch.setenv("ALIBABA_API_KEY", "")
    s = load_settings(tmp_path / "d", dotenv=False)
    assert s.remote_tts and not s.alibaba_api_key and not s.provider_errors
    assert (s.alibaba_tts_model, s.alibaba_voice_clone_model, s.alibaba_s6) == (PLUS, "voice-enrollment", "auto")
    assert AB.endpoints(s) == ("https://dashscope-intl.aliyuncs.com/api/v1",
                               "wss://dashscope-intl.aliyuncs.com/api-ws/v1/inference")
    assert any(w.startswith("Alibaba API 키가 비어 있음") for w in settings_warnings(s))
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-alias-123")
    s = load_settings(tmp_path / "d", dotenv=False)
    assert s.alibaba_api_key == "sk-alias-123" and "sk-alias-123" not in repr(s)
    assert "sk-alias-123" not in json.dumps(s.public_dict(), default=str)
    monkeypatch.setenv("ALIBABA_WORKSPACE_ID", "ws123")       # optional: the workspace gateway
    s = load_settings(tmp_path / "d", dotenv=False)
    assert AB.endpoints(s) == ("https://ws123.ap-southeast-1.maas.aliyuncs.com/api/v1",
                               "wss://ws123.ap-southeast-1.maas.aliyuncs.com/api-ws/v1/inference")
    monkeypatch.setenv("ALIBABA_TTS_MODE", "bogus")
    assert load_settings(tmp_path / "d", dotenv=False).provider_errors


def test_missing_key_pauses_cloud_with_a_notice_and_the_worker_goes_on(ctx, cloud, tmp_path):
    ctx.settings.alibaba_api_key = ""
    cw = _cw(ctx, cloud)
    cw._hello()
    rel, sha = _ref(ctx)
    tid = _clone_task(ctx, "대사입니다.", rel, sha)
    assert cw.claim() is None
    info = AB.cloud_status_row(ctx)["info"]
    assert info["phase"] == "waiting_resource" and info["waiting_reason"].startswith("Alibaba API 키가 비어 있음")
    st = TestClient(app).get("/api/settings").json()["alibaba"]
    assert st["key_missing_notice"].startswith("Alibaba API 키가 비어 있음") and st["key_configured"] is False
    w = _worker(tmp_path, "pc")
    t = _start(w)
    _until(lambda: _row(ctx, tid)["state"] == "done", 20, "worker did it")
    _stop(w, t)
    assert not cloud.calls


# ------------------------------------------------------------------ limits
def test_daily_char_limit_pauses_cloud_and_the_worker_takes_the_task(ctx, cloud, tmp_path):
    ctx.settings.alibaba_daily_char_limit = 5
    cw = _cw(ctx, cloud)
    cw._hello()
    rel, sha = _ref(ctx)
    tid = _clone_task(ctx, "다섯 글자를 넘는 문장입니다.", rel, sha)
    assert cw.claim() is None and _row(ctx, tid)["state"] == "queued"
    cw.heartbeat()
    row = AB.cloud_status_row(ctx)
    assert row["info"]["phase"] == "waiting_resource" and "ALIBABA_DAILY_CHAR_LIMIT" in row["info"]["waiting_reason"]
    assert row["info"]["cloud_info"]["pause_code"] == "daily_char_limit"
    w = _worker(tmp_path, "pc")
    t = _start(w)
    _until(lambda: _row(ctx, tid)["state"] == "done", 20, "worker did it")
    _stop(w, t)
    assert jload(_row(ctx, tid)["result_meta"])["worker_id"] == w.id and not cloud.calls
    card = next(x for x in TestClient(app).get("/api/workers").json()["workers"] if x["kind"] == "cloud")
    assert card["cloud"]["pause_code"] == "daily_char_limit" and card["cloud"]["limits"]["daily_chars"] == 5


def test_voice_limit_skips_only_new_voices_and_monthly_cost_limit(ctx, cloud):
    cw = _cw(ctx, cloud)
    rel, sha = _ref(ctx, "a")
    assert _clone_task(ctx, "첫 대사.", rel, sha) and cw.step()          # voice of ref a registered
    ctx.settings.alibaba_daily_voice_limit = 1
    rel2, sha2 = _ref(ctx, "b", f0=215.0)
    new = _clone_task(ctx, "새 목소리가 필요한 대사.", rel2, sha2)
    old = _clone_task(ctx, "이미 등록한 목소리의 대사.", rel, sha)
    got = cw.claim()
    assert got and got["id"] == old                           # the new voice waits, the registered one goes on
    assert cw.paused_reason() is None and _row(ctx, new)["state"] == "queued"
    ctx.settings.alibaba_daily_voice_limit = 0
    ctx.settings.alibaba_monthly_cost_limit_usd = 0.0001
    AB.Usage(ctx).add(chars=100)
    assert AB.Usage(ctx).limit_reason(10, 0)[0] == "monthly_cost_limit"
    assert cw.claim() is None and cw.paused_reason()[0] == "monthly_cost_limit"


# ------------------------------------------------------------------ errors
def test_rate_limit_auth_balance_and_network_errors_release_the_task_and_pause(ctx, cloud):
    cw = _cw(ctx, cloud)
    cw._hello()
    rel, sha = _ref(ctx)
    tid = _clone_task(ctx, "대사입니다.", rel, sha)
    cloud.fail("enroll", 400, "Arrearage")
    assert cw.step()
    row = _row(ctx, tid)
    assert row["state"] == "queued" and row["attempts"] == 0 and row["worker_id"] is None   # no attempt counted
    assert cw.paused_reason()[0] == "Arrearage" and "잔액" in cw.paused_reason()[1]
    assert cw.claim() is None                                  # pausing
    cw._pause_until = 0
    cloud.fail("synth", 429, "Throttling.RateQuota")          # WebSocket task-failed
    assert cw.step()
    pr = cw.paused_reason()
    assert pr[0] == "Throttling.RateQuota" and "429" in pr[1] and 10 < cw._pause_until - time.time() <= 21
    cw._pause_until = 0
    cloud.ws_refuse.append(401)                               # handshake refused
    assert cw.step()
    assert cw.paused_reason()[0] == "http_401" and "ALIBABA_API_KEY" in cw.paused_reason()[1]
    assert cw._pause_until - time.time() > 600
    cw._pause_until = 0

    def down(*a, **k):
        raise OSError("connection refused")
    cw.client._ws_connect = down
    assert cw.step()
    assert cw.paused_reason()[0] == "ws_connect_error"
    cw.client._ws_connect, cw._pause_until = cloud.ws_connect, 0
    assert cw.step() and _row(ctx, tid)["state"] == "done"     # recovered: the same row, done once
    assert cloud.count("enroll") == 2                          # the refused first attempt + the successful one
    cw.heartbeat()
    assert AB.cloud_status_row(ctx)["info"]["last_error"]["code"] == "ws_connect_error"


def test_refused_or_never_ready_reference_goes_to_the_worker(ctx, cloud):
    api = TestClient(app)
    _hello(api)
    cw = _cw(ctx, cloud)
    rel, sha = _ref(ctx, "short")
    t1 = _clone_task(ctx, "첫 대사.", rel, sha)
    cloud.fail("enroll", 400, "InvalidParameter.AudioDuration")
    assert cw.step()
    assert _row(ctx, t1)["state"] == "queued"
    assert ctx.db.one("SELECT state FROM cloud_voices WHERE ref_sha256=?", (sha,))["state"] == "unsupported"
    t2 = _clone_task(ctx, "둘째 대사.", rel, sha)
    assert cw.claim() is None                                  # sentences of that voice stay for the worker
    r = _api(api, "claim", {"worker_id": "pc", "models": [BASEM], "kinds": ["clone"], "max_batch": 4})
    assert {x["id"] for x in r["tasks"]} == {t1, t2}
    rel3, sha3 = _ref(ctx, "other", f0=215.0)                 # a voice that never becomes OK: removed again
    t3 = _clone_task(ctx, "셋째 대사.", rel3, sha3)
    cloud.final_status = "UNDEPLOYED"
    assert cw.step()
    assert _row(ctx, t3)["state"] == "queued" and cw._skip.get(t3) == "bad_ref"
    assert not cloud.voices and cloud.deleted


def test_content_refusal_without_a_worker_fails_with_a_clear_code(ctx, cloud):
    ctx.settings.alibaba_tts_mode = "only"
    cw = _cw(ctx, cloud)
    rel, sha = _ref(ctx)
    tid = _clone_task(ctx, "금지된 문장.", rel, sha)
    cloud.fail("synth", 400, "DataInspectionFailed")
    assert cw.step()
    row = _row(ctx, tid)
    assert row["state"] == "failed" and row["error_code"] == "alibaba_content" and "콘텐츠" in row["error"]


def test_enrollment_usage_is_traced(ctx, cloud):
    cloud.enroll_usage = {"count": 1}
    cw = _cw(ctx, cloud)
    rel, sha = _ref(ctx)
    assert _clone_task(ctx, "대사.", rel, sha) and cw.step()
    cw.heartbeat()
    assert '"usage": {"count": 1}' in _log(ctx, "app")
    assert AB.status(ctx)["enroll_usage"] == {"count": 1}
    card = next(x for x in TestClient(app).get("/api/workers").json()["workers"] if x["kind"] == "cloud")
    assert card["cloud"]["enroll_usage"] == {"count": 1}


# ----------------------------------------------------------------- cleanup
def test_cleanup_deletes_voices_no_active_approval_uses(ctx, cloud):
    import datetime as dt
    cw = _cw(ctx, cloud)
    rel, sha = _ref(ctx, "a")
    assert _clone_task(ctx, "대사.", rel, sha) and cw.step()
    rel2, sha2 = _ref(ctx, "b", f0=215.0)
    assert _clone_task(ctx, "대사 둘.", rel2, sha2) and cw.step()
    ctx.db.execute("INSERT INTO voice_versions(id, edition_id, book_id, character_id, candidate_id, version, "
                   "ref_audio_path, ref_text, ref_sha256, model, approved_at, active) VALUES "
                   "('vv_x','e','b','c','vc',1,?,?,?,?,?,1)", (rel2, "t", sha2, BASEM, "2026-01-01"))
    assert cw.cleanup() == 0                                   # still fresh
    assert cw.cleanup(now=dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=4)) == 1
    st = {r["ref_sha256"]: r["state"] for r in ctx.db.all("SELECT * FROM cloud_voices WHERE kind='clone'")}
    assert st == {sha: "deleted", sha2: "active"} and len(cloud.voices) == 1


# ------------------------------------------------------------ key / secrets
def test_key_check_is_free_and_secrets_never_leak(ctx, cloud):
    app.state.alibaba_transport = cloud.transport()
    try:
        api = TestClient(app)
        r = api.post("/api/settings/check-alibaba", headers={"X-NTS-Client": "1"}).json()
        assert r["ok"] and r["state"] == "ok" and r["key_fingerprint"] == hashlib.sha256(KEY.encode()).hexdigest()[:8]
        assert [c["endpoint"] for c in cloud.calls] == ["list"]   # nothing created, nothing synthesized
        ctx.settings.alibaba_api_key = "sk-wrong-key-0000000000"
        r = api.post("/api/settings/check-alibaba", headers={"X-NTS-Client": "1"}).json()
        assert not r["ok"] and r["state"] == "auth"
        ctx.settings.alibaba_api_key = KEY
        cw = _cw(ctx, cloud)
        cw._hello()
        cloud.ws_refuse.append(401)
        rel, sha = _ref(ctx)
        _clone_task(ctx, "대사.", rel, sha)
        cw.step()
        cw.heartbeat()
        texts = [json.dumps(api.get("/api/settings").json()), json.dumps(api.get("/api/workers").json()),
                 _log(ctx, "app"), _log(ctx, "errors"), repr(ctx.settings)]
        assert all(KEY not in t for t in texts)
        assert cloud.auth_headers and set(cloud.auth_headers) <= {f"Bearer {KEY}", "Bearer sk-wrong-key-0000000000"}
        assert KEY in ctx.settings.secret_values()
    finally:
        app.state.alibaba_transport = None


def test_pcm_frames_split_mid_sample_and_language_codes():
    x = (np.arange(10, dtype="<i2") * 1000).tobytes()
    y = AB.pcm16_to_float(x[:7] + x[7:])
    assert len(y) == 10 and abs(y[3] - 3000 / 32768) < 1e-6
    assert AB.lang_code("Korean") == "ko" and AB.lang_code("unknown") is None
    assert AB.resample(np.ones(16000, dtype=np.float32), 16000).shape == (24000,)
