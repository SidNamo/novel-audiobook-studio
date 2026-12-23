"""Browser check (Node + Playwright) of two screen fixes (TASK-069): ① volume sync – changing the volume / mute of one
<audio> on the 캐릭터/목소리 (S6) screen applies to every other player on the page, to players drawn later, and is
remembered after a reload (localStorage); the same helper serves every screen (S8 player); ② the ▲/▼ priority
buttons of 작업 현황 and the S0 volume order sit stacked beside the number, same size, no wrap, at 1280 and 390 px.
Skipped without Node + Playwright."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from tests.test_editions_audio import _source_done
from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok

SCRIPT = Path(__file__).parent / "e2e" / "volume_prio_ui.js"


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_volume_sync_and_priority_arrows(ctx, engine, fake_groq, live_server):
    b = _source_done(ctx, engine, fake_groq)            # S6 voice samples exist (fake local TTS)
    cfg = {"base": str(live_server.base_url).rstrip("/"), "book": b["id"], "shots": os.environ.get("VOL_UI_SHOTS", "")}
    env = {**os.environ, "VOL_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=300, env=env, cwd=str(SCRIPT.parent))
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    v = res["volume"]
    assert v["players"] >= 2, v
    assert all(abs(x - 0.3) < 0.01 for x in v["after_change"]), v          # every player follows the one changed
    assert all(v["after_mute"]), v
    assert not any(v["after_unmute"]), v
    assert abs(v["new_player"] - 0.3) < 0.01, v                               # a player drawn later
    assert all(abs(x - 0.3) < 0.01 for x in v["after_reload"]) and v["stored"], v   # remembered
    assert v["events"] < 50, v                                                # no echo loop
    for w in ("w1280", "w390"):
        for where in ("jobs", "s0"):
            c = res["prio"][w][where]
            assert c and c["n"] >= 1, (w, where, c)
            # ▲ above ▼, same width/height, same left edge; number vertically centred to their left
            assert c["same_size"] and c["stacked"] and c["aligned_x"] and c["num_centered"] and c["num_left"], (w, where, c)
        assert not res["prio"][w]["wide"], w
