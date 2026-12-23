"""nts-worker without a server: WORKER_DEVICE choice from free resources, measured speed, .env parsing, the spool,
the persistent worker id and the crash journal. (Server + worker together: nts/tests/test_remote_tts.py.)"""
from __future__ import annotations

import os
import time

import pytest

from nts_worker import config
from nts_worker.config import Config
from nts_worker.device import Perf, choose, model_memory_mb
from nts_worker.spool import Journal, Spool, identity, worker_id
from nts_worker.worker import Worker

BASE = "Qwen/Qwen3-TTS-12Hz-1.7B-Base"           # bf16 ≈ 4266 MB, float32 ≈ 7508 MB (estimate)
SMALL = "Qwen/Qwen3-TTS-12Hz-0.6B-Base"


def cfg(**kw) -> Config:
    return Config(server_url="http://x", token="t", **kw)


def gpu(i=0, free=12000, total=12288, name="RTX 3060", bf16=True, cap="8.6"):
    return {"index": i, "name": name, "free_mb": free, "total_mb": total, "bf16": bf16, "capability": cap}


def probe(ram=32000, gpus=()):
    return {"avail_mb": ram, "total_mb": 64000, "cpu_count": 8, "gpus": list(gpus)}


def test_estimates_match_the_server_formula():
    assert model_memory_mb(BASE, "bfloat16") == int(1.7e9 * 2 / 2**20) + 1024
    assert model_memory_mb(BASE, "float32") == int(1.7e9 * 4 / 2**20) + 1024
    assert model_memory_mb("no-size", "float32") == 0


def test_auto_prefers_the_gpu_with_the_most_free_vram():
    ch = choose("auto", probe(gpus=[gpu(0, free=6000), gpu(1, free=20000, name="RTX 4090", cap="8.9")]), BASE, cfg())
    assert ch.device == "cuda:1" and ch.dtype == "bfloat16" and "RTX 4090" in ch.reason


def test_auto_uses_float16_on_gpus_without_bf16():
    ch = choose("auto", probe(gpus=[gpu(free=12000, name="GTX 1080 Ti", bf16=False, cap="6.1")]), BASE, cfg())
    assert ch.device == "cuda:0" and ch.dtype == "float16"


def test_auto_falls_back_to_cpu_when_the_gpu_is_busy():
    # another program holds most of the VRAM: 3000 MB free − 1024 reserve < 4266 needed
    ch = choose("auto", probe(ram=32000, gpus=[gpu(free=3000)]), BASE, cfg())
    assert ch.device == "cpu" and ch.dtype == "float32" and "여유 VRAM 3000MB" in ch.reason


def test_auto_waits_when_nothing_fits():
    ch = choose("auto", probe(ram=4000, gpus=[gpu(free=2000)]), BASE, cfg())
    assert ch.device is None and not ch.fatal and "RAM 4000MB" in ch.reason
    assert choose("auto", probe(ram=4000), SMALL, cfg()).device is None          # 0.6B fp32 ≈ 3313 + 1024 reserve
    assert choose("auto", probe(ram=5000), SMALL, cfg()).device == "cpu"


def test_auto_takes_the_cpu_when_this_machine_measured_it_faster(tmp_path):
    perf = Perf(tmp_path / "perf.json")
    for _ in range(3):
        perf.add("cuda:0:GT 1030", BASE, 9000, 1000)     # old GPU: RTF 9
        perf.add("cpu", BASE, 3000, 1000)                # CPU: RTF 3
    ch = choose("auto", probe(gpus=[gpu(free=12000, name="GT 1030")]), BASE, cfg(), perf=perf)
    assert ch.device == "cpu" and "RTF" in ch.reason
    assert Perf(tmp_path / "perf.json").rtf("cpu", BASE) == 3.0                 # kept across restarts


def test_auto_avoids_a_gpu_in_cooldown():
    ch = choose("auto", probe(gpus=[gpu()]), BASE, cfg(), cooldown={"cuda:0": time.time() + 60})
    assert ch.device == "cpu" and "메모리 부족" in ch.reason


