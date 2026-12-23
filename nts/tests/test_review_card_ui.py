"""Browser check (Node + Playwright) of the '확인 필요' card (TASK-086) at 390 / 1280 px – see tests/e2e/review_card_ui.js."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from tests.test_failed_chunks import s2_failed_book
from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok
from tests.test_pipeline_e2e import drive_source
from tests.test_review_items import grow_s2

SCRIPT = Path(__file__).parent / "e2e" / "review_card_ui.js"


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_review_card_ui(ctx, engine, fake_groq, live_server):  # noqa: F811
    ctx.settings.live_check_s = 0.3
    fb = s2_failed_book(ctx, engine, fake_groq)
    fake_groq.calls.clear()
    big = drive_source(ctx, engine, fake_groq)
    grow_s2(ctx, big, 400)
    cfg = {"base": str(live_server.base_url).rstrip("/"), "failbook": fb["id"], "big": big["id"],
           "shots": os.environ.get("REVIEW_UI_SHOTS", "")}
    env = {**os.environ, "REVIEW_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=400, env=env, cwd=str(SCRIPT.parent))
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    for width in (390, 1280):
        c = res["checks"][f"w{width}"]
        # placement: stepper card → '확인 필요' → … → registry card
        assert c["order"] and c["order"]["card"] < c["order"]["registry"] and c["order"]["stepper"] < c["order"]["card"], c
        assert c["fail_in_card"] and "분석 청크 1개가 검증에 실패" in c["fail_in_card"], c
        assert "검증 실패 청크 1" in c["fail_kinds"], c
        assert c["kinds"][0].startswith("전체") and any(k.startswith("미상 화자") for k in c["kinds"]) and \
            any(k.startswith("화자 확인 필요") for k in c["kinds"]), c
        assert c["rows"] == 50 and "1~50" in c["pager"], c
        assert c["filtered"]["all_same"] and c["filtered"]["n"] > 0 and c["filtered"]["pressed"] == "true", c
        assert c["row_has"]["reason"] and c["row_has"]["cand"] and c["row_has"]["src"] and c["row_has"]["s3"], c
        assert c["s4_empty"] and "확인할 항목이 없습니다" in c["s4_empty"], c
        assert c["jobs_link"] and c["jobs_link"].endswith("/review/S2/check"), c
        assert c["check_scrolled"] is not None and abs(c["check_scrolled"]) < 120, c
        for k in ("wide_s2", "wide_s3", "wide_jobs"):
            assert not c[k], (k, c)
    c = res["checks"]["w1280"]
    assert c["after_accept"] == c["before_accept"] - 1, c
    assert c["after_save"] == c["before_save"] - 1, c
    assert c["s3_focus"] and "만 보는 중" in c["s3_focus"] and c["s3_target"], c
