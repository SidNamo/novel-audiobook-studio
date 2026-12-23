"""Browser check (Node + Playwright) of the gender UI at 1280 / 390 px: S3 성별·연령 column with select, tooltip and
[성별·연령 다시 추정], S6 '성별 확인 필요 N명' summary, filter and per-card choice (which unblocks S6). JS errors are
collected; no horizontal scroll at 390 px. Skipped without Node + Playwright."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from app.api.main import app
from tests.test_gender import _book, _c
from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok

SCRIPT = Path(__file__).parent / "e2e" / "gender_ui.js"


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_gender_ui(ctx, engine, fake_groq, monkeypatch, live_server):
    b = _book(ctx, engine, monkeypatch, {"Alice": "female", "Bob": "male", "alien": "unknown"})
    alien = _c(ctx, b["id"], "alien")
    cfg = {"base": str(live_server.base_url).rstrip("/"), "book": b["id"], "shots": os.environ.get("GENDER_UI_SHOTS", "")}
    env = {**os.environ, "GENDER_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    app.state.groq_transport = fake_groq.transport()
    try:
        p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=300, env=env,
                           cwd=str(SCRIPT.parent))
    finally:
        app.state.groq_transport = None
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    for w in ("w1280", "w390"):
        c = res["checks"][w]
        assert "성별·연령" in c["s3_header"] and c["s3_selects"] >= 6 and c["s3_tip"] >= 3, c
        assert "성별 확인" in c["s6_summary"] and c["s6_cards"] >= 3, c
        assert not c["wide_s3"] and not c["wide_voices"], (w, {k: v for k, v in c.items() if k != "s3_header"})
    c1 = res["checks"]["w1280"]
    assert c1["s3_need"] and c1["toast"], c1
    assert "샘플 보류 1명" in c1["s6_summary"] and c1["s6_blocked_text"] and c1["f0_text"], c1
    assert c1["s6_filtered"] < c1["s6_cards"], c1
    assert c1["picked"], c1
    a = _c(ctx, b["id"], "alien")
    assert a["gender"] == "male" and a["gender_source"] == "user" and alien["gender"] == "unknown"
