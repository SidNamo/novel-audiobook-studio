"""Per-stage result / review-material downloads and full-stage ZIPs (§8.4, AT-29/30/33/34).

Exports only *read* stored data: no AI call, no commit, no state change. Large
files stream from disk; ZIPs are assembled in `exports_tmp/` with per-entry
SHA-256, verified against the export manifest, streamed, then deleted.
Never exported: `.env`, keys, the DB file, other books' data, absolute paths.
"""
from __future__ import annotations

import csv
import hashlib
import io
import os
import re
import zipfile
from dataclasses import dataclass, field
from typing import Callable, Iterable, Iterator

from app.context import Ctx
from app.domain.model import STAGE_NAMES
from app.logging_jsonl import LOG_KINDS, Scrubber, iter_log
from app.processing.s1_preprocess import _csv_safe, volume_label, write_csv
from app.storage.db import jdump, jload, new_id, utcnow

EDITION_STAGES = {"S4", "S5", "S6", "S7", "S8", "S9"}
_STORE_EXT = (".mp3", ".wav", ".zip")


@dataclass
class Entry:
    name: str                       # path inside the ZIP / download name
    kind: str                       # result | review | usage | log | manifest
    rel_path: str | None = None     # stored artifact (data-relative)
    gen: Callable[[], Iterable[bytes]] | None = None
    bulk: Callable[[], Iterable[tuple[str, str]]] | None = None   # many stored files: yields (zip name, rel_path)
    draft: bool = False
    size: int | None = None
    meta: dict = field(default_factory=dict)

    def chunks(self, ctx: Ctx) -> Iterator[bytes]:
        if self.rel_path:
            with open(ctx.files.abs(self.rel_path), "rb") as f:
                while True:
                    b = f.read(256 * 1024)
                    if not b:
                        break
                    yield b
        else:
            for b in self.gen():
                yield b if isinstance(b, bytes) else str(b).encode("utf-8")


def _text(s: str) -> Callable[[], Iterable[bytes]]:
    return lambda: [s.encode("utf-8")]


def _jsonl(rows_fn: Callable[[], Iterable[dict]]) -> Callable[[], Iterable[bytes]]:
    def g():
        for r in rows_fn():
            yield (jdump(r) + "\n").encode("utf-8")
    return g


def _safe_name(s: str) -> str:
    return re.sub(r"[^0-9A-Za-z가-힣ぁ-んァ-ン一-龥._-]+", "_", s)[:120]


# ------------------------------------------------------------ resolution
def resolve(ctx: Ctx, book_id: str, stage: str, edition_id: str | None, snapshot_id: str | None) -> dict:
    book = ctx.db.one("SELECT * FROM books WHERE id=? AND deleted=0", (book_id,))
    if not book:
        raise KeyError("book not found")
    if stage not in STAGE_NAMES:
        raise KeyError("unknown stage")
    ed = None
    if stage in EDITION_STAGES:
        ed = ctx.db.one("SELECT * FROM editions WHERE id=? AND book_id=? AND status!='deleted'",
                        (edition_id or book["active_edition_id"] or "", book_id))
        if not ed:
            raise KeyError("edition not found for this book")
    snap = None
    if snapshot_id:
        snap = ctx.db.one("SELECT * FROM stage_snapshots WHERE id=? AND book_id=? AND stage=?", (snapshot_id, book_id, stage))
        if not snap or (ed and snap["edition_id"] != ed["id"]):
            raise KeyError("snapshot not found for this book/stage")
    else:
        col = f"{stage.lower()}_snapshot_id"
        cur_id = (ed or book).get(col) if col in (ed or book) else None
        draft = ctx.db.one("SELECT * FROM stage_snapshots WHERE book_id=? AND IFNULL(edition_id,'')=? AND stage=? "
                           "AND status='draft' ORDER BY version DESC LIMIT 1", (book_id, ed["id"] if ed else "", stage))
        snap = draft or (ctx.db.one("SELECT * FROM stage_snapshots WHERE id=?", (cur_id,)) if cur_id else None)
    return {"book": book, "edition": ed, "snapshot": snap}


def versions(ctx: Ctx, book_id: str, stage: str, edition_id: str | None) -> list[dict]:
    rows = ctx.db.all("SELECT id, version, status, created_at, committed_at, model, provider FROM stage_snapshots "
                      "WHERE book_id=? AND IFNULL(edition_id,'')=? AND stage=? ORDER BY version DESC",
                      (book_id, edition_id or "" if stage in EDITION_STAGES else "", stage))
    return rows


