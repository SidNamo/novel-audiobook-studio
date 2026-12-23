"""Browser check (Node + Playwright) of the real-time log tab (TASK-081) at 1280 / 390 px – see tests/e2e/log_stream_ui.js.
Skipped without Node + Playwright."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok

SCRIPT = Path(__file__).parent / "e2e" / "log_stream_ui.js"


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_log_stream_ui(ctx, live_server):  # noqa: F811
    ctx.settings.live_check_s = 0.2
    for i in range(700):
        ctx.log.progress("stage_progress", f"old {i} ")
    cfg = {"base": str(live_server.base_url).rstrip("/"), "logs": str(ctx.settings.logs_dir),
           "shots": os.environ.get("LOGSTREAM_UI_SHOTS", "")}
    env = {**os.environ, "LOGSTREAM_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost",
           "no_proxy": "127.0.0.1,localhost"}
    p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=300, env=env, cwd=str(SCRIPT.parent))
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    for width in (1280, 390):
        c = res["checks"][f"w{width}"]
        assert c["initial"] == 500, c                                   # last 500 of 700
        assert "원격 nts-worker" in c["note"], c["note"]
        assert c["status"] and c["live"] and c["after_live"] == 500 and c["old_dropped"], c
        assert c["err"] and "lv-error" in c["err_color"][0] and c["err_color"][1] == "rgb(192, 57, 43)", c["err_color"]
        assert c["no_traceback"], c
        assert c["max200"] == 200 and c["flood"] and c["flood_count"] == 200 and c["max_dom"] == 200, c
        assert c["paused_btn"] and c["paused_hidden"] and c["resumed"] and c["resume_btn"] == "일시정지", c
        assert c["at_bottom"] and c["auto_off"] and c["stayed_up"] and c["auto_on"] and c["back_bottom"], c
        assert "long" in c["long"]["cls"] and "open" in c["long"]["cls"] and c["long"]["before"] <= 240 < c["long"]["after"], c
        assert c["level"] and c["level_live"] and c["level_info_hidden"], c
        assert c["service"] and c["text"], c
        assert c["hidden_status"] and c["hidden_not_rendered"] and c["visible_again"], c
        assert c["visible_count"] == 200 and "away 100" in c["visible_first"], c  # only the last N on return
        assert not c["wide"] and c["stopped"], c
