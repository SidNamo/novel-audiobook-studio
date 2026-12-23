"""Browser check of live updates (TASK-058) with a real server, a worker thread and a slowed fake Groq:
S2 rows appear on the S2 screen without reload while S2 runs, unsaved input in a live table is kept while new
rows arrive, and every screen loads without JS errors at 1280/390 px. Skipped without Node + Playwright."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from tests.conftest import upload
from tests.test_live import live_server  # noqa: F401  (fixture)

NODE = shutil.which("node")
SCRIPT = Path(__file__).parent / "e2e" / "live_ui.js"


def _playwright_ok() -> bool:
    if not NODE:
        return False
    return subprocess.run([NODE, "-e", "require('playwright')"], capture_output=True).returncode == 0


def _novel(n: int = 70) -> str:
    names = ["Alice", "Bob", "Carol", "Dave", "Erin", "Frank", "Grace", "Heidi"]
    out = ["Chapter 1: The Long Night", ""]
    for i in range(n):
        a, b = names[i % len(names)], names[(i + 3) % len(names)]
        out.append(f'{a} looked at {b} for a long moment. "We have to leave before dawn, {b}," {a} said.')
        out.append(f'"I know," {b} replied quietly. The wind kept howling over the hill number {i}.')
    return "\n".join(out) + "\n"


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_live_ui_s2_rows_edit_protection_and_no_js_errors(ctx, fake_groq, live_server, tmp_path):
    import httpx
    from app.scheduler.engine import Engine, Providers
    from app.storage.db import jload
    from tests.fakes import FakeQwenRuntime
    ctx.settings.analysis_chunk_chars = 400  # many small S2 chunks
    ctx.settings.live_check_s = 0.3
    slow = fake_groq.handle

    def handle(request):  # ~1 s per Groq analysis call so the browser sees S2 progress
        body = request.content.decode("utf-8", "replace")
        if "You annotate a novel" in body:
            time.sleep(1.0)
        return slow(request)
    engine = Engine(ctx, role="all", worker_id="ui-worker",
                    providers=Providers(ctx, groq_transport=httpx.MockTransport(handle),
                                        qwen_runtime=FakeQwenRuntime(ctx.settings, ctx.log)))
    book = upload(ctx, _novel(), target="ko")
    stop = threading.Event()

    def work():
        while not stop.is_set():
            try:
                if not engine.run_once():
                    time.sleep(0.05)
            except Exception:  # pragma: no cover - surfaced by the assertions below
                time.sleep(0.1)
    th = threading.Thread(target=work, daemon=True)
    th.start()
    try:
        t0 = time.time()
        while time.time() - t0 < 60:  # wait until S2 has written its first rows
            b = ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],))
            if b["s2_draft_id"] and ctx.db.scalar("SELECT COUNT(*) FROM source_annotations WHERE snapshot_id=?",
                                                  (b["s2_draft_id"],)):
                break
            time.sleep(0.2)
        else:
            pytest.fail("S2 did not start")
        bid = book["id"]
        routes = ["#/", "#/books", "#/jobs", "#/logs", "#/settings", f"#/book/{bid}", f"#/book/{bid}/text",
                  f"#/book/{bid}/search", f"#/book/{bid}/voices", f"#/book/{bid}/editions", f"#/book/{bid}/settings",
                  f"#/book/{bid}/usage", f"#/book/{bid}/audio", f"#/book/{bid}/logs",
                  *[f"#/book/{bid}/review/S{i}" for i in range(10)]]
        shots = os.environ.get("LIVE_UI_SHOTS", "")
        signal = tmp_path / "typed.signal"
        cfg = {"base": str(live_server.base_url).rstrip("/"), "book": bid, "routes": routes, "shots": shots,
               "signal": str(signal)}

        def worker_edit():  # once the browser has typed, the "worker" changes every character row
            from app.storage.db import Database
            t1 = time.time()
            while not signal.exists() and time.time() - t1 < 200:
                time.sleep(0.1)
            w = Database(ctx.settings.db_path)
            with w.tx():
                w.execute("UPDATE characters SET description_ko='업데이트된 설명' WHERE book_id=?", (bid,))
            w.close()
        threading.Thread(target=worker_edit, daemon=True).start()
        env = {**os.environ, "LIVE_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
        p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=400, env=env,
                           cwd=str(SCRIPT.parent))
        assert p.returncode == 0, p.stderr[-3000:]
        res = json.loads(p.stdout.strip().splitlines()[-1])
    finally:
        stop.set()
        th.join(30)
    assert not res["errors"], res["errors"][:10]
    s2 = res["checks"]["s2_rows"]
    assert s2["later"] > s2["first"] and s2["same_page"], s2  # new rows without reload
    assert "sse" in s2["live_mode"], s2
    ek = res["checks"]["edit_kept"]
    assert ek.get("other_rows_updated"), ek  # the rest of the table did update live
    assert ek["during"]["value"] == "편집중인이름" and ek["during"]["focused"], ek  # typed text + focus kept
    assert ek["after_blur"]["value"] == "편집중인이름", ek  # unsaved edit still kept after leaving the field
    assert ek["during"]["desc"] != "업데이트된 설명", ek  # the edited row's update waits
    assert res["checks"]["routes_390"]["wide"] == [], res["checks"]["routes_390"]
    stats = jload(ctx.db.one("SELECT stats_json FROM stage_snapshots WHERE book_id=? AND stage='S2' ORDER BY version "
                             "DESC LIMIT 1", (book["id"],))["stats_json"], {})
    assert stats.get("api_chunks", 0) >= 2
