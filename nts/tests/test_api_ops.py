"""HTTP API, security boundaries, logs, recovery, backup/migration, priorities
(AT-14, AT-16, AT-19, AT-20, AT-23, AT-24, AT-29, AT-30, AT-34, AT-36, AT-40, AT-43, AT-44)."""
from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.logging_jsonl import JsonlLogger, Scrubber, iter_log, log_files
from app.processing import s3_review as S3
from app.processing import s6_voice as S6
from app.processing.exports import build_zip
from app.processing.search import search
from app.scheduler import jobs as J
from app.scheduler.engine import Engine
from app.storage.db import LATEST_VERSION, Database, online_backup, restore_backup
from tests.conftest import GROQ_KEY, SAMPLE_EN, confirm_import, run_until_idle, upload
from tests.test_pipeline_e2e import drive_source

H = {"X-NTS-Client": "1"}


@pytest.fixture
def client(ctx):
    return TestClient(app)


def _finish_source(ctx, engine, fake_groq, **kw):
    b = drive_source(ctx, engine, fake_groq, **kw)
    for it in ctx.db.all("SELECT * FROM source_review_items WHERE status='pending' AND book_id=?", (b["id"],)):
        S3.set_annotation(ctx, b["id"], it["segment_id"], {"speaker_id": "narrator", "kind": "narration"})
    S3.commit_s3(ctx, b["id"])
    run_until_idle(engine)
    return ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],))


# ------------------------------------------------------------------ API
def test_api_upload_flow_and_csrf_guard(ctx, client, engine):
    r = client.post("/api/books", files={"files": ("n.txt", SAMPLE_EN.encode(), "text/plain")}, data={"target_language": "ko"})
    assert r.status_code == 403  # no client header → rejected
    r = client.post("/api/books", headers={**H, "Origin": "http://evil.example"},
                    files={"files": ("n.txt", SAMPLE_EN.encode(), "text/plain")}, data={"target_language": "ko"})
    assert r.status_code == 403
    r = client.post("/api/books", headers=H, files=[("files", ("a.txt", SAMPLE_EN.encode(), "text/plain")),
                                                     ("files", ("b.txt", SAMPLE_EN.encode(), "text/plain"))],
                    data={"target_language": "Korean"})
    assert r.status_code == 200 and len(r.json()["created"]) == 2  # multiple works in one upload
    bid = r.json()["created"][0]["id"]
    assert r.json()["created"][0]["target_language"] == "ko"
    run_until_idle(engine)
    s0 = client.get(f"/api/books/{bid}/s0").json()
    assert s0["source_language"] == "en"
    # unambiguous single TXT → S0 was auto-confirmed by the worker; a later manual confirm is refused (S1 started)
    ev = ctx.db.one("SELECT actor FROM review_events WHERE book_id=? AND action='confirm_import'", (bid,))
    assert ev["actor"] == "auto"
    assert client.post(f"/api/books/{bid}/s0/confirm", headers=H, json={}).status_code == 409
    s1 = client.get(f"/api/books/{bid}/s1").json()
    assert s1["editable"] and s1["pending_blocking"] >= 1
    assert client.post(f"/api/books/{bid}/s1/commit", headers=H).status_code == 409  # gate
    assert client.post(f"/api/books/{bid}/s1/bulk-approve", headers=H).json()["approved"] >= 1
    assert client.post(f"/api/books/{bid}/s1/commit", headers=H).status_code == 200
    d = client.get(f"/api/books/{bid}").json()
    assert d["stages"][1]["committed"]["status"] == "committed"
    # language validation
    r = client.post("/api/books", headers=H, files={"files": ("n.txt", b"hi", "text/plain")}, data={"target_language": "!!"})
    assert r.status_code == 400


def test_no_account_features_and_secrets_hidden(ctx, client):
    """AT-23/24: no login/user tables or endpoints; settings never return the key."""
    tables = {r["name"] for r in ctx.db.all("SELECT name FROM sqlite_master WHERE type='table'")}
    assert not any(t in tables for t in ("users", "accounts", "sessions", "invites", "api_keys", "user_keys"))
    paths = [r.path for r in app.routes]
    assert not any(k in p for p in paths for k in ("login", "signup", "register", "invite", "/users"))
    body = client.get("/api/settings").text
    assert GROQ_KEY not in body and '"key_fingerprint"' in body
    assert client.get("/api/dashboard").status_code == 200


