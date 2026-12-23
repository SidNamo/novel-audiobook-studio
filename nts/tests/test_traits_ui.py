"""Browser check (Node + Playwright) of the S3 description-evidence / automatic-assignment UI and the S6 evidence
display, at 1280 and 390 px, with JS errors collected on every screen. Skipped without Node + Playwright."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok
from tests.test_traits_extras import _book

SCRIPT = Path(__file__).parent / "e2e" / "traits_ui.js"


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_traits_and_auto_speaker_ui(ctx, engine, fake_groq, monkeypatch, live_server):
    b = _book(ctx, engine, fake_groq, monkeypatch)
    bid = b["id"]
    routes = ["#/", "#/books", "#/jobs", f"#/book/{bid}", f"#/book/{bid}/voices", f"#/book/{bid}/settings",
              *[f"#/book/{bid}/review/S{i}" for i in range(10)]]
    cfg = {"base": str(live_server.base_url).rstrip("/"), "book": bid, "routes": routes,
           "shots": os.environ.get("TRAITS_UI_SHOTS", "")}
    env = {**os.environ, "TRAITS_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=300, env=env, cwd=str(SCRIPT.parent))
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    for w in ("w1280", "w390"):
        c = res["checks"][w]
        assert c["auto_badge"] and "자동 배정" in c["auto_badge"], c
        assert c["auto_rows"] >= 1 and c["auto_reason"], c
        assert c["trait_rows"] >= 4 and c["has_voice_label"], c
        assert c["basis_rows"] >= 2 and any("걸걸한 목소리로" in x for x in c["chips"]), c
        assert c["has_estimate"] and c["auto_speaker_badge"] and c.get("prompt_reset"), c
    assert res["checks"]["w1280"]["added"], res["checks"]["w1280"]
    assert any(t["quote"] == "UI에서 추가한 낮은 목소리" and t["origin"] == "user"
               for t in ctx.db.all("SELECT * FROM character_traits WHERE book_id=?", (bid,)))
    c = res["checks"]["w390"]
    assert not c["wide_s3"] and not c["wide_voices"] and c["wide_routes"] == [], c
