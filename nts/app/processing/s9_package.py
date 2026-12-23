"""S9 – MP3 packaging on complete-utterance boundaries + WebVTT + timing index (§7, §7.1, AT-13/35/36/37/39).

* parts are cut only between complete utterances, chapter (or volume) boundaries first;
* each part's time axis starts at 0 ms; cue times come from the real PCM sample
  counts (including inserted pauses) and are checked against the encoded MP3;
* WebVTT text is exactly the S5 sentence text; VTT/timings/search map are all
  derived from the same `audio_timings` rows (DB is the source of truth);
* unchanged parts (same audio + settings) are reused from the previous S9 version.
"""
from __future__ import annotations

import os
import shutil

import numpy as np

from app.context import Ctx
from app.domain.model import PAUSES_MS
from app.processing import reading as R
from app.processing import vtt
from app.processing.editions import edition_settings
from app.processing.s6_voice import current_voice_map
from app.processing.s8_tts import segment_audio
from app.processing.snapshots import commit_snapshot, create_snapshot, get_snapshot, register_artifact, update_stats
from app.providers.audio.ffmpeg import FFmpegAudioProcessor
from app.providers.audio.wav import read_wav, resample, silence, wav_bytes
from app.scheduler.steps import GateError, StepResult
from app.storage.db import jdump, jload, new_id, utcnow
from app.storage.files import sha256_file, stable_hash

TARGET_RMS = 0.08


def _settings_key(st: dict) -> dict:
    return {k: st[k] for k in ("part_mode", "part_target_minutes", "part_target_mb", "part_grouping", "bitrate_kbps",
                               "sample_rate", "channels", "normalize_loudness")}


GAP_FACTOR = {"quick": 0.5, "cut": 0.25, "hesitate": 1.6, "shock": 2.2}
KEEP_SILENCE = ("hesitate", "shock")      # an emotional pause is never shortened by the clips' own silence


def pause_for(base_ms: int, code: str | None, trail_ms: int, lead_ms: int) -> int:
    """Pause before a line from the acting analysis (TASK-077): quick reply / interruption shorter, hesitation /
    stunned silence longer; silence the TTS clips already have at the joint is taken off (not for the emotional
    pauses), never below 40 % of the planned pause."""
    ms = int(round(base_ms * GAP_FACTOR.get(code or "normal", 1.0)))
    if code == "shock":
        ms = max(ms, 900)
    if code not in KEEP_SILENCE:
        ms = max(int(ms * 0.4), ms - trail_ms - lead_ms)
    return max(0, ms)


def plan_parts(ctx: Ctx, ed: dict) -> list[dict]:
    return list(iter_parts(ctx, ed))


