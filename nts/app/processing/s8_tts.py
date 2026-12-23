"""S8 – TTS of every spoken localized segment with approved voices (§6.3, AT-12/16/39/44).

Narration, titles, dialogue, thoughts, system text and sound effects are all
synthesized (any `spoken` segment). Results are cached by input hash
(text + voice_version + language + model): re-runs reuse verified audio and only
changed segments are synthesized again.
"""
from __future__ import annotations

import re
import statistics

import numpy as np

from app.context import Ctx
from app.domain import languages
from app.processing import reading as R
from app.processing.s6_voice import current_voice_map, ordered_rows
from app.processing.snapshots import commit_snapshot, create_snapshot, get_snapshot, register_artifact, review_event
from app.providers.tts.remote import WorkerLost
from app.providers.audio.wav import analyze, silence, wav_bytes
from app.scheduler import jobs as J
from app.scheduler.steps import GateError, StepResult
from app.storage.db import jdump, jload, new_id, utcnow
from app.storage.files import stable_hash

BATCH = 8
PIECE_GAP_MS = 120
_SENT = re.compile(r"(?<=[.!?。！？…])\s+|(?<=[。！？])")
_CLAUSE = re.compile(r"(?<=[,;:、，；：])\s*")


def split_for_tts(text: str, max_chars: int) -> list[str]:
    """Split only at sentence/clause punctuation or spaces – never inside a word (§6.3)."""
    text = text.strip()
    if len(text) <= max_chars:
        return [text]
    out: list[str] = []
    for level in (_SENT, _CLAUSE):
        parts = [p for p in level.split(text) if p.strip()]
        if len(parts) > 1:
            cur = ""
            for p in parts:
                cand = (cur + " " + p).strip() if cur else p
                if len(cand) <= max_chars or not cur:
                    cur = cand
                else:
                    out.append(cur)
                    cur = p
            if cur:
                out.append(cur)
            res = []
            for o in out:
                res.extend(split_for_tts(o, max_chars) if len(o) > max_chars and o != text else [o])
            return res
    words = text.split(" ")
    if len(words) > 1:
        cur = ""
        for w in words:
            cand = (cur + " " + w).strip() if cur else w
            if len(cand) <= max_chars or not cur:
                cur = cand
            else:
                out.append(cur)
                cur = w
        if cur:
            out.append(cur)
        return out
    return [text]  # unbreakable token run (e.g. CJK without punctuation) – keep whole


def input_hash(text: str, voice_version_id: str, language: str, model: str, rerun: int = 0,
               instruction: str | None = None) -> str:
    return stable_hash({"t": text, "v": voice_version_id, "l": language, "m": model, "split": "v1"} |
                       ({"rerun": rerun} if rerun else {}) | ({"i": instruction} if instruction else {}))


def audio_hash(ctx: Ctx, ed: dict, r: dict, v: dict) -> str:
    """input_hash of a segment incl. its acting instruction (TASK-077; None when the engine cannot use one, so the
    hash – and every cached clip – stays as before)."""
    from app.processing.expression import for_edition
    return input_hash(r["localized_text"], v["id"], ed["target_language"], ctx.settings.qwen_tts_model, _rr(ed),
                      for_edition(ctx, ed).instruction(r))


def _rr(ed: dict) -> int:
    from app.processing.rerun import nonce
    return nonce(ed, "S8")


def _valid_s7(ctx: Ctx, ed: dict) -> bool:
    s7 = get_snapshot(ctx, ed["s7_snapshot_id"])
    if not s7 or s7["status"] != "committed":
        return False
    inp = jload(s7["input_snapshot_ids"], {})
    vm = current_voice_map(ctx, ed["id"])
    need = {r["character_id"] for r in ordered_rows(ctx, ed)}
    return inp.get("S5") == ed["s5_snapshot_id"] and inp.get("voices") == {k: vm[k]["id"] for k in sorted(need) if k in vm} \
        and need <= set(vm)


class _NoActivity:
    """Activity sink when S8 runs without a worker (tests, tools)."""

    def phase(self, name: str, **fields) -> None:
        pass

    def update(self, **fields) -> None:
        pass

    def progress(self, done: int, total: int, unit_id: str | None = None) -> None:
        pass

    def mem(self, when: str, **fields) -> None:
        pass


FRAME_HZ = 12.5        # Qwen3-TTS 12Hz codec: 24000 Hz / 1920 samples per codec frame (qwen-tts 0.1.1 tokenizer v2)
RECENT_N = 10          # synthesized segments the speed (RTF) and the ETA are measured on
MIN_ETA_SAMPLES = 3
# typical speaking rate (non-space characters per second) – only used for the generation cap, never shown as a speed
_CPS = {"ko": 7.0, "ja": 8.0, "zh": 5.0}


def expected_seconds(text: str, language: str) -> float:
    n = len("".join((text or "").split()))
    return max(1.0, n / _CPS.get((language or "").split("-")[0], 14.0))


def token_cap(text: str, language: str, factor: float) -> int:
    """max_new_tokens for one piece: expected speech length × factor + 2 s, in codec frames. A generation that hits
    it did not stop by itself (runaway) and is flagged '길이 이상' instead of growing memory and time without end."""
    return int((expected_seconds(text, language) * factor + 2.0) * FRAME_HZ) + 1


def batch_size(ctx: Ctx, tts) -> int | None:
    """TTS_BATCH_SIZE, or automatic: 1 on the CPU (one sentence at a time – bounded memory, progress per segment);
    None on a GPU = the previous behaviour (BATCH segments per step, a speaker's pieces in one call).
    Remote (nts-worker): always 1 piece per call = one task; the worker batches tasks of one voice itself."""
    if getattr(tts, "remote", False):
        return 1
    if ctx.settings.tts_batch_size:
        return ctx.settings.tts_batch_size
    dev = getattr(tts, "device", None) or ctx.settings.qwen_device or "auto"
    return None if str(dev).startswith("cuda") else 1


