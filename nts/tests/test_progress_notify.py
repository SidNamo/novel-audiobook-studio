"""Progress stepper ('what now'), notifications and auto-advance (user request 2026-11-24)."""
from __future__ import annotations

import io
import zipfile

from fastapi.testclient import TestClient

from app.api import services
from app.api.main import app
from app.processing import notify
from app.processing import s1_preprocess as S1
from app.processing import s3_review as S3
from app.processing import s6_voice as S6
from app.scheduler import jobs as J
from tests.conftest import SAMPLE_EN, run_until_idle, upload

H = {"X-NTS-Client": "1"}


def _zip(names):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for n in names:
            zf.writestr(n, "The rain fell on the quiet town. Nobody went outside that night at all.\n")
    return buf.getvalue()


def _book(ctx, bid):
    return ctx.db.one("SELECT * FROM books WHERE id=?", (bid,))


def test_s0_auto_confirm_only_when_unambiguous(ctx, engine):
    ok = upload(ctx, _zip(["series/1권.txt", "series/2권.txt", "series/10권.txt"]), name="s.zip")
    amb = upload(ctx, _zip(["series/prologue.txt", "series/ending.txt"]), name="a.zip")
    run_until_idle(engine)
    assert _book(ctx, ok["id"])["import_confirmed"] == 1          # numbered volumes → automatic
    b = _book(ctx, amb["id"])
    assert b["import_confirmed"] == 0                                # order not derivable → user decides
    j = J.job_for(ctx, amb["id"])
    assert j["waiting_reason"] == "waiting_import_review" and "권 번호" in j["detail"]
    pr = services.book_progress(ctx, b)
    assert pr["now"]["type"] == "action" and pr["now"]["stage"] == "S0" and pr["stages"][0]["status"] == "action"
    n = ctx.db.one("SELECT * FROM notifications WHERE book_id=? AND kind='action'", (amb["id"],))
    assert n and n["stage"] == "S0" and n["link"].endswith("/review/S0") and n["read_at"] is None


def test_progress_and_notifications_follow_the_pipeline(ctx, engine, fake_groq):
    book = upload(ctx, SAMPLE_EN)                 # contains a protected-string candidate → S1 review
    run_until_idle(engine)
    b = _book(ctx, book["id"])
    pr = services.book_progress(ctx, b)
    st = {s["stage"]: s["status"] for s in pr["stages"]}
    assert st["S0"] == "done" and st["S1"] == "action" and st["S2"] == "todo" and st["S9"] == "todo"
    assert pr["now"]["type"] == "action" and pr["now"]["stage"] == "S1" and pr["stages"][1]["count"] >= 1
    n1 = ctx.db.one("SELECT * FROM notifications WHERE book_id=? AND stage='S1' AND kind='action'", (b["id"],))
    assert n1["read_at"] is None and "확인 필요" in n1["title"]
    # the user resolves S1 → the alert is resolved, S2 runs automatically, then S3 needs the user
    S1.bulk_approve_safe(ctx, b["s1_draft_id"])
    S1.commit_s1(ctx, b["id"])
    J.ensure_job(ctx, b["id"], None, "S2")
    assert ctx.db.one("SELECT read_at FROM notifications WHERE id=?", (n1["id"],))["read_at"]
    run_until_idle(engine)
    pr = services.book_progress(ctx, _book(ctx, b["id"]))
    st = {s["stage"]: s["status"] for s in pr["stages"]}
    assert st["S1"] == "done" and st["S2"] == "done" and st["S3"] == "action"
    for it in ctx.db.all("SELECT * FROM source_review_items WHERE status='pending'"):
        S3.set_annotation(ctx, b["id"], it["segment_id"], {"speaker_id": "narrator"})
    S3.commit_s3(ctx, b["id"])
    run_until_idle(engine)
    pr = services.book_progress(ctx, _book(ctx, b["id"]))
    assert pr["now"]["stage"] == "S7" and pr["now"]["link"].endswith("/voices")   # voice approval always asks
    assert ctx.db.one("SELECT * FROM notifications WHERE book_id=? AND stage='S7' AND read_at IS NULL", (b["id"],))
    ed = _book(ctx, b["id"])["active_edition_id"]
    S6.approve_all(ctx, ed)
    run_until_idle(engine)
    pr = services.book_progress(ctx, _book(ctx, b["id"]))
    assert pr["now"]["type"] == "done" and pr["done_count"] == 10
    done = ctx.db.one("SELECT * FROM notifications WHERE book_id=? AND kind='done'", (b["id"],))
    assert done and "오디오북 완성" in done["title"] and done["link"].endswith("/audio")
    # API: list, unread count, mark read; dashboard to-do is empty now
    c = TestClient(app)
    r = c.get("/api/notifications").json()
    assert r["unread"] >= 1 and r["items"][0]["id"] == r["last_id"]
    assert c.post("/api/notifications/read", headers=H, json={}).json()["marked"] >= 1
    assert c.get("/api/notifications").json()["unread"] == 0
    d = c.get("/api/dashboard").json()
    assert d["todo"] == [] and d["books"][0]["progress"]["now"]["type"] == "done"
    assert c.get(f"/api/books/{b['id']}").json()["progress"]["done_count"] == 10