@pytest.mark.parametrize("url", ["/static/../.env", "/static/..%2F..%2F.env", "/api/books/..%2F..%2F.env",
                                 "/api/media/part/..%2F..%2Fapp.db.mp3", "/api/media/sample/x.wav", "/.env",
                                 "/api/books/x/stages/S1/file?name=../../.env"])
def test_path_traversal_blocked(ctx, client, url):
    """AT-20: no route can serve files outside the stored artifacts / data dir."""
    open(os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env.test-sentinel"), "w").write("SECRET=1")
    try:
        r = client.get(url)
        assert r.status_code in (400, 404, 405)
        assert "SECRET=1" not in r.text and "SQLite format" not in r.text
    finally:
        os.unlink(os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env.test-sentinel"))


def test_file_store_rejects_escape(ctx):
    from app.storage.files import PathEscapeError
    for bad in ("../x", "/etc/passwd", "books/../../x", "a\x00b"):
        with pytest.raises(PathEscapeError):
            ctx.files.abs(bad)


# ---------------------------------------------------------- exports/search
def test_exports_do_not_change_state_and_cjk_search(ctx, engine, fake_groq, client):
    text = ("제1화\n\n그는 '빛의 검'을 들었다. 그녀는 빛의 검을 보았다.\n\"빛의 검이다!\" 민수가 외쳤다.\n\n"
            "제2화\n\n아무도 말하지 않았다.\n")
    b = _finish_source(ctx, engine, fake_groq, text=text, target="ko", source="ko")  # identity edition (ko → ko)
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    assert ed["identity"] == 1
    S6.approve_all(ctx, ed["id"])
    run_until_idle(engine)
    # AT-36: 3 occurrences → 3 results with MP3 positions; 2-char query uses LIKE fallback
    r = search(ctx, b["id"], "빛의 검", layer="localized")
    assert r["total"] == 3
    assert all(p["mapped"] and p["precision"] == "sentence_start" for x in r["results"] for p in x["positions"])
    assert search(ctx, b["id"], "검", layer="source")["total"] == 3
    # AT-30: export = read-only (DB, artifacts and job state unchanged)
    def fingerprint():
        rows = []
        for t in ("books", "jobs", "stage_snapshots", "localized_segments", "audio_parts", "artifacts", "api_requests"):
            rows.append(json.dumps(ctx.db.all(f"SELECT * FROM {t}"), sort_keys=True, default=str))
        hashes = [hashlib.sha256(ctx.files.abs(a["rel_path"]).read_bytes()).hexdigest()
                  for a in ctx.db.all("SELECT rel_path FROM artifacts ORDER BY rel_path")]
        return hashlib.sha256("".join(rows + hashes).encode()).hexdigest()
    before = fingerprint()
    for st in ["S0", "S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8", "S9"]:
        resp = client.get(f"/api/books/{b['id']}/stages/{st}/zip")
        assert resp.status_code == 200
        zf = zipfile.ZipFile(io.BytesIO(resp.content))
        man = json.loads(zf.read("manifest.json"))
        assert man["stage"] == st and man["file_count"] == len(zf.namelist()) - 1
        for f in man["files"]:
            assert hashlib.sha256(zf.read(f["path"])).hexdigest() == f["sha256"]
        usage = json.loads(zf.read("usage.json"))
        if st in ("S0", "S3", "S6", "S7", "S8", "S9"):
            assert usage["requests"] == [] and "0 AI requests" in usage["note"]
    assert fingerprint() == before
    assert not list(ctx.settings.exports_tmp.glob("*.zip"))  # temp ZIPs cleaned
    # single file download from S9 (mp3 + vtt with same base name)
    lst = client.get(f"/api/books/{b['id']}/stages/S9/files").json()["files"]
    names = [f["name"] for f in lst]
    mp3 = [n for n in names if n.endswith(".mp3")][0]
    assert mp3[:-4] + ".vtt" in names
    assert client.get(f"/api/books/{b['id']}/stages/S9/file", params={"name": mp3}).status_code == 200


# ------------------------------------------------------------------ logs
def test_log_rotation_scrub_and_merge(tmp_path):
    secret = "gsk_ABCDEFGHIJKLMNOP1234"
    lg = JsonlLogger(tmp_path, "test", max_bytes=600, backups=3, secrets=[secret], data_dir=tmp_path, echo=False)
    for i in range(40):
        lg.app("evt", message=f"call {i} with key {secret} at {tmp_path}/books/x", book_id="b1",
               headers={"Authorization": f"Bearer {secret}"}, text="novel body must not be logged")
    files = log_files(tmp_path, "app")
    assert 2 <= len(files) <= 4  # rotated, bounded backups
    recs = list(iter_log(tmp_path, "app", {"book_id": "b1"}))
    assert recs and all(json.loads(json.dumps(r)) for r in recs)
    blob = "".join(p.read_text() for p in files)
    assert secret not in blob and str(tmp_path) not in blob and "novel body" not in blob
    eid = lg.error("boom", ValueError(f"bad {secret}"), book_id="b1", stage_id="S2")
    err = list(iter_log(tmp_path, "errors", {"error_id": eid}))[0]
    assert err["error_code"] == "ValueError" and secret not in err["message"] and err["traceback"]


def test_log_write_failure_falls_back_to_stderr(tmp_path, capsys):
    """Unwritable log volume → stderr fallback + warning flag; the caller is not crashed (AT-40/44)."""
    from app import logging_jsonl
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x")
    lg = JsonlLogger(blocker / "logs", "test", echo=False)
    rec = lg.app("evt", message="x")
    assert rec["event_type"] == "evt"
    assert logging_jsonl.log_health()["write_failed"]
    assert "log_write_failed" in capsys.readouterr().err
    logging_jsonl._state.update({"write_failed": False, "last_failure": None})


def test_progress_and_app_logs_for_normal_run(ctx, engine, fake_groq):
    """AT-43: normal (error-free) work leaves progress + API metadata events, without novel text or keys."""
    b = _finish_source(ctx, engine, fake_groq)
    prog = list(iter_log(ctx.settings.logs_dir, "progress", {"book_id": b["id"]}))
    types = {e["event_type"] for e in prog}
    assert {"queued", "stage_started", "stage_progress", "stage_completed", "stage_waiting"} <= types
    assert any(e.get("completed_units") is not None and e.get("total_units") for e in prog)
    app_ev = list(iter_log(ctx.settings.logs_dir, "app", {"book_id": b["id"]}))
    groq = [e for e in app_ev if e["event_type"] == "groq_request"]
    assert groq and all(e["model"] and e["stage_id"] in ("S1", "S2", "S4") for e in groq)
    blob = "".join(p.read_text() for p in ctx.settings.logs_dir.glob("*.jsonl"))
    assert "Alice opened the door" not in blob and GROQ_KEY not in blob


# -------------------------------------------------------------- recovery
def test_crash_recovery_resumes_from_checkpoint(ctx, fake_groq):
    """AT-16/44: a worker dies mid-stage (lease left behind) → new worker resumes; no duplicates/fake completion."""
    from app.scheduler.engine import Providers
    from tests.fakes import FakeQwenRuntime
    prov = Providers(ctx, groq_transport=fake_groq.transport(), qwen_runtime=FakeQwenRuntime(ctx.settings, ctx.log))
    w1 = Engine(ctx, role="all", worker_id="w1", providers=prov)
    long_text = SAMPLE_EN + "".join(f"\nChapter {i}\n\nAlice walked {i} miles. \"Tired,\" Alice said.\n" for i in range(3, 40))
    b = drive_source(ctx, w1, fake_groq, text=long_text)
    for it in ctx.db.all("SELECT * FROM source_review_items WHERE status='pending'"):
        S3.set_annotation(ctx, b["id"], it["segment_id"], {"speaker_id": "narrator"})
    S3.commit_s3(ctx, b["id"])
    # w1 processes a few S4 chunks then "crashes" holding the lease
    for _ in range(4):
        w1.run_once()
    ed_id = ctx.db.one("SELECT active_edition_id FROM books WHERE id=?", (b["id"],))["active_edition_id"]
    j = J.job_for(ctx, b["id"], ed_id)
    assert j["stage"] == "S4" and j["completed_units"]
    done_before = j["completed_units"]
    tr_calls = fake_groq.count("translation")
    with ctx.db.tx():
        ctx.db.update("jobs", {"id": j["id"]}, {"lease_owner": "w1", "lease_until": time.time() - 1, "state": "running"})
    # a paused book must stay paused after restart
    other = upload(ctx, SAMPLE_EN, name="other.txt")
    J.pause_book(ctx, other["id"])
    w2 = Engine(ctx, role="all", worker_id="w2", providers=prov)
    rec = w2.recover()
    assert rec["stale_leases"] == 1
    run_until_idle(w2)
    j = J.job_for(ctx, b["id"], ed_id)
    assert j["stage"] in ("S7",) and j["waiting_reason"] == "waiting_voice_approval", j
    assert J.job_for(ctx, other["id"])["state"] == "paused"
    # completed chunks were reused: total translation calls == number of chunks (no re-translation)
    plan_total = ctx.db.scalar("SELECT COUNT(*) FROM chunk_plans WHERE snapshot_id=(SELECT s4_snapshot_id FROM editions WHERE id=?)",
                               (ed_id,))
    assert fake_groq.count("translation") == plan_total
    assert ctx.db.scalar("SELECT COUNT(*) FROM localized_segments WHERE snapshot_id=(SELECT s4_snapshot_id FROM editions "
                         "WHERE id=?)", (ed_id,)) == ctx.db.scalar(
        "SELECT COUNT(*) FROM segments WHERE snapshot_id=?", (b["s1_snapshot_id"],))
    prog = [e["event_type"] for e in iter_log(ctx.settings.logs_dir, "progress", {})]
    assert "recovery_started" in prog and "recovery_completed" in prog and "stage_resumed" in prog


def test_tts_gpu_oom_retries_then_completes(ctx, engine, fake_groq):
    """AT-40: GPU OOM during S8 → logged with error_id, waiting_resource, then completes on retry."""
    from tests.fakes import FakeQwenModel, _FakeOOM
    b = _finish_source(ctx, engine, fake_groq)
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    FakeQwenModel.fail_next.append(_FakeOOM("CUDA out of memory"))
    S6.approve_all(ctx, ed["id"])
    run_until_idle(engine)
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["state"] == "waiting_resource" and j["last_error_id"]
    err = list(iter_log(ctx.settings.logs_dir, "errors", {"error_id": j["last_error_id"]}))[0]
    assert err["error_code"] == "gpu_oom" and err["stage_id"] == "S8" and err["traceback"]
    with ctx.db.tx():
        ctx.db.update("jobs", {"id": j["id"]}, {"next_retry_at": 0})
    run_until_idle(engine)
    assert J.job_for(ctx, b["id"], ed["id"])["state"] == "completed"


def test_ffmpeg_failure_logged(ctx, engine, fake_groq, monkeypatch):
    from app.providers.audio import ffmpeg as F
    b = _finish_source(ctx, engine, fake_groq)
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    monkeypatch.setattr(F.FFmpegAudioProcessor, "available", lambda self: (False, "ffmpeg/ffprobe not found in PATH"))
    S6.approve_all(ctx, ed["id"])
    run_until_idle(engine)
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["stage"] == "S9" and j["state"] == "waiting_resource"
    errs = list(iter_log(ctx.settings.logs_dir, "errors", {"stage_id": "S9"}))
    assert errs and errs[-1]["error_code"] == "ffmpeg_missing"


# ------------------------------------------------------ priorities/books
def test_three_books_priority_and_isolation(ctx, engine, fake_groq):
    """AT-14: per-book isolation, priority order, multi-select pause."""
    ids = [upload(ctx, SAMPLE_EN.replace("Alice", n), name=f"{n}.txt")["id"] for n in ("Ann", "Bea", "Cid")]
    run_until_idle(engine)
    for i in ids:
        confirm_import(ctx, i)
    J.move_priority(ctx, ids[2], "up")
    J.move_priority(ctx, ids[2], "up")
    order = [b["id"] for b in ctx.db.all("SELECT id FROM books ORDER BY priority")]
    assert order[0] == ids[2]
    J.pause_book(ctx, ids[1])
    run_until_idle(engine)
    assert J.job_for(ctx, ids[1])["state"] == "paused"
    for i in (ids[0], ids[2]):
        assert J.job_for(ctx, i)["waiting_reason"] == "waiting_preprocess_review"
    # characters/usage isolated per book
    chars = {c["book_id"] for c in ctx.db.all("SELECT book_id FROM characters")}
    assert chars <= set(ids)


# ------------------------------------------------------- backup/migrate
def test_online_backup_restore_and_migration(ctx, tmp_path):
    """AT-19: consistent backup while the DB is in use; restore; migrations idempotent with pre-upgrade backup."""
    upload(ctx, SAMPLE_EN)
    dest = online_backup(ctx.db, tmp_path / "b.db")
    c = sqlite3.connect(dest)
    assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert c.execute("SELECT COUNT(*) FROM books").fetchone()[0] == 1
    c.close()
    assert ctx.db.migrate(ctx.settings.backups_dir) == []  # already current
    newdb = tmp_path / "restored.db"
    restore_backup(dest, newdb)
    d2 = Database(newdb)
    assert d2.scalar("SELECT COUNT(*) FROM books") == 1 and d2.current_version() == LATEST_VERSION
    # simulate an old v1 database being upgraded → backup taken first
    old = tmp_path / "old.db"
    d3 = Database(old)
    from app.storage.db import MIGRATIONS, _split_sql
    d3.conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, name TEXT, applied_at TEXT)")
    for stmt in _split_sql(MIGRATIONS[0][2]):
        d3.conn.execute(stmt)
    d3.conn.execute("INSERT INTO schema_migrations VALUES(1,'initial','x')")
    applied = d3.migrate(tmp_path / "bk")
    assert applied == list(range(2, LATEST_VERSION + 1)) and list((tmp_path / "bk").glob("pre_migrate_v1_*.db"))


def test_restart_reclaims_own_dead_lease_immediately(ctx, engine):
    """A restarted worker slot (same host/role) reclaims its previous incarnation's lease without waiting for expiry,
    but never steals a lease from another live worker process."""
    import socket
    from app.scheduler.engine import _dead_local_owner
    book = upload(ctx, SAMPLE_EN)
    j = J.job_for(ctx, book["id"])
    dead = f"{socket.gethostname()}-all-{os.getpid()}-old1"          # same pid → previous incarnation
    with ctx.db.tx():
        ctx.db.update("jobs", {"id": j["id"]}, {"lease_owner": dead, "lease_until": time.time() + 999})
    w = Engine(ctx, role="all", worker_id=f"{socket.gethostname()}-all-{os.getpid()}-new1", providers=engine.p)
    assert w.recover()["stale_leases"] == 1
    assert J.job_for(ctx, book["id"])["lease_owner"] is None
    live = f"{socket.gethostname()}-all-1-x"                          # pid 1 is alive (init)
    assert _dead_local_owner(live) is False
    assert _dead_local_owner(f"{socket.gethostname()}-all-999999-x") is True


def test_dashboard_hides_dead_workers_and_recover_prunes(ctx, client, engine):
    """Recreated containers leave heartbeat rows behind; the dashboard lists only live workers."""
    import datetime as _dt
    old = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=2)).isoformat()
    recent = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(minutes=3)).isoformat()
    with ctx.db.tx():
        ctx.db.execute("INSERT INTO worker_status VALUES('dead-text-1-a','text',?,'{}')", (old,))
        ctx.db.execute("INSERT INTO worker_status VALUES('recent-tts-1-b','tts',?,'{}')", (recent,))
    engine.heartbeat({})
    d = client.get("/api/dashboard").json()
    assert {w["worker_id"] for w in d["workers"]} == {"recent-tts-1-b", engine.worker_id} and d["stale_workers"] == 1
    engine.recover()
    assert not ctx.db.one("SELECT 1 FROM worker_status WHERE worker_id='dead-text-1-a'")
    assert ctx.db.one("SELECT 1 FROM worker_status WHERE worker_id='recent-tts-1-b'")
