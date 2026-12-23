"""Browser check (Node + Playwright) of TASK-084 at 1280 / 390 px: the job list's line of an S2 job retrying a
transient text-AI error ('일시 오류(NVIDIA 응답 시간 초과) – 다시 시도(연속 7번째, 23분째)') and the '[▶ 진행]을 누르면 이어서
합니다' hint of a job that failed on a transient error (job list and book page). No JS errors, no horizontal scroll.
Skipped without Node + Playwright."""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from tests.conftest import upload
from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok

SCRIPT = Path(__file__).parent / "e2e" / "transient_ui.js"


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_transient_ui(ctx, live_server):  # noqa: F811
    ctx.settings.live_check_s = 0.3
    waiting = upload(ctx, "Chapter 1\nHello there.\n", auto_speakers=True)
    failed = upload(ctx, "Chapter 1\nGood night.\n", auto_speakers=True)
    with ctx.db.tx():
        ctx.db.execute("UPDATE jobs SET stage='S2', state='queued', wait_scope='transient', next_retry_at=?, detail=? "
                       "WHERE book_id=?", (time.time() + 300, "일시 오류(NVIDIA 응답 시간 초과) – 15초 뒤 다시 시도(연속 7번째, "
                                           "23분째) · NVIDIA network error: ReadTimeout", waiting["id"]))
        ctx.db.execute("UPDATE jobs SET stage='S2', state='failed', detail=? WHERE book_id=?",
                       ("NVIDIA network error: ReadTimeout", failed["id"]))
    cfg = {"base": str(live_server.base_url).rstrip("/"), "failed_book": failed["id"],
           "shots": os.environ.get("TRANSIENT_UI_SHOTS", "")}
    env = {**os.environ, "TRANSIENT_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost",
           "no_proxy": "127.0.0.1,localhost"}
    p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=300, env=env, cwd=str(SCRIPT.parent))
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    for width in (1280, 390):
        x = res["checks"][f"w{width}"]
        assert x["jobs"] and "일시 오류(NVIDIA 응답 시간 초과) – 다시 시도(연속 7번째, 23분째)" in x["jobs"], x["jobs"]
        assert "15초 뒤" not in x["jobs"].split("일시 오류(NVIDIA")[1][:60], x["jobs"]     # seconds are counted down
        assert x["jobs_hint"] and x["book_hint"], x
        assert not x["wide_jobs"] and not x["wide_book"], width
