"""Browser check (Node + Playwright) of the worker screen #/workers (TASK-067) at 1280 / 390 px: a remote GPU worker
card (연결됨, IP, '…째' connection time, GPU, model, current S8 tasks of a book), the queue table, a gone worker
greyed out, the link from the dashboard's 워커 / GPU card, refresh from the live feed when a worker reports (TASK-068;
was a 5-second poll), the connection fields (WebSocket, reconnects, last disconnect, a worker whose WebSocket closed
shown as '끊김 – 연결 끊김' with its held task), no JS errors, no horizontal scroll.
Skipped without Node + Playwright."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok
from tests.test_worker_monitor import NOVEL, STATUS, TOKEN, _ago, _book, _from, _post, _queue

SCRIPT = Path(__file__).parent / "e2e" / "workers_ui.js"


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_workers_ui(ctx, engine, live_server):
    s = ctx.settings
    s.tts_backend, s.worker_token = "remote", TOKEN
    _book(ctx, title="아주아주긴제목의모바일화면줄바꿈확인용소설책제목입니다_그리고더길게")
    a = _from("203.0.113.7")
    _post(a, "hello", {"worker_id": "gpu1", "protocol": 2,
                       "status": {**STATUS, "phase_since": _ago(30), "host": "very-long-hostname-for-phone-width.example.lan"}})
    with ctx.db.tx():
        ctx.db.execute("UPDATE worker_status SET info=json_set(info,'$.hello_at',?) WHERE worker_id='remote:gpu1'",
                       (_ago(12 * 60 + 5),))
    _queue(ctx, 4)
    _post(a, "claim", {"worker_id": "gpu1", "kinds": ["clone"], "models": [s.qwen_tts_model], "max_batch": 3,
                       "loaded_model": s.qwen_tts_model})
    _post(a, "hello", {"worker_id": "old", "protocol": 2, "status": {"name": "laptop"}})
    _post(a, "bye", {"worker_id": "old"})
    # gpu1 is on the WebSocket channel and reconnected twice; "cut" lost its WebSocket a minute ago
    with ctx.db.tx():
        ctx.db.execute("UPDATE worker_status SET info=json_set(info,'$.transport','ws','$.ws_connected',json('true'),"
                       "'$.reconnects',2,'$.disconnected_at',?,'$.disconnect_reason','connection_lost') "
                       "WHERE worker_id='remote:gpu1'", (_ago(300),))
    _post(a, "hello", {"worker_id": "cut", "protocol": 2, "status": {"name": "office-pc"}})
    with ctx.db.tx():
        ctx.db.execute("UPDATE worker_status SET info=json_set(info,'$.transport','ws','$.ws_connected',json('false'),"
                       "'$.disconnected_at',?,'$.disconnect_reason','connection_lost') WHERE worker_id='remote:cut'",
                       (_ago(60),))
    engine.heartbeat(engine._worker_info())
    s.live_check_s = 0.2
    cfg = {"base": str(live_server.base_url).rstrip("/"), "shots": os.environ.get("WORKERS_UI_SHOTS", ""),
           "token": TOKEN}
    env = {**os.environ, "WORKERS_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost",
           "no_proxy": "127.0.0.1,localhost"}
    p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=300, env=env, cwd=str(SCRIPT.parent))
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    for w in ("w1280", "w390"):
        c = res["checks"][w]
        card = c["card"] or ""
        assert c["link"] == "#/workers" and c["nav_active"] == "워커", c
        assert "gpu-box" in card and "연결됨" in card and "203.0.113.7" in card and "12분째" in card, card
        assert "NVIDIA RTX 4090" in card and "Qwen3-TTS-Base" in card and "합성 중" in card, card
        assert "목소리 복제 합성" in card and "S8" in card and "아주아주긴제목" in card, card
        assert c["gone"] and "끊김 – 정상 종료" in c["gone"]["text"] and float(c["gone"]["opacity"]) < 1, c["gone"]
        assert "연결 방식" in card and "WebSocket" in card and "재연결" in card and "2회" in card, card
        assert "마지막 끊김" in card and "5분 전" in card and "연결이 갑자기 끊김" in card, card
        cut = c["cut"] or ""
        assert "끊김 – 연결 끊김" in cut and "1분 전 끊김" in cut, cut
        assert "원격 TTS 대기열" in c["page"] and "대기 1건" in c["page"], c["page"]
        assert NOVEL not in c["page"] and TOKEN not in c["page"]
        assert not c["wide"], w
        assert c["refreshes"] >= 1, c               # a worker heartbeat → live feed → screen refreshed