def _speaker_names(ctx: Ctx, ed: dict) -> dict[str, str]:
    names = {c["id"]: c["name"] for c in ctx.db.all("SELECT id, name FROM characters WHERE book_id=?", (ed["book_id"],))}
    for p in ctx.db.all("SELECT character_id, display_name FROM localized_profiles WHERE edition_id=?", (ed["id"],)):
        if p["display_name"]:
            names[p["character_id"]] = p["display_name"]
    names.setdefault("narrator", "내레이터")
    return names


def _reusable_hashes(ctx: Ctx, ed: dict) -> set[str]:
    return {r["input_hash"] for r in ctx.db.all("SELECT DISTINCT input_hash FROM audio_segments WHERE edition_id=? AND "
                                                "status IN ('ok','accepted','flagged')", (ed["id"],))}


def _plan(ctx: Ctx, ed: dict, vm: dict, failed: dict, rp: R.Plan | None = None) -> dict:
    """Before synthesis: how many spoken segments really need the model (the rest re-uses verified audio), their
    characters (ETA basis) and the speakers whose voice-clone prompt is needed, in order of first use.
    Spoken = read under the reading options (TASK-074: titles / post information)."""
    have = _reusable_hashes(ctx, ed)
    model, rr = ctx.settings.qwen_tts_model, _rr(ed)
    total = synth = chars = 0
    speakers: list[str] = []
    for r in R.iter_read(ctx, ed, p=rp):
        total += 1
        v = vm.get(r["speaker_id"])
        if r["localized_segment_id"] in failed or not v:
            continue
        if audio_hash(ctx, ed, r, v) in have:
            continue
        synth += 1
        chars += len("".join((r["localized_text"] or "").split()))
        if r["speaker_id"] not in speakers:
            speakers.append(r["speaker_id"])
    return {"total": total, "synth": synth, "reuse": total - synth - len(failed), "synth_chars": chars,
            "speakers": speakers, "at": utcnow()}


def speed(stats: dict) -> dict:
    """Measured speed of the recent synthesized segments: real-time factor (wall time ÷ audio length) and ETA for the
    characters still to synthesize. `eta_at` is None ('계산 중') until MIN_ETA_SAMPLES segments were measured."""
    import datetime as dt
    rec = (stats.get("recent") or [])[-RECENT_N:]
    out = {"samples": len(rec), "rtf": None, "eta_at": None, "eta_s": None}
    wall = sum(x[0] for x in rec)
    audio = sum(x[1] for x in rec)
    chars = sum(x[2] for x in rec)
    if audio > 0:
        out["rtf"] = round(wall / audio, 2)
    plan = stats.get("plan") or {}
    if len(rec) >= MIN_ETA_SAMPLES and chars > 0:
        left = max(0, int(plan.get("synth_chars", 0)) - int(stats.get("synth_chars_done", 0)))
        eta_s = left * (wall / 1000.0) / chars
        out["eta_s"] = int(eta_s)
        out["eta_at"] = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=eta_s)).isoformat(timespec="seconds")
    return out


