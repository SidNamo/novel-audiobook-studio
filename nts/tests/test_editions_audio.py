"""Edition-level behaviour: alignment/transfer, staleness & reuse, unsupported TTS language, MP3 parts
(AT-07, AT-08, AT-13, AT-17, AT-26, AT-27, AT-37, AT-38, AT-39)."""
from __future__ import annotations

import json

import pytest

from app.processing import s3_review as S3
from app.processing import s5_review as S5
from app.processing import s6_voice as S6
from app.processing import vtt
from app.processing.editions import set_style, switch_language, update_settings
from app.processing.exports import listing
from app.processing.search import search
from app.processing.s9_package import repackage
from app.scheduler import jobs as J
from tests.conftest import run_until_idle, set_route
from tests.fakes import FakeQwenModel
from tests.test_pipeline_e2e import drive_source

MERGE_TEXT = """Chapter 1

"Run MERGE_ME now," Alice said.
"No way!" Bob shouted.
The end came at 3 o'clock.
"""


def _source_done(ctx, engine, fake_groq, text=None, target="ko"):
    b = drive_source(ctx, engine, fake_groq, **({"text": text} if text else {}), target=target)
    for it in ctx.db.all("SELECT * FROM source_review_items WHERE status='pending' AND book_id=?", (b["id"],)):
        if it["segment_id"]:
            S3.set_annotation(ctx, b["id"], it["segment_id"], {"speaker_id": "narrator", "kind": "narration"})
        else:
            S3.resolve_merge_item(ctx, b["id"], it["id"], "dismiss")
    S3.commit_s3(ctx, b["id"])
    run_until_idle(engine)
    return ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],))


def _approve_and_finish(ctx, engine, edition_id):
    r = S6.approve_all(ctx, edition_id)
    assert not r["missing"], r
    run_until_idle(engine)


def test_multi_speaker_merge_split_by_alignment(ctx, engine, fake_groq):
    """AT-07: the translator merged two speakers → alignment model splits it back, speakers kept."""
    text = 'Chapter 1\n\n"Run MERGE_ME now." "No way!"\nAlice and Bob argued.\n'
    b = _source_done(ctx, engine, fake_groq, text=text)
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    assert fake_groq.count("alignment") == 1
    rows = ctx.db.all("SELECT * FROM localized_segments WHERE snapshot_id=? ORDER BY sequence", (ed["s4_snapshot_id"],))
    split = [r for r in rows if json.loads(r["alignment"]).get("aligned_by") == "alignment_model"]
    assert len(split) == 2 and all(len(json.loads(r["source_segment_ids"])) == 1 for r in split)


def test_multi_speaker_merge_unresolved_goes_to_review(ctx, engine, fake_groq):
    set_route(ctx, "alignment")  # alignment assist disabled → must not guess a speaker
    text = 'Chapter 1\n\n"Run MERGE_ME now." "No way!"\nAlice and Bob argued.\n'
    b = _source_done(ctx, engine, fake_groq, text=text)
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["stage"] == "S5" and j["waiting_reason"] == "waiting_localization_review"
    d = S5._draft(ctx, ed["id"])
    items = ctx.db.all("SELECT * FROM localization_review_items WHERE s4_snapshot_id=? AND status='pending'", (d["id"],))
    merge = [i for i in items if i["item_type"] == "multi_speaker_merge"][0]
    row = S5._row(ctx, d["id"], merge["localized_segment_id"])
    assert row["speaker_id"] is None
    with pytest.raises(ValueError):
        S5.accept(ctx, ed["id"], merge["id"])  # cannot be accepted blindly
    parts = row["localized_text"].split('" "')
    chars = {c["name"]: c["id"] for c in S3.characters_with_stats(ctx, b["id"])}
    spk = [c for c in chars.values() if c.startswith("char_")] or ["narrator"]
    S5.split_segment(ctx, ed["id"], row["localized_segment_id"],
                     [{"text": parts[0] + '"', "speaker_id": spk[0]}, {"text": '"' + parts[1], "speaker_id": spk[-1]}])
    for it in ctx.db.all("SELECT * FROM localization_review_items WHERE s4_snapshot_id=? AND status='pending'", (d["id"],)):
        S5.accept(ctx, ed["id"], it["id"])
    S5.commit_s5(ctx, ed["id"])
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (ed["id"],))
    assert ed["translation_completed"] == 1
    # S3 source annotations untouched by S5 edits
    s3_rows = ctx.db.all("SELECT * FROM source_annotations WHERE snapshot_id=?", (b["s3_snapshot_id"],))
    assert all(r["speaker_id"] for r in s3_rows if r["kind"] != "other")


