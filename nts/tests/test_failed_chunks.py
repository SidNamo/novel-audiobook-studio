"""Failed analysis/translation chunks (TASK-083). The S2/S4 job stops on chunk_plans.status='failed'; the screen used to
draw its [재시도] buttons only from the snapshot stats key `chunks_failed`, which newer drafts never write – the user
saw "확인 필요" with nothing to press. The API now sends `failed_chunks` from the same table the job stops on."""
from __future__ import annotations

import re
from pathlib import Path

from fastapi.testclient import TestClient

from app.api.main import app
from app.processing import chunkplan as CP
from app.scheduler import jobs as J
from tests.conftest import GROQ_KEY, run_until_idle
from tests.test_groq_truncation import _novel, _poisoned
from tests.test_pipeline_e2e import drive_source

H = {"X-NTS-Client": "1"}
STATIC = Path(__file__).resolve().parent.parent / "app" / "web" / "static"


def s2_failed_book(ctx, engine, fake_groq):
    fake_groq.content_fn = lambda purpose, user: "this is not json" if purpose == "analysis" and _poisoned(user) else None
    b = drive_source(ctx, engine, fake_groq, text=_novel(60))
    fake_groq.content_fn = None
    return b


def test_s2_failed_chunks_come_from_chunk_plans_and_retry_resumes(ctx, engine, fake_groq):
    b = s2_failed_book(ctx, engine, fake_groq)
    j = J.job_for(ctx, b["id"])
    assert j["state"] == "waiting_review" and j["waiting_reason"] == "waiting_analysis_review"
    c = TestClient(app)
    v = c.get(f"/api/books/{b['id']}/s2").json()
    assert "chunks_failed" not in v["stats"]  # the old screen condition: no buttons at all
    draft = ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],))["s2_draft_id"]
    fc = v["failed_chunks"]
    assert fc["count"] == CP.counts(ctx, draft)["failed"] == 1  # same number the job stops on
    it = fc["items"][0]
    assert it["unit_id"].startswith("s2_") and it["n_segments"] > 0 and it["first_seq"] <= it["last_seq"]
    assert it["error"] and it["attempts"] >= 1 and len(it["error"]) <= 200
    assert GROQ_KEY not in str(fc)
    # job line: link to the S2 screen, the reason detail and the edition id (None for S0–S3)
    row = [r for r in c.get("/api/jobs").json() if r["book_id"] == b["id"]][0]
    assert row["link"] == f"#/book/{b['id']}/review/S2" and "검증 실패" in row["detail"]
    now = c.get(f"/api/books/{b['id']}").json()
    nx = now["progress"]["now"]  # "지금 할 일" card: what to do, not the automatic stage's description
    assert "재시도" in nx["message"] and "자동" not in nx["message"] and nx["link"].endswith("/review/S2"), nx
    cur = now["current"]
    assert cur["link"] == f"#/book/{b['id']}/review/S2" and "edition_id" in cur
    # [실패한 청크 다시 시도] → pending again, no failed count shown, the job continues to S3
    assert c.post(f"/api/books/{b['id']}/s2/retry-failed", headers=H).json()["retried"] == 1
    assert c.get(f"/api/books/{b['id']}/s2").json()["failed_chunks"]["count"] == 0
    run_until_idle(engine)
    assert J.job_for(ctx, b["id"])["stage"] == "S3"
    assert c.get(f"/api/books/{b['id']}/s2").json()["failed_chunks"] == {"count": 0, "items": []}  # committed


def test_s2_mark_unknown_from_the_api_resumes(ctx, engine, fake_groq):
    b = s2_failed_book(ctx, engine, fake_groq)
    c = TestClient(app)
    assert c.post(f"/api/books/{b['id']}/s2/mark-unknown", headers=H).json()["segments"] > 0
    run_until_idle(engine)
    assert J.job_for(ctx, b["id"])["stage"] == "S3"


def test_s4_failed_chunks_and_keep_manual(ctx, engine, fake_groq):
    from app.processing import s3_review as S3
    fake_groq.break_placeholders = True
    b = drive_source(ctx, engine, fake_groq)
    for it in ctx.db.all("SELECT * FROM source_review_items WHERE status='pending'"):
        S3.set_annotation(ctx, b["id"], it["segment_id"], {"speaker_id": "narrator"})
    S3.commit_s3(ctx, b["id"])
    run_until_idle(engine)
    ed = ctx.db.one("SELECT * FROM editions WHERE book_id=?", (b["id"],))
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["waiting_reason"] == "waiting_translation_review"
    c = TestClient(app)
    v = c.get(f"/api/editions/{ed['id']}/s4").json()
    draft = v["latest"]["id"]
    assert v["failed_chunks"]["count"] == CP.counts(ctx, draft)["failed"] > 0
    row = [r for r in c.get("/api/jobs").json() if r["edition_id"] == ed["id"]][0]
    assert row["link"] == f"#/book/{b['id']}/review/S4"
    fake_groq.break_placeholders = False
    assert c.post(f"/api/editions/{ed['id']}/s4/keep-manual", headers=H).json()["chunks"] == v["failed_chunks"]["count"]
    assert c.get(f"/api/editions/{ed['id']}/s4").json()["failed_chunks"]["count"] == 0
    run_until_idle(engine)
    assert J.job_for(ctx, b["id"], ed["id"])["stage"] not in ("S4",)


def test_every_review_stop_has_a_hint_on_screen():
    """Each waiting_reason a stage can stop on has a 'what to do, where' line (REVIEW_HINT) and a Korean label."""
    app_root = STATIC.parent.parent
    reasons = set()
    for p in list((app_root / "processing").glob("*.py")) + list((app_root / "scheduler").glob("*.py")):
        for m in re.finditer(r'StepResult\("review"[^)]*?waiting_reason="([a-z_]+)"', p.read_text(), re.S):
            reasons.add(m.group(1))
    assert {"waiting_analysis_review", "waiting_translation_review", "waiting_speaker_review"} <= reasons
    js = (STATIC / "app.js").read_text()
    hints = js[js.index("const REVIEW_HINT="):js.index("function reviewQuick")]
    labels = (STATIC / "labels.js").read_text()
    for r in reasons | {"waiting_upstream"}:
        assert f"{r}:" in hints, r
        assert f'"{r}"' in labels, r
