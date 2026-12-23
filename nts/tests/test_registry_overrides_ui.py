"""Browser check (Node + Playwright) of TASK-089/090 at 390 / 1280 px: the S2 re-run reset box says every entry but
the narrator/system is hidden (user-edited ones included) and the old speaker saves (bulk included) are cleared too
(restorable), with counts and no extra checkbox; applying the reset, and restoring the
batch with its speaker saves from '숨긴 항목 N개 보기'. Skipped without Node + Playwright."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from app.processing import registry_reset as RR
from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok
from tests.test_registry_reset_overrides import _book_with_saves

SCRIPT = Path(__file__).parent / "e2e" / "registry_overrides_ui.js"


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_clear_overrides_ui(ctx, engine, fake_groq, live_server):
    b, _ = _book_with_saves(ctx, engine, fake_groq)
    n = RR.preview(ctx, b["id"])["counts"]
    cfg = {"base": str(live_server.base_url).rstrip("/"), "book": b["id"], "shots": os.environ.get("REGISTRY_UI_SHOTS", "")}
    env = {**os.environ, "REGISTRY_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=300, env=env, cwd=str(SCRIPT.parent))
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    for w in ("w390", "w1280"):
        c = res["checks"][w]
        assert "내레이터·시스템을 뺀 모든 인물을 숨깁니다(직접 고친 인물 포함, 되돌리기 가능)" in c["notice"], c
        assert "예전 화자 저장(일괄 저장 포함)도 함께 지웁니다" in c["notice"], c
        assert c["default"] is False and c["checkboxes"] == 1, c
        assert "S6 목소리 후보" in c["preview"] and "S3에서 직접 정한 화자" in c["preview"], c
        assert "지울 화자 저장 5개" in c["summary"] and "일괄 저장 3개" in c["summary"], c
        assert "직접 고친 인물 4명" in c["user_summary"] and "직접 만든 인물 1명" in c["user_summary"], c
        assert f"목소리 있는 인물 {n['voice']}명" in c["user_summary"] and n["voice"] >= 1, c
        assert not c["wide_dialog"], c
    c = res["checks"]["w1280"]
    assert c["toast"] and "예전 화자 저장 지움" in c["toast"], c
    assert c["ov_line"] and "지운 화자 저장 5개" in c["ov_line"], c
    assert c["batch_button"] and "화자 저장 5" in c["batch_button"], c
    assert c["restored"] and "화자 저장 5개 되살림" in c["restored"], c
    assert ctx.db.scalar("SELECT COUNT(*) FROM source_overrides WHERE book_id=? AND origin='user'", (b["id"],)) == 5
    assert not RR.hidden(ctx, b["id"])