def s8_step(ctx: Ctx, job: dict, tts, act=None) -> StepResult:
    act = act or _NoActivity()
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (job["edition_id"],))
    if not ed["s5_snapshot_id"]:
        raise GateError("S8 requires committed S5")
    if not _valid_s7(ctx, ed):
        raise GateError("S8 blocked: every required speaker voice must be approved (S7)")
    s5 = ed["s5_snapshot_id"]
    rp = R.plan_for(ctx, ed)  # reading options (titles / post information); empty = default = unchanged inputs
    inputs = {"S5": s5, "S7": ed["s7_snapshot_id"], "model": ctx.settings.qwen_tts_model} | \
        ({"rerun": _rr(ed)} if _rr(ed) else {}) | R.s8_input(rp)
    from app.processing.expression import fingerprint as _expr_fp
    if _expr_fp(ctx, ed):   # acting instructions changed → S8 runs again (only changed lines are synthesized)
        inputs["expr"] = _expr_fp(ctx, ed)
    cur = get_snapshot(ctx, ed["s8_snapshot_id"])
    if cur and cur["status"] == "committed" and jload(cur["input_snapshot_ids"], {}) == inputs:
        return StepResult("stage_done", next_stage="S9", detail="S8 결과 재사용(입력 변경 없음)")
    draft = ctx.db.one("SELECT * FROM stage_snapshots WHERE edition_id=? AND stage='S8' AND status='draft' "
                       "ORDER BY version DESC LIMIT 1", (ed["id"],))
    if draft is None or jload(draft["input_snapshot_ids"], {}) != inputs:
        if draft:
            with ctx.db.tx():
                ctx.db.update("stage_snapshots", {"id": draft["id"]}, {"status": "superseded"})
        draft = create_snapshot(ctx, book_id=ed["book_id"], edition_id=ed["id"], stage="S8", inputs=inputs,
                                provider="qwen3-tts", model=ctx.settings.qwen_tts_model)
    from app.processing.snapshots import update_stats
    stats = jload(draft["stats_json"], {}) or {}
    total = R.count_read(ctx, ed, rp)
    cursor = stats.get("cursor", -1)
    vm = current_voice_map(ctx, ed["id"])
    failed = stats.get("failed") or {}
    if not stats.get("synth_done") and (cursor == -1 or not stats.get("plan")):
        # start of a scan: count the real synthesis work first, so the screens show N/total before the model loads
        plan = _plan(ctx, ed, vm, failed, rp)
        stats.update(plan=plan, synth_chars_done=0, synth_count=0)
        update_stats(ctx, draft["id"], plan=plan, synth_chars_done=0, synth_count=0)
    plan = stats.get("plan") or {}
    act.progress(int(stats.get("done", 0)), total)
    act.update(snapshot_id=draft["id"], total=total, done=int(stats.get("done", 0)), synth_total=plan.get("synth"),
               synth_done=int(stats.get("synth_count", 0)), reused=plan.get("reuse"), audio_ms=int(stats.get("audio_ms", 0)),
               failed=len(failed), **speed(stats))
    # nothing to synthesize (e.g. only the reading options changed and every clip is cached): no TTS model needed –
    # the check runs before the first real synthesis instead
    checked = plan.get("synth") != 0
    if checked:
        w = _tts_gate(ctx, ed, tts)
        if w is not None:
            return w
    if not stats.get("synth_done"):
        remaining = max(0, total - int(stats.get("done", 0)))
        ctx.files.ensure_free(int(remaining) * 300_000, ctx.settings.min_free_disk_mb)
        if checked:
            _prepare_voices(ctx, ed, vm, plan, tts, act)
        bs = batch_size(ctx, tts)
        want = bs or BATCH
        todo, reused, audio_ms, done = [], 0, 0, int(stats.get("done", 0))
        last = None
        for r in R.iter_read(ctx, ed, after=cursor, p=rp, page=200):
            last = r
            done += 1
            if r["localized_segment_id"] in failed:
                continue  # the worker died on it repeatedly – left for S8 review
            v = vm.get(r["speaker_id"])
            if not v:
                raise GateError(f"no approved voice for speaker {r['speaker_id']}")
            ih = audio_hash(ctx, ed, r, v)
            ex = ctx.db.one("SELECT * FROM audio_segments WHERE edition_id=? AND input_hash=? AND status IN "
                            "('ok','accepted','flagged') ORDER BY created_at DESC LIMIT 1", (ed["id"], ih))
            if ex and _file_ok(ctx, ex):
                if ex["localized_segment_id"] != r["localized_segment_id"]:
                    _link_existing(ctx, ed, r, ex)
                reused += 1
                audio_ms += int(ex["duration_ms"] or 0)
                if reused >= 400:
                    break
                continue
            todo.append((r, ih, v))
            if len(todo) >= want:
                break
        if todo and not checked:  # a clip the plan counted as cached is gone: the model is needed after all
            w = _tts_gate(ctx, ed, tts)
            if w is not None:
                return w
            _prepare_voices(ctx, ed, vm, {**plan, "speakers": [t[0]["speaker_id"] for t in todo]}, tts, act)
        if last is not None:
            if todo and hasattr(tts, "prefetch") and ctx.settings.remote_prefetch:
                # remote workers: queue this batch's pieces and the next sentences now, so every connected worker
                # (and a GPU's batch) has work while the sentences are assembled one by one
                calls = _calls(ctx, ed, todo)
                calls += _lookahead(ctx, ed, vm, failed, last["sequence"], ctx.settings.remote_prefetch - len(calls), rp)
                tts.prefetch(calls)
            try:
                made, synth = _synth_rows(ctx, ed, todo, vm, tts, bs, act, draft["id"],
                                          _speaker_names(ctx, ed) if todo else {})
            except WorkerLost as e:
                return _skip_lost(ctx, ed, draft, stats, todo, e, total)
            audio_ms += sum(x[1] for x in synth)
            recent = ((stats.get("recent") or []) + [list(x) for x in synth])[-RECENT_N:]
            st2 = {"cursor": last["sequence"], "done": done, "synthesized": stats.get("synthesized", 0) + made,
                   "reused": stats.get("reused", 0) + reused, "audio_ms": int(stats.get("audio_ms", 0)) + audio_ms,
                   "recent": recent, "synth_count": int(stats.get("synth_count", 0)) + made,
                   "synth_chars_done": int(stats.get("synth_chars_done", 0)) + sum(x[2] for x in synth)}
            if made and stats.get("remote_lost_run"):
                st2["remote_lost_run"] = 0
            update_stats(ctx, draft["id"], **st2)
            sp = speed({**stats, **st2})
            act.update(done=done, total=total, synth_done=st2["synth_count"], audio_ms=st2["audio_ms"],
                       last_segment_id=last["localized_segment_id"], **sp)
            if made:
                act.mem("after_segment")
            return StepResult("progress", completed=done, total=total, unit_type="segment",
                              unit_id=last["localized_segment_id"], checkpoint_id=draft["id"],
                              eta_at=sp["eta_at"], own_eta=True)
        update_stats(ctx, draft["id"], synth_done=True)
    act.phase("finalize")
    return _finalize(ctx, ed, draft, total)


def _tts_gate(ctx: Ctx, ed: dict, tts) -> StepResult | None:
    """The TTS model is available and speaks the edition's language (raises / returns the wait result)."""
    caps = tts.capabilities()
    from app.processing.capabilities import store_qwen_caps
    store_qwen_caps(ctx, "tts", caps.as_dict())
    if not caps.available:
        from app.providers.base import ResourceUnavailable
        raise ResourceUnavailable(caps.reason or "TTS unavailable")
    extra = languages.parse_extra_tags(ctx.settings.qwen_extra_language_tags)
    if not languages.qwen_language_name(ed["target_language"], caps.languages, extra):
        return StepResult("wait", waiting_reason="waiting_tts_language",
                          detail=f"{ctx.settings.qwen_tts_model}가 {ed['target_language']}를 지원하지 않음")
    return None


def _voice_arg(ctx: Ctx, v: dict) -> dict:
    return {"id": v["id"], "ref_audio_abs": str(ctx.files.abs(v["ref_audio_path"])), "ref_text": v["ref_text"]}


def _calls(ctx: Ctx, ed: dict, todo: list) -> list[dict]:
    """The synthesize_batch calls _synth_rows will make for `todo` with one piece per call (remote batch size)."""
    lang, factor = ed["target_language"], ctx.settings.tts_max_tokens_factor
    from app.processing.expression import for_edition
    ex = for_edition(ctx, ed)
    out = []
    for r, _ih, v in todo:
        voice = _voice_arg(ctx, v)
        instr = ex.instruction(r)
        for piece in split_for_tts(r["localized_text"], ctx.settings.tts_max_chars):
            out.append({"texts": [piece], "voice": voice, "language": lang, "seed": None,
                        "max_new_tokens": token_cap(piece, lang, factor),
                        **({"instructions": [instr]} if instr else {})})
    return out


