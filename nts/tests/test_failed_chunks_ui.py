"""Browser check (Node + Playwright) of TASK-083 at 390 / 1280 px – see tests/e2e/failed_chunks_ui.js."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from app.scheduler import jobs as J
from tests.conftest import run_until_idle
from tests.test_failed_chunks import s2_failed_book
from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok
from tests.test_pipeline_e2e import drive_source

SCRIPT = Path(__file__).parent / "e2e" / "failed_chunks_ui.js"


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_failed_chunks_ui(ctx, engine, fake_groq, live_server):  # noqa: F811
    from app.processing import s3_review as S3
    ctx.settings.live_check_s = 0.3
    b2 = s2_failed_book(ctx, engine, fake_groq)
    fake_groq.calls.clear()  # drive_source checks per-book call counts
    fake_groq.break_placeholders = True
    b4 = drive_source(ctx, engine, fake_groq)
    for it in ctx.db.all("SELECT * FROM source_review_items WHERE status='pending' AND book_id=?", (b4["id"],)):
        S3.set_annotation(ctx, b4["id"], it["segment_id"], {"speaker_id": "narrator"})
    S3.commit_s3(ctx, b4["id"])
    run_until_idle(engine)
    ed = ctx.db.one("SELECT * FROM editions WHERE book_id=?", (b4["id"],))
    assert J.job_for(ctx, b4["id"], ed["id"])["waiting_reason"] == "waiting_translation_review"
    assert J.job_for(ctx, b2["id"])["waiting_reason"] == "waiting_analysis_review"
    cfg = {"base": str(live_server.base_url).rstrip("/"), "s2book": b2["id"], "s4book": b4["id"],
           "shots": os.environ.get("FAILED_UI_SHOTS", "")}
    env = {**os.environ, "FAILED_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=300, env=env, cwd=str(SCRIPT.parent))
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    for width in (390, 1280):
        c = res["checks"][f"w{width}"]
        assert c["s2box"] and "분석 청크 1개가 검증에 실패" in c["s2box"], c
        assert c["s2buttons"] == ["실패한 청크 다시 시도", "미상으로 두고 S3에서 지정"], c
        assert c["s2details"] and "실패한 청크 1개 보기" in c["s2details"], c
        j = c["jobs"]
        assert j and j["retry"] and j["other"] and j["link"] and "할 일:" in j["text"] and "검증 실패" in j["text"], j
        assert c["s4box"] and "번역 청크" in c["s4box"] and c["s4buttons"] == ["실패한 청크 다시 시도", "S5에서 직접 번역"], c
        assert not c["s2wide"] and not c["jobs_wide"] and not c["s4wide"], c
    c = res["checks"]["w1280"]
    assert c["book_hint"] and "실패한 청크 다시 시도" in c["book_hint"], c
    assert c["toast"] and "다시 시도" in c["toast"] and c["box_gone"], c
    assert J.job_for(ctx, b2["id"])["state"] in ("queued", "running")  # resumed
