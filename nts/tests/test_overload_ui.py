"""Browser check (Node + Playwright) of TASK-080 at 1280 / 390 px: congestion on the NVIDIA text-AI worker card, the S2
line of the job list, overloads per model on the usage panel, the settings screen's model list with recent format
errors and the same-provider backup model check box. No JS errors, no horizontal scroll. Skipped without Node +
Playwright."""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from app.providers import llm_queue as LQ
from app.providers import overload as OV
from tests.conftest import upload
from tests.fakes_nvidia import NV_MODEL, NV_MODEL2, FakeNvidia
from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok
from tests.test_overload import BUSY, _call, _client, _nv

SCRIPT = Path(__file__).parent / "e2e" / "overload_ui.js"


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_overload_ui(ctx, live_server, clock):  # noqa: F811
    s = ctx.settings
    s.live_check_s = 0.3
    _nv(s, models=f"{NV_MODEL},{NV_MODEL2}")
    fake = FakeNvidia()
    c = _client(ctx, fake, clock)
    _call(c, unit_id="ok1")                                    # one good answer (format 0/1 … then 1 overload)
    fake.forced.append((503, BUSY, None))
    with pytest.raises(Exception):
        _call(c, unit_id="u2")
    w = LQ.LLMWorker(ctx, "nvidia", client=object(), name="nv1")
    w.heartbeat()
    book = upload(ctx, "Chapter 1\nHello there.\n", auto_speakers=True)
    with ctx.db.tx():
        ctx.db.execute("UPDATE jobs SET stage='S2', state='queued', wait_scope='overloaded', next_retry_at=?, detail=? "
                       "WHERE book_id=?", (time.time() + 300, "NVIDIA 혼잡(deepseek-v4.1-flash) – 5초 뒤 다시 시도(연속 37번째, 12분째) "
                                           "· Service temporarily overloaded", book["id"]))
    cfg = {"base": str(live_server.base_url).rstrip("/"), "shots": os.environ.get("OVERLOAD_UI_SHOTS", "")}
    env = {**os.environ, "OVERLOAD_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost",
           "no_proxy": "127.0.0.1,localhost"}
    p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=300, env=env, cwd=str(SCRIPT.parent))
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    for width in (1280, 390):
        x = res["checks"][f"w{width}"]
        assert x["card"] and "혼잡(503)" in x["card"] and "연속 과부하 1번" in x["card"] and "5초 간격으로 계속 재시도" in x["card"], x
        assert x["usage"] and NV_MODEL in x["usage"] and "1번" in x["usage"], x["usage"]
        assert x["jobs"] and "NVIDIA 혼잡(deepseek-v4.1-flash) – 다시 시도(연속 37번째, 12분째)" in x["jobs"], x["jobs"]
        assert x["routes"] and "같은 업체 예비 모델 사용" in x["routes"] and "최근 형식 오류 0/1" in x["routes"], x["routes"]
        assert "예비 모델" in x["routes"] and x["fallback"] and x["checked"], x
        assert not x["wide_workers"] and not x["wide_jobs"] and not x["wide_settings"], width
    assert OV.fallback_enabled(ctx.db, s) is False             # 1280 turned it on, 390 off again
