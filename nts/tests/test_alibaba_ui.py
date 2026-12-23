"""Browser check (Node + Playwright) of the Alibaba cloud TTS screens (TASK-072) at 1280 / 390 px: the cloud worker
card on #/workers (mode, today's characters / voices / estimated cost against the limits, remaining, pause reason,
last error code), the dashboard's worker line, the settings card – no API key anywhere, no JS errors, no horizontal
scroll. Skipped without Node + Playwright."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from app.providers.tts import alibaba as AB
from tests.fakes_alibaba import KEY, FakeDashScope
from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok

SCRIPT = Path(__file__).parent / "e2e" / "alibaba_ui.js"


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_alibaba_ui(ctx, engine, live_server):
    s = ctx.settings
    s.tts_backend, s.worker_token = "remote", "test-worker-token-0123456789abcdef"
    s.alibaba_tts_enabled, s.alibaba_api_key, s.alibaba_tts_mode = True, KEY, "both"
    s.alibaba_daily_char_limit = 5000
    fake = FakeDashScope()
    cw = AB.CloudWorker(ctx, transport=fake.transport(), ws_connect=fake.ws_connect)
    cw._hello()
    AB.Usage(ctx).add(chars=4000, clones=2, requests=20)
    fake.fail("enroll", 400, "Arrearage")
    from tests.test_alibaba import _clone_task, _ref
    rel, sha = _ref(ctx)
    _clone_task(ctx, "대사입니다.", rel, sha)
    assert cw.step()
    cw.heartbeat()
    engine.heartbeat(engine._worker_info())
    cfg = {"base": str(live_server.base_url).rstrip("/"), "shots": os.environ.get("ALIBABA_UI_SHOTS", "")}
    env = {**os.environ, "ALIBABA_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost",
           "no_proxy": "127.0.0.1,localhost"}
    p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=300, env=env, cwd=str(SCRIPT.parent))
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    for w in ("w1280", "w390"):
        c = res["checks"][w]
        card = c["card"] or ""
        assert "Alibaba Cloud (클라우드)" in card and "클라우드 TTS (Alibaba Cloud)" in card, card
        assert "both – nts-worker와 함께" in card and "4,000 / 5,000자" in card and "남은 1,000자" in card, card
        assert "오늘 목소리 등록" in card and "2 / 60개" in card and "$0.12" in card, card   # 4000/1e4×0.30
        assert "Arrearage" in card and "잔액" in card, card                    # pause reason + last error code
        assert "클라우드 Alibaba (both)" in (c["header"] or ""), c["header"]
        assert "Alibaba Cloud" in (c["dashboard"] or "")
        st = c["settings"] or ""
        assert "켜짐" in st and "지문 " in st and "Alibaba 연결·키 확인" in st and "$0.3" in st, st
        assert "qwen-audio-3.1-tts-plus" in card and "voice-enrollment" in card and "S6 auto" in card, card
        assert KEY not in card and KEY not in st and KEY not in (c["dashboard"] or "")
        assert not c["workers_wide"] and not c["settings_wide"], w
