"""Real-time log view (TASK-081): /api/logs/stream follows the ends of app/progress/errors.jsonl – backlog of the last
N lines, new lines as they are written (by any service – here a second JsonlLogger = another process), resume from
Last-Event-ID without duplicates, one file rotation, several browsers at once, the connection limit with the polling
fallback, filters, and no secrets / tracebacks / extra fields in what is sent."""
from __future__ import annotations

import threading
import time

from fastapi.testclient import TestClient

from app.api import live
from app.api.main import app
from app.logging_jsonl import JsonlLogger, Scrubber
from tests.test_live import _read_events, live_server  # noqa: F401  (fixture)
from tests.conftest import GROQ_KEY

ALLOWED = {"t", "k", "s", "l", "e", "m", "id", "cut"}


def _other(ctx, service: str, **kw) -> JsonlLogger:
    """Another service writing to the same files (worker-groq, the Alibaba cloud worker …)."""
    return JsonlLogger(ctx.settings.logs_dir, service, secrets=ctx.settings.secret_values(),
                       data_dir=ctx.settings.data_dir, echo=False, **kw)


def _msgs(lines):
    return [x["m"] for x in lines]


def test_backlog_merges_three_files_in_time_order_and_filters(ctx):
    w = _other(ctx, "worker-groq")
    ctx.log.app("ev_a", "first")
    time.sleep(0.003)  # timestamps have millisecond resolution
    w.progress("stage_progress", None, percent=12.5, completed_units=3, total_units=24, unit_type="chunks")
    time.sleep(0.003)
    w.error("job_failed", message="boom here", error_code="X")
    time.sleep(0.003)
    ctx.log.app("ev_b", "warned", level="WARNING")
    c = TestClient(app)
    d = c.get("/api/logs/live?n=3").json()
    assert _msgs(d["lines"]) == ["3/24 chunks 12.5%", "boom here", "warned"]  # last 3 over all files, oldest first
    assert [x["k"] for x in d["lines"]] == ["progress", "errors", "app"]
    err = d["lines"][1]
    assert err["l"] == "ERROR" and err["s"] == "worker-groq" and err["id"].startswith("err_")
    assert d["lines"][2]["l"] == "WARN"
    assert set(d["cursor"].split(",")) and live.decode_cursor(d["cursor"])
    assert _msgs(c.get("/api/logs/live?n=50&level=WARN").json()["lines"]) == ["boom here", "warned"]
    assert _msgs(c.get("/api/logs/live?n=50&level=ERROR").json()["lines"]) == ["boom here"]
    assert [x["s"] for x in c.get("/api/logs/live?n=50&service=worker-groq").json()["lines"]] == ["worker-groq"] * 2
    assert _msgs(c.get("/api/logs/live?n=50&q=FIRST").json()["lines"]) == ["first"]
    assert c.get("/api/logs/live").headers["cache-control"] == "no-store"
    # polling continuation: only what was added since the cursor
    cur = c.get("/api/logs/live?n=0").json()["cursor"]
    w.app("later", "after the cursor")
    d2 = c.get(f"/api/logs/live?cursor={cur}").json()
    assert _msgs(d2["lines"]) == ["after the cursor"] and d2["cursor"] != cur
    assert c.get(f"/api/logs/live?cursor={d2['cursor']}").json()["lines"] == []


def test_no_secrets_tracebacks_or_extra_fields(ctx):
    key = GROQ_KEY
    w = _other(ctx, "worker")
    try:
        raise RuntimeError(f"auth failed for {key}")
    except RuntimeError as e:
        w.error("provider_error", e, book_id="b1", api_key=key, prompt="novel text here")
    w.app("req", f"Authorization: Bearer {key} sent to {ctx.settings.data_dir}/books/x", headers={"authorization": key})
    long = "가" * 5000
    w.app("big", long)
    c = TestClient(app)
    d = c.get("/api/logs/live?n=10").json()
    blob = str(d)
    assert key not in blob and "gsk_testkey" not in blob
    assert "Traceback" not in blob and "novel text here" not in blob and str(ctx.settings.data_dir) not in blob
    for x in d["lines"]:
        assert set(x) <= ALLOWED, x
    big = [x for x in d["lines"] if x["e"] == "big"][0]
    assert len(big["m"]) == live.STREAM_MSG_MAX and big["cut"] == 5000
    # a secret that somehow reached the file unmasked is masked again on the way out
    with open(ctx.settings.logs_dir / "app.jsonl", "a", encoding="utf-8") as f:
        f.write('{"timestamp":"2099-01-01T00:00:00.000+00:00","level":"INFO","event_type":"raw","service":"x",'
                f'"message":"leak {key}"}}\n')
    raw = c.get("/api/logs/live?n=1").json()["lines"][0]
    assert raw["e"] == "raw" and key not in raw["m"] and "***" in raw["m"]


