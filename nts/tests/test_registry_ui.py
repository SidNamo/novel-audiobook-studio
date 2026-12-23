"""Browser check (Node + Playwright) of TASK-078 at 1280 / 390 px: the S2 re-run dialog's "인물·임시 엔티티 목록
초기화" checkbox (off by default) with its preview, applying it, and '숨긴 항목 N개 보기' → restore on S3/S2.
JS errors are collected; no horizontal scroll at 390 px. Skipped without Node + Playwright."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from app.processing import registry_reset as RR
from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok
from tests.test_registry_reset import _protected_book

SCRIPT = Path(__file__).parent / "e2e" / "registry_ui.js"


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_registry_reset_ui(ctx, engine, fake_groq, live_server):
    b = _protected_book(ctx, engine, fake_groq)
    to_hide = {a["id"] for a in RR.preview(ctx, b["id"])["archive"]}
    cfg = {"base": str(live_server.base_url).rstrip("/"), "book": b["id"], "shots": os.environ.get("REGISTRY_UI_SHOTS", "")}
    env = {**os.environ, "REGISTRY_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=300, env=env, cwd=str(SCRIPT.parent))
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    for w in ("w1280", "w390"):
        c = res["checks"][w]
        assert c["checkbox_default"] is False, c
        assert "숨길 항목" in c["preview"] and "남길 항목" in c["preview"] and "S6 목소리 후보" in c["preview"], c
        assert c["preview_items"] >= 3, c
        assert c["s3_link"] and "숨긴 항목" in c["s3_link"] and c["hidden_rows"] >= 1, c
        assert c["s2_link"] and "숨긴 항목" in c["s2_link"], c
        assert not c["wide_dialog"] and not c["wide_s3"] and not c["wide_s2"] and not c["wide_hidden"], (w, c)
    c1 = res["checks"]["w1280"]
    assert c1["toast"] and c1["restored"], c1
    hidden = {h["id"] for h in RR.hidden(ctx, b["id"])}
    assert hidden and hidden < to_hide          # applied from the browser, then one entry restored
    assert len(to_hide - hidden) == 1