# --------------------------------------------------------------- entries
def entries(ctx: Ctx, book_id: str, stage: str, edition_id: str | None = None, snapshot_id: str | None = None) -> tuple[list[Entry], dict]:
    r = resolve(ctx, book_id, stage, edition_id, snapshot_id)
    book, ed, snap = r["book"], r["edition"], r["snapshot"]
    out: list[Entry] = []
    is_draft = bool(snap and snap["status"] == "draft")
    if snap and snap["status"] != "draft":
        for a in ctx.db.all("SELECT * FROM artifacts WHERE book_id=? AND stage=? AND snapshot_id=? ORDER BY rel_path",
                            (book_id, stage, snap["id"])):
            if not ctx.files.exists(a["rel_path"]):
                continue
            base = _artifact_name(ctx, a, book, ed, snap)
            out.append(Entry(name=f"results/{base}", kind="result", rel_path=a["rel_path"], size=a["size"],
                             meta={"sha256": a["sha256"], "artifact_kind": a["kind"]}))
    builder = _STAGE_BUILDERS.get(stage)
    if builder:
        out.extend(builder(ctx, book, ed, snap))
    out.extend(_review_history(ctx, book, ed, stage))
    out.extend(_usage_entries(ctx, book, ed, stage))
    out.extend(_log_entries(ctx, book, ed, stage))
    for e in out:
        if is_draft and e.kind in ("result", "review") and not e.name.startswith("draft/"):
            e.draft = True
    info = {"book_id": book_id, "edition_id": ed["id"] if ed else None, "stage": stage,
            "stage_name": STAGE_NAMES[stage], "snapshot_id": snap["id"] if snap else None,
            "snapshot_status": snap["status"] if snap else "none", "snapshot_version": snap["version"] if snap else None,
            "label": "draft" if is_draft else ("committed" if snap and snap["status"] == "committed" else
                                              (snap["status"] if snap else "no data yet")),
            "model": snap["model"] if snap else None, "provider": snap["provider"] if snap else None,
            "input_snapshot_ids": jload(snap["input_snapshot_ids"], {}) if snap else {},
            "target_language": ed["target_language"] if ed else None, "source_language": book["source_language"]}
    return out, info


def _artifact_name(ctx: Ctx, a: dict, book: dict, ed: dict | None, snap: dict) -> str:
    rel = a["rel_path"]
    marker = f"/{snap['id']}/"
    if marker in rel:
        return rel.split(marker, 1)[1]
    return os.path.basename(rel)


# ---------- stage specific
def _s0(ctx: Ctx, book: dict, ed, snap) -> list[Entry]:
    from app.processing.s0_import import s0_summary
    out = [Entry(name=f"results/original_upload{os.path.splitext(book['original_path'])[1]}", kind="result",
                 rel_path=book["original_path"], meta={"sha256": book["original_sha256"]})]
    for v in ctx.db.all("SELECT * FROM volumes WHERE book_id=? ORDER BY ordinal", (book["id"],)):
        out.append(Entry(name=f"results/volumes_original/{volume_label(v)}", kind="result", rel_path=v["rel_path"],
                         meta={"sha256": v["sha256"]}))
    out.append(Entry(name="review/import_report.json", kind="review", gen=_text(jdump(s0_summary(ctx, book["id"])))))
    return out