def test_follow_survives_one_rotation_and_truncation(ctx):
    scrub = Scrubber([], None)
    f = live.stream_filter()
    w = JsonlLogger(ctx.settings.logs_dir, "worker", max_bytes=4000, backups=5, echo=False)
    w.progress("p", "before")
    _, cur = live.stream_backlog(ctx.settings.logs_dir, 0, f, scrub)
    n = 0
    while not (ctx.settings.logs_dir / "progress.jsonl.1").exists():
        w.progress("p", f"line {n}")
        n += 1
    w.progress("p", "after rotation")
    lines, cur2, skipped, gap = live.stream_follow(ctx.settings.logs_dir, cur, f, scrub)
    assert _msgs(lines) == [f"line {i}" for i in range(n)] + ["after rotation"]  # nothing lost, nothing twice
    assert not skipped and not gap
    # more than one rotation between two checks: the gap is reported (lines only in older backups)
    i = 0
    while not (ctx.settings.logs_dir / "progress.jsonl.3").exists():  # cur2 file is now .2: two rotations
        w.progress("p", f"flood {i}")
        i += 1
    w.progress("p", "last")
    lines, cur3, _, gap = live.stream_follow(ctx.settings.logs_dir, cur2, f, scrub)
    assert gap and lines and lines[-1]["m"] == "last"
    # truncated file (log cleared by hand): start over from its beginning
    (ctx.settings.logs_dir / "progress.jsonl").write_text("")
    w.progress("p", "fresh")
    lines, _, _, _ = live.stream_follow(ctx.settings.logs_dir, cur3, f, scrub)
    assert _msgs(lines) == ["fresh"]


def test_tick_cap_skips_a_flood_but_keeps_the_newest(ctx, monkeypatch):
    monkeypatch.setattr(live, "STREAM_TICK_MAX", 5)
    scrub = Scrubber([], None)
    _, cur = live.stream_backlog(ctx.settings.logs_dir, 0, live.stream_filter(), scrub)
    for i in range(12):
        ctx.log.app("e", f"m{i}")
    lines, _, skipped, _ = live.stream_follow(ctx.settings.logs_dir, cur, live.stream_filter(), scrub)
    assert skipped == 7 and _msgs(lines) == [f"m{i}" for i in range(7, 12)]


def test_sse_stream_new_lines_resume_and_concurrent_clients(ctx, live_server):
    ctx.settings.live_check_s = 0.1
    ctx.settings.live_heartbeat_s = 0.5
    for i in range(5):
        ctx.log.app("old", f"old {i}")
    c = live_server
    w = _other(ctx, "worker-cloudflare")

    def write_later(msgs, delay=0.4):
        def run():
            time.sleep(delay)
            for m in msgs:
                w.app("new", m)
        threading.Thread(target=run, daemon=True).start()

    got_lines = lambda e, cm: sum(len(x.get("data", {}).get("lines", [])) for x in e if x.get("event") == "lines")  # noqa: E731
    with c.stream("GET", "/api/logs/stream?n=2&max_s=10") as r1, c.stream("GET", "/api/logs/stream?n=3&max_s=10") as r2:
        assert r1.status_code == 200 and r1.headers["content-type"].startswith("text/event-stream")
        assert r1.headers["x-accel-buffering"] == "no"
        it1, it2 = r1.iter_lines(), r2.iter_lines()
        ev1, _ = _read_events(it1, lambda e, cm: len(e) >= 1)
        ev2, _ = _read_events(it2, lambda e, cm: len(e) >= 1)
        assert ev1[0]["event"] == "hello" and _msgs(ev1[0]["data"]["lines"]) == ["old 3", "old 4"]
        assert _msgs(ev2[0]["data"]["lines"]) == ["old 2", "old 3", "old 4"]
        assert live.decode_cursor(ev1[0]["id"])
        assert live.LOG_STREAMS.connections == 2
        write_later(["n1", "n2"])
        ev1, _ = _read_events(it1, lambda e, cm: got_lines(e, cm) >= 2)
        ev2, _ = _read_events(it2, lambda e, cm: got_lines(e, cm) >= 2)
        for ev in (ev1, ev2):  # both browsers see the same new lines
            new = [x for e in ev if e.get("event") == "lines" for x in e["data"]["lines"]]
            assert _msgs(new) == ["n1", "n2"] and new[0]["s"] == "worker-cloudflare"
        last_id = [e for e in ev1 if e.get("id")][-1]["id"]
    # the browser reconnects with Last-Event-ID: exactly the lines written meanwhile, no backlog again
    w.app("new", "while away 1")
    w.error("oops", message="while away 2")
    with c.stream("GET", "/api/logs/stream?n=500&max_s=5", headers={"Last-Event-ID": last_id}) as r:
        ev, _ = _read_events(r.iter_lines(), lambda e, cm: len(e) >= 1)
        assert ev[0]["event"] == "hello" and ev[0]["data"]["resumed"] is True
        assert _msgs(ev[0]["data"]["lines"]) == ["while away 1", "while away 2"]
    t0 = time.time()
    while live.LOG_STREAMS.connections and time.time() - t0 < 5:
        time.sleep(0.05)
    assert live.LOG_STREAMS.connections == 0


def test_connection_limit_answers_503_with_polling_fallback(ctx, live_server):
    ctx.settings.live_check_s = 0.1
    ctx.settings.live_max_connections = 1
    c = live_server
    with c.stream("GET", "/api/logs/stream?max_s=5") as r1:
        it = r1.iter_lines()  # keep a reference: a dropped iterator closes the response
        _read_events(it, lambda e, cm: len(e) >= 1)
        r2 = c.get("/api/logs/stream?max_s=1")
        assert r2.status_code == 503 and r2.json()["poll_url"] == "/api/logs/live"
    assert c.get("/api/logs/live?n=5").status_code == 200