def _lookahead(ctx: Ctx, ed: dict, vm: dict, failed: dict, after_seq: int, limit: int,
               rp: R.Plan | None = None) -> list[dict]:
    """Calls of the next spoken sentences that will need the model (not re-usable audio), up to `limit` pieces."""
    if limit <= 0:
        return []
    model, rr = ctx.settings.qwen_tts_model, _rr(ed)
    todo = []
    pieces = 0
    import itertools
    for r in itertools.islice(R.iter_read(ctx, ed, after=after_seq, p=rp, page=4 * limit + 50), 4 * limit + 50):
        v = vm.get(r["speaker_id"])
        if r["localized_segment_id"] in failed or not v:
            continue
        ih = audio_hash(ctx, ed, r, v)
        if ctx.db.one("SELECT 1 FROM audio_segments WHERE edition_id=? AND input_hash=? AND status IN "
                      "('ok','accepted','flagged') LIMIT 1", (ed["id"], ih)):
            continue
        todo.append((r, ih, v))
        pieces += len(split_for_tts(r["localized_text"], ctx.settings.tts_max_chars))
        if pieces >= limit:
            break
    return _calls(ctx, ed, todo)[:limit]


def _skip_lost(ctx: Ctx, ed: dict, draft: dict, stats: dict, todo: list, e, total: int) -> StepResult:
    """A remote task lost its worker REMOTE_TASK_MAX_ATTEMPTS times (the sentence keeps killing nts-worker, e.g.
    out of memory): leave the sentence for S8 review like a local crash streak and go on. Two such sentences in a
    row point at the worker's settings, not the text: the job waits (waiting_resource) instead."""
    from app.processing.snapshots import update_stats
    from app.providers.base import ResourceUnavailable
    failed = dict(stats.get("failed") or {})
    ids = [it[0]["localized_segment_id"] for it in todo]
    for sid in ids:
        failed[sid] = {"reason": "worker_crash", "remote": True, "error": str(e)[:300], "at": utcnow()}
    run = int(stats.get("remote_lost_run") or 0) + 1
    update_stats(ctx, draft["id"], failed=failed, remote_lost_run=run)
    ctx.log.error("tts_segment_skipped", message="S8 sentence skipped – remote worker lost repeatedly: " + ", ".join(ids[:5]),
                  error_code="worker_lost", retryable=False, book_id=ed["book_id"], edition_id=ed["id"], stage_id="S8",
                  unit_id=ids[0] if ids else None, next_action="S8 review lists it; check nts-worker memory/device")
    if run >= 2:
        raise ResourceUnavailable("원격 TTS 워커가 서로 다른 문장 처리 중 연속으로 끊겼습니다(메모리 부족 의심). nts-worker의 "
                                  "WORKER_DEVICE·모델(QWEN_TTS_MODEL=…0.6B-Base)·메모리를 확인하세요. 30분 뒤 다시 시도하며 "
                                  "[▶ 진행]으로 바로 시도할 수 있습니다.", retry_after_s=1800, code="remote_worker_lost")
    return StepResult("progress", completed=int(stats.get("done", 0)), total=total, unit_type="segment",
                      unit_id=ids[0] if ids else None, checkpoint_id=draft["id"])


def _prepare_voices(ctx: Ctx, ed: dict, vm: dict, plan: dict, tts, act) -> None:
    """② 음성 복제 준비: build the voice-clone prompt of every speaker still to synthesize (k/N, the current speaker),
    once per worker process. Bounded by the prompt cache size (later speakers are prepared when first used)."""
    if not hasattr(tts, "prepare") or not hasattr(tts, "has_prompt"):
        return
    spk = [s for s in (plan.get("speakers") or []) if s in vm][:max(1, ctx.settings.tts_prompt_cache)]
    todo = [s for s in spk if not tts.has_prompt(vm[s]["id"])]
    if not todo:
        return
    names = _speaker_names(ctx, ed)
    n = len(spk)
    for s in todo:
        k = spk.index(s) + 1
        v = vm[s]
        act.phase("voice_prompt", unit=s, voice_k=k, voice_n=n, voice_name=names.get(s, s))
        tts.prepare({"id": v["id"], "ref_audio_abs": str(ctx.files.abs(v["ref_audio_path"])), "ref_text": v["ref_text"]})
    act.mem("voices_ready")


