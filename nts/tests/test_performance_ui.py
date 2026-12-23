"""Browser check (Node + Playwright, 1280 / 390 px) of the S3 acting panel (TASK-077): analysed lines with spans,
filter, merge two spans in the editor and save → locked. No JS errors, no horizontal scroll."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from app.processing import performance as P
from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok
from tests.test_performance import book  # noqa: F401  (fixture)

SCRIPT = Path(__file__).parent / "e2e" / "perf_ui.js"


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_perf_panel_ui(ctx, engine, fake_groq, book, live_server):  # noqa: F811
    ctx.settings.live_check_s = 0.3
    cfg = {"base": str(live_server.base_url).rstrip("/"), "book": book["id"], "shots": os.environ.get("PF_UI_SHOTS", "")}
    env = {**os.environ, "PF_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=300, env=env, cwd=str(SCRIPT.parent))
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    c = res["checks"]
    for w in (1280, 390):
        assert c[f"panel_{w}"] and c[f"panel_{w}"]["rows"] >= 3 and 2 in c[f"panel_{w}"]["spans"], c[f"panel_{w}"]
        assert "대화 구역·화자·감정·연기 구간" in c[f"panel_{w}"]["text"] and c[f"wide_{w}"] is False
    assert c["multi"] and c["toast"] and "다시 합성" in c["toast"], c
    assert c["after"] and c["wide_after"] is False
    locked = [x for x in P.current(ctx, book["id"]).values() if x["locked"]]
    assert len(locked) == 1 and len(locked[0]["spans"]) == 1
