"""nts-worker status (TASK-070): the fixed hardware facts (`hw`) go with hello and again only when they change (the
GPU becomes known after the first probe), the changing values (`hw_live`) with every heartbeat; the worker's own
CPU_THREADS is reported; a collector error never breaks the status. (Collectors themselves: nts/tests/test_hwinfo.py.)"""
from __future__ import annotations

import pytest

from nts_worker import hwinfo
from nts_worker.config import Config
from nts_worker.worker import Worker


@pytest.fixture
def w(tmp_path, monkeypatch):
    monkeypatch.setattr(hwinfo, "static", lambda **kw: {"cpu": {"model": "Intel(R) Core(TM) i7-10700 CPU @ 2.90GHz",
                                                               "cores": 8, "threads": 16},
                                                       "os": {"kind": "docker_desktop_wsl2", "vm_memory": True},
                                                       "gpu": {"nvidia": []}})
    c = Config(server_url="http://x", token="t", cpu_threads=8, data_dir=tmp_path / "d")
    wk = Worker(c, logger=lambda *a, **k: None)
    wk.hw_live = type("L", (), {"sample": lambda self: {"cpu_pct": 50.0, "avail_mb": 7000}})()
    yield wk
    wk.release_identity()


def test_hw_with_hello_live_with_every_heartbeat(w):
    st = w._status(hello=True)
    assert st["hw"]["cpu"]["cores"] == 8 and st["hw"]["cpu"]["use_threads"] == 8
    assert st["hw"]["cpu"]["use_threads_set"] == 8 and st["hw_live"]["cpu_pct"] == 50.0
    hb = w._status()
    assert "hw" not in hb and hb["hw_live"]["avail_mb"] == 7000        # unchanged → not sent again
    w.last_probe = {"gpus": [{"index": 0, "name": "RTX 3060", "total_mb": 12288, "free_mb": 9000,
                              "capability": "8.6", "bf16": True}]}
    hb = w._status()                                                     # the GPU became known → sent once
    assert hb["hw"]["gpu"]["nvidia"] == [{"index": 0, "name": "RTX 3060", "total_mb": 12288, "capability": "8.6",
                                          "bf16": True}]
    assert "hw" not in w._status() and "hw" in w._status(hello=True)     # every (re)connect sends it again


def test_collector_error_does_not_break_status(w):
    w.hw_live = type("L", (), {"sample": lambda self: 1 / 0})()
    st = w._status()
    assert st["version"] and "hw_live" not in st and st["hw"]["cpu"]["cores"] == 8