def iter_parts(ctx: Ctx, ed: dict):
    """Yield ordered parts one by one (bounded memory): {volume_id, chapter_id, items:[{type:'audio'|'pause', ...}]}."""
    st = edition_settings(ed)
    s5 = ed["s5_snapshot_id"]
    vm = current_voice_map(ctx, ed["id"])
    rp = R.plan_for(ctx, ed)  # reading options (TASK-074): skipped titles / post information are not packaged
    if st["part_mode"] == "size":
        target_ms = int(float(st["part_target_mb"]) * 1024 * 1024 * 8 / (int(st["bitrate_kbps"]) * 1000) * 1000)
    else:
        target_ms = int(float(st["part_target_minutes"]) * 60_000)
    target_ms = max(1, target_ms)
    from app.processing.expression import for_edition
    ex = for_edition(ctx, ed)      # acting analysis (TASK-077): pause before a line, edge silence of the clips
    prev_trail = 0
    cur: dict | None = None
    done_part: list[dict] = []
    part_no = 0
    prev_ch = prev_vol = None
    pending_pause = 0
    chapter_ms: dict[str, int] = {}
    if st["part_grouping"] == "volume":  # first pass: chapter lengths for boundary-first packing
        for r in R.iter_read(ctx, ed, p=rp):
            a = segment_audio(ctx, ed, r, vm)
            chapter_ms[r["chapter_id"]] = chapter_ms.get(r["chapter_id"], 0) + (a["duration_ms"] if a else 0)

    def new_part(vol, ch):
        if cur is not None and cur["items"]:
            done_part.append(cur)
        return {"volume_id": vol, "chapter_id": ch, "items": [], "dur": 0, "exception": None}

    def finish(p):
        nonlocal part_no
        part_no += 1
        p["part_no"] = part_no
        p["base_name"] = f"part_{part_no:04d}"
        from app.processing.rerun import nonce
        p["content_hash"] = stable_hash({"items": [(x.get("loc"), x.get("sha256"), x.get("ms")) for x in p["items"]],
                                         "settings": _settings_key(st), "lang": ed["target_language"]} |
                                        ({"rerun": nonce(ed, "S9")} if nonce(ed, "S9") else {}))
        return p

    for r in ctx.db.iter("SELECT * FROM localized_segments WHERE snapshot_id=? ORDER BY sequence", (s5,)):
        lid = r["localized_segment_id"]
        if lid in rp.skip:
            # not read under the reading options: leaves a paragraph pause and keeps its chapter/volume boundary for
            # the next read segment (a skipped chapter title → the chapter pause; the title pause needs a title read)
            pending_pause = max(pending_pause, PAUSES_MS["paragraph"])
            continue
        if not r["spoken"] and lid in rp.add:
            r = R.adjust(r, rp)
        boundary = None
        if r["volume_id"] != prev_vol:
            boundary = "volume"
        elif r["chapter_id"] != prev_ch:
            boundary = "chapter"
        if not r["spoken"]:
            pending_pause = max(pending_pause, PAUSES_MS["separator"] if r["non_spoken_reason"] == "decorative_separator"
                                else PAUSES_MS["paragraph"])
            if boundary:
                prev_vol, prev_ch = r["volume_id"], r["chapter_id"]
                if boundary == "volume" or st["part_grouping"] == "chapter":
                    if cur is not None and cur["items"]:
                        done_part.append(cur)
                    cur = None
            while done_part:
                yield finish(done_part.pop(0))
            continue
        a = segment_audio(ctx, ed, r, vm)
        if not a:
            raise GateError(f"no verified audio for {r['localized_segment_id']} (S8 incomplete)")
        if boundary == "volume" or (boundary == "chapter" and st["part_grouping"] == "chapter"):
            if cur is not None and cur["items"]:
                done_part.append(cur)
            cur = None
            pending_pause = 0
        gap = 0
        if cur is not None and cur["items"]:
            if boundary == "chapter":
                gap = PAUSES_MS["chapter"]
            elif r["paragraph_start"]:
                gap = PAUSES_MS["paragraph"]
            else:
                gap = PAUSES_MS["sentence"]
            if cur["items"][-1].get("kind") == "title":
                gap = max(gap, PAUSES_MS["title"])
            gap = max(gap, pending_pause)
            if ex.perf and boundary != "chapter" and gap:
                gap = pause_for(gap, ex.gap(r), prev_trail, int((jload(a.get("diagnostics"), {}) or {}).get("lead_ms") or 0))
        prev_trail = int((jload(a.get("diagnostics"), {}) or {}).get("trail_ms") or 0)
        need = gap + a["duration_ms"]
        if cur is None:
            cur = new_part(r["volume_id"], r["chapter_id"])
            gap = 0
        elif boundary == "chapter" and cur["items"] and cur["dur"] + gap + chapter_ms.get(r["chapter_id"], 0) > target_ms:
            cur = new_part(r["volume_id"], r["chapter_id"])  # prefer the chapter boundary over a mid-chapter cut
            gap = 0
        elif cur["items"] and cur["dur"] + need > target_ms:
            cur = new_part(r["volume_id"], r["chapter_id"])  # complete-utterance boundary inside a long chapter
            gap = 0
        if gap:
            cur["items"].append({"type": "pause", "ms": gap})
            cur["dur"] += gap
        cur["items"].append({"type": "audio", "loc": r["localized_segment_id"], "text": r["localized_text"],
                             "kind": r["kind"], "audio_id": a["id"], "path": a["rel_path"], "sha256": a["sha256"],
                             "duration_ms": a["duration_ms"], "chapter_id": r["chapter_id"]})
        cur["dur"] += a["duration_ms"]
        if len([i for i in cur["items"] if i["type"] == "audio"]) == 1 and a["duration_ms"] > target_ms:
            cur["exception"] = f"single complete utterance ({a['duration_ms']} ms) exceeds part target ({target_ms} ms)"
        pending_pause = 0
        prev_vol, prev_ch = r["volume_id"], r["chapter_id"]
        while done_part:
            yield finish(done_part.pop(0))
    if cur is not None and cur["items"]:
        done_part.append(cur)
    while done_part:
        yield finish(done_part.pop(0))