def _s1(ctx: Ctx, book, ed, snap) -> list[Entry]:
    if not snap:
        return []
    out = []
    sid = snap["id"]
    items = lambda: ctx.db.iter("SELECT * FROM preprocess_items WHERE snapshot_id=? ORDER BY created_at", (sid,))
    cols = ["id", "segment_id", "item_type", "risk", "status", "original", "proposed", "final_text", "reason",
            "provider", "model", "confidence", "reviewer", "reviewed_at"]
    if snap["status"] == "draft":
        out.append(Entry(name="draft/segments.jsonl", kind="result", draft=True, gen=_jsonl(lambda: (
            {"source_segment_id": r["segment_id"], "volume_id": r["volume_id"], "chapter_id": r["chapter_id"],
             "sequence": r["sequence"], "source_start": r["source_start"], "source_end": r["source_end"],
             "base_text": r["base_text"], "spoken": bool(r["spoken"]), "non_spoken_reason": r["non_spoken_reason"],
             "possible_kind": r["possible_kind"]}
            for r in ctx.db.iter("SELECT * FROM segments WHERE snapshot_id=? ORDER BY sequence", (sid,))))))
        out.append(Entry(name="draft/protected_spans.jsonl", kind="review", draft=True, gen=_jsonl(
            lambda: ctx.db.iter("SELECT id, segment_id, start, end, text, reason, origin, status FROM protected_spans "
                                "WHERE snapshot_id=?", (sid,)))))
    out.append(Entry(name="review/preprocess_review_items.jsonl", kind="review",
                     gen=_jsonl(lambda: ({c: i[c] for c in cols} for i in items()))))
    out.append(Entry(name="review/preprocess_review_items.csv", kind="review",
                     gen=lambda: [write_csv(list(items()), cols).encode("utf-8")]))
    out.append(Entry(name="review/diagnostics.json", kind="review", gen=_text(snap["stats_json"] or "{}")))
    return out


def _trait_entries(ctx: Ctx, book) -> list[Entry]:
    from app.processing import traits as TR
    rows = lambda: TR.export_rows(ctx, book["id"])
    return [Entry(name="review/character_traits_current.jsonl", kind="review", gen=_jsonl(rows)),
            Entry(name="review/character_traits_current.csv", kind="review",
                  gen=lambda: [write_csv(rows(), TR.EXPORT_COLS).encode("utf-8")])]


def _s2(ctx: Ctx, book, ed, snap) -> list[Entry]:
    if not snap:
        return []
    out = [Entry(name="review/diagnostics.json", kind="review", gen=_text(snap["stats_json"] or "{}")),
           *_trait_entries(ctx, book)]
    if snap["status"] == "draft":
        out.append(Entry(name="draft/source_annotations.jsonl", kind="result", draft=True, gen=_jsonl(
            lambda: ctx.db.iter("SELECT segment_id, kind, speaker_id, emotion, delivery, confidence, needs_review, "
                                "review_reason FROM source_annotations WHERE snapshot_id=?", (snap["id"],)))))
        out.append(Entry(name="draft/characters.json", kind="result", draft=True,
                         gen=lambda: [jdump(ctx.db.all("SELECT * FROM characters WHERE book_id=?", (book["id"],))).encode()]))
    return out


def _s3(ctx: Ctx, book, ed, snap) -> list[Entry]:
    from app.processing.s3_review import characters_with_stats
    cols = ["id", "segment_id", "item_type", "reason", "status", "resolution", "created_at", "resolved_at"]
    s2 = book["s2_snapshot_id"] or ""
    items = lambda: ctx.db.all("SELECT * FROM source_review_items WHERE s2_snapshot_id=? ORDER BY created_at", (s2,))
    return [
        Entry(name="review/speaker_review_items_current.csv", kind="review",
              gen=lambda: [write_csv(items(), cols).encode("utf-8")]),
        Entry(name="review/speaker_review_items_current.jsonl", kind="review",
              gen=_jsonl(lambda: ({c: i[c] for c in cols} for i in items()))),
        Entry(name="review/user_overrides.jsonl", kind="review",
              gen=_jsonl(lambda: ctx.db.iter("SELECT * FROM source_overrides WHERE book_id=?", (book["id"],)))),
        Entry(name="review/characters_current.json", kind="review",
              gen=lambda: [jdump(characters_with_stats(ctx, book["id"])).encode()]),
        *_trait_entries(ctx, book),
    ]


def _s4(ctx: Ctx, book, ed, snap) -> list[Entry]:
    out = [Entry(name="review/glossary_current.json", kind="review",
                 gen=lambda: [jdump(ctx.db.all("SELECT * FROM glossary_terms WHERE edition_id=?", (ed["id"],))).encode()]),
           Entry(name="review/profiles_current.json", kind="review",
                 gen=lambda: [jdump(ctx.db.all("SELECT * FROM localized_profiles WHERE edition_id=?", (ed["id"],))).encode()])]
    if snap and snap["status"] == "draft":
        out.append(Entry(name="review/diagnostics.json", kind="review", gen=_text(snap["stats_json"] or "{}")))
        out.append(Entry(name="draft/translated_units.jsonl", kind="result", draft=True, gen=_jsonl(lambda: (
            {"unit_id": u["unit_id"], "input_hash": u["input_hash"], "result": jload(ctx.files.read_text(u["result_path"]), {})}
            for u in ctx.db.iter("SELECT * FROM job_units WHERE scope_type='edition' AND scope_id=? AND stage='S4' "
                                 "AND status='done' AND result_path IS NOT NULL ORDER BY unit_id", (ed["id"],))
            if ctx.files.exists(u["result_path"])))))
    return out