def _synth_rows(ctx: Ctx, ed: dict, todo: list, vm: dict, tts, bs: int | None, act, snapshot_id: str,
                names: dict) -> tuple[int, list[tuple[int, int, int]]]:
    """Synthesize the given (row, input_hash, voice) items. bs=None: one call per speaker group (GPU default);
    bs=N: at most N pieces per call. Returns (count, [(wall_ms, audio_ms, chars) per synthesized segment])."""
    import time as _t
    model = ctx.settings.qwen_tts_model
    lang = ed["target_language"]
    factor = ctx.settings.tts_max_tokens_factor
    from app.processing.expression import for_edition
    ex = for_edition(ctx, ed)
    groups: dict[str, list] = {}
    for it in todo:
        groups.setdefault(it[0]["speaker_id"], []).append(it)
    made, samples = 0, []
    for spk, items in groups.items():
        v = items[0][2]
        voice = _voice_arg(ctx, v)
        pieces, owners, instrs = [], [], []
        row_instr = [ex.instruction(r) for r, _ih, _v in items]
        for idx, (r, ih, _v) in enumerate(items):
            for p in split_for_tts(r["localized_text"], ctx.settings.tts_max_chars):
                pieces.append(p)
                owners.append(idx)
                instrs.append(row_instr[idx])
        caps_tok = [token_cap(p, lang, factor) for p in pieces]
        first = items[0][0]
        txt = (first["localized_text"] or "").strip()
        act.phase("synth", unit=first["localized_segment_id"], units=[it[0]["localized_segment_id"] for it in items],
                  seg={"id": first["localized_segment_id"], "seq": first["sequence"], "speaker_id": spk,
                       "speaker_name": names.get(spk, spk), "head": txt[:60] + ("…" if len(txt) > 60 else ""),
                       "chars": len(txt), "pieces": len(pieces), "segments": len(items), "started_at": utcnow()},
                  snapshot_id=snapshot_id)
        act.mem("before_segment")
        t0 = _t.monotonic()
        chunk = len(pieces) if bs is None else bs
        wavs: list = []
        sr = 24000
        for i in range(0, len(pieces), chunk):
            part = pieces[i:i + chunk]
            ins = instrs[i:i + chunk]
            kw = {"instructions": ins} if any(ins) and getattr(tts, "accepts_instructions", False) else {}
            w, sr = tts.synthesize_batch(part, voice, lang, max_new_tokens=max(caps_tok[i:i + chunk]), **kw)
            if len(w) != len(part):
                raise RuntimeError("TTS returned a different number of clips than requested")
            wavs.extend(w)
            del w
        wall_ms = int((_t.monotonic() - t0) * 1000)
        per: dict[int, list] = {}
        capped: dict[int, bool] = {}
        for j, (o, w) in enumerate(zip(owners, wavs)):
            per.setdefault(o, []).append(w)
            if len(w) / sr >= (caps_tok[j] / FRAME_HZ) * 0.97:
                capped[o] = True
        del wavs
        gchecks = _gender_check_first(ctx, ed, spk, v, items, per, sr, tts, voice)
        total_audio = sum(sum(len(c) for c in per[i]) for i in range(len(items))) or 1
        for idx, (r, ih, _v) in enumerate(items):
            clips = per[idx]
            audio = clips[0]
            for c in clips[1:]:
                audio = np.concatenate([audio, silence(PIECE_GAP_MS, sr), c])
            q = analyze(audio, sr, r["localized_text"])
            if idx in gchecks:
                q["gender_check"] = gchecks[idx]
                if gchecks[idx]["verdict"] == "mismatch":
                    q["issues"] = [*q["issues"], "gender_mismatch_suspected"]
            if capped.get(idx):
                q["issues"] = [*q["issues"], "length_cap_reached"]
                ctx.log.app("tts_length_cap", level="WARNING", book_id=ed["book_id"], edition_id=ed["id"],
                            stage_id="S8", unit_id=r["localized_segment_id"],
                            counts={"duration_ms": q["duration_ms"], "chars": len(r["localized_text"] or "")})
            share = sum(len(c) for c in clips) / total_audio
            seg_wall = int(wall_ms * share)
            rel = f"{ctx.files.edition_dir(ed['book_id'], ed['id'])}/audio/segments/{r['localized_segment_id']}_{ih[:10]}.wav"
            sha, _ = ctx.files.atomic_write_bytes(rel, wav_bytes(audio, sr))
            dev = str(getattr(tts, "device", "") or "")
            applied = bool(row_instr[idx]) and dev.endswith("alibaba-cloud")
            diag = {**q, "pieces": len(clips), "emotion_requested": r["emotion"], "delivery_requested": r["delivery"],
                    "instruction_requested": row_instr[idx],
                    "emotion_applied": ("instruction (Alibaba): " + row_instr[idx]) if applied else
                    ("not applied – this engine has no instruction control" if row_instr[idx] else
                     "neutral (Base VoiceClone has no instruction control)"),
                    "synth_wall_ms": seg_wall, "rtf": round(seg_wall / max(1, q["duration_ms"]), 3),
                    "device": getattr(tts, "device", None), "batch": bs or "group"}
            with ctx.db.tx():
                ctx.db.insert("audio_segments", {"id": new_id("aud"), "edition_id": ed["id"], "book_id": ed["book_id"],
                                                 "localized_segment_id": r["localized_segment_id"], "input_hash": ih,
                                                 "voice_version_id": v["id"], "provider": "qwen3-tts", "model": model,
                                                 "sample_rate": sr, "num_samples": int(len(audio)),
                                                 "duration_ms": q["duration_ms"], "rel_path": rel, "sha256": sha,
                                                 "status": "flagged" if q["issues"] else "ok", "diagnostics": jdump(diag),
                                                 "created_at": utcnow()})
            samples.append((seg_wall, int(q["duration_ms"]), len("".join((r["localized_text"] or "").split()))))
            made += 1
            del audio, clips
        del per
    if made:
        ctx.log.app("tts_batch_completed", book_id=ed["book_id"], edition_id=ed["id"], stage_id="S8", provider="qwen3-tts",
                    model=model, synthesized=made, counts={"wall_ms": sum(x[0] for x in samples),
                                                           "audio_ms": sum(x[1] for x in samples)})
    return made, samples


def _gender_check_first(ctx: Ctx, ed: dict, spk: str, v: dict, items: list, per: dict, sr: int, tts,
                        voice: dict) -> dict[int, dict]:
    """Safety net after VoiceDesign: the first ("reference") utterance cloned with a newly approved voice version –
    the longest line of this batch – gets an F0 check against the speaker's gender/age. A mismatch is re-synthesised
    with another seed (same text, same voice) up to VOICE_GENDER_MAX_RETRIES times; if it stays a mismatch the
    utterance is flagged "gender_mismatch_suspected" for S8 review. Once per voice version."""
    if not ctx.settings.voice_gender_check or spk in ("narrator", "system"):
        return {}
    if ctx.db.one("SELECT 1 FROM audio_segments WHERE edition_id=? AND voice_version_id=? AND diagnostics LIKE "
                  "'%\"gender_check\"%' LIMIT 1", (ed["id"], v["id"])):
        return {}
    from app.processing.gender import voice_gender
    from app.providers.audio.pitch import check as f0_check
    c = ctx.db.one("SELECT * FROM characters WHERE book_id=? AND id=?", (ed["book_id"], spk))
    vg = voice_gender(c or {"id": spk})
    if vg.get("gender") not in ("male", "female"):
        return {}
    idx = max(range(len(items)), key=lambda i: len(items[i][0]["localized_text"] or ""))
    text = items[idx][0]["localized_text"]

    def joined(clips):
        a = clips[0]
        for x in clips[1:]:
            a = np.concatenate([a, silence(PIECE_GAP_MS, sr), x])
        return a
    g = {**f0_check(joined(per[idx]), sr, vg["gender"], vg.get("age")), "attempt": 1}
    tries = 0
    while g["verdict"] == "mismatch" and tries < ctx.settings.voice_gender_max_retries:
        tries += 1
        pieces = split_for_tts(text, ctx.settings.tts_max_chars)
        seed = int(stable_hash([v["id"], text, tries])[:8], 16)
        try:
            wavs, _sr = tts.synthesize_batch(pieces, voice, ed["target_language"], seed=seed,
                                             max_new_tokens=max(token_cap(p, ed["target_language"],
                                                                          ctx.settings.tts_max_tokens_factor)
                                                                for p in pieces))
        except TypeError:  # a provider without seed control
            break
        per[idx] = list(wavs)
        g = {**f0_check(joined(per[idx]), sr, vg["gender"], vg.get("age")), "attempt": tries + 1, "seed": seed}
    if g["verdict"] == "mismatch":
        g["suspected"] = True
        ctx.log.app("tts_gender_mismatch", book_id=ed["book_id"], edition_id=ed["id"], stage_id="S8", unit_id=spk,
                    message=f"F0 {g.get('f0_hz')} Hz, expected {vg['gender']}", counts={"attempts": g["attempt"]})
    return {idx: g}


