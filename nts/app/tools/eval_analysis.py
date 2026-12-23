"""Before / after evaluation of speaker + emotion + acting spans on scenarios with answers (TASK-077 stage 6).

    docker compose exec worker python -m app.admin eval-analysis --provider groq --limit 12
    docker compose exec worker python -m app.admin eval-tts --book BOOK_ID --limit 5

eval-analysis: each scenario (app/tools/eval_scenarios.json – requirement §28 cases) is analysed twice with the real
provider: 'before' = the existing S2 chunk analysis (one emotion per line), 'after' = S2P on the S2 result (zone
speaker, emotion bundle, spans). Scores against the answers: speaker accuracy, emotion hits (and 'laugh read as
joy' errors), span count inside the expected range, boundary near the expected word, tokens of each method. Real
calls → real (free-tier) usage, recorded in the usage ledger with stage EVAL. Re-running answers from the stored
responses (no new call) unless --fresh. The JSON report goes to data/eval/.

eval-tts: up to N lines of the book that have an acting instruction are synthesized on the Alibaba cloud twice
(instruction / off) – WAV files under data/eval/tts/<book>/ to listen to. Needs the worker container (cloud worker)
running and ALIBABA_TTS_ENABLED=true; uses a few characters of the daily cloud limit.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from app.domain.model import NARRATOR_ID, UNKNOWN_ID
from app.processing import performance as P
from app.storage.db import utcnow

SCENARIOS = Path(__file__).with_name("eval_scenarios.json")


def load(limit: int | None = None) -> list[dict]:
    sc = json.loads(SCENARIOS.read_text(encoding="utf-8"))["scenarios"]
    return sc[:limit] if limit else sc


def _segments(sc: dict) -> list[dict]:
    out = []
    for k, line in enumerate([x for x in sc["text"].split("\n") if x.strip()]):
        t = line.strip()
        hint = "dialogue" if t[:1] in "\"“" else "thought" if t[:1] in "'‘" else None
        out.append({"segment_id": f"{sc['id']}_{k:02d}", "text": t, "hint": hint})
    return out


def _registry(sc: dict) -> list[dict]:
    return [{"id": f"char_{i:03d}", "name": c["name"], "aliases": c.get("aliases", []), "provisional": False,
             "entity_type": "individual", "description": c.get("description") or "", "description_ko": c["name"],
             "gender": c.get("gender") or "unknown"} for i, c in enumerate(sc["characters"], 1)]


def _find(segs: list[dict], quote: str) -> dict | None:
    return next((s for s in segs if s["text"].startswith(quote) or quote in s["text"]), None)


def _speaker_ok(pred: str | None, want: str, ids: dict) -> bool:
    if want == "any":
        return True
    if want == "unknown":
        return pred in (None, UNKNOWN_ID)
    if want == "narrator":
        return pred == NARRATOR_ID
    return pred == ids.get(want)


def run(ctx, provider, limit: int | None = None, fresh: bool = False) -> dict:
    """provider: GroqAnalysisProvider on the client of the chosen text-AI provider."""
    tag = f"eval:{int(time.time())}" if fresh else "eval"
    results, totals = [], {"lines": 0, "before_speaker": 0, "after_speaker": 0, "emotion_lines": 0, "before_emotion": 0,
                           "after_emotion": 0, "joy_errors_before": 0, "joy_errors_after": 0, "span_lines": 0,
                           "spans_ok": 0, "cut_lines": 0, "cut_ok": 0, "failed": 0}
    for sc in load(limit):
        segs, reg = _segments(sc), _registry(sc)
        ids = {c["name"]: c["id"] for c in reg}
        valid = {c["id"] for c in reg}
        rec = {"id": sc["id"], "case": sc["case"], "lines": []}
        try:
            before = provider.analyze(segs, {"language": "ko", "book_id": "eval", "unit_id": f"{tag}:{sc['id']}:s2",
                                             "previous": [], "following": [], "recent_scenes": []}, reg, {})
            b_by = {a["segment_id"]: a for a in before.annotations}
            rows = []
            for i, s in enumerate(segs):
                a = b_by.get(s["segment_id"]) or {}
                rows.append({"segment_id": s["segment_id"], "sequence": i, "text": s["text"], "spoken": True,
                             "kind": a.get("kind") or ("dialogue" if s["hint"] else "narration"),
                             "speaker_id": a.get("speaker_id") or UNKNOWN_ID, "locked": False, "candidates": []})
            req = {"scene": None, "chars": [{"id": c["id"], "n": c["name"], **({"al": c["aliases"]} if c["aliases"] else {}),
                                             **({"g": c["gender"]} if c["gender"] != "unknown" else {})} for c in reg],
                   "zones": [{"id": "z1", "segs": [({"id": r["segment_id"], "k": "u", "t": r["text"], "sp": r["speaker_id"]}
                                                    if P.is_speech(r) else {"id": r["segment_id"], "k": "n", "t": r["text"]})
                                                   for r in rows]}]}
            after = provider.analyze_performance(req, {"book_id": "eval", "unit_id": f"{tag}:{sc['id']}:s2p",
                                                       "language": "Korean",
                                                       "n_units": sum(1 for r in rows if P.is_speech(r))},
                                                 lambda d, _i: P.parse_answer(d, {"z1": rows}, valid))
        except Exception as e:  # noqa: BLE001 – one scenario failing must not stop the evaluation
            totals["failed"] += 1
            rec["error"] = f"{type(e).__name__}: {e}"[:300]
            results.append(rec)
            continue
        for ans in sc["answers"]:
            s = _find(segs, ans["quote"])
            if not s:
                continue
            b = b_by.get(s["segment_id"]) or {}
            u = after["utts"].get(s["segment_id"]) or {}
            line = {"text": s["text"], "want": ans.get("speaker"), "before": b.get("speaker_id"), "after": u.get("sp"),
                    "before_emotion": b.get("emotion"), "after_emotion": u.get("e"),
                    "spans": [s["text"][x["a"]:x["b"]] for x in u.get("spans") or []]}
            totals["lines"] += 1
            line["before_ok"] = _speaker_ok(b.get("speaker_id"), ans["speaker"], ids)
            line["after_ok"] = _speaker_ok(u.get("sp"), ans["speaker"], ids)
            totals["before_speaker"] += line["before_ok"]
            totals["after_speaker"] += line["after_ok"]
            if ans.get("emotion_any"):
                totals["emotion_lines"] += 1
                totals["before_emotion"] += b.get("emotion") in ans["emotion_any"]
                totals["after_emotion"] += u.get("e") in ans["emotion_any"]
            for bad in ans.get("not_emotion") or []:
                totals["joy_errors_before"] += b.get("emotion") == bad
                totals["joy_errors_after"] += u.get("e") == bad
            if ans.get("spans"):
                lo, hi = ans["spans"]
                totals["span_lines"] += 1
                line["spans_ok"] = lo <= len(line["spans"]) <= hi
                totals["spans_ok"] += line["spans_ok"]
            if ans.get("cut_near"):
                totals["cut_lines"] += 1
                k = s["text"].find(ans["cut_near"])
                bounds = [x["a"] for x in (u.get("spans") or [])[1:]]
                line["cut_ok"] = k >= 0 and any(abs(b_ - k) <= 3 for b_ in bounds)
                totals["cut_ok"] += line["cut_ok"]
            rec["lines"].append(line)
        results.append(rec)
    tokens = {}
    for kind in ("s2", "s2p"):
        r = ctx.db.one("SELECT COUNT(*) n, SUM(prompt_tokens) p, SUM(completion_tokens) c, SUM(usage_source='unknown') u "
                       "FROM api_requests WHERE book_id='eval' AND unit_id LIKE ?", (f"{tag}:%:{kind}",))
        tokens[kind] = {"requests": r["n"] or 0, "prompt_tokens": r["p"] or 0, "completion_tokens": r["c"] or 0,
                        "unknown_usage": r["u"] or 0}
    pct = lambda a, b: round(100 * a / b, 1) if b else None  # noqa: E731
    summary = {"speaker_accuracy_before_pct": pct(totals["before_speaker"], totals["lines"]),
               "speaker_accuracy_after_pct": pct(totals["after_speaker"], totals["lines"]),
               "emotion_hit_before_pct": pct(totals["before_emotion"], totals["emotion_lines"]),
               "emotion_hit_after_pct": pct(totals["after_emotion"], totals["emotion_lines"]),
               "laugh_as_joy_before": totals["joy_errors_before"], "laugh_as_joy_after": totals["joy_errors_after"],
               "span_count_ok_pct": pct(totals["spans_ok"], totals["span_lines"]),
               "boundary_near_expected_pct": pct(totals["cut_ok"], totals["cut_lines"]),
               "tokens": tokens, "scenarios_failed": totals["failed"]}
    return {"at": utcnow(), "provider": getattr(provider, "name", None), "model": getattr(provider, "model", None),
            "note": "감정은 '대략 맞는 범주' 기준, 실제 연기 품질은 음성을 들어서 판단해야 합니다(eval-tts).",
            "summary": summary, "totals": totals, "scenarios": results}


def tts_samples(ctx, book_id: str, limit: int = 5, wait_s: float = 600.0) -> dict:
    """Synthesize up to `limit` instructed lines twice (instruction / off) on the cloud and save the WAVs."""
    from app.processing import expression as EX
    cur = P.current(ctx, book_id)
    picked = [p for p in cur.values() if (p.get("d") or len(p.get("spans") or []) > 1 or (p.get("i") or 1) >= 2)][:limit]
    out_dir = ctx.files.abs(f"eval/tts/{book_id}")
    out_dir.mkdir(parents=True, exist_ok=True)
    jobs = []
    for p in picked:
        try:
            jobs.append((p["segment_id"], EX.preview(ctx, book_id, p["segment_id"])))
        except ValueError as e:
            jobs.append((p["segment_id"], {"error": str(e)}))
    index = []
    end = time.time() + wait_s
    for seg, j in jobs:
        item = {"segment_id": seg, **{k: j.get(k) for k in ("text", "instruction", "error")}, "files": {}}
        for mode, tid in (j.get("tasks") or {}).items():
            while True:
                state, data, err = EX.preview_audio(ctx, tid)
                if data is not None or state == "failed" or time.time() > end:
                    break
                time.sleep(2)
            if data is not None:
                f = out_dir / f"{seg}_{mode}.wav"
                f.write_bytes(data)
                item["files"][mode] = {"path": str(f), "state": state}
            else:
                item["files"][mode] = {"state": state, "error": err}
        index.append(item)
    (out_dir / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"dir": str(out_dir), "items": index}