def _s5(ctx: Ctx, book, ed, snap) -> list[Entry]:
    if not snap:
        return []
    sid = snap["id"]
    cols = ["id", "localized_segment_id", "item_type", "reason", "status", "resolution", "created_at", "resolved_at"]
    items = lambda: ctx.db.all("SELECT * FROM localization_review_items WHERE s4_snapshot_id=? ORDER BY created_at", (sid,))
    out = [Entry(name="review/translation_review_items.csv", kind="review",
                 gen=lambda: [write_csv(items(), cols).encode("utf-8")]),
           Entry(name="review/translation_review_items.jsonl", kind="review",
                 gen=_jsonl(lambda: ({c: i[c] for c in cols} for i in items())))]
    if snap["status"] == "draft":
        vols = ctx.db.all("SELECT * FROM volumes WHERE book_id=? ORDER BY ordinal", (book["id"],))

        def draft_txt():
            for v in vols:
                yield f"§§ 권 {v['ordinal']} — {v['original_name']} §§ [DRAFT]\n".encode()
                for r in ctx.db.iter("SELECT localized_text FROM localized_segments WHERE snapshot_id=? AND volume_id=? "
                                     "ORDER BY sequence", (sid, v["id"])):
                    yield (r["localized_text"] + "\n").encode()
        out.append(Entry(name="draft/full_translation_working.txt", kind="result", draft=True, gen=draft_txt))
    return out


def _s6(ctx: Ctx, book, ed, snap) -> list[Entry]:
    out = []
    cands = ctx.db.all("SELECT * FROM voice_candidates WHERE edition_id=? ORDER BY character_id, created_at", (ed["id"],))
    for c in cands:
        for s in ctx.db.all("SELECT * FROM voice_samples WHERE candidate_id=?", (c["id"],)):
            if s["audio_path"] and ctx.files.exists(s["audio_path"]):
                base = f"results/voices/{c['character_id']}/{c['id']}/{os.path.basename(s['audio_path'])}"
                out.append(Entry(name=base, kind="result", rel_path=s["audio_path"], meta={"sha256": s["sha256"]}))
                out.append(Entry(name=base[:-4] + ".ref_text.txt" if s["sample_kind"] == "reference" else base[:-4] + ".txt",
                                 kind="result", gen=_text(s["text"])))
    out.append(Entry(name="review/voice_candidates.json", kind="review", gen=lambda: [jdump([
        {**c, "quality": jload(c["quality"], {}),
         "samples": ctx.db.all("SELECT * FROM voice_samples WHERE candidate_id=?", (c["id"],))} for c in cands]).encode()]))
    return out


def _s7(ctx: Ctx, book, ed, snap) -> list[Entry]:
    out = []
    vs = ctx.db.all("SELECT * FROM voice_versions WHERE edition_id=? ORDER BY character_id, version", (ed["id"],))
    for v in vs:
        if v["active"] and ctx.files.exists(v["ref_audio_path"]):
            out.append(Entry(name=f"results/approved/{v['character_id']}_v{v['version']}.wav", kind="result",
                             rel_path=v["ref_audio_path"], meta={"sha256": v["ref_sha256"]}))
            out.append(Entry(name=f"results/approved/{v['character_id']}_v{v['version']}.ref_text.txt", kind="result",
                             gen=_text(v["ref_text"] or "")))
    cols = ["id", "character_id", "version", "candidate_id", "ref_text", "ref_sha256", "approved_at", "active", "approval_batch"]
    out.append(Entry(name="review/voice_versions.csv", kind="review", gen=lambda: [write_csv(vs, cols).encode()]))
    out.append(Entry(name="review/voice_versions.json", kind="review", gen=_text(jdump(vs))))
    return out


