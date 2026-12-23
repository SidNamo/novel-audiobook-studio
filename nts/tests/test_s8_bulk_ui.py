"""Browser check (Node + Playwright, 390 / 1280 px) of the S8 bulk accept button (TASK-073): disabled with the reason
while S8 runs, enabled live when it waits for the review, confirm dialog (dismiss = nothing changes, accept = toast
'N개 승인' + table emptied, S8 re-queued), no JS errors, no horizontal scroll; and no 'VoiceDesign' / 'VoiceClone' in
the visible texts of the overview / S6 / jobs / workers / S8 screens (model IDs excepted). Skipped without Node +
Playwright."""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path

import pytest

from app.processing import s8_tts as S8
from app.scheduler import jobs as J
from app.storage.db import Database
from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok
from tests.test_s8_bulk_accept import MODEL_ID, flagged_book

SCRIPT = Path(__file__).parent / "e2e" / "s8_bulk_ui.js"


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_s8_bulk_accept_ui(ctx, engine, fake_groq, live_server, tmp_path):
    ctx.settings.live_check_s = 0.3
    b, ed, rows = flagged_book(ctx, engine, fake_groq, n=3)
    j = J.job_for(ctx, b["id"], ed["id"])
    with ctx.db.tx():  # as if S8 were still running (e.g. a [재생성] in progress)
        ctx.db.update("jobs", {"id": j["id"]}, {"state": "running", "waiting_reason": None})
    signal = tmp_path / "review.signal"

    def back_to_review():
        t0 = time.time()
        while not signal.exists() and time.time() - t0 < 200:
            time.sleep(0.1)
        w = Database(ctx.settings.db_path)
        with w.tx():
            w.execute("UPDATE jobs SET state='waiting_review', waiting_reason='waiting_audio_review' WHERE id=?", (j["id"],))
        w.close()
    threading.Thread(target=back_to_review, daemon=True).start()
    cfg = {"base": str(live_server.base_url).rstrip("/"), "book": b["id"], "signal": str(signal),
           "shots": os.environ.get("S8B_UI_SHOTS", "")}
    env = {**os.environ, "S8B_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=300, env=env, cwd=str(SCRIPT.parent))
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    c = res["checks"]
    assert c["running"] and c["running"]["disabled"] and c["running"]["text"] == "표시된 구간 모두 승인(3개)", c["running"]
    assert "본편 TTS 진행 중" in c["running"]["row"], c["running"]
    assert c["enabled_live"] and not c["enabled_live"]["disabled"], c
    assert c["dismiss_msg"] == "3개 구간을 '문제 없음 처리'로 승인합니다.", c["dismiss_msg"]
    assert c["rows_after_dismiss"] == 3 and c["btn_after_dismiss"]["text"].endswith("(3개)"), c
    assert c["ready_1280"] and c["rows_before"] == 3, c
    assert c["accept_msg"] and "3개 구간" in c["accept_msg"], c
    assert c["toast"] and "3개 승인" in c["toast"], c
    assert c["rows_after"] == "0" and c["btn_after"] is None, c
    for k in ("wide_running", "wide_390", "wide_1280"):
        assert c[k] is False, (k, c[k])
    # server side: all three accepted, S8 re-queued
    assert not [it for it in S8.review_items(ctx, ed["id"]) if it["status"] == "pending"]
    assert J.job_for(ctx, b["id"], ed["id"])["state"] in ("queued", "running", "completed", "waiting_review")
    # Korean S6 names on screen
    for k, t in res["texts"].items():
        left = re.findall(r".{0,30}Voice(?:Design|Clone).{0,30}", MODEL_ID.sub("", t))
        assert not left, (k, left)
    assert "캐릭터 목소리 설계" in res["texts"]["overview"], res["texts"]["overview"][:2000]
