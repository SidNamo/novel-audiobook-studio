"""Live change feed (TASK-058): DB change counters/rev via triggers, SSE stream, polling fallback, `since` APIs,
log tail. Worker writes are simulated with a *separate* Database connection (the worker is another process that
shares only the SQLite file)."""
from __future__ import annotations

import json
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from app.api import live
from app.api.main import app
from app.storage.db import Database
from tests.conftest import SAMPLE_EN, upload
from tests.test_pipeline_e2e import drive_source


def _other_process(ctx) -> Database:
    return Database(ctx.settings.db_path)


def _scopes(ctx, cursor):
    return set(live.scopes_since(ctx.db, cursor))


def test_triggers_record_scopes_and_row_rev_from_another_connection(ctx, engine, fake_groq):
    b = drive_source(ctx, engine, fake_groq)
    sid = b["s2_draft_id"] or b["s2_snapshot_id"]
    cur = live.current_cursor(ctx.db)
    assert cur > 0
    rows = ctx.db.all("SELECT segment_id, rev FROM source_annotations WHERE snapshot_id=? ORDER BY rev", (sid,))
    assert rows and all(r["rev"] > 0 for r in rows)
    w = _other_process(ctx)  # "worker" write
    seg = rows[0]["segment_id"]
    with w.tx():
        w.execute("UPDATE source_annotations SET emotion='sad' WHERE snapshot_id=? AND segment_id=?", (sid, seg))
        w.execute("UPDATE jobs SET completed_units=IFNULL(completed_units,0)+1 WHERE book_id=?", (b["id"],))
    w.close()
    assert live.current_cursor(ctx.db) > cur  # web process sees it through the DB
    assert {f"s2:{b['id']}", f"jobs:{b['id']}"} <= _scopes(ctx, cur)
    assert ctx.db.scalar("SELECT rev FROM source_annotations WHERE snapshot_id=? AND segment_id=?", (sid, seg)) > cur
    # a lease/heartbeat-only job update is not a progress change
    cur2 = live.current_cursor(ctx.db)
    ctx.db.execute("UPDATE jobs SET heartbeat_at='x', lease_until=1 WHERE book_id=?", (b["id"],))
    assert live.current_cursor(ctx.db) == cur2
    # notifications / usage scopes
    ctx.db.execute("INSERT INTO notifications(kind,title,created_at,updated_at) VALUES('info','t','x','x')")
    assert "notif" in _scopes(ctx, cur2)


def test_changes_endpoint_polling_fallback(ctx, engine):
    c = TestClient(app)
    d0 = c.get("/api/changes").json()
    assert d0["scopes"] == [] and set(d0["logs"]) == {"app", "progress", "errors"}
    upload(ctx, SAMPLE_EN, target="ko")
    d1 = c.get(f"/api/changes?cursor={d0['cursor']}").json()
    assert d1["cursor"] > d0["cursor"] and any(s.startswith("book:") for s in d1["scopes"])
    assert c.get(f"/api/changes?cursor={d1['cursor']}").json()["scopes"] == []
    assert c.get(f"/api/changes?cursor={d1['cursor'] + 999}").json()["scopes"] == ["*"]  # restored older DB
    assert c.get("/api/changes").headers["cache-control"] == "no-store"


def _read_events(lines, until, timeout=8.0):
    """Parse SSE lines (one shared iterator) until `until(events, comments)` is true."""
    events, comments, cur = [], [], {}
    t0 = time.time()
    for line in lines:
        if line.startswith(":"):
            comments.append(line)
        elif line.startswith("event:"):
            cur["event"] = line[6:].strip()
        elif line.startswith("id:"):
            cur["id"] = line[3:].strip()
        elif line.startswith("data:"):
            cur["data"] = json.loads(line[5:])
        elif line == "" and cur:
            events.append(cur)
            cur = {}
        if until(events, comments) or time.time() - t0 > timeout:
            break
    return events, comments


@pytest.fixture
def live_server(ctx):
    """Real HTTP server (TestClient buffers a streaming body until it ends, so SSE timing needs a socket)."""
    import socket
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    t0 = time.time()
    while not srv.started and time.time() - t0 < 10:
        time.sleep(0.05)
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=10) as c:
        yield c
    srv.should_exit = True
    th.join(10)


def test_sse_stream_headers_hello_change_heartbeat(ctx, engine, live_server):
    ctx.settings.live_check_s = 0.1
    ctx.settings.live_heartbeat_s = 0.3
    c = live_server
    with c.stream("GET", "/api/events?max_s=4") as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        assert r.headers["x-accel-buffering"] == "no" and "no-cache" in r.headers["cache-control"]
        lines = r.iter_lines()
        ev, _ = _read_events(lines, lambda e, cm: len(e) >= 1)
        assert ev[0]["event"] == "hello" and ev[0]["data"]["scopes"] == []
        start = ev[0]["data"]["cursor"]

        def write():  # another process uploads a book while the stream is open
            time.sleep(0.3)
            w = _other_process(ctx)
            with w.tx():
                w.execute("INSERT INTO notifications(kind,title,created_at,updated_at) VALUES('info','x','x','x')")
            w.close()
        threading.Thread(target=write).start()
        ev, cm = _read_events(lines, lambda e, cm: any(x["event"] == "change" for x in e) and cm)
        ch = [x for x in ev if x["event"] == "change"][0]
        assert "notif" in ch["data"]["scopes"] and ch["data"]["cursor"] > start and ch["id"] == str(ch["data"]["cursor"])
        assert cm and cm[0].startswith(": hb")  # heartbeat comment keeps the connection alive
    # reconnect with a cursor (or Last-Event-ID) → hello lists what changed meanwhile
    upload(ctx, SAMPLE_EN, target="ko")
    with c.stream("GET", "/api/events?max_s=1", headers={"Last-Event-ID": str(start)}) as r:
        ev, _ = _read_events(r.iter_lines(), lambda e, cm: len(e) >= 1)
        assert any(s.startswith("book:") for s in ev[0]["data"]["scopes"]) and "notif" in ev[0]["data"]["scopes"]
    t0 = time.time()
    while live.HUB.connections and time.time() - t0 < 5:  # closed tabs free their slot (disconnect detected)
        time.sleep(0.05)
    assert live.HUB.connections == 0


