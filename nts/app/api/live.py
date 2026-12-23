"""Live change feed for the web UI (SSE + polling fallback) and incremental log tail.

How changes are detected (works across the API and worker processes, which only share the SQLite file):
  * SQLite triggers (migration v6) bump `change_seq.v` and record the sequence per coarse scope in
    `change_counters` on every progress-relevant write (jobs, S1~S9 result rows, usage, notifications ...).
  * One cached read of `change_seq` per `live_check_s` is shared by all connections (ChangeHub), so the DB cost
    does not grow with the number of open tabs. Only when the number moves does a connection run one indexed
    query `scope WHERE seq > cursor` for itself.
  * JSONL logs are files, so their (inode, size) is watched with stat() on the same cadence.

The stream carries only scope names and numbers – never text, paths or secrets. Clients then call the normal
list endpoints with `since=<cursor>` to fetch just the changed rows. Reading the feed never changes state.
"""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from app.context import get_ctx
from app.logging_jsonl import LOG_KINDS

router = APIRouter()
MAX_SCOPES = 400  # more distinct scopes than this since a cursor → "*" (client refreshes everything it shows)


def current_cursor(db) -> int:
    try:
        return int(db.scalar("SELECT v FROM change_seq WHERE id=1") or 0)
    except Exception:  # pre-v6 DB (should not happen: migrations run at start-up)
        return 0


def scopes_since(db, cursor: int) -> list[str]:
    rows = db.all("SELECT scope FROM change_counters WHERE seq>? ORDER BY seq LIMIT ?", (int(cursor), MAX_SCOPES + 1))
    if len(rows) > MAX_SCOPES:
        return ["*"]
    return [r["scope"] for r in rows]


def log_signature(logs_dir: Path) -> dict[str, str]:
    out = {}
    for k in LOG_KINDS:
        try:
            st = os.stat(Path(logs_dir) / f"{k}.jsonl")
            out[k] = f"{st.st_ino}:{st.st_size}"
        except OSError:
            out[k] = "0:0"
    return out


