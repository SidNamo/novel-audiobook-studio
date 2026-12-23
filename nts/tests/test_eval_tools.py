"""Evaluation commands (TASK-077 stage 6) run end to end against the fakes: scoring, token accounting and the report
file of `eval-analysis`; the WAV pairs of `eval-tts`. The numbers here say nothing about real model quality – the
user runs the commands on the server with the real provider."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from app import admin
from app.providers.analysis.groq_analysis import GroqAnalysisProvider
from app.providers.text_ai import make_client
from app.tools import eval_analysis as EV
from tests.test_alibaba import cloud  # noqa: F401  (fixture)
from tests.test_expression import done_book  # noqa: F401  (fixture)


def test_scenarios_cover_the_requirement_cases():
    sc = EV.load()
    assert len(sc) >= 12 and {"two_people", "same_speaker_twice", "three_people", "nickname_honorific", "late_reveal",
                               "ambiguous", "monologue", "hidden_emotion", "fake_laugh", "escalation", "no_split"} <= \
        {s["id"] for s in sc}
    for s in sc:
        segs = EV._segments(s)
        for a in s["answers"]:
            assert EV._find(segs, a["quote"]), (s["id"], a["quote"])   # every answer points at a real line


def test_eval_analysis_runs_scores_and_counts_tokens(ctx, fake_groq):
    client = make_client("groq", ctx.settings, ctx.db, ctx.log, transport=fake_groq.transport())
    res = EV.run(ctx, GroqAnalysisProvider(client, ctx.settings.text_model("analysis")), limit=4)
    s = res["summary"]
    assert s["scenarios_failed"] == 0 and res["totals"]["lines"] >= 8
    assert s["tokens"]["s2"]["requests"] == 4 and s["tokens"]["s2p"]["requests"] == 4
    assert s["tokens"]["s2p"]["prompt_tokens"] > 0 and s["speaker_accuracy_after_pct"] is not None
    # a second run re-uses the stored answers (no new calls) unless --fresh
    n = len(fake_groq.calls)
    EV.run(ctx, GroqAnalysisProvider(client, ctx.settings.text_model("analysis")), limit=4)
    assert len(fake_groq.calls) == n
    # the admin command writes the report under data/eval/
    rc = admin._eval(SimpleNamespace(cmd="eval-analysis", provider="groq", limit=2, fresh=True), client=client)
    assert rc == 0 and len(fake_groq.calls) == n + 4
    rep = sorted(Path(ctx.settings.data_dir, "eval").glob("analysis_groq_*.json"))
    assert rep and json.loads(rep[-1].read_text())["summary"]["tokens"]["s2"]["requests"] >= 2


def test_eval_tts_writes_both_versions(ctx, engine, cloud, done_book):  # noqa: F811
    b, _ed = done_book
    res = EV.tts_samples(ctx, b["id"], limit=1, wait_s=30)
    it = res["items"][0]
    assert it["instruction"] and set(it["files"]) == {"instruction", "off"}
    for f in it["files"].values():
        assert Path(f["path"]).read_bytes()[:4] == b"RIFF"
    assert Path(res["dir"], "index.json").exists()