def test_sse_connection_limit_falls_back_to_polling(ctx):
    ctx.settings.live_max_connections = 1
    assert live.HUB.acquire(1)  # one tab already connected
    try:
        r = TestClient(app).get("/api/events?max_s=1")
        assert r.status_code == 503 and r.json()["fallback"] == "poll"
    finally:
        live.HUB.release()


def test_s2_since_returns_only_changed_rows_and_window_keys(ctx, engine, fake_groq):
    b = drive_source(ctx, engine, fake_groq)
    c = TestClient(app)
    full = c.get(f"/api/books/{b['id']}/s2?limit=5").json()
    assert full["keys"] is None and len(full["rows"]) == 5 and full["total"] >= 5 and "characters" in full
    cur = full["cursor"]
    inc = c.get(f"/api/books/{b['id']}/s2?limit=5&since={cur}&chars=0&usage=0").json()
    assert inc["rows"] == [] and inc["keys"] == [r["segment_id"] for r in full["rows"]]
    assert "characters" not in inc and "usage" not in inc  # registry/usage skipped when their scope did not move
    seg = full["rows"][2]["segment_id"]
    sid = full["snapshot_id"]
    w = _other_process(ctx)
    with w.tx():
        w.execute("UPDATE source_annotations SET delivery='shout' WHERE snapshot_id=? AND segment_id=?", (sid, seg))
    w.close()
    inc = c.get(f"/api/books/{b['id']}/s2?limit=5&since={inc['cursor']}&chars=0&usage=0").json()
    assert [r["segment_id"] for r in inc["rows"]] == [seg] and inc["rows"][0]["delivery"] == "shout"
    # GET with since is read-only: nothing moved
    assert c.get(f"/api/changes?cursor={inc['cursor']}").json()["scopes"] == []


def test_s1_s3_s5_since(ctx, engine, fake_groq):
    from app.processing import s3_review as S3
    b = drive_source(ctx, engine, fake_groq)
    c = TestClient(app)
    r3 = c.get(f"/api/books/{b['id']}/s3?status=all").json()
    assert r3["items"], "fixture should leave S3 review items"
    it = r3["items"][0]
    inc = c.get(f"/api/books/{b['id']}/s3?status=all&since={r3['cursor']}&chars=0&extra=0").json()
    assert inc["items"] == [] and inc["keys"] == [x["id"] for x in r3["items"]] and "metadata_blocks" not in inc
    S3.set_annotation(ctx, b["id"], it["segment_id"], {"speaker_id": "narrator", "kind": "narration"})
    inc2 = c.get(f"/api/books/{b['id']}/s3?status=all&since={inc['cursor']}&chars=0&extra=0").json()
    assert it["id"] in [x["id"] for x in inc2["items"]]  # an override (joined table) marks the item changed
    assert all("context" in x for x in inc2["items"])
    r1 = c.get(f"/api/books/{b['id']}/s1?status=").json()
    assert r1["keys"] is None and "cursor" in r1
    assert c.get(f"/api/books/{b['id']}/s1?status=&since={r1['cursor']}").json()["items"] == []


def test_log_tail_reads_only_new_lines_and_follows_rotation(ctx):
    from app.logging_jsonl import JsonlLogger
    lg = JsonlLogger(ctx.settings.logs_dir, "worker", max_bytes=2000, backups=3, echo=False)
    c = TestClient(app)
    lg.progress("stage_started", book_id="b1", stage_id="S2", message="first")
    d = c.get("/api/logs?kind=progress&book_id=b1").json()
    assert d["events"][0]["message"] == "first" and ":" in d["cursor"]
    t = c.get(f"/api/logs/tail?kind=progress&book_id=b1&cursor={d['cursor']}").json()
    assert t["events"] == []
    lg.progress("unit_completed", book_id="b1", stage_id="S2", message="second")
    lg.progress("unit_completed", book_id="other", stage_id="S2", message="other book")
    t2 = c.get(f"/api/logs/tail?kind=progress&book_id=b1&cursor={t['cursor']}").json()
    assert [e["message"] for e in t2["events"]] == ["second"]
    base = ctx.settings.logs_dir / "progress.jsonl"
    ino, i = base.stat().st_ino, 0
    while base.stat().st_ino == ino:  # write until exactly one rotation happened (2000-byte files)
        lg.progress("unit_completed", book_id="b1", stage_id="S2", message=f"m{i}")
        i += 1
    lg.progress("unit_completed", book_id="b1", stage_id="S2", message="after")
    t3 = c.get(f"/api/logs/tail?kind=progress&book_id=b1&cursor={t2['cursor']}").json()
    got = [e["message"] for e in t3["events"]]
    assert got == ["after", *[f"m{k}" for k in range(i - 1, -1, -1)]]  # rotated part + new file, newest first
    assert not t3.get("gap")
    for k in range(60):  # several rotations since the cursor → the client is told to reload
        lg.progress("unit_completed", book_id="b1", stage_id="S2", message=f"z{k}")
    assert c.get(f"/api/logs/tail?kind=progress&book_id=b1&cursor={t3['cursor']}").json()["gap"] is True