def _s8(ctx: Ctx, book, ed, snap) -> list[Entry]:
    """All segment WAVs as one streamed bulk entry + a streamed mapping JSONL (bounded memory for huge books)."""
    from app.processing.s6_voice import current_voice_map
    from app.processing.s8_tts import segment_audio
    out = []
    if ed["s5_snapshot_id"]:
        vm = current_voice_map(ctx, ed["id"])

        def pairs():
            from app.processing.reading import iter_read
            for r in iter_read(ctx, ed):  # what S8/S9 read under the reading options (TASK-074)
                yield r, segment_audio(ctx, ed, r, vm)

        def wavs():
            for r, a in pairs():
                if a and ctx.files.exists(a["rel_path"]):
                    yield f"results/segments/{r['sequence']:09d}_{r['localized_segment_id']}.wav", a["rel_path"]

        def mapping():
            for r, a in pairs():
                ok = bool(a and ctx.files.exists(a["rel_path"]))
                yield {"localized_segment_id": r["localized_segment_id"], "sequence": r["sequence"],
                       "text": r["localized_text"], "speaker_id": r["speaker_id"],
                       "voice_version_id": a["voice_version_id"] if ok else None,
                       "duration_ms": a["duration_ms"] if ok else None, "status": a["status"] if ok else "not_generated",
                       "diagnostics": jload(a["diagnostics"], {}) if ok else None}
        out.append(Entry(name="results/segments/", kind="result", bulk=wavs))
        out.append(Entry(name="review/tts_segments_current.jsonl", kind="review", gen=_jsonl(mapping)))
    out.append(Entry(name="review/tts_review_items.jsonl", kind="review", gen=_jsonl(
        lambda: ctx.db.iter("SELECT * FROM tts_review_items WHERE edition_id=? ORDER BY created_at", (ed["id"],)))))
    return out


def _s9(ctx: Ctx, book, ed, snap) -> list[Entry]:
    out = []
    if snap and snap["status"] == "draft":
        for p in ctx.db.all("SELECT * FROM audio_parts WHERE snapshot_id=? ORDER BY part_no", (snap["id"],)):
            for rel, ext in ((p["rel_path"], ".mp3"), (p["vtt_path"], ".vtt"), (p["timings_path"], ".timings.jsonl")):
                if rel and ctx.files.exists(rel):
                    out.append(Entry(name=f"draft/{p['base_name']}{ext}", kind="result", rel_path=rel, draft=True))
        out.append(Entry(name="review/verification_draft.json", kind="review", gen=_text(snap["stats_json"] or "{}")))
    return out


_STAGE_BUILDERS = {"S0": _s0, "S1": _s1, "S2": _s2, "S3": _s3, "S4": _s4, "S5": _s5, "S6": _s6, "S7": _s7,
                   "S8": _s8, "S9": _s9}


def _review_history(ctx: Ctx, book, ed, stage) -> list[Entry]:
    if ed:
        q = ("SELECT * FROM review_events WHERE edition_id=? AND stage=? ORDER BY at", (ed["id"], stage))
    else:
        q = ("SELECT * FROM review_events WHERE book_id=? AND stage=? AND edition_id IS NULL ORDER BY at", (book["id"], stage))
    return [Entry(name="review/review_history.jsonl", kind="review", gen=_jsonl(lambda: ctx.db.iter(*q)))]


# ------------------------------------------------------------ usage & logs
def usage_rows(ctx: Ctx, book_id: str, edition_id: str | None, stage: str | None) -> list[dict]:
    sql = "SELECT * FROM api_requests WHERE book_id=?"
    args: list = [book_id]
    if edition_id:
        sql += " AND edition_id=?"
        args.append(edition_id)
    if stage:
        sql += " AND stage=?"
        args.append(stage)
    rows = ctx.db.all(sql + " ORDER BY started_at", args)
    for r in rows:
        r["provider"] = r.get("provider") or "groq"
        if not r["usage_known"]:
            r["prompt_tokens"] = r["completion_tokens"] = r["total_tokens"] = "unknown"
        from app.providers.connections import kind_of
        if kind_of(ctx.db, r["provider"]) == "cloudflare":   # TASK-091: provider = connection id
            r["kind"] = "cloudflare"
            if r.get("neurons_est") is None:
                r["neurons_est"] = "unknown"   # no usage reported or model not in the price table
        else:
            r["neurons_est"] = ""              # not applicable (Groq bills tokens)
    return rows


USAGE_COLS = ["id", "book_id", "edition_id", "stage", "purpose", "provider", "model", "unit_id", "started_at",
              "finished_at", "status", "http_status", "latency_ms", "prompt_tokens", "completion_tokens", "total_tokens",
              "usage_known", "estimated_tokens", "neurons_est", "error_code"]


