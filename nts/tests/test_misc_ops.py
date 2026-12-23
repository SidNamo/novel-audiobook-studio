"""Remaining operational checks: encoding override, S5 retranslate/protection, admin CLI (TASK-008/022/038)."""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from app.processing import s3_review as S3
from app.processing import s5_review as S5
from app.providers.groq_client import GroqClient
from app.providers.translation.groq_translation import GroqTranslationProvider
from tests.conftest import GROQ_MODELS, confirm_import, run_until_idle, upload
from tests.test_pipeline_e2e import drive_source


def test_encoding_manual_override_redecodes(ctx, engine):
    raw = "첫 문장입니다. 두 번째 문장입니다.".encode("cp949")
    book = upload(ctx, raw, name="k.txt", target="en", auto_confirm=False)
    run_until_idle(engine)
    v = ctx.db.one("SELECT * FROM volumes WHERE book_id=?", (book["id"],))
    assert v["encoding"] == "cp949"
    confirm_import(ctx, book["id"], encodings={v["id"]: "latin-1"}, source_language="ko")
    v2 = ctx.db.one("SELECT * FROM volumes WHERE id=?", (v["id"],))
    assert v2["encoding"] == "latin-1" and v2["encoding_manual"] == 1
    assert v2["sha256"] == v["sha256"]  # original bytes untouched; only the decoded copy changes
    ev = ctx.db.all("SELECT action FROM review_events WHERE book_id=? AND stage='S0'", (book["id"],))
    assert {"set_encoding", "set_source_language", "confirm_import"} <= {e["action"] for e in ev}


def test_s5_retranslate_and_protection_guard(ctx, engine, fake_groq):
    b = drive_source(ctx, engine, fake_groq)
    for it in ctx.db.all("SELECT * FROM source_review_items WHERE status='pending'"):
        S3.set_annotation(ctx, b["id"], it["segment_id"], {"speaker_id": "narrator"})
    S3.commit_s3(ctx, b["id"])
    run_until_idle(engine)
    ed = ctx.db.one("SELECT * FROM editions WHERE book_id=?", (b["id"],))
    row = [r for r in ctx.db.all("SELECT * FROM localized_segments WHERE snapshot_id=?", (ed["s5_snapshot_id"],))
           if "asdfi3n312rfsda" in r["localized_text"]][0]
    with pytest.raises(ValueError, match="protected"):
        S5.edit_text(ctx, ed["id"], row["localized_segment_id"], "보호 문자열을 지운 번역")
    tr = GroqTranslationProvider(GroqClient(ctx.settings, ctx.db, ctx.log, transport=fake_groq.transport()),
                                 GROQ_MODELS["translation"])
    n = fake_groq.count("translation")
    new = S5.retranslate(ctx, ed["id"], row["localized_segment_id"], tr)
    assert fake_groq.count("translation") == n + 1 and "asdfi3n312rfsda" in new["localized_text"]
    assert ctx.db.one("SELECT stage, purpose FROM api_requests ORDER BY started_at DESC LIMIT 1") == \
        {"stage": "S5", "purpose": "retranslate"}
    d = S5._draft(ctx, ed["id"])
    pend = ctx.db.all("SELECT * FROM localization_review_items WHERE s4_snapshot_id=? AND status='pending'", (d["id"],))
    assert [p["item_type"] for p in pend] == ["retranslated"]  # needs the user's confirmation
    S5.accept(ctx, ed["id"], pend[0]["id"])
    S5.commit_s5(ctx, ed["id"])
    # releasing protection for this edition only re-queues S4 for this edition
    S5.set_edition_protection(ctx, ed["id"], "asdfi3n312rfsda", protect=False)
    ed2 = ctx.db.one("SELECT * FROM editions WHERE id=?", (ed["id"],))
    assert "asdfi3n312rfsda" in json.loads(ed2["settings_json"])["released_protected"]


def test_admin_cli_backup_check(ctx, tmp_path):
    upload(ctx, "Hello world. This is a test.\n")
    env_dir = str(ctx.settings.data_dir)
    r = subprocess.run([sys.executable, "-m", "app.admin", "backup", "--dest", str(tmp_path / "x.db")],
                       capture_output=True, text=True, env={"DATA_DIR": env_dir, "PATH": "/usr/bin:/bin"},
                       cwd=str(__import__("pathlib").Path(__file__).resolve().parents[1]))
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "x.db").exists()
    r = subprocess.run([sys.executable, "-m", "app.admin", "check"], capture_output=True, text=True,
                       env={"DATA_DIR": env_dir, "PATH": "/usr/bin:/bin"},
                       cwd=str(__import__("pathlib").Path(__file__).resolve().parents[1]))
    assert r.returncode == 0 and json.loads(r.stdout)["integrity"] == "ok"


def test_benchmark_report_counts_zero_source_calls_for_new_edition(ctx, engine, fake_groq):
    from app.processing.editions import switch_language
    from app.tools.benchmark import report
    b = drive_source(ctx, engine, fake_groq)
    for it in ctx.db.all("SELECT * FROM source_review_items WHERE status='pending'"):
        S3.set_annotation(ctx, b["id"], it["segment_id"], {"speaker_id": "narrator"})
    S3.commit_s3(ctx, b["id"])
    run_until_idle(engine)
    switch_language(ctx, b["id"], "ja")
    run_until_idle(engine)
    r = report(ctx, b["id"])
    ja = [e for e in r["editions"] if e["target_language"] == "ja"][0]
    assert ja["source_analysis_calls_after_edition_created"] == 0
    assert any(t["stage"] == "S2" and t["prompt_tokens"] for t in r["tokens"])


def test_user_pause_survives_edits_and_switch_back_resumes(ctx, engine, fake_groq):
    from app.processing.editions import switch_language
    from app.scheduler import jobs as J
    b = drive_source(ctx, engine, fake_groq)
    for it in ctx.db.all("SELECT * FROM source_review_items WHERE status='pending'"):
        S3.set_annotation(ctx, b["id"], it["segment_id"], {"speaker_id": "narrator"})
    S3.commit_s3(ctx, b["id"])
    run_until_idle(engine)
    ed = ctx.db.one("SELECT * FROM editions WHERE book_id=?", (b["id"],))
    J.pause_book(ctx, b["id"])
    J.ensure_job(ctx, b["id"], ed["id"], "S4")          # e.g. glossary edit while paused
    assert J.job_for(ctx, b["id"], ed["id"])["state"] == "paused"
    run_until_idle(engine)
    assert J.job_for(ctx, b["id"], ed["id"])["state"] == "paused"
    switch_language(ctx, b["id"], "ja")
    switch_language(ctx, b["id"], "ko")                   # explicit re-activation resumes
    assert J.job_for(ctx, b["id"], ed["id"])["state"] == "queued"
