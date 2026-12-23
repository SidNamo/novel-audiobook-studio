"""Browser check (Node + Playwright) of the '하드웨어·성능' block on the worker screen (TASK-070) at 1280 / 390 px:
the company PC worker (i7-10700 8 cores / 16 threads, Docker Desktop WSL2, VM 15.5 GB '– PC 전체 아님', container limit
10 GB, RAM type/speed not detectable → no line at all (nor '알 수 없음'), no NVIDIA, RTF ≈ 7.6 with its explanation,
seconds per sentence, sentences per hour), a GPU worker (RTX 3060, compute capability, bf16, CUDA, driver,
utilisation), a local worker of this server, unlabelled memory abbreviations gone, no JS errors, no horizontal
scroll. Skipped without Node + Playwright."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from app.storage.db import jdump
from tests.test_hwinfo import _hw_company
from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok
from tests.test_worker_monitor import STATUS, TOKEN, _ago, _book, _from, _post, _queue

SCRIPT = Path(__file__).parent / "e2e" / "worker_hw_ui.js"


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_worker_hw_ui(ctx, engine, live_server, tmp_path):
    s = ctx.settings
    s.tts_backend, s.worker_token = "remote", TOKEN
    _book(ctx)
    a = _from("203.0.113.7")
    hw = _hw_company(tmp_path)
    office = {**STATUS, "name": "office-pc", "device": "cpu", "dtype": "float32", "gpu": None, "gpu_total_mb": None,
              "gpu_free_mb": None, "rss_mb": 4100, "avail_mb": 6100, "total_mb": 15872, "cpu_threads": 8, "rtf": 7.6,
              "model": "Qwen/Qwen3-TTS-12Hz-0.6B-Base", "hw": hw}
    _post(a, "hello", {"worker_id": "office", "protocol": 2, "status": office})
    _post(a, "heartbeat", {"worker_id": "office", "tasks": [], "status": {"hw_live": {
        "cpu_pct": 93.5, "cpu_busy": 14.96, "cpu_scope": "container", "cpu_avail": 16, "load": [7.9, 7.5, 6.0],
        "cpu_mhz": 2904, "avail_mb": 6100, "used_mb": 4140, "limit_mb": 10240, "total_mb": 15872,
        "host_avail_mb": 11000}}})
    gpu_hw = {"cpu": {"model": "AMD Ryzen 7 5800X 8-Core Processor", "cores": 8, "threads": 16, "use_threads": 16,
                      "use_threads_set": 0},
              "os": {"system": "Linux", "kind": "docker", "container": True, "vm_memory": False, "arch": "x86_64"},
              "mem": {"total_mb": 64000}, "ram": {"source": "dmi", "type": "DDR4", "speed_mts": 3200,
                                                  "configured_mts": 3200, "modules": 2, "total_mb": 65536},
              "gpu": {"nvidia": [{"index": 0, "name": "NVIDIA GeForce RTX 3060", "total_mb": 12288,
                                  "capability": "8.6", "bf16": True}], "cuda": "12.8", "driver": "560.94"}}
    _post(a, "hello", {"worker_id": "gpu1", "protocol": 2, "status": {
        **STATUS, "name": "gpu-box", "gpu": "NVIDIA GeForce RTX 3060", "gpu_free_mb": 7000, "rtf": 0.31, "hw": gpu_hw,
        "hw_live": {"cpu_pct": 12.0, "cpu_busy": 1.9, "cpu_scope": "container", "cpu_avail": 16,
                    "gpu": [{"index": 0, "util_pct": 37, "used_mb": 5000, "total_mb": 12288, "temp_c": 61}]}}})
    ids = _queue(ctx, 12)
    with ctx.db.tx():
        for n, tid in enumerate(ids):
            meta = {"lengths": [3 * 24000], "sample_rate": 24000, "wall_ms": 22800}
            ctx.db.execute("UPDATE tts_tasks SET state='done', worker_id='office', done_at=?, result_meta=? WHERE id=?",
                           (_ago(60 + n), jdump(meta), tid))
    engine.heartbeat(engine._worker_info())
    cfg = {"base": str(live_server.base_url).rstrip("/"), "shots": os.environ.get("WORKER_HW_UI_SHOTS", "")}
    env = {**os.environ, "WORKER_HW_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost",
           "no_proxy": "127.0.0.1,localhost"}
    p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=300, env=env, cwd=str(SCRIPT.parent))
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    for wd in ("w1280", "w390"):
        c = res["checks"][wd]
        o = c["office"] or ""
        for want in ("하드웨어·성능", "Intel(R) Core(TM) i7-10700 CPU @ 2.90GHz", "물리 코어 8개", "논리 스레드 16개",
                     "기본 2.9GHz", "8개 (CPU_THREADS=8)", "CPU 사용률", "93.5%", "이 컨테이너",
                     "Docker Desktop 컨테이너 (Windows · WSL2)", "WSL2", "가용 메모리", "6.0GB", "전체 메모리", "15.5GB",
                     "PC 전체 아님", "컨테이너 메모리 상한", "10.0GB", "지금 사용 4.0GB", "워커 사용 메모리 (RSS)", "4.0GB",
                     "NVIDIA GPU 없음", "속도 (RTF)", "7.6", "음성 1초를 만드는 데 걸린 초",
                     "문장당 처리 시간", "22.8초", "최근 12문장 평균", "시간당 처리", "지난 1시간 실제 12문장",
                     "시간당 약 158문장"):
            assert want in o, (wd, want, o)
        assert "RSS 4.0GB" not in o            # the old abbreviated memory line is replaced
        for gone in ("메모리 종류·속도", "알 수 없음", "사용자 입력", "WORKER_HW", "DDR4"):
            assert gone not in o, (wd, gone)   # what cannot be detected is not shown
        g = c["gpu"] or ""
        for want in ("NVIDIA GeForce RTX 3060", "VRAM 전체 12.0GB", "여유 6.8GB", "compute 8.6", "bf16 지원",
                     "사용률 37%", "CUDA 12.8", "드라이버 560.94", "메모리 종류·속도", "DDR4", "자동 – DMI", "모듈 2개",
                     "3200 MT/s", "PC 실제 전체 64.0GB",
                     "CPU_THREADS=0 → 쓸 수 있는 코어 전부", "0.31"):
            assert want in g, (wd, want, g)
        assert "하드웨어·성능" in (c["local"] or "") and "가용 메모리" in c["local"], c["local"]
        assert TOKEN not in c["page"]
        assert not c["wide"], wd
        assert c["label_overflow"] == [], c["label_overflow"]