def s9_step(ctx: Ctx, job: dict, audio: FFmpegAudioProcessor | None = None) -> StepResult:
    audio = audio or FFmpegAudioProcessor()
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (job["edition_id"],))
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (ed["book_id"],))
    s8 = get_snapshot(ctx, ed["s8_snapshot_id"])
    if not s8 or s8["status"] != "committed" or jload(s8["input_snapshot_ids"], {}).get("S5") != ed["s5_snapshot_id"]:
        raise GateError("S9 requires a committed S8 snapshot for the current S5")
    rk = R.plan_for(ctx, ed).key
    if (jload(s8["input_snapshot_ids"], {}) or {}).get("reading") != rk:
        # the reading options changed after this S8 was made: S8 first (cached clips re-used), then S9
        return StepResult("stage_done", next_stage="S8", detail="읽기 옵션 변경 – S8(합성 대상)부터 다시 진행")
    from app.processing.expression import acting_key, fingerprint as expr_fp
    if (jload(s8["input_snapshot_ids"], {}) or {}).get("expr") != expr_fp(ctx, ed):
        # acting instructions changed after this S8: S8 first (only the changed lines are synthesized), then S9
        return StepResult("stage_done", next_stage="S8", detail="연기 지시 변경 – S8부터 다시 진행(바뀐 대사만 합성)")
    st = edition_settings(ed)
    from app.processing.rerun import nonce
    inputs = {"S8": s8["id"], "settings": _settings_key(st)} | ({"rerun": nonce(ed, "S9")} if nonce(ed, "S9") else {}) | \
        ({"acting": acting_key(ctx, ed["book_id"])} if acting_key(ctx, ed["book_id"]) else {})
    cur = get_snapshot(ctx, ed["s9_snapshot_id"])
    if cur and cur["status"] == "committed" and jload(cur["input_snapshot_ids"], {}) == inputs:
        return StepResult("job_done", detail="S9 결과 재사용(입력 변경 없음)")
    draft = ctx.db.one("SELECT * FROM stage_snapshots WHERE edition_id=? AND stage='S9' AND status='draft' "
                       "ORDER BY version DESC LIMIT 1", (ed["id"],))
    if draft is None or jload(draft["input_snapshot_ids"], {}) != inputs:
        if draft:
            with ctx.db.tx():
                ctx.db.update("stage_snapshots", {"id": draft["id"]}, {"status": "superseded"})
        draft = create_snapshot(ctx, book_id=ed["book_id"], edition_id=ed["id"], stage="S9", inputs=inputs,
                                provider="ffmpeg", model=audio.version(), config=_settings_key(st))
    stats = jload(draft["stats_json"], {}) or {}
    if not stats.get("plan"):
        stats["plan"] = _write_plan(ctx, ed, draft)
        update_stats(ctx, draft["id"], plan=stats["plan"])
        return StepResult("progress", completed=0, total=len(stats["plan"]) + 1, unit_type="mp3_part", unit_id="plan",
                          checkpoint_id=draft["id"])
    plan = stats["plan"]
    done = set(stats.get("parts_done", []))
    total = len(plan) + 1
    for meta in plan:
        if meta["base_name"] in done:
            continue
        p = jload(ctx.files.read_text(meta["plan_path"]))
        est = int(p["dur"] / 1000 * int(st["bitrate_kbps"]) * 1000 / 8) + p["dur"] * 100
        ctx.files.ensure_free(est, ctx.settings.min_free_disk_mb)
        _package_part(ctx, book, ed, draft, p, st, audio, total_parts=len(plan))
        done.add(meta["base_name"])
        update_stats(ctx, draft["id"], parts_done=sorted(done), parts_total=len(plan))
        return StepResult("progress", completed=len(done), total=total, unit_type="mp3_part", unit_id=meta["base_name"],
                          checkpoint_id=draft["id"])
    return _finalize(ctx, book, ed, draft, plan, st)