def _file_ok(ctx: Ctx, a: dict) -> bool:
    """Cheap integrity check for cache reuse: file exists with the exact PCM16 size recorded."""
    if not ctx.files.exists(a["rel_path"]):
        return False
    import os
    return os.path.getsize(ctx.files.abs(a["rel_path"])) == 44 + 2 * int(a["num_samples"] or 0)


def _link_existing(ctx: Ctx, ed: dict, r: dict, ex: dict) -> None:
    """Same text+voice under a different segment id (e.g. after a split): reuse the file, new row."""
    with ctx.db.tx():
        ctx.db.insert("audio_segments", {**{k: ex[k] for k in ("edition_id", "book_id", "input_hash", "voice_version_id",
                                                               "provider", "model", "sample_rate", "num_samples",
                                                               "duration_ms", "rel_path", "sha256", "status",
                                                               "diagnostics")},
                                         "id": new_id("aud"), "localized_segment_id": r["localized_segment_id"],
                                         "created_at": utcnow()})


def segment_audio(ctx: Ctx, ed: dict, r: dict, vm: dict) -> dict | None:
    v = vm.get(r["speaker_id"])
    if not v:
        return None
    ih = audio_hash(ctx, ed, r, v)
    plain = input_hash(r["localized_text"], v["id"], ed["target_language"], ctx.settings.qwen_tts_model, _rr(ed))
    # the acting version first; the earlier (neutral) clip stays usable until S8 has made the new one
    for h_ in dict.fromkeys((ih, plain)):
        a = ctx.db.one("SELECT * FROM audio_segments WHERE edition_id=? AND input_hash=? AND localized_segment_id=? "
                       "AND status IN ('ok','accepted','flagged') ORDER BY created_at DESC LIMIT 1",
                       (ed["id"], h_, r["localized_segment_id"])) or \
            ctx.db.one("SELECT * FROM audio_segments WHERE edition_id=? AND input_hash=? AND status IN "
                       "('ok','accepted','flagged') ORDER BY created_at DESC LIMIT 1", (ed["id"], h_))
        if a:
            return a
    return None


def _iter_mapping(ctx: Ctx, ed: dict, vm: dict):
    for r in R.iter_read(ctx, ed):
        yield r, segment_audio(ctx, ed, r, vm)


def _cps(r: dict, a: dict) -> float | None:
    if not a or not a["duration_ms"]:
        return None
    return len("".join(r["localized_text"].split())) / (a["duration_ms"] / 1000)


def _finalize(ctx: Ctx, ed: dict, draft: dict, total: int) -> StepResult:
    """Streaming verification: coverage, duration outliers, flagged clips (bounded memory)."""
    vm = current_voice_map(ctx, ed["id"])
    failed = (jload(draft["stats_json"], {}) or {}).get("failed") or {}
    missing = 0
    cps: list[float] = []
    for r, a in _iter_mapping(ctx, ed, vm):
        if not a or not ctx.files.exists(a["rel_path"]):
            if r["localized_segment_id"] not in failed:
                missing += 1
            continue
        c = _cps(r, a)
        if c is not None:
            cps.append(c)
    if missing:
        from app.processing.snapshots import update_stats
        update_stats(ctx, draft["id"], synth_done=False, cursor=-1, done=0, plan=None)
        ctx.log.app("tts_coverage_gap", book_id=ed["book_id"], edition_id=ed["id"], stage_id="S8", level="WARNING",
                    missing=missing, message="re-scanning to synthesize missing segments")
        return StepResult("progress", completed=total - missing, total=total, unit_type="segment")
    med = statistics.median(cps) if cps else None
    del cps
    now = utcnow()
    with ctx.db.tx():
        ctx.db.execute("DELETE FROM tts_review_items WHERE s8_snapshot_id=? AND status='pending'", (draft["id"],))
    batch = []
    for r, a in _iter_mapping(ctx, ed, vm):
        if not a or not ctx.files.exists(a["rel_path"]):  # skipped after repeated worker deaths (see `failed`)
            f = failed.get(r["localized_segment_id"]) or {}
            if not ctx.db.one("SELECT 1 FROM tts_review_items WHERE s8_snapshot_id=? AND localized_segment_id=? AND "
                              "audio_segment_id IS NULL AND status!='pending'", (draft["id"], r["localized_segment_id"])):
                batch.append({"id": new_id("tri"), "edition_id": ed["id"], "s8_snapshot_id": draft["id"],
                              "localized_segment_id": r["localized_segment_id"], "audio_segment_id": None,
                              "reason": f"음성 생성 실패: 이 구간에서 TTS 워커가 {f.get('count', 2)}번 연속 비정상 종료"
                                        "(메모리 부족 의심) – 설정을 바꾼 뒤 [재생성]",
                              "status": "pending", "created_at": now})
            continue
        reasons = []
        if a["status"] == "flagged":
            reasons += (jload(a["diagnostics"], {}) or {}).get("issues", [])
        c = _cps(r, a)
        if med and c is not None and len(r["localized_text"]) >= 12 and (c > med * 3 or c < med / 3):
            reasons.append(f"duration outlier ({c:.1f} chars/s vs median {med:.1f})")
        if reasons and a["status"] != "accepted":
            if not ctx.db.one("SELECT 1 FROM tts_review_items WHERE s8_snapshot_id=? AND audio_segment_id=? "
                              "AND status!='pending'", (draft["id"], a["id"])):
                batch.append({"id": new_id("tri"), "edition_id": ed["id"], "s8_snapshot_id": draft["id"],
                              "localized_segment_id": r["localized_segment_id"], "audio_segment_id": a["id"],
                              "reason": "; ".join(reasons), "status": "pending", "created_at": now})
    with ctx.db.tx():
        ctx.db.insert_many("tts_review_items", batch)
    if batch:
        return StepResult("review", waiting_reason="waiting_audio_review",
                          detail=f"자동 검사에 걸린 TTS 세그먼트 {len(batch)}개 – 듣고 재생성 또는 승인",
                          completed=total, total=total, unit_type="segment")
    _write_s8_artifacts(ctx, ed, draft, vm)
    commit_snapshot(ctx, draft["id"], stats={"segments": total, "median_cps": med})
    return StepResult("stage_done", next_stage="S9")


