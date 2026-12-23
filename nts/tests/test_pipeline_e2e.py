"""End-to-end pipeline with fake Groq (HTTP level) and fake Qwen3-TTS (model level) + real FFmpeg.

Covers AT-03/04/05/06/09/10/11/12/25/28/33/35/36 in mock form. Real Groq/GPU
verification is NOT implied by these tests.
"""
from __future__ import annotations

import json
import zipfile

import pytest

from app.processing import s1_preprocess as S1
from app.processing import s3_review as S3
from app.processing import s5_review as S5
from app.processing import s6_voice as S6
from app.processing import vtt
from app.processing.editions import switch_language
from app.processing.exports import build_zip, listing
from app.processing.search import search
from app.scheduler import jobs as J
from tests.conftest import GROQ_KEY, SAMPLE_EN, confirm_import, run_until_idle, upload


def _job(ctx, book_id, edition_id=None):
    return J.job_for(ctx, book_id, edition_id)


def drive_source(ctx, engine, fake_groq, text=SAMPLE_EN, target="ko", source="en", auto_speakers=False):
    # strict S3 gate by default here (book setting auto_assign_speakers=false): these tests use the one
    # unattributable line as a review stop; the default automatic assignment is tested in test_traits_extras.py
    book = upload(ctx, text, target=target, auto_speakers=auto_speakers)
    run_until_idle(engine)
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],))
    assert b["source_language"] == source
    assert b["import_confirmed"] == 1  # unambiguous single TXT → S0 auto-confirmed, S1 ran
    if not b["s1_snapshot_id"]:
        # AT-03: S1 waits for review → nothing may call S2/S4 before S1 is committed
        assert fake_groq.count("analysis") == 0 and fake_groq.count("translation") == 0
    j = _job(ctx, book["id"])
    if "asdfi3n312rfsda" in text:
        assert j["stage"] == "S1" and j["waiting_reason"] == "waiting_preprocess_review", j
        assert fake_groq.count("analysis") == 0
        b = ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],))
        prot = ctx.db.all("SELECT * FROM protected_spans WHERE snapshot_id=?", (b["s1_draft_id"],))
        assert any(p["text"] == "asdfi3n312rfsda" for p in prot)
        S1.bulk_approve_safe(ctx, b["s1_draft_id"])
        S1.commit_s1(ctx, book["id"])
        J.ensure_job(ctx, book["id"], None, "S2")
        run_until_idle(engine)
    return ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],))


