"""Browser check (Node + Playwright, 1280 / 390 px) of the '제목·글 정보 읽기' card (TASK-074): defaults selected,
detected book-title line with its evidence, choosing options shows the impact before saving, save → only S8/S9 again;
S8 rows marked '읽기 옵션으로 제외'; S3 points to the card. No JS errors, no horizontal scroll. Skipped without Node +
Playwright."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from app.processing import reading as R
from app.scheduler import jobs as J
from tests.conftest import run_until_idle
from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok
from tests.test_reading_options import book_done

SCRIPT = Path(__file__).parent / "e2e" / "reading_ui.js"


def _run(live_server, b, phase):
    cfg = {"base": str(live_server.base_url).rstrip("/"), "book": b["id"], "phase": phase,
           "shots": os.environ.get("RD_UI_SHOTS", "")}
    env = {**os.environ, "RD_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=300, env=env, cwd=str(SCRIPT.parent))
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    return res["checks"]


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_reading_card_ui(ctx, engine, live_server):
    ctx.settings.live_check_s = 0.3
    b, ed = book_done(ctx, engine)
    c = _run(live_server, b, "edit")
    for w in (1280, 390):
        i = c[f"initial_{w}"]
        assert i and i["checked"] == {"rd-chapter_title": "all", "rd-book_title": "all", "rd-metadata": "keep"}, i
        assert "“청람(靑嵐)”" in i["text"] and "감지 근거: 책 제목과 같음" in i["text"], i["text"]
        assert "현재 설정이 S8/S9에 반영" in i["impact"] and i["save"] is False, i
        assert c[f"wide_{w}"] is False
    pv = c["preview"]
    assert pv and pv["save"] and "저장하면: S8/S9만 다시 진행" in pv["impact"] and "제외 3구간" in pv["impact"], pv
    assert c["wide_preview"] is False
    assert c["toast"] and "S8/S9만 다시 진행" in c["toast"], c["toast"]
    assert c["after_save"] and "반영 대기" in c["after_save"]["impact"], c["after_save"]
    o = R.options(ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],)))
    assert (o["chapter_title"], o["book_title"], o["metadata"]) == ("none", "all", "all")
    assert J.job_for(ctx, b["id"], ed["id"])["stage"] == "S8"
    run_until_idle(engine)
    assert J.job_for(ctx, b["id"], ed["id"])["state"] == "completed"
    c = _run(live_server, b, "s8")
    # S8 shows 50 rows a page (TASK-082/085): the excluded badges on page 1 are the excluded rows among the first 50
    from fastapi.testclient import TestClient
    from app.api.main import app
    first = TestClient(app).get(f"/api/editions/{ed['id']}/s8?offset=0&limit=50").json()["rows"]
    want = sum(1 for x in first if x["reading_excluded"])
    assert want >= 1
    for w in (1280, 390):
        s = c[f"s8_{w}"]
        assert s and s["excluded"] == want and "각 화 시작의 제목: 읽지 않기" in s["card"], s
        assert c[f"s8_wide_{w}"] is False
    assert c["s3"] and c["s3_wide"] is False