def _write_plan(ctx: Ctx, ed: dict, draft: dict) -> list[dict]:
    """Stream the part plan to per-part JSON files; keep only a small index in the snapshot stats."""
    out = f"{_out_dir(ctx, ed, draft['id'])}/plan"
    index = []
    for p in iter_parts(ctx, ed):
        rel = f"{out}/{p['base_name']}.json"
        ctx.files.atomic_write_json(rel, p)
        index.append({"base_name": p["base_name"], "part_no": p["part_no"], "plan_path": rel, "dur": p["dur"],
                      "volume_id": p["volume_id"], "chapter_id": p["chapter_id"]})
    return index


def _out_dir(ctx: Ctx, ed: dict, snap_id: str) -> str:
    return f"{ctx.files.edition_dir(ed['book_id'], ed['id'])}/audio/{snap_id}"


def _package_part(ctx: Ctx, book: dict, ed: dict, draft: dict, p: dict, st: dict, audio: FFmpegAudioProcessor,
                  total_parts: int) -> None:
    out = _out_dir(ctx, ed, draft["id"])
    tdir = f"{ctx.files.edition_dir(ed['book_id'], ed['id'])}/timed_text/{draft['id']}"
    mp3_rel, vtt_rel, tim_rel = f"{out}/{p['base_name']}.mp3", f"{tdir}/{p['base_name']}.vtt", f"{tdir}/{p['base_name']}.timings.jsonl"
    with ctx.db.tx():
        old = ctx.db.one("SELECT id FROM audio_parts WHERE snapshot_id=? AND part_no=?", (draft["id"], p["part_no"]))
        if old:
            ctx.db.execute("DELETE FROM audio_timings WHERE part_id=?", (old["id"],))
            ctx.db.execute("DELETE FROM audio_parts WHERE id=?", (old["id"],))
    reused = _try_reuse(ctx, ed, p, mp3_rel)
    pid = new_id("part")
    if reused:
        cues, pcm_ms, probe = reused["cues"], reused["duration_ms"], {"duration_ms": reused["probe_duration_ms"]}
    else:
        sr = None
        chunks, cues, pos = [], [], 0
        for it in p["items"]:
            if it["type"] == "pause":
                if sr is None:
                    continue
                sil = silence(it["ms"], sr)
                chunks.append(sil)
                pos += len(sil)
                continue
            a, asr = read_wav(ctx.files.abs(it["path"]))
            if sr is None:
                sr = asr
            if asr != sr:
                a = resample(a, asr, sr)
            if st["normalize_loudness"] and len(a):
                rms = float(np.sqrt(np.mean(a ** 2)))
                if rms > 1e-4:
                    a = a * min(TARGET_RMS / rms, 4.0)
                peak = float(np.max(np.abs(a)))
                if peak > 0.98:
                    a = a * (0.98 / peak)
            start = pos
            chunks.append(a)
            pos += len(a)
            cues.append({"id": it["loc"], "start_ms": int(round(start * 1000 / sr)),
                         "end_ms": int(round(pos * 1000 / sr)), "text": it["text"]})
        pcm = np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.float32)
        pcm_ms = int(round(len(pcm) * 1000 / sr)) if sr else 0
        wav_rel = f"{out}/{p['base_name']}.wav"
        ctx.files.atomic_write_bytes(wav_rel, wav_bytes(pcm, sr or 24000))
        tmp_mp3 = ctx.files.abs(f"{out}/.tmp_{p['base_name']}.mp3")
        vols = {v["id"]: v for v in ctx.db.all("SELECT * FROM volumes WHERE book_id=?", (book["id"],))}
        tags = {"title": f"{book['title']} – {p['base_name']}", "album": f"{book['title']} [{ed['target_language']}]",
                "artist": "AI narration (Qwen3-TTS)", "track": f"{p['part_no']}/{total_parts}",
                "language": ed["target_language"],
                "comment": f"volume {vols.get(p['volume_id'], {}).get('ordinal')}, chapter {p['chapter_id']}"}
        audio.encode_mp3(ctx.files.abs(wav_rel), tmp_mp3, sample_rate=int(st["sample_rate"]), channels=int(st["channels"]),
                         bitrate_kbps=int(st["bitrate_kbps"]), tags=tags)
        os.replace(tmp_mp3, ctx.files.abs(mp3_rel))
        if not st.get("keep_intermediate_wav", True):
            os.unlink(ctx.files.abs(wav_rel))
        probe = audio.probe(ctx.files.abs(mp3_rel))
    problems = []
    tol = 120
    if abs(probe["duration_ms"] - pcm_ms) > tol:
        problems.append(f"encoded duration {probe['duration_ms']} ms differs from PCM {pcm_ms} ms")
    content = vtt.build(cues)
    problems += vtt.validate(content, cues, probe["duration_ms"])
    vsha, _ = ctx.files.atomic_write_text(vtt_rel, content)
    tl = "".join(jdump({"edition_id": ed["id"], "mp3_snapshot_id": draft["id"], "part": p["base_name"],
                        "localized_segment_id": c["id"], "start_ms": c["start_ms"], "end_ms": c["end_ms"],
                        "text": c["text"]}) + "\n" for c in cues)
    ctx.files.atomic_write_text(tim_rel, tl)
    status = "ok" if not problems else "needs_review"
    with ctx.db.tx():
        ctx.db.insert("audio_parts", {
            "id": pid, "edition_id": ed["id"], "snapshot_id": draft["id"], "part_no": p["part_no"],
            "volume_id": p["volume_id"], "chapter_id": p["chapter_id"], "base_name": p["base_name"], "rel_path": mp3_rel,
            "vtt_path": vtt_rel, "timings_path": tim_rel, "sha256": sha256_file(ctx.files.abs(mp3_rel)), "vtt_sha256": vsha,
            "size": os.path.getsize(ctx.files.abs(mp3_rel)), "duration_ms": pcm_ms, "probe_duration_ms": probe["duration_ms"],
            "first_segment_id": cues[0]["id"] if cues else None, "last_segment_id": cues[-1]["id"] if cues else None,
            "segment_count": len(cues), "exception_reason": p["exception"], "status": status,
            "verification": jdump({"problems": problems, "content_hash": p["content_hash"], "reused": bool(reused),
                                   "probe": probe})})
        ctx.db.conn.executemany("INSERT INTO audio_timings(edition_id,mp3_snapshot_id,part_id,localized_segment_id,cue_id,"
                                "start_ms,end_ms) VALUES(?,?,?,?,?,?,?)",
                                [(ed["id"], draft["id"], pid, c["id"], vtt.safe_cue_id(c["id"]), c["start_ms"], c["end_ms"])
                                 for c in cues])
    ctx.log.app("mp3_part_packaged", book_id=book["id"], edition_id=ed["id"], stage_id="S9", unit_id=p["base_name"],
                duration_ms=pcm_ms, probe_duration_ms=probe["duration_ms"], status=status, reused=bool(reused),
                file=mp3_rel, level="INFO" if status == "ok" else "WARNING")