def test_protected_string_broken_by_model_is_rejected(ctx, engine, fake_groq):
    """AT-28: model drops the placeholder → validation fails → retried → never stored as success."""
    fake_groq.break_placeholders = True
    b = drive_source(ctx, engine, fake_groq)
    for it in ctx.db.all("SELECT * FROM source_review_items WHERE status='pending'"):
        S3.set_annotation(ctx, b["id"], it["segment_id"], {"speaker_id": "narrator"})
    S3.commit_s3(ctx, b["id"])
    run_until_idle(engine)
    ed = ctx.db.one("SELECT * FROM editions WHERE book_id=?", (b["id"],))
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["waiting_reason"] == "waiting_translation_review", j
    assert ed["s4_snapshot_id"] is None
    fake_groq.break_placeholders = False
    from app.processing.s4_translate import retry_failed
    retry_failed(ctx, ed["id"])
    run_until_idle(engine)
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (ed["id"],))
    rows = ctx.db.all("SELECT * FROM localized_segments WHERE snapshot_id=?", (ed["s4_snapshot_id"],))
    assert any("asdfi3n312rfsda" in r["localized_text"] for r in rows)


def test_style_glossary_s3_voice_and_part_changes_reuse(ctx, engine, fake_groq):
    """AT-08/17/37: change scopes only re-run what they must."""
    b = _source_done(ctx, engine, fake_groq)
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    _approve_and_finish(ctx, engine, ed["id"])
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (ed["id"],))
    first_s9 = ed["s9_snapshot_id"]
    analysis = fake_groq.count("analysis")
    clone_calls = sum(1 for c in FakeQwenModel.calls if c[0] == "clone")
    # 1) MP3 part settings only → S9 only, no TTS, VTT regenerated, old version kept
    update_settings(ctx, ed["id"], {"part_target_minutes": 0.1})
    repackage(ctx, ed["id"])
    run_until_idle(engine)
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (ed["id"],))
    assert ed["s9_snapshot_id"] != first_s9
    assert sum(1 for c in FakeQwenModel.calls if c[0] == "clone") == clone_calls
    assert ctx.db.one("SELECT status FROM stage_snapshots WHERE id=?", (first_s9,))["status"] == "superseded"
    old_parts = ctx.db.all("SELECT * FROM audio_parts WHERE snapshot_id=?", (first_s9,))
    assert all(ctx.files.exists(p["rel_path"]) for p in old_parts)
    new_parts = ctx.db.all("SELECT * FROM audio_parts WHERE snapshot_id=? ORDER BY part_no", (ed["s9_snapshot_id"],))
    assert len(new_parts) > len(old_parts)
    # search links point to the CURRENT version only
    r = search(ctx, b["id"], "Alice", layer="source")
    pos = [p for x in r["results"] for p in x["positions"] if p.get("mapped")]
    assert pos and all(p["mp3_snapshot_id"] == ed["s9_snapshot_id"] for p in pos)
    # 2) style change → re-translation of this edition only, S2 untouched
    tr = fake_groq.count("translation")
    set_style(ctx, ed["id"], "localized")
    run_until_idle(engine)
    assert fake_groq.count("translation") > tr and fake_groq.count("analysis") == analysis
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (ed["id"],))
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["state"] == "completed", j  # voices still valid (profiles unchanged) → straight to MP3
    # 3) glossary change → only chunks containing the term re-translate
    from app.storage.db import new_id, utcnow
    with ctx.db.tx():
        ctx.db.insert("glossary_terms", {"id": new_id("gl"), "book_id": b["id"], "edition_id": ed["id"],
                                         "source_term": "grin", "target_term": "미소", "origin": "user",
                                         "updated_at": utcnow()})
    tr = fake_groq.count("translation")
    J.ensure_job(ctx, b["id"], ed["id"], "S4")
    run_until_idle(engine)
    assert fake_groq.count("translation") == tr + 1  # chapter 1 chunk only (chapter 2 reused)
    assert fake_groq.count("analysis") == analysis
    # the fake translator ignores the glossary → glossary_mismatch must be reviewed (never auto-passed)
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["waiting_reason"] == "waiting_localization_review"
    d = S5._draft(ctx, ed["id"])
    pend = ctx.db.all("SELECT * FROM localization_review_items WHERE s4_snapshot_id=? AND status='pending'", (d["id"],))
    assert {p["item_type"] for p in pend} == {"glossary_mismatch"}
    assert S5.bulk_accept(ctx, ed["id"], ["glossary_mismatch"]) == len(pend)
    S5.commit_s5(ctx, ed["id"])
    run_until_idle(engine)
    assert J.job_for(ctx, b["id"], ed["id"])["state"] == "completed"
    # 4) S3 speaker change → no re-translation (cache), transfer + TTS for affected speaker only
    tr = fake_groq.count("translation")
    seg = ctx.db.one("SELECT segment_id FROM source_annotations WHERE snapshot_id=? AND kind='dialogue' LIMIT 1",
                     (b["s3_snapshot_id"],))["segment_id"]
    S3.set_annotation(ctx, b["id"], seg, {"speaker_id": "system"})
    S3.commit_s3(ctx, b["id"])
    run_until_idle(engine)
    assert fake_groq.count("translation") == tr and fake_groq.count("analysis") == analysis
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (ed["id"],))
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["waiting_reason"] == "waiting_voice_approval"  # new speaker 'system' needs an approved voice
    before = len(FakeQwenModel.calls)
    _approve_and_finish(ctx, engine, ed["id"])
    synth = sum(len(c[1]) for c in FakeQwenModel.calls[before:] if c[0] == "clone")
    assert synth == 1, FakeQwenModel.calls[before:]  # only the re-assigned line is synthesized again
    assert J.job_for(ctx, b["id"], ed["id"])["state"] == "completed"