def usage_summary(rows: list[dict]) -> dict:
    from app.config import CF_PRICE_SOURCE, CF_USD_PER_1K_NEURONS
    summ: dict = {}
    prov: dict = {}
    from app.providers.connections import kind_of
    for r in rows:
        pv = r.get("provider") or "groq"
        cf = r.get("kind") == "cloudflare" or kind_of(None, pv) == "cloudflare"
        k = f"{pv}|{r['stage']}|{r['purpose']}|{r['model']}"
        s = summ.setdefault(k, {"provider": pv, "stage": r["stage"], "purpose": r["purpose"], "model": r["model"],
                                "requests": 0, "ok": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
                                "requests_with_unknown_usage": 0,
                                **({"neurons_est": 0.0, "requests_with_unknown_neurons": 0} if cf else {})})
        t_ = prov.setdefault(pv, {"provider": pv, "requests": 0, "ok": 0, "prompt_tokens": 0, "completion_tokens": 0,
                                  "total_tokens": 0, "requests_with_unknown_usage": 0,
                                  **({"neurons_est": 0.0, "requests_with_unknown_neurons": 0}
                                     if cf else {})})
        for x in (s, t_):
            x["requests"] += 1
            x["ok"] += 1 if r["status"] == "ok" else 0
            if r["usage_known"]:
                for t in ("prompt_tokens", "completion_tokens", "total_tokens"):
                    x[t] += int(r[t] or 0) if r[t] not in ("unknown", None) else 0
            else:
                x["requests_with_unknown_usage"] += 1
            if cf and r["status"] == "ok":
                if isinstance(r.get("neurons_est"), (int, float)):
                    x["neurons_est"] = round(x["neurons_est"] + float(r["neurons_est"]), 3)
                else:
                    x["requests_with_unknown_neurons"] += 1
    for x in prov.values():
        if "neurons_est" in x:
            x["usd_est_after_free"] = round(x["neurons_est"] / 1000 * CF_USD_PER_1K_NEURONS, 4)
    return {"groups": list(summ.values()), "providers": list(prov.values()), "count": len(rows),
            "note": "tokens are summed only for responses that reported usage; failed/lost requests are 'unknown', "
                    "never counted as 0. Groq costs are not computed (Groq does not return prices). Cloudflare "
                    "neurons are an ESTIMATE from the configured price table – not Cloudflare's bill.",
            "neurons_price_source": CF_PRICE_SOURCE}


def _usage_entries(ctx: Ctx, book, ed, stage) -> list[Entry]:
    rows = usage_rows(ctx, book["id"], ed["id"] if ed else None, stage)
    data = {"book_id": book["id"], "edition_id": ed["id"] if ed else None, "stage": stage, "requests": rows,
            "summary": usage_summary(rows)}
    if not rows:
        data["note"] = "0 AI requests attributed to this stage (해당 없음 / none)."
    return [Entry(name="usage.json", kind="usage", gen=_text(jdump(data))),
            Entry(name="usage.csv", kind="usage", gen=lambda: [write_csv(rows, USAGE_COLS).encode("utf-8") if rows else
                                                               (write_csv([], USAGE_COLS) + "# 0 requests (none)\n").encode()])]


def _log_entries(ctx: Ctx, book, ed, stage) -> list[Entry]:
    scrub = Scrubber(ctx.settings.secret_values(), ctx.settings.data_dir)
    out = []
    for kind in LOG_KINDS:
        filt = {"book_id": book["id"], "stage_id": stage}
        if ed:
            filt["edition_id"] = ed["id"]

        def gen(kind=kind, filt=filt):
            n = 0
            for rec in iter_log(ctx.settings.logs_dir, kind, filt):
                n += 1
                yield (jdump(scrub(rec)) + "\n").encode("utf-8")
            if n == 0:
                return
        out.append(Entry(name=f"logs/{kind}.jsonl", kind="log", gen=gen))
    return out


