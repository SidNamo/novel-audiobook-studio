"""Browser check (Node + Playwright) of the '확인 필요' card's sort and '신뢰도 X 이상 일괄 저장' (TASK-087) at 390 / 1280 px –
see tests/e2e/bulk_confirm_ui.js."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from tests.test_bulk_confirm import chars2, seed
from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok
from tests.test_pipeline_e2e import drive_source

SCRIPT = Path(__file__).parent / "e2e" / "bulk_confirm_ui.js"


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_bulk_confirm_ui(ctx, engine, fake_groq, live_server):  # noqa: F811
    ctx.settings.live_check_s = 0.3
    b = drive_source(ctx, engine, fake_groq)
    a, z = chars2(ctx, b["id"])
    specs = ([{"speaker": a, "conf": 0.95}] * 30 + [{"speaker": "unknown", "conf": 0.92, "cands": [z]}] * 10 +
             [{"speaker": a, "conf": 0.6}] * 10 + [{"speaker": "unknown", "conf": 0.99, "cands": []}] * 10 +
             [{"speaker": z, "conf": 1.0}] * 5)
    seed(ctx, b, specs)
    cfg = {"base": str(live_server.base_url).rstrip("/"), "book": b["id"], "a": a, "z": z,
           "shots": os.environ.get("REVIEW_UI_SHOTS", "")}
    env = {**os.environ, "BULK_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=400, env=env, cwd=str(SCRIPT.parent))
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    for width in (390, 1280):
        c = res["checks"][f"w{width}"]
        assert c["sort_default"] == "confidence_desc" and c["conf_desc"], c
        assert c["seq_sorted"], c
        assert c["thr_default"] == "0.90" and c["btn"] == f"{c['api_count']}개 저장" and c["api_count"] >= 45, c
        assert c["btn_095"] == f"{c['api_count_095']}개 저장" and c["api_count_095"] < c["api_count"], c
        assert c["thr_remembered"] == "0.95", c
        pv = c["preview"]
        assert pv and "이상" in pv["title"] and "화자별" in pv["spk"] and "신뢰도" in pv["band"] and pv["examples"] >= 1, c
        assert "틀릴 수 있습니다" in pv["warn"] and "제안할 화자가 없는" in pv["excl"], c
        assert c["cancel_closed"], c
        assert not c["wide_preview"] and not c["wide"], c
    c = res["checks"]["w1280"]
    assert c["saved"] and c["after_total"] == c["before_total"] - c["api_count"], c
    assert c["recent"] and f"{c['api_count']}개" in c["recent"], c
    assert c["undo_total"] == c["before_total"] - 1, c   # one segment was saved again by hand after the batch
    assert c["recent_after_undo"] == 0, c
