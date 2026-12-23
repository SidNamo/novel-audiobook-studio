"""Browser check (Node + Playwright) of TASK-091 at 1280 / 390 px: settings screen '공급자 연결' / '모델 관리' /
'단계별 경로' (add a second NVIDIA account, register a model, put it first in S2 with ▲ and save) and the worker
screen's card per connection. No JS errors, no horizontal scroll, the typed key never appears in the page (masked
only). Skipped without Node + Playwright."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok

SCRIPT = Path(__file__).parent / "e2e" / "textai_ui.js"
KEY = "nvapi-UI-ACCOUNT-0123456789abcdefSECRET"


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_textai_connections_models_routes_ui(ctx, live_server):
    cfg = {"base": str(live_server.base_url).rstrip("/"), "key": KEY, "shots": os.environ.get("TEXTAI_UI_SHOTS", "")}
    env = {**os.environ, "TEXTAI_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=300, env=env, cwd=str(SCRIPT.parent))
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    for w, cid in (("w1280", "nv-b"), ("w390", "nv-c")):
        c = res["checks"][w]
        assert "공급자 연결" in c["conn"] and "Groq" in c["conn"] and "gsk_…mnop" in c["conn"], c["conn"][:500]
        assert not any(t in c["conn"] for t in ("DB에 저장됨", "가져옴", ".env에만")), c["conn"][:500]
        assert c["added"] and f"계정 {cid}" in c["added"] and "nvap…CRET" in c["added"] and "분당 요청" in c["added"]
        assert c["model"] and "deepseek-ai/deepseek-v4.1-flash" in c["model"]
        assert c["route"] and c["route"][0] == cid, c["route"]
        assert "개 항목" in c["route_text"] and "사용 가능" in c["route_text"], c["route_text"]
        assert c["legacy"] == 0 and ".env" not in c["conn"], c["conn"][:500]
        assert c["workers"] and "텍스트 AI 연결" in c["workers"] and f"계정 {cid}" in c["workers"]
        assert KEY not in c["settings_html"] and KEY not in c["workers_html"]
        assert not c["wide_settings"] and not c["wide_workers"] and not c["form_wide"], w
    s = ctx.settings
    assert s.text_providers("analysis")[0] == "nv-c"
    from app.providers import connections as C
    assert C.get(ctx.db, s, "nv-b").api_key(s) == KEY and C.get(ctx.db, s, "nv-b").value("rpm_limit", s) == 20