def _try_reuse(ctx: Ctx, ed: dict, p: dict, mp3_rel: str) -> dict | None:
    """Reuse an identical part from an earlier S9 version (hard link or copy) – no re-encode."""
    for old in ctx.db.all("SELECT * FROM audio_parts WHERE edition_id=? AND status='ok' AND verification LIKE ? "
                          "ORDER BY rowid DESC", (ed["id"], f'%"content_hash": "{p["content_hash"]}"%')):
        if not ctx.files.exists(old["rel_path"]) or sha256_file(ctx.files.abs(old["rel_path"])) != old["sha256"]:
            continue
        dst = ctx.files.abs(mp3_rel)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            dst.unlink()
        try:
            os.link(ctx.files.abs(old["rel_path"]), dst)
        except OSError:
            shutil.copy2(ctx.files.abs(old["rel_path"]), dst)
        cues = []
        texts = {x["loc"]: x["text"] for x in p["items"] if x["type"] == "audio"}
        for t in ctx.db.all("SELECT * FROM audio_timings WHERE part_id=? ORDER BY start_ms", (old["id"],)):
            cues.append({"id": t["localized_segment_id"], "start_ms": t["start_ms"], "end_ms": t["end_ms"],
                         "text": texts.get(t["localized_segment_id"], "")})
        return {"cues": cues, "duration_ms": old["duration_ms"], "probe_duration_ms": old["probe_duration_ms"]}
    return None