class ChangeHub:
    """Process-wide cache of (cursor, log signature), refreshed at most every `max_age` seconds."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._at = 0.0
        self._state: tuple[int, dict] = (0, {})
        self.connections = 0

    def state(self, max_age: float) -> tuple[int, dict]:
        with self._lock:
            now = time.monotonic()
            if now - self._at >= max_age:
                c = get_ctx()
                self._state = (current_cursor(c.db), log_signature(c.settings.logs_dir))
                self._at = now
            return self._state

    def acquire(self, limit: int) -> bool:
        with self._lock:
            if self.connections >= limit:
                return False
            self.connections += 1
            return True

    def release(self) -> None:
        with self._lock:
            self.connections = max(0, self.connections - 1)


HUB = ChangeHub()


def _changed_logs(old: dict, new: dict) -> list[str]:
    return [f"logs:{k}" for k in LOG_KINDS if old.get(k) != new.get(k)]


def _sse(event: str, data: dict, eid: int | str | None = None) -> bytes:
    head = f"id: {eid}\n" if eid is not None else ""
    return f"{head}event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()


SSE_HEADERS = {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no", "Connection": "keep-alive"}


@router.get("/api/events")
async def events(request: Request, cursor: int | None = None, max_s: float = 300.0):
    """Server-sent change notifications. `cursor` (or the Last-Event-ID header on browser auto-reconnect) makes the
    first message list every scope changed since then, so a reconnecting tab catches up. The stream ends after
    `max_s` seconds (≤ 1 h); EventSource reconnects by itself and continues from the last id."""
    c = get_ctx()
    s = c.settings
    if not HUB.acquire(s.live_max_connections):
        return JSONResponse({"error": "too many live connections", "fallback": "poll", "poll_url": "/api/changes"},
                            status_code=503, headers={"Retry-After": "30"})
    last_id = request.headers.get("last-event-id")
    if cursor is None and last_id and last_id.isdigit():
        cursor = int(last_id)
    max_s = min(max(1.0, max_s), 3600.0)

    async def gen():
        try:
            cur, logs = await asyncio.to_thread(HUB.state, 0.0)
            scopes = await asyncio.to_thread(scopes_since, c.db, cursor) if cursor is not None and cursor < cur else []
            yield f"retry: 3000\n".encode() + _sse("hello", {"cursor": cur, "scopes": scopes, "logs": logs}, cur)
            started = last_beat = time.monotonic()
            while True:
                await asyncio.sleep(s.live_check_s)
                if await request.is_disconnected():
                    return
                now = time.monotonic()
                if now - started > max_s:
                    return
                ncur, nlogs = await asyncio.to_thread(HUB.state, s.live_check_s * 0.9)
                changed = await asyncio.to_thread(scopes_since, c.db, cur) if ncur > cur else []
                changed += _changed_logs(logs, nlogs)
                if ncur < cur:  # DB restored from a backup: counters went back → refresh everything
                    changed = ["*"]
                if changed:
                    cur, logs = ncur, nlogs
                    last_beat = now
                    yield _sse("change", {"cursor": cur, "scopes": changed}, cur)
                elif now - last_beat >= s.live_heartbeat_s:
                    last_beat = now
                    yield b": hb\n\n"
        finally:
            HUB.release()

    return StreamingResponse(gen(), media_type="text/event-stream", headers=SSE_HEADERS)


@router.get("/api/changes")
def changes(cursor: int | None = None):
    """Polling fallback with the same payload as one SSE message (cheap: one indexed read)."""
    c = get_ctx()
    cur = current_cursor(c.db)
    if cursor is None or cursor == cur:
        scopes: list[str] = []
    elif cursor > cur:  # DB restored from an older backup
        scopes = ["*"]
    else:
        scopes = scopes_since(c.db, cursor)
    return JSONResponse({"cursor": cur, "scopes": scopes, "logs": log_signature(c.settings.logs_dir)},
                        headers={"Cache-Control": "no-store"})


# ----------------------------------------------------------------- log tail
TAIL_MAX_BYTES = 2 * 1024 * 1024


def _match(rec: dict, line: str, filt: dict) -> bool:
    q = filt.get("q")
    for k, v in filt.items():
        if k in ("q", "date_from", "date_to") or v in (None, ""):
            continue
        if str(rec.get(k)) != str(v):
            return False
    ts = rec.get("timestamp", "")
    if filt.get("date_from") and ts[:10] < filt["date_from"]:
        return False
    if filt.get("date_to") and ts[:10] > filt["date_to"]:
        return False
    return not (q and q.lower() not in line.lower())


def _read_from(path: Path, offset: int, budget: int) -> tuple[list[str], int]:
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read(budget)
    end = data.rfind(b"\n")
    if end < 0:
        return [], offset
    return data[:end + 1].decode("utf-8", errors="replace").splitlines(), offset + end + 1


def tail_log(logs_dir: Path, kind: str, cursor: str | None, filt: dict) -> dict:
    """Events appended to `<kind>.jsonl` after `cursor` ("inode:offset"). Follows one rotation (`.1`). Reads at
    most TAIL_MAX_BYTES per call (`more`=True asks the client to call again). Without a cursor: no events, just
    the current end position. `gap`=True: more than one rotation since the cursor (client reloads the list)."""
    base = Path(logs_dir) / f"{kind}.jsonl"
    try:
        st = os.stat(base)
    except OSError:
        return {"events": [], "cursor": "0:0", "more": False}
    end_cursor = f"{st.st_ino}:{st.st_size}"
    if not cursor or ":" not in cursor:
        return {"events": [], "cursor": end_cursor, "more": False}
    try:
        ino, off = (int(x) for x in cursor.split(":", 1))
    except ValueError:
        return {"events": [], "cursor": end_cursor, "more": False, "reset": True}
    lines: list[str] = []
    gap = False
    budget = TAIL_MAX_BYTES
    new_cursor = end_cursor
    more = False
    if ino == st.st_ino:
        if off > st.st_size:  # truncated → start over
            off = 0
        lines, pos = _read_from(base, off, budget)
        new_cursor = f"{st.st_ino}:{pos}"
        more = pos < st.st_size and len(lines) > 0 and pos - off >= budget - 65536
    else:
        rotated = base.with_name(base.name + ".1")
        gap = True  # the cursor's file was rotated more than once: lines in between are only in older backups
        try:
            rst = os.stat(rotated)
            if rst.st_ino == ino and off <= rst.st_size:
                gap = False
                lines, _ = _read_from(rotated, off, budget)
                budget = max(0, budget - sum(len(x.encode()) + 1 for x in lines))
        except OSError:
            pass
        more_lines, pos = _read_from(base, 0, budget) if budget else ([], 0)
        lines += more_lines
        new_cursor = f"{st.st_ino}:{pos}"
        more = pos < st.st_size
    events = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if _match(rec, line, filt):
            events.append(rec)
    events.reverse()  # newest first, like /api/logs
    return {"events": events, "cursor": new_cursor, "more": more, "gap": gap}


@router.get("/api/logs/tail")
def logs_tail(kind: str = "app", cursor: str | None = None, book_id: str | None = None,
              edition_id: str | None = None, stage_id: str | None = None, job_id: str | None = None,
              error_id: str | None = None, date_from: str | None = None, date_to: str | None = None,
              q: str | None = None):
    if kind not in LOG_KINDS:
        raise ValueError("kind must be app|progress|errors")
    filt = {"book_id": book_id, "edition_id": edition_id, "stage_id": stage_id, "job_id": job_id,
            "error_id": error_id, "date_from": date_from, "date_to": date_to, "q": q}
    return {"kind": kind, **tail_log(get_ctx().settings.logs_dir, kind, cursor, filt)}


# ------------------------------------------------- live log stream (TASK-081, `docker compose logs -f` in the browser)
# Every service (api, worker, worker-groq/cloudflare/nvidia, the Alibaba cloud worker) appends to the same three JSONL
# files, so following their ends shows the whole server – without mounting the docker socket. Remote nts-workers on
# other PCs write their own logs there and are out of scope. A line carries only fields the log screen already shows
# (time, service, level, event, message, error_id); the traceback and every other field stay in the file. The message
# was scrubbed when written and is scrubbed again here (secrets, data paths) and cut to STREAM_MSG_MAX characters.
STREAM_MSG_MAX = 2000
STREAM_BACKLOG_MAX = 2000         # lines a fresh connection gets (the browser keeps at most 2000)
STREAM_BACKLOG_BYTES = 4 * 1024 * 1024  # per log kind, read backwards from the end for the backlog
STREAM_TICK_MAX = 2000            # lines sent per check; a flood beyond that is skipped (counted in `skipped`)
_LEVELS = {"ERROR": 3, "CRITICAL": 3, "FATAL": 3, "WARNING": 2, "WARN": 2, "INFO": 1, "DEBUG": 0}
_LEVEL_SHORT = {3: "ERROR", 2: "WARN", 1: "INFO", 0: "DEBUG"}


class ConnCounter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.connections = 0

    def acquire(self, limit: int) -> bool:
        with self._lock:
            if self.connections >= limit:
                return False
            self.connections += 1
            return True

    def release(self) -> None:
        with self._lock:
            self.connections = max(0, self.connections - 1)


LOG_STREAMS = ConnCounter()


def _level_rank(rec: dict) -> int:
    return _LEVELS.get(str(rec.get("level") or "INFO").upper(), 1)


def stream_line(kind: str, rec: dict, scrub) -> dict:
    """One display line: `t s l e m` (+ error_id). Never the traceback or other payload fields."""
    msg = rec.get("message")
    if msg in (None, "") and (rec.get("percent") is not None or rec.get("completed_units") is not None):
        pct = rec.get("percent")
        msg = (f"{rec.get('completed_units') if rec.get('completed_units') is not None else ''}/"
               f"{rec.get('total_units') if rec.get('total_units') is not None else ''} {rec.get('unit_type') or ''}"
               f"{f' {pct}%' if pct is not None else ''}").strip()
    m = scrub.text(str(msg)) if msg not in (None, "") else ""
    out = {"t": str(rec.get("timestamp") or ""), "k": kind, "s": scrub.text(str(rec.get("service") or "-")),
           "l": _LEVEL_SHORT[_level_rank(rec)], "e": scrub.text(str(rec.get("event_type") or "")), "m": m}
    if len(m) > STREAM_MSG_MAX:
        out["m"], out["cut"] = m[:STREAM_MSG_MAX], len(m)
    if rec.get("error_id"):
        out["id"] = scrub.text(str(rec["error_id"]))
    return out


def stream_filter(service: str | None = None, level: str | None = None, q: str | None = None) -> dict:
    svc = {x.strip() for x in (service or "").split(",") if x.strip()}
    lv = str(level or "").upper()
    return {"service": svc, "min": _LEVELS.get(lv, 0) if lv else 0, "q": (q or "").strip().lower()}


def _stream_match(line: dict, f: dict) -> bool:
    if f["service"] and line["s"] not in f["service"]:
        return False
    if f["min"] and _LEVELS.get(line["l"], 1) < f["min"]:
        return False
    if f["q"] and f["q"] not in " ".join((line["t"], line["s"], line["l"], line["e"], line["m"], line.get("id", ""))).lower():
        return False
    return True


def _parse_lines(raw: list[str], kind: str, f: dict, scrub) -> list[dict]:
    out = []
    for s in raw:
        s = s.strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        ln = stream_line(kind, rec, scrub)
        if _stream_match(ln, f):
            out.append(ln)
    return out


def _tail_bytes(path: Path, end: int, budget: int) -> tuple[list[str], bool]:
    """Complete lines in the last `budget` bytes before `end`; True when the read reached the file start."""
    start = max(0, end - budget)
    with open(path, "rb") as fh:
        fh.seek(start)
        data = fh.read(end - start)
    if start > 0:
        nl = data.find(b"\n")
        data = data[nl + 1:] if nl >= 0 else b""
    return data.decode("utf-8", errors="replace").splitlines(), start == 0


def encode_cursor(cur: dict) -> str:
    return ",".join(f"{k}={cur.get(k, '0:0')}" for k in LOG_KINDS)


def decode_cursor(s: str | None) -> dict | None:
    if not s:
        return None
    out = {}
    for part in s.split(","):
        k, _, v = part.partition("=")
        if k in LOG_KINDS and ":" in v and all(x.isdigit() for x in v.split(":", 1)):
            out[k] = v
    return out if len(out) == len(LOG_KINDS) else None


def stream_backlog(logs_dir: Path, n: int, f: dict, scrub) -> tuple[list[dict], dict]:
    """The last `n` matching lines over the three logs (oldest first) and the end position of each file."""
    n = max(0, min(int(n), STREAM_BACKLOG_MAX))
    lines: list[dict] = []
    cur = {}
    for kind in LOG_KINDS:
        base = Path(logs_dir) / f"{kind}.jsonl"
        try:
            st = os.stat(base)
        except OSError:
            cur[kind] = "0:0"
            continue
        cur[kind] = f"{st.st_ino}:{st.st_size}"
        if not n:
            continue
        got: list[dict] = []
        budget = STREAM_BACKLOG_BYTES
        try:
            raw, whole = _tail_bytes(base, st.st_size, budget)
            got = _parse_lines(raw, kind, f, scrub)
            if len(got) < n and whole:  # the current file is short: look into the newest rotated backup too
                rot = base.with_name(base.name + ".1")
                budget -= st.st_size
                if budget > 0 and rot.exists():
                    raw, _ = _tail_bytes(rot, os.stat(rot).st_size, budget)
                    got = _parse_lines(raw, kind, f, scrub) + got
        except OSError:
            pass
        lines += got[-n:]
    lines.sort(key=lambda x: x["t"])  # stable: equal timestamps keep their file order
    return lines[-n:] if n else [], cur


def stream_follow(logs_dir: Path, cur: dict, f: dict, scrub) -> tuple[list[dict], dict, int]:
    """Lines appended since `cur` (per kind "inode:offset"; follows rotation and truncation like the log tail).
    Returns (lines oldest first, new cursor, number of lines skipped because more than STREAM_TICK_MAX arrived,
    gap = a file was rotated more than once since `cur`, so lines in between are only in older backups)."""
    lines: list[dict] = []
    new = dict(cur)
    gap = False
    for kind in LOG_KINDS:
        c = cur.get(kind) or "0:0"
        raw: list[dict] = []
        for _ in range(4):  # ≤ 4 × 2 MiB per check; the rest follows on the next check
            t = tail_log(logs_dir, kind, c, {})
            gap = gap or (bool(t.get("gap")) and not c.startswith("0:"))
            c = t["cursor"]
            raw += reversed(t["events"])
            if not t.get("more"):
                break
        new[kind] = c
        for rec in raw:
            if isinstance(rec, dict):
                ln = stream_line(kind, rec, scrub)
                if _stream_match(ln, f):
                    lines.append(ln)
    lines.sort(key=lambda x: x["t"])
    skipped = max(0, len(lines) - STREAM_TICK_MAX)
    return lines[skipped:], new, skipped, gap


def _stream_scrub():
    from app.logging_jsonl import Scrubber
    s = get_ctx().settings
    return Scrubber(s.secret_values(), s.data_dir)


@router.get("/api/logs/stream")
async def logs_stream(request: Request, n: int = 500, service: str | None = None, level: str | None = None,
                      q: str | None = None, cursor: str | None = None, max_s: float = 300.0):
    """SSE: the last `n` lines of app/progress/errors (merged by time), then every new line as it is written.
    Each message's id is the file position, so EventSource's automatic reconnect (Last-Event-ID) continues exactly
    where it stopped – no line twice, none lost while the files stay within one rotation. Filters: `service`
    (comma list), `level` (minimum: INFO/WARN/ERROR), `q` (text in the shown line)."""
    c = get_ctx()
    s = c.settings
    if not LOG_STREAMS.acquire(s.live_max_connections):
        return JSONResponse({"error": "too many live log connections", "fallback": "poll", "poll_url": "/api/logs/live"},
                            status_code=503, headers={"Retry-After": "30"})
    resume = decode_cursor(request.headers.get("last-event-id")) or decode_cursor(cursor)
    f = stream_filter(service, level, q)
    scrub = _stream_scrub()
    max_s = min(max(1.0, max_s), 3600.0)

    async def gen():
        try:
            if resume:
                lines, cur, skipped, gap = await asyncio.to_thread(stream_follow, s.logs_dir, resume, f, scrub)
            else:
                (lines, cur), skipped, gap = await asyncio.to_thread(stream_backlog, s.logs_dir, n, f, scrub), 0, False
            yield b"retry: 3000\n" + _sse("hello", {"resumed": bool(resume), "lines": lines, "skipped": skipped, "gap": gap},
                                          encode_cursor(cur))
            started = last_beat = time.monotonic()
            while True:
                await asyncio.sleep(s.live_check_s)
                if await request.is_disconnected():
                    return
                now = time.monotonic()
                if now - started > max_s:
                    return
                lines, ncur, skipped, gap = await asyncio.to_thread(stream_follow, s.logs_dir, cur, f, scrub)
                moved = ncur != cur
                cur = ncur
                if lines or skipped or gap:
                    last_beat = now
                    yield _sse("lines", {"lines": lines, "skipped": skipped, "gap": gap}, encode_cursor(cur))
                elif moved:  # only non-matching lines: move the resume position without a message
                    last_beat = now
                    yield f"id: {encode_cursor(cur)}\n".encode() + b": moved\n\n"
                elif now - last_beat >= s.live_heartbeat_s:
                    last_beat = now
                    yield b": hb\n\n"
        finally:
            LOG_STREAMS.release()

    return StreamingResponse(gen(), media_type="text/event-stream", headers=SSE_HEADERS)


@router.get("/api/logs/live")
def logs_live(n: int = 500, service: str | None = None, level: str | None = None, q: str | None = None,
              cursor: str | None = None):
    """Polling fallback of /api/logs/stream: without `cursor` the backlog, with it the lines added since."""
    s = get_ctx().settings
    f = stream_filter(service, level, q)
    scrub = _stream_scrub()
    cur = decode_cursor(cursor)
    if cur:
        lines, cur, skipped, gap = stream_follow(s.logs_dir, cur, f, scrub)
    else:
        (lines, cur), skipped, gap = stream_backlog(s.logs_dir, n, f, scrub), 0, False
    return JSONResponse({"lines": lines, "cursor": encode_cursor(cur), "skipped": skipped, "gap": gap},
                        headers={"Cache-Control": "no-store"})