def test_explicit_gpu_never_falls_back_to_cpu():
    ch = choose("gpu", probe(gpus=[gpu(free=2000)]), BASE, cfg())
    assert ch.device is None and not ch.fatal and "VRAM" in ch.reason
    none = choose("gpu", probe(), BASE, cfg())
    assert none.device is None and none.fatal
    assert choose("cuda:1", probe(gpus=[gpu(0), gpu(1)]), BASE, cfg()).device == "cuda:1"
    assert choose("cuda:3", probe(gpus=[gpu(0)]), BASE, cfg()).fatal


def test_explicit_cpu_checks_ram_and_min_free_override():
    assert choose("cpu", probe(ram=9000, gpus=[gpu()]), BASE, cfg()).device == "cpu"
    assert choose("cpu", probe(ram=6000), BASE, cfg()).device is None
    assert choose("cpu", probe(ram=6000), BASE, cfg(min_free_mb=0)).device == "cpu"      # 0 = no check
    assert choose("cpu", probe(ram=6000), BASE, cfg(min_free_mb=5500)).device is None     # 5500 + 1024 reserve


def test_the_resident_model_counts_as_free_when_it_is_swapped_out():
    # VoiceDesign (1.7B bf16 ≈ 4266 MB) is loaded on the GPU and uses its memory; Base replaces it
    p = probe(gpus=[gpu(free=1500)])
    vd = {"model": "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign", "device": "cuda:0", "dtype": "bfloat16"}
    assert choose("auto", p, BASE, cfg()).device == "cpu"
    assert choose("auto", p, BASE, cfg(), resident=vd).device == "cuda:0"


def test_env_file_parsing_and_device_names(tmp_path, monkeypatch):
    for k in ("NTS_SERVER_URL", "WORKER_TOKEN", "WORKER_DEVICE", "MAX_BATCH", "WORKER_NAME", "DATA_DIR"):
        monkeypatch.delenv(k, raising=False)
    env = tmp_path / ".env"
    env.write_text('NTS_SERVER_URL="http://10.0.0.5:8000/"\nWORKER_TOKEN=abc  # comment\nWORKER_DEVICE=CUDA\n'
                   f"MAX_BATCH=99\nDATA_DIR={tmp_path / 'd'}\n")
    c = config.load(env)
    assert c.server_url == "http://10.0.0.5:8000" and c.token == "abc" and c.device == "gpu" and c.max_batch == 32
    monkeypatch.setenv("WORKER_DEVICE", "tpu")
    assert config.load(env).device == "auto"
    assert any("tpu" in e for e in config.load(env).errors)


def test_spool_worker_id_and_journal(tmp_path):
    sp = Spool(tmp_path / "spool")
    sp.put("tt_1", {"sha256": "x"}, b"\0" * 8)
    (tmp_path / "spool" / "tt_2.json").write_text("{}")             # meta without data = crash mid-write
    assert sp.ids() == ["tt_1"] and sp.load("tt_1")[1] == b"\0" * 8
    sp.drop("tt_1")
    assert sp.ids() == []
    with pytest.raises(ValueError):
        sp.put("../evil", {}, b"")
    a = worker_id(tmp_path / "state")
    assert a == worker_id(tmp_path / "state") and worker_id(tmp_path / "state", "fixed") == "fixed"
    i1, s1, l1 = identity(tmp_path / "ids")
    i2, s2, l2 = identity(tmp_path / "ids")          # a second worker on the same DATA_DIR gets its own slot
    assert (s1, s2) == (0, 1) and i1 != i2
    l1.close()                                        # worker 1 died: its restart takes slot 0 and its id back
    i3, s3, l3 = identity(tmp_path / "ids")
    assert (i3, s3) == (i1, 0)
    l2.close()
    l3.close()
    j = Journal(tmp_path / "state")
    assert j.previous() is None
    j.write({"phase": "model_loading", "device": "cuda:0"})
    assert j.previous()["device"] == "cuda:0"
    j.clear()
    assert j.previous() is None


def test_crash_during_gpu_load_makes_auto_avoid_that_gpu(tmp_path):
    c = cfg(device="auto", data_dir=tmp_path / "d")
    c.ensure_dirs()
    Journal(c.state_dir).write({"phase": "model_loading", "model": BASE, "device": "cuda:0", "pid": os.getpid()})
    w = Worker(c, logger=lambda *a, **k: None)
    w._after_crash(w.journal.previous())
    assert w.cooldown["cuda:0"] > time.time()
    assert choose("auto", probe(gpus=[gpu()]), BASE, c, cooldown=w.cooldown).device == "cpu"
