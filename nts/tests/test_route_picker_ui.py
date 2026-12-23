"""Browser check (Node + Playwright) of the TASK-092 '단계별 경로' picker at 1280 / 390 px: [+ 항목] → connection →
only its registered models (those already in the route greyed out), '모델 관리에서 등록' for a connection without
models, the new entry visible at once with '저장하지 않은 변경', and after [경로 저장] the warnings, the connection
card and the worker screen show the new route without a page reload. No source labels. Skipped without Node +
Playwright."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from tests.conftest import GROQ_MODELS, add_conn, set_route
from tests.fakes_nvidia import NV_MODEL, NV_MODEL2
from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok

SCRIPT = Path(__file__).parent / "e2e" / "route_picker_ui.js"


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_route_picker_add_save_and_refresh_ui(ctx, live_server):
    add_conn(ctx, "nvidia", "nvidia", models=[NV_MODEL, NV_MODEL2])
    add_conn(ctx, "nvidia", "nvidia-2", name="NVIDIA 계정 B")          # no model registered
    set_route(ctx, "translation")                                      # empty → '연결 없음' warning
    cfg = {"base": str(live_server.base_url).rstrip("/"), "shots": os.environ.get("ROUTE_UI_SHOTS", "")}
    env = {**os.environ, "ROUTE_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=300, env=env, cwd=str(SCRIPT.parent))
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    a, b = res["checks"]["w1280"], res["checks"]["w390"]
    # 1280: empty translation → add NVIDIA's model
    assert "S4:translation" in a["warn_before"] and "어느 단계에도 안 씀" in a["nv_before"]
    assert "모델 관리에서 등록" in a["nomodel"] and a["model_conn"] == "nvidia-2"
    assert a["choices"] == [{"m": NV_MODEL, "off": False}, {"m": NV_MODEL2, "off": False}], a["choices"]
    assert "새 항목 – 저장 전" in a["after_add"] and "저장하지 않은 변경" in a["after_add"] and a["picked_off"] is True
    assert a["saved"] and "사용 가능" in a["saved"]
    assert "S4:translation" not in a["warn_after"], a["warn_after"]
    assert a["conn_after"] and not a["reloaded"]
    assert a["server"] == [f"nvidia|{NV_MODEL}"]
    assert a["workers"] and "S4 번역" in a["workers"]
    # 390: alignment already has groq 20b (greyed out) → add groq 120b as a same-connection backup
    off = {x["m"]: x["off"] for x in b["choices"]}
    assert off[GROQ_MODELS["alignment"]] is True and off["openai/gpt-oss-120b"] is False, b["choices"]
    assert b["saved"] and "같은 연결 예비 모델" in b["saved"] and not b["reloaded"]
    assert b["server"] == ["groq|openai/gpt-oss-20b", "groq|openai/gpt-oss-120b"]
    assert b["workers"] and "S4 정렬" in b["workers"]
    for c in (a, b):
        assert not c["wide_picker"] and not c["wide"]
        assert not any(t in c["saved"] for t in ("가져옴", ".env", "DB에 저장된 경로"))
    s = ctx.settings
    assert s.text_providers("translation") == ("nvidia",) and s.text_models("alignment", "groq") == [
        "openai/gpt-oss-20b", "openai/gpt-oss-120b"]