# ------------------------------------------------------------------- ZIP
def build_zip(ctx: Ctx, book_id: str, stage: str, edition_id: str | None = None, snapshot_id: str | None = None):
    ents, info = entries(ctx, book_id, stage, edition_id, snapshot_id)
    est = sum((os.path.getsize(ctx.files.abs(e.rel_path)) if e.rel_path else 1 << 20) for e in _iter_expanded(ents))
    ctx.files.ensure_free(est, ctx.settings.min_free_disk_mb)
    ctx.settings.exports_tmp.mkdir(parents=True, exist_ok=True)
    path = ctx.settings.exports_tmp / f"{new_id('zip')}.zip"
    files_meta = []
    log_counts = {}
    try:
        with zipfile.ZipFile(path, "w", allowZip64=True) as zf:
            seen = set()
            for e in _iter_expanded(ents):
                name = e.name
                n = 1
                while name in seen:
                    root, ext = os.path.splitext(e.name)
                    name = f"{root}_{n}{ext}"
                    n += 1
                seen.add(name)
                comp = zipfile.ZIP_STORED if name.lower().endswith(_STORE_EXT) else zipfile.ZIP_DEFLATED
                h = hashlib.sha256()
                size = 0
                lines = 0
                zi = zipfile.ZipInfo(name, date_time=_zip_time())
                zi.compress_type = comp
                with zf.open(zi, "w", force_zip64=True) as w:
                    for b in e.chunks(ctx):
                        w.write(b)
                        h.update(b)
                        size += len(b)
                        if e.kind == "log":
                            lines += b.count(b"\n")
                if e.kind == "log":
                    log_counts[name] = lines
                files_meta.append({"path": name, "sha256": h.hexdigest(), "size": size, "kind": e.kind,
                                   "draft": e.draft, **({"source_sha256": e.meta["sha256"]} if e.meta.get("sha256") else {})})
            manifest = {**info, "generated_at": utcnow(), "file_count": len(files_meta), "files": files_meta,
                        "log_event_counts": log_counts,
                        "notes": ["Export only serializes stored data; no AI call or state change was made.",
                                  "Entries marked draft=true are unconfirmed working data.",
                                  "Empty log files mean 0 events for this book/stage scope."]}
            zf.writestr("manifest.json", jdump(manifest))
        _verify_zip(path, files_meta)
    except BaseException:
        if path.exists():
            path.unlink()
        raise
    ctx.log.app("stage_export_built", book_id=book_id, edition_id=info["edition_id"], stage_id=stage,
                message=f"stage ZIP built ({len(files_meta)} files)", size=os.path.getsize(path))
    return path, info


def _iter_expanded(ents: list[Entry]):
    for e in ents:
        if e.bulk:
            for nm, rel in e.bulk():
                yield Entry(name=nm, kind=e.kind, rel_path=rel, draft=e.draft)
        else:
            yield e


def _zip_time() -> tuple:
    import time as _t
    lt = _t.localtime()
    return (max(1980, lt.tm_year), lt.tm_mon, lt.tm_mday, lt.tm_hour, lt.tm_min, lt.tm_sec)


def _verify_zip(path, files_meta: list[dict]) -> None:
    with zipfile.ZipFile(path) as zf:
        names = [i.filename for i in zf.infolist() if i.filename != "manifest.json"]
        if len(names) != len(files_meta):
            raise RuntimeError("ZIP entry count does not match manifest")
        bad = zf.testzip()
        if bad:
            raise RuntimeError(f"ZIP CRC check failed for {bad}")
        sizes = {i.filename: i.file_size for i in zf.infolist()}
        for f in files_meta:
            if sizes.get(f["path"]) != f["size"]:
                raise RuntimeError(f"ZIP size mismatch for {f['path']}")


def find_entry(ctx: Ctx, book_id: str, stage: str, name: str, edition_id: str | None, snapshot_id: str | None) -> Entry:
    ents, _ = entries(ctx, book_id, stage, edition_id, snapshot_id)
    for e in _iter_expanded(ents):
        if e.name == name:
            return e
    raise KeyError("file not part of this stage export")


def listing(ctx: Ctx, book_id: str, stage: str, edition_id: str | None = None, snapshot_id: str | None = None) -> dict:
    ents, info = entries(ctx, book_id, stage, edition_id, snapshot_id)
    return {**info, "versions": versions(ctx, book_id, stage, info["edition_id"]),
            "files": [{"name": e.name, "kind": e.kind, "draft": e.draft,
                       "size": (os.path.getsize(ctx.files.abs(e.rel_path)) if e.rel_path else None),
                       **({"bulk_count": sum(1 for _ in e.bulk())} if e.bulk else {})} for e in ents]}