def _finalize(ctx: Ctx, book: dict, ed: dict, draft: dict, parts: list, st: dict) -> StepResult:
    rows = ctx.db.all("SELECT * FROM audio_parts WHERE snapshot_id=? ORDER BY part_no", (draft["id"],))
    problems = []
    if len(rows) != len(parts):
        problems.append(f"part count {len(rows)} != planned {len(parts)}")
    # coverage: every spoken S5 segment exactly once, in order (streamed comparison)
    exp_iter = ({"localized_segment_id": r["localized_segment_id"]} for r in R.iter_read(ctx, ed))
    got_iter = ctx.db.iter("SELECT t.localized_segment_id FROM audio_timings t JOIN audio_parts p ON p.id=t.part_id "
                           "WHERE t.mp3_snapshot_id=? ORDER BY p.part_no, t.start_ms", (draft["id"],))
    n_exp = n_got = 0
    mismatch = None
    import itertools
    for e, g in itertools.zip_longest(exp_iter, got_iter):
        n_exp += 1 if e else 0
        n_got += 1 if g else 0
        if mismatch is None and (e or {}).get("localized_segment_id") != (g or {}).get("localized_segment_id"):
            mismatch = ((e or {}).get("localized_segment_id"), (g or {}).get("localized_segment_id"))
    if mismatch:
        problems.append(f"audio coverage/order mismatch: {n_got} cues vs {n_exp} spoken segments, first diff {mismatch}")
    bad = [r["base_name"] for r in rows if r["status"] != "ok"]
    out = _out_dir(ctx, ed, draft["id"])
    tdir = f"{ctx.files.edition_dir(ed['book_id'], ed['id'])}/timed_text/{draft['id']}"
    report = {"parts": len(rows), "problems": problems, "parts_needing_review": bad,
              "exceptions": [{"part": r["base_name"], "reason": r["exception_reason"]} for r in rows if r["exception_reason"]],
              "total_duration_ms": sum(r["duration_ms"] or 0 for r in rows),
              "note": "coverage/order verified against S5; pronunciation accuracy is not implied"}
    sha_r, size_r = ctx.files.atomic_write_json(f"{out}/verification_report.json", report)
    if problems or bad:
        update_stats(ctx, draft["id"], verification=report)
        return StepResult("review", waiting_reason="waiting_mp3_review",
                          detail=f"MP3 검증 문제: {problems or bad}", unit_type="mp3_part")
    vols = {v["id"]: v for v in ctx.db.all("SELECT * FROM volumes WHERE book_id=?", (book["id"],))}
    playlist = "#EXTM3U\n" + "".join(f"#EXTINF:{(r['duration_ms'] or 0) // 1000},{book['title']} {r['base_name']}\n"
                                     f"{r['base_name']}.mp3\n" for r in rows)
    sha_p, size_p = ctx.files.atomic_write_text(f"{out}/playlist.m3u", playlist)
    manifest = {"book_id": book["id"], "edition_id": ed["id"], "stage": "S9", "snapshot_id": draft["id"],
                "target_language": ed["target_language"], "settings": _settings_key(st),
                "input_snapshot_ids": jload(draft["input_snapshot_ids"], {}),
                "parts": [{"part_no": r["part_no"], "file": f"{r['base_name']}.mp3", "vtt": f"{r['base_name']}.vtt",
                           "timings": f"{r['base_name']}.timings.jsonl", "volume_id": r["volume_id"],
                           "volume_ordinal": vols.get(r["volume_id"], {}).get("ordinal"), "chapter_id": r["chapter_id"],
                           "first_segment_id": r["first_segment_id"], "last_segment_id": r["last_segment_id"],
                           "segment_count": r["segment_count"], "duration_ms": r["duration_ms"],
                           "probe_duration_ms": r["probe_duration_ms"], "sha256": r["sha256"], "vtt_sha256": r["vtt_sha256"],
                           "size": r["size"], "exception_reason": r["exception_reason"]} for r in rows]}
    sha_m, size_m = ctx.files.atomic_write_json(f"{out}/manifest.json", manifest)
    w = ctx.files.atomic_writer(f"{tdir}/search_index.jsonl")
    for t in ctx.db.iter("SELECT t.*, p.base_name, p.part_no FROM audio_timings t JOIN audio_parts p ON p.id=t.part_id "
                         "WHERE t.mp3_snapshot_id=? ORDER BY p.part_no, t.start_ms", (draft["id"],)):
        w.write(jdump({"localized_segment_id": t["localized_segment_id"], "part_no": t["part_no"],
                       "file": t["base_name"] + ".mp3", "start_ms": t["start_ms"], "end_ms": t["end_ms"]}) + "\n")
    w.__exit__(None, None, None)
    for rel, s, z, k in ((f"{out}/verification_report.json", sha_r, size_r, "verification"),
                         (f"{out}/playlist.m3u", sha_p, size_p, "playlist"), (f"{out}/manifest.json", sha_m, size_m, "manifest"),
                         (f"{tdir}/search_index.jsonl", w.sha256, w.size, "search_index")):
        register_artifact(ctx, book_id=book["id"], edition_id=ed["id"], stage="S9", rel_path=rel, kind=k, sha256=s,
                          size=z, snapshot_id=draft["id"])
    for r in rows:
        for rel, k, s in ((r["rel_path"], "mp3", r["sha256"]), (r["vtt_path"], "vtt", r["vtt_sha256"]),
                          (r["timings_path"], "timings", None)):
            register_artifact(ctx, book_id=book["id"], edition_id=ed["id"], stage="S9", rel_path=rel, kind=k, sha256=s,
                              size=os.path.getsize(ctx.files.abs(rel)), snapshot_id=draft["id"])
    commit_snapshot(ctx, draft["id"], stats={"parts": len(rows), "total_duration_ms": report["total_duration_ms"]},
                    manifest_sha=sha_m)
    return StepResult("job_done", detail=f"MP3 오디오북 완성: {len(rows)}개 파트")


def repackage(ctx: Ctx, edition_id: str) -> None:
    """Re-run S9 only (e.g. after changing part settings): reuses S8 audio, no TTS calls."""
    from app.scheduler import jobs as J
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))
    d = ctx.db.one("SELECT * FROM stage_snapshots WHERE edition_id=? AND stage='S9' AND status='draft' ORDER BY version DESC "
                   "LIMIT 1", (edition_id,))
    if d:
        with ctx.db.tx():
            ctx.db.update("stage_snapshots", {"id": d["id"]}, {"status": "superseded"})
    J.ensure_job(ctx, ed["book_id"], edition_id, "S9")