def test_full_pipeline_en_to_ko_then_ja(ctx, engine, fake_groq):
    b = drive_source(ctx, engine, fake_groq)
    j = _job(ctx, b["id"])
    # one ambiguous line → S3 review; S4 must not start (AT-10)
    assert j["stage"] == "S3" and j["waiting_reason"] == "waiting_speaker_review", j
    assert fake_groq.count("translation") == 0
    items = ctx.db.all("SELECT * FROM source_review_items WHERE status='pending'")
    assert len(items) == 1
    chars = {c["name"]: c["id"] for c in S3.characters_with_stats(ctx, b["id"])}
    assert {"Alice", "Bob"} <= set(chars)
    S3.set_annotation(ctx, b["id"], items[0]["segment_id"], {"speaker_id": chars["Bob"], "kind": "dialogue"})
    S3.commit_s3(ctx, b["id"])
    analysis_calls = fake_groq.count("analysis")
    run_until_idle(engine)
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],))
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    ej = _job(ctx, b["id"], ed["id"])
    assert ed["target_language"] == "ko" and ed["identity"] == 0
    # S5 auto-committed (no risk), S6 generated voices → waiting for the single bulk approval
    assert ed["s5_snapshot_id"], ej
    assert ej["stage"] == "S7" and ej["waiting_reason"] == "waiting_voice_approval", ej
    # protected string preserved byte-for-byte in the Korean translation (AT-28)
    rows = ctx.db.all("SELECT * FROM localized_segments WHERE snapshot_id=?", (ed["s5_snapshot_id"],))
    alien = [r for r in rows if "asdfi3n312rfsda" in r["localized_text"]]
    assert alien and all("asdfi3n312rfsda" in json.loads(r["preserved_spans"]) for r in alien)
    assert any("가" <= ch <= "힣" for ch in rows[1]["localized_text"])
    view = S6.approval_view(ctx, ed["id"])
    assert view["rows"][0]["character_id"] == "narrator"
    for r in view["rows"]:
        cand = r["candidates"][0]
        assert cand["valid"], cand["invalid_reason"]
        kinds = [s["sample_kind"] for s in cand["samples"]]
        assert kinds.count("reference") == 1 and kinds.count("test") >= 2
        assert cand["ref_text"] == cand["samples"][0]["text"] or any(s["text"] == cand["ref_text"] for s in cand["samples"])
    res = S6.approve_all(ctx, ed["id"])
    assert not res["missing"] and res["s8_queued"]
    run_until_idle(engine)
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (ed["id"],))
    ej = _job(ctx, b["id"], ed["id"])
    assert ej["state"] == "completed", ej
    parts = ctx.db.all("SELECT * FROM audio_parts WHERE snapshot_id=? ORDER BY part_no", (ed["s9_snapshot_id"],))
    assert parts and all(p["status"] == "ok" for p in parts)
    # every spoken segment (narration, titles, dialogue...) has a cue, in order (AT-12/35)
    spoken = [r["localized_segment_id"] for r in ctx.db.all(
        "SELECT localized_segment_id FROM localized_segments WHERE snapshot_id=? AND spoken=1 ORDER BY sequence",
        (ed["s5_snapshot_id"],))]
    cues = []
    for p in parts:
        content = ctx.files.read_text(p["vtt_path"])
        parsed = vtt.parse(content)
        assert parsed[0]["start_ms"] == 0
        cues += [c["id"] for c in parsed]
        assert ctx.files.abs(p["rel_path"]).stat().st_size > 0
    assert cues == spoken
    # search → MP3 position (AT-36)
    r = search(ctx, b["id"], "Alice", layer="source")
    assert r["total"] >= 3
    assert any(pos.get("mapped") for res_ in r["results"] for pos in res_["positions"])
    # stage ZIP downloads with usage + logs + manifest (AT-29/34)
    for st in ["S0", "S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8", "S9"]:
        path, info = build_zip(ctx, b["id"], st)
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            assert {"usage.csv", "usage.json", "logs/app.jsonl", "logs/progress.jsonl", "logs/errors.jsonl",
                    "manifest.json"} <= names, (st, names)
            man = json.loads(zf.read("manifest.json"))
            assert man["file_count"] == len(names) - 1
            blob = b"".join(zf.read(n) for n in names)
            assert GROQ_KEY.encode() not in blob
            assert str(ctx.settings.data_dir).encode() not in blob
        path.unlink()
    lst = listing(ctx, b["id"], "S5")
    assert any(f["name"].endswith("full_translation_final.txt") for f in lst["files"])
    assert any("/volumes/" in f["name"] and f["name"].endswith(".txt") for f in lst["files"])
    lst = listing(ctx, b["id"], "S9")
    assert any(f["name"].endswith(".vtt") for f in lst["files"]) and any(f["name"].endswith(".mp3") for f in lst["files"])

    # ---- AT-05/25: later Japanese edition reuses S1–S3; Korean outputs remain available
    s1, s2, s3 = b["s1_snapshot_id"], b["s2_snapshot_id"], b["s3_snapshot_id"]
    ko_ed = ed
    switch_language(ctx, b["id"], "ja")
    run_until_idle(engine)
    b2 = ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],))
    assert (b2["s1_snapshot_id"], b2["s2_snapshot_id"], b2["s3_snapshot_id"]) == (s1, s2, s3)
    assert fake_groq.count("analysis") == analysis_calls  # 0 new source-analysis calls
    ja = ctx.db.one("SELECT * FROM editions WHERE id=?", (b2["active_edition_id"],))
    assert ja["target_language"] == "ja" and ja["s5_snapshot_id"]
    ko = ctx.db.one("SELECT * FROM editions WHERE id=?", (ko_ed["id"],))
    assert ko["status"] == "inactive" and ko["s9_snapshot_id"] == ko_ed["s9_snapshot_id"]
    for p in parts:
        assert ctx.files.exists(p["rel_path"]) and ctx.files.exists(p["vtt_path"])
    # switching back reuses everything (no new translation calls)
    tcalls = fake_groq.count("translation")
    switch_language(ctx, b["id"], "ko")
    run_until_idle(engine)
    assert fake_groq.count("translation") == tcalls
    ko = ctx.db.one("SELECT * FROM editions WHERE id=?", (ko_ed["id"],))
    assert ko["status"] == "active" and ko["s9_snapshot_id"] == ko_ed["s9_snapshot_id"]


def test_identity_edition_no_translation_calls(ctx, engine, fake_groq):
    b = drive_source(ctx, engine, fake_groq, target="en")
    items = ctx.db.all("SELECT * FROM source_review_items WHERE status='pending'")
    for it in items:
        S3.set_annotation(ctx, b["id"], it["segment_id"], {"speaker_id": "narrator", "kind": "narration"})
    S3.commit_s3(ctx, b["id"])
    run_until_idle(engine)
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],))
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    assert ed["identity"] == 1 and ed["s5_snapshot_id"]
    assert fake_groq.count("translation") == 0 and fake_groq.count("profiles") == 0  # AT-06