def _write_s8_artifacts(ctx: Ctx, ed: dict, snap: dict, vm: dict) -> None:
    out = f"{ctx.files.edition_dir(ed['book_id'], ed['id'])}/manifests/{snap['id']}"
    w = ctx.files.atomic_writer(f"{out}/tts_segments.jsonl")
    n = 0
    for r, a in _iter_mapping(ctx, ed, vm):
        n += 1
        w.write(jdump({"localized_segment_id": r["localized_segment_id"], "sequence": r["sequence"],
                       "text": r["localized_text"], "speaker_id": r["speaker_id"], "voice_version_id": a["voice_version_id"],
                       "audio_segment_id": a["id"], "audio_path": a["rel_path"], "sha256": a["sha256"],
                       "duration_ms": a["duration_ms"], "sample_rate": a["sample_rate"], "status": a["status"],
                       "diagnostics": jload(a["diagnostics"], {})}) + "\n")
    w.__exit__(None, None, None)
    cov = {"spoken_segments": n, "missing": 0, "duplicates": 0, "order": "source sequence",
           "note": "coverage proves every spoken segment has verified audio; it does not prove pronunciation accuracy"}
    sha, size = ctx.files.atomic_write_json(f"{out}/coverage_report.json", cov)
    manifest = {"book_id": ed["book_id"], "edition_id": ed["id"], "stage": "S8", "snapshot_id": snap["id"],
                "input_snapshot_ids": jload(snap["input_snapshot_ids"], {}), "model": snap["model"],
                "files": [{"path": "tts_segments.jsonl", "sha256": w.sha256, "size": w.size},
                          {"path": "coverage_report.json", "sha256": sha, "size": size}]}
    msha, msize = ctx.files.atomic_write_json(f"{out}/manifest.json", manifest)
    for p, s, z, k in ((f"{out}/tts_segments.jsonl", w.sha256, w.size, "tts_map"), (f"{out}/coverage_report.json", sha, size, "coverage"),
                       (f"{out}/manifest.json", msha, msize, "manifest")):
        register_artifact(ctx, book_id=ed["book_id"], edition_id=ed["id"], stage="S8", rel_path=p, kind=k, sha256=s,
                          size=z, snapshot_id=snap["id"])


# ------------------------------------------------------------- display
def measured_speed(ctx: Ctx, limit: int = 50) -> list[dict]:
    """Real-time factor actually measured on this server (wall time ÷ audio length of the last synthesized
    segments, per model and device). The only speed the UI states – no guessed numbers."""
    out: dict[tuple, dict] = {}
    for a in ctx.db.all("SELECT model, diagnostics, created_at FROM audio_segments WHERE provider='qwen3-tts' AND "
                        "diagnostics LIKE '%\"synth_wall_ms\"%' ORDER BY created_at DESC LIMIT ?", (limit * 4,)):
        d = jload(a["diagnostics"], {}) or {}
        if not d.get("duration_ms") or d.get("synth_wall_ms") is None:
            continue
        k = (a["model"], d.get("device") or "?")
        g = out.setdefault(k, {"model": a["model"], "device": k[1], "segments": 0, "wall_ms": 0, "audio_ms": 0,
                               "last_at": a["created_at"]})
        if g["segments"] >= limit:
            continue
        g["segments"] += 1
        g["wall_ms"] += int(d["synth_wall_ms"])
        g["audio_ms"] += int(d["duration_ms"])
    res = []
    for g in out.values():
        g["rtf"] = round(g["wall_ms"] / g["audio_ms"], 2) if g["audio_ms"] else None
        res.append(g)
    return sorted(res, key=lambda g: g["last_at"], reverse=True)


def tts_overview(ctx: Ctx, ed: dict) -> dict:
    """Numbers of the current S8 run for the S8 screen (plan, done, audio length, failed segments)."""
    d = ctx.db.one("SELECT id, stats_json, status FROM stage_snapshots WHERE edition_id=? AND stage='S8' ORDER BY version "
                   "DESC LIMIT 1", (ed["id"],))
    st = jload(d["stats_json"], {}) if d else {}
    st = st or {}
    plan = st.get("plan") or {}
    return {"snapshot_status": d["status"] if d else None, "plan": plan, "done": st.get("done"),
            "synth_done": st.get("synth_count"), "audio_ms": st.get("audio_ms"), "failed": len(st.get("failed") or {}),
            "batch": ctx.settings.tts_batch_size or "auto", "model": ctx.settings.qwen_tts_model, **speed(st)}


# ------------------------------------------------------------- review ops
def review_items(ctx: Ctx, edition_id: str) -> list[dict]:
    d = ctx.db.one("SELECT * FROM stage_snapshots WHERE edition_id=? AND stage='S8' ORDER BY version DESC LIMIT 1",
                   (edition_id,))
    if not d:
        return []
    return ctx.db.all("SELECT * FROM tts_review_items WHERE s8_snapshot_id=? ORDER BY created_at", (d["id"],))


def accept_audio(ctx: Ctx, edition_id: str, item_id: str) -> None:
    it = ctx.db.one("SELECT * FROM tts_review_items WHERE id=?", (item_id,))
    if it and not it["audio_segment_id"]:
        raise ValueError("음성이 만들어지지 않은 구간은 승인할 수 없습니다 – [재생성]하세요")
    with ctx.db.tx():
        ctx.db.update("tts_review_items", {"id": item_id}, {"status": "accepted", "resolved_at": utcnow()})
        ctx.db.update("audio_segments", {"id": it["audio_segment_id"]}, {"status": "accepted"})
        review_event(ctx, book_id=it["edition_id"] and ctx.db.scalar("SELECT book_id FROM editions WHERE id=?", (edition_id,)),
                     edition_id=edition_id, stage="S8", action="accept_audio",
                     item_type="audio_segment", item_id=it["audio_segment_id"])
    _requeue_if_done(ctx, edition_id)


