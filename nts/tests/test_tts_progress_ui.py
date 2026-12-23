"""Browser check (Node + Playwright) of the S8 progress display at 1280 / 390 px (TASK-065): S8 screen panel
(③ 본편 합성 done/total, current sentence + speaker, ticking elapsed time, measured RTF, ETA), the job bar on the
overview, the 작업 현황 row, '응답 없음' pushed live when the worker's alive signal gets old, audio players of the
finished segments, no JS errors, no horizontal scroll. Skipped without Node + Playwright."""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

from app.processing import s6_voice as S6
from app.scheduler import jobs as J
from app.storage.db import Database, jdump, utcnow
from tests.conftest import run_until_idle
from tests.test_editions_audio import _source_done
from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok

SCRIPT = Path(__file__).parent / "e2e" / "tts_progress_ui.js"


def _ago(s: float) -> str:
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=s)).isoformat(timespec="milliseconds")


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_tts_progress_ui(ctx, engine, fake_groq, live_server, tmp_path):
    ctx.settings.live_check_s = 0.3
    b = _source_done(ctx, engine, fake_groq)
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    S6.approve_all(ctx, ed["id"])
    run_until_idle(engine)  # everything synthesized (audio players on the S8 screen)
    j = J.job_for(ctx, b["id"], ed["id"])
    seg = ctx.db.one("SELECT * FROM localized_segments WHERE snapshot_id=? AND spoken=1 ORDER BY sequence LIMIT 1 OFFSET 3",
                     (ed["s5_snapshot_id"],))
    act = {"job_id": j["id"], "stage": "S8", "phase": "synth", "since": _ago(12), "updated_at": _ago(12),
           "alive_at": utcnow(), "total": 120, "done": 41, "synth_total": 100, "synth_done": 21, "reused": 20,
           "audio_ms": 754_000, "rtf": 3.4, "samples": 10, "eta_at": (dt.datetime.now(dt.timezone.utc)
                                                                       + dt.timedelta(minutes=95)).isoformat(),
           "rss_mb": 5120, "avail_mb": 1900, "unit": seg["localized_segment_id"],
           "seg": {"id": seg["localized_segment_id"], "speaker_id": "narrator", "speaker_name": "내레이터",
                   "head": "아주 긴 서술 문장이 이어지고 있습니다 그리고 모바일 화면에서도 줄바꿈이 되어야 합니다 아주아주아주긴단어",
                   "chars": 220, "pieces": 1, "segments": 1, "started_at": _ago(12)}}
    with ctx.db.tx():
        ctx.db.update("jobs", {"id": j["id"]}, {"stage": "S8", "state": "running", "completed_units": 41,
                                                "total_units": 120, "unit_type": "segment", "activity": jdump(act)})
    signal = tmp_path / "stale.signal"

    def go_stale():  # the "worker" stops sending its alive signal (as if it was killed)
        t0 = time.time()
        while not signal.exists() and time.time() - t0 < 200:
            time.sleep(0.1)
        w = Database(ctx.settings.db_path)
        with w.tx():
            w.execute("UPDATE jobs SET activity=? WHERE id=?", (jdump({**act, "alive_at": _ago(600)}), j["id"]))
        w.close()
    threading.Thread(target=go_stale, daemon=True).start()
    cfg = {"base": str(live_server.base_url).rstrip("/"), "book": b["id"], "signal": str(signal),
           "shots": os.environ.get("TTS_UI_SHOTS", "")}
    env = {**os.environ, "TTS_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=300, env=env, cwd=str(SCRIPT.parent))
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    for w in ("w1280", "w390"):
        c = res["checks"][w]
        t = c["s8_panel"] or ""
        assert "③ 본편 합성: 41/120 세그먼트 (34.1%)" in t and "완성된 음성 12:34" in t, (w, t)
        assert "[내레이터]" in t and "아주 긴 서술 문장" in t and "이 세그먼트 경과" in t, (w, t)
        assert "실제 시간의 3.4배" in t and "최근 10개 실측" in t and "남은 시간 약" in t, (w, t)
        assert "새로 합성 21/100 (재사용 20)" in t and "마지막 신호" in t, (w, t)
        assert c["elapsed1"] and c["elapsed2"] and c["elapsed1"] != c["elapsed2"], c   # ticks every second
        assert c["audio_players"] >= 5, c
        assert "본편 합성" in (c["bar"] or "") and c["overview_row"] and "본편 합성" in (c["jobs_row"] or ""), c
        assert not c["wide_s8"] and not c["wide_overview"] and not c["wide_jobs"], (w, c)
    assert "응답 없음" in (res["checks"]["stale"] or "") and "OOMKilled" in res["checks"]["stale"], res["checks"]