def test_unsupported_tts_language_translation_only(ctx, engine, fake_groq):
    """AT-27/38: Qwen does not support the target → S5 kept, TXT downloadable, no MP3, search unmapped."""
    b = _source_done(ctx, engine, fake_groq, target="ar")
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["state"] == "waiting_tts_language" and ed["translation_completed"] == 1, j
    assert ed["tts_language_supported"] == 0 and ed["s9_snapshot_id"] is None
    assert ctx.db.scalar("SELECT COUNT(*) FROM audio_parts") == 0
    files = [f["name"] for f in listing(ctx, b["id"], "S5", ed["id"])["files"]]
    assert any(n.endswith("full_translation_final.txt") for n in files)
    r = search(ctx, b["id"], "Alice", layer="source")
    assert r["results"] and all(not p["mapped"] for x in r["results"] for p in x["positions"])


def test_tiny_part_target_utterance_boundaries(ctx, engine, fake_groq):
    """AT-13: very small target → parts cut only between utterances, oversize utterance recorded."""
    b = _source_done(ctx, engine, fake_groq)
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    update_settings(ctx, ed["id"], {"part_target_minutes": 0.01})  # 600 ms
    _approve_and_finish(ctx, engine, ed["id"])
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (ed["id"],))
    parts = ctx.db.all("SELECT * FROM audio_parts WHERE snapshot_id=? ORDER BY part_no", (ed["s9_snapshot_id"],))
    spoken = ctx.db.scalar("SELECT COUNT(*) FROM localized_segments WHERE snapshot_id=? AND spoken=1", (ed["s5_snapshot_id"],))
    assert len(parts) == spoken  # one utterance per part, never cut inside
    assert all(p["exception_reason"] for p in parts)
    for p in parts:
        cues = vtt.parse(ctx.files.read_text(p["vtt_path"]))
        assert len(cues) == 1 and cues[0]["start_ms"] == 0 and cues[0]["end_ms"] <= p["probe_duration_ms"] + 60


def test_disk_full_waits_without_deleting(ctx, engine, fake_groq):
    """AT-39: low disk → waiting_storage, existing outputs kept, resumes after space is freed."""
    b = _source_done(ctx, engine, fake_groq)
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    s5_files = [a["rel_path"] for a in ctx.db.all("SELECT rel_path FROM artifacts WHERE edition_id=?", (ed["id"],))]
    ctx.settings.min_free_disk_mb = 10 ** 9
    S6.approve_all(ctx, ed["id"])
    run_until_idle(engine)
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["state"] == "waiting_storage" and j["stage"] == "S8"
    assert all(ctx.files.exists(p) for p in s5_files)
    ctx.settings.min_free_disk_mb = 1
    with ctx.db.tx():
        ctx.db.update("jobs", {"id": j["id"]}, {"next_retry_at": 0})
    run_until_idle(engine)
    assert J.job_for(ctx, b["id"], ed["id"])["state"] == "completed"


def test_language_switch_pauses_old_and_keeps_outputs(ctx, engine, fake_groq):
    """AT-14/25: one active edition per book; switching pauses the old job after its unit."""
    b = _source_done(ctx, engine, fake_groq)
    ko = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    assert J.job_for(ctx, b["id"], ko["id"])["waiting_reason"] == "waiting_voice_approval"
    ja = switch_language(ctx, b["id"], "ja")
    jk = J.job_for(ctx, b["id"], ko["id"])
    assert jk["state"] == "paused"
    assert ctx.db.scalar("SELECT COUNT(*) FROM editions WHERE book_id=? AND status='active'", (b["id"],)) == 1
    run_until_idle(engine)
    # inactive edition never progresses on its own
    assert J.job_for(ctx, b["id"], ko["id"])["state"] == "paused"
    ko2 = ctx.db.one("SELECT * FROM editions WHERE id=?", (ko["id"],))
    assert ko2["s5_snapshot_id"] == ko["s5_snapshot_id"] and ko2["status"] == "inactive"
    assert ctx.db.one("SELECT * FROM editions WHERE id=?", (ja["id"],))["s5_snapshot_id"]