def _latest_s8(ctx: Ctx, edition_id: str) -> dict | None:
    return ctx.db.one("SELECT * FROM stage_snapshots WHERE edition_id=? AND stage='S8' ORDER BY version DESC LIMIT 1",
                      (edition_id,))


_ACCEPTABLE_SQL = ("FROM tts_review_items i JOIN audio_segments a ON a.id=i.audio_segment_id WHERE i.s8_snapshot_id=? "
                   "AND i.status='pending' AND a.status IN ('ok','flagged')")


def flag_summary(ctx: Ctx, edition_id: str) -> dict:
    """Counts behind the S8 '표시된 구간 모두 승인' button: every pending item of the latest S8 (not one page)."""
    d = _latest_s8(ctx, edition_id)
    if not d:
        return {"acceptable": 0, "failed": 0, "pending": 0, "accepted": 0}
    sid = d["id"]
    return {"acceptable": ctx.db.scalar("SELECT COUNT(*) " + _ACCEPTABLE_SQL, (sid,)) or 0,
            "failed": ctx.db.scalar("SELECT COUNT(*) FROM tts_review_items WHERE s8_snapshot_id=? AND status='pending' "
                                    "AND audio_segment_id IS NULL", (sid,)) or 0,
            "pending": ctx.db.scalar("SELECT COUNT(*) FROM tts_review_items WHERE s8_snapshot_id=? AND status='pending'",
                                     (sid,)) or 0,
            "accepted": ctx.db.scalar("SELECT COUNT(*) FROM tts_review_items WHERE s8_snapshot_id=? AND status='accepted'",
                                      (sid,)) or 0}


def accept_all_flagged(ctx: Ctx, edition_id: str) -> dict:
    """Accept every pending flagged item of the latest S8 that has a clip ('문제 없음 처리'), in one transaction.

    Same effect per item as `accept_audio` (item accepted, clip accepted, one review event each, then S8 re-queued when
    nothing is pending). Excluded: items already resolved, items being re-synthesized ('regenerating') and failed items
    without a clip ('음성 생성 실패' – those need [재생성], like the single accept). Only while S8 waits for this review;
    a second call with nothing left returns accepted 0."""
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))
    d = _latest_s8(ctx, edition_id)
    if not ed or not d:
        return {"accepted": 0, "failed_left": 0, "pending_left": 0}
    rows = ctx.db.all("SELECT i.id, i.audio_segment_id " + _ACCEPTABLE_SQL + " ORDER BY i.created_at", (d["id"],))
    if rows:
        job = J.job_for(ctx, ed["book_id"], edition_id)
        if not job or job["stage"] != "S8" or job["state"] != "waiting_review" \
                or job["waiting_reason"] != "waiting_audio_review":
            raise GateError("본편 TTS(S8)가 아직 진행 중입니다 – 끝나고 검토 대기가 되면 일괄 승인할 수 있습니다")
        now = utcnow()
        with ctx.db.tx():
            for it in rows:
                ctx.db.execute("UPDATE tts_review_items SET status='accepted', resolved_at=? WHERE id=? AND status='pending'",
                               (now, it["id"]))
                ctx.db.update("audio_segments", {"id": it["audio_segment_id"]}, {"status": "accepted"})
                review_event(ctx, book_id=ed["book_id"], edition_id=edition_id, stage="S8", action="accept_audio",
                             item_type="audio_segment", item_id=it["audio_segment_id"], after={"bulk": True})
        ctx.log.app("tts_review_bulk_accept", book_id=ed["book_id"], edition_id=edition_id, stage_id="S8",
                    accepted=len(rows))
        _requeue_if_done(ctx, edition_id)
    s = flag_summary(ctx, edition_id)
    return {"accepted": len(rows), "failed_left": s["failed"], "pending_left": s["pending"]}


def regenerate_audio(ctx: Ctx, edition_id: str, localized_segment_id: str) -> None:
    """Drop the cached clip for this segment (kept on disk as history) so S8 synthesizes it again."""
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))
    with ctx.db.tx():
        ctx.db.execute("UPDATE audio_segments SET status='replaced' WHERE edition_id=? AND localized_segment_id=? "
                       "AND status IN ('ok','flagged','accepted')", (edition_id, localized_segment_id))
        ctx.db.execute("UPDATE tts_review_items SET status='regenerating', resolved_at=? WHERE edition_id=? AND "
                       "localized_segment_id=? AND status='pending'", (utcnow(), edition_id, localized_segment_id))
        review_event(ctx, book_id=ed["book_id"], edition_id=edition_id, stage="S8", action="regenerate",
                     item_type="localized_segment", item_id=localized_segment_id)
    d = ctx.db.one("SELECT * FROM stage_snapshots WHERE edition_id=? AND stage='S8' AND status='draft' ORDER BY version DESC "
                   "LIMIT 1", (edition_id,))
    if d:
        from app.processing.snapshots import update_stats
        failed = dict((jload(d["stats_json"], {}) or {}).get("failed") or {})
        failed.pop(localized_segment_id, None)  # a skipped segment gets another try (e.g. after a smaller model)
        update_stats(ctx, d["id"], synth_done=False, cursor=-1, done=0, plan=None, failed=failed)
    J.ensure_job(ctx, ed["book_id"], edition_id, "S8")


def _requeue_if_done(ctx: Ctx, edition_id: str) -> None:
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (edition_id,))
    d = ctx.db.one("SELECT * FROM stage_snapshots WHERE edition_id=? AND stage='S8' AND status='draft' ORDER BY version DESC "
                   "LIMIT 1", (edition_id,))
    if d and not ctx.db.scalar("SELECT COUNT(*) FROM tts_review_items WHERE s8_snapshot_id=? AND status='pending'", (d["id"],)):
        J.ensure_job(ctx, ed["book_id"], edition_id, "S8")