def test_failure_and_quota_notifications(ctx, engine, fake_groq):
    book = upload(ctx, SAMPLE_EN)
    run_until_idle(engine)
    b = _book(ctx, book["id"])
    S1.bulk_approve_safe(ctx, b["s1_draft_id"])
    S1.commit_s1(ctx, b["id"])
    # a short per-minute 429 is waited out in place: no notification, the job never leaves `running` (TASK-062)
    fake_groq.forced.append((429, {"error": {"message": "slow down"}}, {"retry-after": "1"}))
    # a daily limit (TPD) stops the job and tells the user – once
    fake_groq.forced.append((429, {"error": {"message": "Rate limit reached for model `openai/gpt-oss-120b` on tokens "
                                             "per day (TPD): Limit 200000, Used 199500, Requested 3000."}},
                             {"retry-after": "3000"}))
    J.ensure_job(ctx, b["id"], None, "S2")
    run_until_idle(engine)
    j = J.job_for(ctx, b["id"])
    assert j["state"] == "waiting_quota" and j["wait_scope"] == "groq_tpd", j
    qs = ctx.db.all("SELECT * FROM notifications WHERE dedupe_key LIKE '%:quota:%'")
    assert len(qs) == 1 and "일일" in qs[0]["title"] and qs[0]["kind"] == "warning", qs
    assert not ctx.db.one("SELECT 1 FROM notifications WHERE title LIKE '%한도 대기%'")  # the 1 s wait made none
    q = qs[0]
    with ctx.db.tx():  # time passes: the Retry-After window and the job's retry time are over
        ctx.db.execute("UPDATE jobs SET next_retry_at=0 WHERE book_id=?", (b["id"],))
        ctx.db.execute("UPDATE rate_limits SET retry_after_until=NULL")
    run_until_idle(engine)
    assert ctx.db.one("SELECT read_at FROM notifications WHERE id=?", (q["id"],))["read_at"]  # resolved when work resumed
    fake_groq.forced.extend([(404, {"error": {"message": "The model does not exist", "code": "model_not_found"}}, {})])
    S3.set_annotation(ctx, b["id"], ctx.db.one("SELECT segment_id FROM source_review_items WHERE status='pending'")["segment_id"],
                      {"speaker_id": "narrator"})
    S3.commit_s3(ctx, b["id"])
    run_until_idle(engine)
    e = ctx.db.one("SELECT * FROM notifications WHERE kind='error'")
    assert e and "오류" in e["title"] and e["read_at"] is None
    pr = services.book_progress(ctx, _book(ctx, b["id"]))
    assert pr["now"]["type"] == "failed" and pr["now"]["stage"] == "S4"
