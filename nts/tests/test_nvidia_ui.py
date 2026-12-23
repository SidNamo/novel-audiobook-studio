"""Browser check (Node + Playwright) of TASK-079 at 1280 / 390 px: worker-screen on/off switches (text-AI providers
and an nts-worker card, a click applies at once and is stored), the settings screen's NVIDIA card and the per-purpose
provider order with the model picker. No JS errors, no horizontal scroll. Skipped without Node + Playwright."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from app import worker_toggles as WT
from tests.conftest import add_conn, ensure_conn, use_route
from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok
from tests.test_worker_monitor import TOKEN, _from, _post

SCRIPT = Path(__file__).parent / "e2e" / "nvidia_ui.js"


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_nvidia_and_switches_ui(ctx, engine, live_server):
    s = ctx.settings
    s.tts_backend, s.worker_token = "remote", TOKEN
    ensure_conn(ctx, "nvidia", key="nvapi-ui-test-key-0123456789",             # TASK-092: DB connections + route
                models=["z-ai/glm-5.3-flash"])
    add_conn(ctx, "cloudflare", "cloudflare", models=["@cf/openai/gpt-oss-120b"])
    use_route(ctx, "analysis", ("nvidia", "cloudflare", "groq"))
    _post(_from("203.0.113.9"), "hello", {"worker_id": "pc1", "protocol": 2, "status": {"name": "office-pc"}})
    WT.set_enabled(ctx, "tts:pc1", False)
    with ctx.db.tx():
        ctx.db.set_state("nvidia_models_check", {"ok": True, "models": ["deepseek-ai/deepseek-v4.1-flash",
                                                                        "z-ai/glm-5.3-flash"], "checked_at": "x"})
    cfg = {"base": str(live_server.base_url).rstrip("/"), "shots": os.environ.get("NVIDIA_UI_SHOTS", "")}
    env = {**os.environ, "NVIDIA_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=300, env=env, cwd=str(SCRIPT.parent))
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    for w, on in (("w1280", False), ("w390", True)):
        c = res["checks"][w]
        assert "워커 사용 켜기/끄기" in c["switches"] and "NVIDIA" in c["switches"] and "Groq" in c["switches"], c
        assert c["after"], c                                        # the click switched it at once
        sw = {x["key"]: x for x in c["server"]}
        assert sw["llm:nvidia"]["enabled"] is on and sw["llm:nvidia"]["source"] == "ui"
        assert "사용자가 끔" in (c["card"] or "") and "쉬는 중" in c["card"], c["card"]
        assert "NVIDIA" in c["nv"] and "nvap…6789" in c["nv"] and "DB에 저장됨" not in c["nv"] and "RPM 35" in c["nv"], c["nv"]
        assert "S2:analysis" in c["routes"] and "NVIDIA" in c["routes"] and "Cloudflare" in c["routes"], c["routes"]
        assert c["legacy"] == 0
        assert not c["wide_workers"] and not c["wide_settings"], w
    assert "같은 연결 예비 모델" in res["checks"]["w1280"]["saved"]
    assert s.text_models("analysis", "nvidia") == ["deepseek-ai/deepseek-v4.1-flash", "z-ai/glm-5.3-flash"]
    assert "nvapi-ui-test-key" not in json.dumps(res)
