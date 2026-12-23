"""S2P – acting analysis per dialogue zone.

After S2 is committed, consecutive speech lines of one scene (S2 chunk) are grouped into dialogue zones by code (at
most ZONE_GAP narration lines between two speech lines). One request covers the zones of one scene: speaker and
listeners decided with the whole zone in view, an emotion bundle per utterance (primary/secondary, intensity and
suppression apart, hidden emotion, intent, attitude, transition), a short direction and – only where the delivery
really changes inside a line – acting spans.

* Span offsets are never taken from the model: it returns `cut` = the source text up to each boundary; the code finds
  them in order, so every span is a substring of the unchanged source and the spans tile the line (no gap/overlap).
* User decisions are locked: a speaker the user set in S3 (source_overrides origin user) is input, never changed; a
  disagreement is only flagged. Acting values the user edited (`locked`) are never overwritten by a re-run.
* A different speaker for a line that is not locked becomes a suggestion (S3 shows it with an accept button); only
  `unknown` lines are filled automatically, and only before S3 is committed (afterwards: suggestion too).
* A zone whose answer looks wrong (many low confidences, a speaker outside the zone's participants, a speaker who is
  his own listener, a locked speaker contradicted) is re-checked once as a whole; what is still doubtful is marked
  needs_review.
* The runner works in the text worker's idle time (no job is touched: an edition in S8 keeps going), one scene per
  tick, resumable: zones are `pending` until their result is stored; daily quota → waits until the reset.
"""
from __future__ import annotations

import re
import time
import unicodedata

from app.context import Ctx
from app.domain.model import (ATTITUDES, GAPS, INTENTS, NARRATOR_ID, PERF_EMOTIONS, PERF_TO_LEGACY,
                              SPEAKER_EVIDENCE, SPEECH_KINDS, TRANSITIONS, UNKNOWN_ID)
from app.providers.base import (CredentialInvalid, CredentialMissing, ProviderError, QuotaExceeded, ValidationFailed)
from app.storage.db import jdump, jload, new_id, utcnow
from app.storage.files import stable_hash

ZONE_GAP = 3            # narration lines allowed between two speech lines of one zone
MAX_ZONE_UTTS = 30      # a longer zone is cut (rare: a whole chapter of dialogue)
MAX_REQUEST_UTTS = 40   # zones of one scene are packed into one request up to this many utterances
CTX_AROUND = 2          # read-only narration lines before / after a zone
MAX_CHARS = 14          # character sheet entries per request
MAX_SPANS = 8
MAX_ATTEMPTS = 2        # a request group that fails twice is marked failed (the run goes on)
LEASE_S = 300
ACTIVE = ("queued", "running", "waiting_quota", "waiting_credential", "waiting_resource")
OPEN = ACTIVE + ("paused",)
THOUGHT_KINDS = {"thought", "inner_monologue"}
_LETTER = re.compile(r"\w", re.UNICODE)


# ------------------------------------------------------------------ source view
def _s3_committed(ctx: Ctx, book: dict) -> bool:
    from app.processing.snapshots import get_snapshot
    s3 = get_snapshot(ctx, book.get("s3_snapshot_id"))
    return bool(s3 and s3["status"] == "committed" and
                (jload(s3["input_snapshot_ids"], {}) or {}).get("S2") == book["s2_snapshot_id"])


def source_rows(ctx: Ctx, book: dict) -> list[dict]:
    """S1 segments with their effective S2/S3 values (model value + user/automatic override), in book order."""
    from app.processing.s3_review import _overrides, effective
    ov = _overrides(ctx, book["id"])
    out = []
    for a in ctx.db.iter("SELECT a.*, s.sequence, s.chapter_id, s.preprocessed_text, s.text_hash, s.spoken "
                         "FROM source_annotations a JOIN segments s ON s.snapshot_id=? AND s.segment_id=a.segment_id "
                         "WHERE a.snapshot_id=? ORDER BY s.sequence", (book["s1_snapshot_id"], book["s2_snapshot_id"])):
        e = effective(a, ov.get(a["segment_id"]), a["text_hash"])
        out.append({"segment_id": a["segment_id"], "sequence": a["sequence"], "chapter_id": a["chapter_id"],
                    "scene_id": a["scene_id"], "text": a["preprocessed_text"] or "", "text_hash": a["text_hash"],
                    "spoken": bool(a["spoken"]), "kind": e["kind"], "speaker_id": e["speaker_id"],
                    "emotion": e["emotion"], "delivery": e["delivery"], "locked": bool(e.get("manual_override")),
                    "auto_assigned": bool(e.get("auto_assigned")),
                    "candidates": jload(a["speaker_candidates"], []) or []})
    return out


def is_speech(r: dict) -> bool:
    return r["spoken"] and r["kind"] in SPEECH_KINDS


def build_zones(rows: list[dict]) -> list[dict]:
    """Dialogue zones: maximal runs of speech lines within one scene and chapter, allowing up to ZONE_GAP narration
    lines between two speech lines (narration inside a zone is kept as context). Deterministic."""
    zones: list[dict] = []
    cur: list[dict] | None = None
    pending: list[dict] = []
    key = None

    def close():
        nonlocal cur, pending
        if cur:
            utts = [r for r in cur if is_speech(r)]
            while utts:   # cut very long zones at an utterance boundary
                part, utts = utts[:MAX_ZONE_UTTS], utts[MAX_ZONE_UTTS:]
                lo, hi = part[0]["sequence"], part[-1]["sequence"]
                zones.append({"rows": [r for r in cur if lo <= r["sequence"] <= hi]})
        cur, pending = None, []

    for r in rows:
        k = (r["scene_id"], r["chapter_id"])
        if k != key:
            close()
            key = k
        if not r["spoken"]:
            continue
        if is_speech(r):
            if cur is None:
                cur = [r]
            else:
                cur.extend(pending)
                cur.append(r)
            pending = []
        elif cur is not None:
            pending.append(r)
            if len(pending) > ZONE_GAP:
                close()
    close()
    for i, z in enumerate(zones, 1):
        rs = z["rows"]
        z.update(zone_id=f"z{i:05d}", scene_id=rs[0]["scene_id"], chapter_id=rs[0]["chapter_id"],
                 first_seq=rs[0]["sequence"], last_seq=rs[-1]["sequence"],
                 input_hash=stable_hash([(r["segment_id"], r["text_hash"], r["kind"], r["speaker_id"], r["locked"])
                                         for r in rs]))
    return zones


# ------------------------------------------------------------------ runs
def active_run(ctx: Ctx, book_id: str) -> dict | None:
    return ctx.db.one(f"SELECT * FROM performance_runs WHERE book_id=? AND status IN ({','.join('?' * len(OPEN))}) "
                      "ORDER BY created_at DESC LIMIT 1", (book_id, *OPEN))


def estimate(ctx: Ctx, book_id: str) -> dict:
    """Requests / tokens a (re-)analysis would need, and how many days the configured daily token limit implies."""
    from app.providers.chat_client import estimate_tokens
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    if not book or not book["s2_snapshot_id"]:
        return {"available": False, "reason": "S2가 확정되지 않았습니다"}
    zones = build_zones(source_rows(ctx, book))
    groups = pack(zones)
    utts = sum(sum(1 for r in z["rows"] if is_speech(r)) for z in zones)
    text_tok = sum(estimate_tokens("".join(r["text"] for r in z["rows"])) for z in zones)
    prompt = text_tok + len(groups) * (estimate_tokens(SYSTEM) + 450)       # + character sheet / scene summary
    completion = utts * 60 + len(groups) * 60
    s = ctx.settings
    prov = s.text_provider("analysis")
    daily = _daily_token_limit(s, s.text_kind(prov))
    total = prompt + completion
    neurons = days = None
    if s.text_kind(prov) == "cloudflare":   # free allowance is in neurons per day (price table: neurons per 1M tokens)
        price = (s.cf_neuron_prices or {}).get(s.text_model("analysis"))
        if price:
            neurons = round(prompt * price[0] / 1e6 + completion * price[1] / 1e6, 1)
            conn = s.connection(prov)
            budget = conn.value("daily_neuron_budget", s) if conn is not None else 0
            days = round(neurons / (budget or 10000), 1)
    elif daily:
        days = round(total / daily, 1)
    return {"available": True, "zones": len(zones), "utterances": utts, "requests": len(groups),
            "prompt_tokens_est": prompt, "completion_tokens_est": completion, "total_tokens_est": total,
            "provider": prov, "model": s.text_model("analysis"), "daily_token_limit": daily, "neurons_est": neurons,
            "days_est": days,
            "days_note": None if days is not None else "일일 무료 한도를 제공자가 알려 주지 않아 일수는 계산하지 않음",
            "note": "추정치입니다. 실제 사용량은 실행 후 사용량 화면(실측)에서 확인하세요. 무료 한도는 앱이 보장하지 않습니다."}


def _daily_token_limit(s, provider: str) -> int | None:
    for name in (f"{'cf' if provider == 'cloudflare' else 'groq'}_daily_token_limit", f"{provider}_tpd_limit",
                 "groq_tpd"):
        v = getattr(s, name, None)
        if isinstance(v, (int, float)) and v > 0:
            return int(v)
    return None


def start_run(ctx: Ctx, book_id: str, actor: str = "user") -> dict:
    """Queue an acting analysis of the whole book (zones re-built from the current S2/S3 values). An open run is
    returned as is (one at a time per book)."""
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    if not book or not book["s2_snapshot_id"]:
        raise ValueError("S2가 확정된 뒤에 연기 분석을 할 수 있습니다")
    run = active_run(ctx, book_id)
    if run:
        return run
    zones = build_zones(source_rows(ctx, book))
    rid = new_id("perf")
    now = utcnow()
    s = ctx.settings
    with ctx.db.tx():
        ctx.db.insert("performance_runs", {"id": rid, "book_id": book_id, "s2_snapshot_id": book["s2_snapshot_id"],
                                           "status": "queued", "actor": actor, "provider": s.text_provider("analysis"),
                                           "model": s.text_model("analysis"),
                                           "stats": jdump({"zones": len(zones), "done": 0, "failed": 0}),
                                           "created_at": now, "updated_at": now})
        for z in zones:
            ctx.db.insert("dialogue_zones", {"run_id": rid, "zone_id": z["zone_id"], "book_id": book_id,
                                             "scene_id": z["scene_id"], "chapter_id": z["chapter_id"],
                                             "first_seq": z["first_seq"], "last_seq": z["last_seq"],
                                             "segment_ids": jdump([r["segment_id"] for r in z["rows"]]),
                                             "status": "pending", "input_hash": z["input_hash"], "updated_at": now})
    ctx.log.app("performance_run_queued", book_id=book_id, counts={"zones": len(zones)},
                message=f"acting analysis queued: {len(zones)} dialogue zone(s)")
    return ctx.db.one("SELECT * FROM performance_runs WHERE id=?", (rid,))


def auto_start(ctx: Ctx, book_id: str) -> dict | None:
    """After S2 is committed (PERFORMANCE_ANALYSIS=auto)."""
    if ctx.settings.performance_analysis != "auto":
        return None
    try:
        return start_run(ctx, book_id, actor="auto")
    except ValueError:
        return None


def control(ctx: Ctx, book_id: str, action: str) -> dict | None:
    run = active_run(ctx, book_id)
    if not run:
        return None
    to = {"pause": "paused", "resume": "queued", "cancel": "cancelled"}[action]
    if action == "resume" and run["status"] != "paused":
        return run
    with ctx.db.tx():
        ctx.db.update("performance_runs", {"id": run["id"]},
                      {"status": to, "updated_at": utcnow(), "next_retry_at": None, "lease_owner": None,
                       **({"finished_at": utcnow()} if to == "cancelled" else {})})
    return ctx.db.one("SELECT * FROM performance_runs WHERE id=?", (run["id"],))


def pack(zones: list[dict]) -> list[list[dict]]:
    """Zones of one scene go into one request (up to MAX_REQUEST_UTTS utterances); a zone is never split."""
    groups: list[list[dict]] = []
    cur: list[dict] = []
    n = 0
    for z in zones:
        k = sum(1 for r in z["rows"] if is_speech(r)) if "rows" in z else len(jload(z["segment_ids"], []))
        if cur and (cur[0]["scene_id"] != z["scene_id"] or n + k > MAX_REQUEST_UTTS):
            groups.append(cur)
            cur, n = [], 0
        cur.append(z)
        n += k
    if cur:
        groups.append(cur)
    return groups


# ------------------------------------------------------------------ prompt
SYSTEM = """You direct the voice acting of a novel written in <<LANG>> for a multi-voice audiobook.
Input: a scene summary, a character sheet, each character's emotional state at the end of the previous zone, and
dialogue zones (consecutive lines; k "u" = utterance to analyse, k "n" = narration, context only; "sp" = current
speaker, "lk":1 = decided by a human, keep it).
Work in this order: understand the scene → who is present and how they relate → who talks to whom in the WHOLE zone
→ speaker and listeners of each utterance → intent → surface vs hidden emotion → changes inside the line → acting
spans → continuity with the previous state → contradictions.
SPEAKER: never assume strict alternation (A→A→B, A→B→C→A, narration or a monologue in between, a newcomer, talking to
oneself all happen). Use, strongest first: an explicit attribution in the narration, verbs of saying, the previous /
next line, question → answer, who is present, personality and speech style, honorifics vs plain speech (존댓말/반말),
terms of address, relationship, what the speaker can know, actions and position. A name inside a quote is usually the
person addressed. If the evidence is weak give your best guess with low "c" and "cand"; "unknown" only when nothing
fits. Never silently "fix" a contradiction in the text: lower "c".
EMOTION: never one label per line by default. A laugh is not joy (mockery, embarrassment, resignation...). Keep
emotions continuous within the scene; a sudden change needs a reason in the text. The same emotion sounds different
per character (a cold man is quiet and low when angry, a hot-tempered one fast and loud) – put that in "d".
SPANS: split a line ONLY where the delivery really changes (e.g. "그래, 네 말이 맞아. 하지만... 난 아직 널 용서할 수
없어." → resigned | acknowledging | hesitant | determined with suppressed anger). Never split word by word; a short
line without change has no spans. "cut" lists, in order, the exact source text from the previous boundary up to each
boundary (copy it, do not paraphrase); the last span needs no cut. "sg" has one entry per span (len(cut)+1).
CODES: e/e2/hid ∈ <<EMOTIONS>>; in ∈ <<INTENTS>>; at ∈ <<ATTITUDES>>; tr ∈ <<TRANSITIONS>>;
gap (pause before the line) ∈ <<GAPS>>; ev ∈ <<EVIDENCE>> (adj = narration next to it, turn = turn taking, reply =
answers a question, self = self-identification, ctx = scene context, honor = speech level / address).
i = intensity 0–3, sup = suppression 0–3 (how much the feeling is held back). hid only when the hidden emotion differs
from the surface one. "d" = a SHORT direction for a voice actor in <<LANG>> (max ~30 characters), never a sentence of
the story. "rv" = a short code when a human should check the line.
OMIT defaults: c 0.9+, e2 [], i 1, sup 0, hid, at, tr "steady", gap "normal", ex 0, li [], cand [], cut/sg, rv.
Return ONLY JSON, one "u" entry for EVERY k "u" line of every zone:
{"z":[{"id":"z00001","p":["char_001"],"u":[{"s":"seg","sp":"char_001","li":["char_002"],"c":0.8,"ev":"adj","ex":1,
"cand":[],"e":"resigned","e2":["angry"],"i":2,"sup":2,"hid":"angry","in":"refuse","at":"cold","tr":"rise","d":"",
"cut":["그래,"],"sg":[{"e":"resigned","i":1,"d":""},{"e":"angry","i":2,"sup":3,"d":""}],"gap":"hesitate"}],
"end":{"char_001":"angry/2"}}]}"""


def system_prompt(lang: str) -> str:
    return (SYSTEM.replace("<<LANG>>", lang).replace("<<EMOTIONS>>", str(PERF_EMOTIONS))
            .replace("<<INTENTS>>", str(INTENTS)).replace("<<ATTITUDES>>", str(ATTITUDES))
            .replace("<<TRANSITIONS>>", str(TRANSITIONS)).replace("<<GAPS>>", str(GAPS))
            .replace("<<EVIDENCE>>", str(SPEAKER_EVIDENCE)))


def _norm(s: str) -> str:
    return unicodedata.normalize("NFKC", s or "").casefold()


def character_sheet(ctx: Ctx, book_id: str, rows: list[dict], extra_ids: set[str]) -> list[dict]:
    """Characters relevant to these zones: current speakers, candidates, previous participants and characters whose
    name / alias occurs in the zone text. Only short fields (the full registry is never sent)."""
    from app.processing.s2_analysis import registry
    reg = registry(ctx, book_id)
    text = _norm(" ".join(r["text"] for r in rows))
    want = set(extra_ids)
    for r in rows:
        want.add(r["speaker_id"])
        want.update(r.get("candidates") or [])
    out = []
    for c in reg:
        named = any(len(n) >= 2 and _norm(n) in text for n in [c["name"], *c["aliases"][:8]])
        if c["id"] in want or named:
            out.append({"id": c["id"], "n": c["name"], **({"al": c["aliases"][:4]} if c["aliases"] else {}),
                        **({"g": c["gender"]} if (c.get("gender") or "unknown") != "unknown" else {}),
                        **({"d": (c.get("description_ko") or c.get("description") or "")[:80]}
                           if (c.get("description_ko") or c.get("description")) else {})})
    out.sort(key=lambda c: (c["id"] not in want, c["id"]))
    return out[:MAX_CHARS]


def build_request(ctx: Ctx, book: dict, zones: list[dict], rows_by_seq: list[dict], prev_state: dict,
                  prev_participants: set[str], recheck: dict | None = None) -> tuple[dict, dict]:
    """(request JSON, {zone_id: [rows]}) for one group of zones of one scene."""
    seq_index = {r["sequence"]: i for i, r in enumerate(rows_by_seq)}
    zrows: dict[str, list[dict]] = {}
    req_zones = []
    for z in zones:
        lo, hi = seq_index[z["first_seq"]], seq_index[z["last_seq"]]
        rs = [r for r in rows_by_seq[lo:hi + 1] if r["spoken"]]
        zrows[z["zone_id"]] = rs
        before = [r for r in rows_by_seq[max(0, lo - 6):lo] if r["spoken"]][-CTX_AROUND:]
        after = [r for r in rows_by_seq[hi + 1:hi + 7] if r["spoken"]][:CTX_AROUND]
        segs = []
        for r in rs:
            if is_speech(r):
                segs.append({"id": r["segment_id"], "k": "u", "t": r["text"], "sp": r["speaker_id"],
                             **({"kind": r["kind"]} if r["kind"] != "dialogue" else {}),
                             **({"lk": 1} if r["locked"] else {})})
            else:
                segs.append({"id": r["segment_id"], "k": "n", "t": r["text"][:200]})
        req_zones.append({"id": z["zone_id"], "segs": segs,
                          **({"before": [r["text"][:160] for r in before]} if before else {}),
                          **({"after": [r["text"][:160] for r in after]} if after else {}),
                          **({"recheck": recheck[z["zone_id"]]} if recheck and z["zone_id"] in recheck else {})})
    all_rows = [r for z in zones for r in zrows[z["zone_id"]]]
    summary = _scene_summary(ctx, book, zones[0]["scene_id"])
    req = {"scene": summary, "chars": character_sheet(ctx, book["id"], all_rows, prev_participants),
           **({"prev_state": prev_state} if prev_state else {}), "zones": req_zones}
    return req, zrows


def _scene_summary(ctx: Ctx, book: dict, scene_id: str | None) -> str | None:
    if not scene_id:
        return None
    from app.scheduler import jobs as J
    unit = ctx.db.one("SELECT * FROM job_units WHERE scope_type='book' AND scope_id=? AND stage='S2' AND unit_id=? "
                      "AND status='done' ORDER BY updated_at DESC LIMIT 1", (book["id"], scene_id))
    res = J.load_unit_result(ctx, unit) if unit else None
    return ((res or {}).get("scene_summary") or None) if isinstance(res, dict) else None


# ------------------------------------------------------------------ validation
def _int(v, lo: int, hi: int, default: int) -> int:
    try:
        return max(lo, min(hi, int(round(float(v)))))
    except (TypeError, ValueError):
        return default


def _code(v, allowed, default=None):
    v = str(v or "").strip().lower()
    return v if v in allowed else default


def _letters(s: str) -> int:
    return len(_LETTER.findall(s))


def compute_spans(text: str, cuts, sgs, base: dict) -> tuple[list[dict], list[str]]:
    """Acting spans of one line from the model's `cut` texts → [{a, b, e, i, sup, d}] with code-point offsets
    relative to the line. Always tiles text[0:len] exactly; a cut that is not found in order → one span + diagnosis."""
    diags: list[str] = []
    n = len(text)
    one = [{"a": 0, "b": n, "e": base["e"], "i": base["i"], "sup": base["sup"], "d": ""}]
    if not isinstance(cuts, list) or not cuts:
        return one, diags
    bounds, pos = [], 0
    for c in cuts:
        c = str(c or "")
        if not c.strip():
            continue
        idx = text.find(c, pos)
        if idx < 0:
            c = c.strip()
            idx = text.find(c, pos)
        if idx < 0:
            return one, ["cut_not_found"]
        end = idx + len(c)
        if pos < end < n:
            bounds.append(end)
            pos = end
    if not bounds:
        return one, diags
    sgs = [g for g in (sgs if isinstance(sgs, list) else []) if isinstance(g, dict)]
    if len(sgs) != len(bounds) + 1:
        diags.append("span_label_count")
    edges = [0, *bounds, n]
    spans = []
    for k in range(len(edges) - 1):
        g = sgs[k] if k < len(sgs) else (sgs[-1] if sgs else {})
        spans.append({"a": edges[k], "b": edges[k + 1], "e": _code(g.get("e"), PERF_EMOTIONS, base["e"]),
                      "i": _int(g.get("i"), 0, 3, base["i"]), "sup": _int(g.get("sup"), 0, 3, 0),
                      "d": str(g.get("d") or "").strip()[:60]})
    # a span without any letter ("...", "!") joins its neighbour; identical adjacent spans merge
    k = 0
    while k < len(spans) and len(spans) > 1:
        sp = spans[k]
        if _letters(text[sp["a"]:sp["b"]]) == 0:
            if k + 1 < len(spans):
                spans[k + 1]["a"] = sp["a"]
            else:
                spans[k - 1]["b"] = sp["b"]
            spans.pop(k)
            continue
        if k > 0 and (spans[k - 1]["e"], spans[k - 1]["i"], spans[k - 1]["sup"]) == (sp["e"], sp["i"], sp["sup"]) \
                and not sp["d"]:
            spans[k - 1]["b"] = sp["b"]
            spans.pop(k)
            continue
        k += 1
    letters = _letters(text)
    if len(spans) > 3 and letters / len(spans) < 3:   # word-by-word splitting: keep the line whole
        diags.append("over_split")
        return one, diags
    while len(spans) > MAX_SPANS:
        spans[-2]["b"] = spans[-1]["b"]
        spans.pop()
        diags.append("too_many_spans")
    check_spans(text, spans)
    return spans, diags


def check_spans(text: str, spans: list[dict]) -> None:
    """Invariant: ordered, contiguous, covering the whole line, text = concatenation of the span texts."""
    if not spans or spans[0]["a"] != 0 or spans[-1]["b"] != len(text):
        raise AssertionError("spans do not cover the line")
    for x, y in zip(spans, spans[1:]):
        if x["b"] != y["a"] or x["a"] >= x["b"]:
            raise AssertionError("spans overlap or leave a gap")
    if "".join(text[s["a"]:s["b"]] for s in spans) != text:
        raise AssertionError("span texts differ from the source")


def parse_answer(data, zrows: dict[str, list[dict]], valid_ids: set[str]) -> dict:
    """Validated answer → {"zones": {zid: {p, end}}, "utts": {seg_id: rec}, "diags": [...]}. Format errors (not a
    JSON object, an utterance missing) raise ValidationFailed – the chat client re-sends the request once."""
    if not isinstance(data, dict) or not isinstance(data.get("z"), list):
        raise ValidationFailed("acting answer missing 'z' list")
    speakers = valid_ids | {NARRATOR_ID, UNKNOWN_ID}
    want = {z: {r["segment_id"]: r for r in rs if is_speech(r)} for z, rs in zrows.items()}
    out = {"zones": {}, "utts": {}, "diags": []}
    for zd in data["z"]:
        if not isinstance(zd, dict) or zd.get("id") not in want:
            continue
        zid = zd["id"]
        p = [x for x in (zd.get("p") or []) if isinstance(x, str) and x in valid_ids]
        end = {}
        for k, v in (zd.get("end") or {}).items() if isinstance(zd.get("end"), dict) else []:
            if k in valid_ids:
                e, _, i = str(v).partition("/")
                if e in PERF_EMOTIONS:
                    end[k] = f"{e}/{_int(i, 0, 3, 1)}"
        out["zones"][zid] = {"p": p, "end": end}
        for u in zd.get("u") or []:
            if not isinstance(u, dict) or u.get("s") not in want[zid]:
                continue
            row = want[zid][u["s"]]
            sp = str(u.get("sp") or "").strip() or UNKNOWN_ID
            if sp not in speakers:
                out["diags"].append({"issue": "invalid_speaker", "segment_id": u["s"], "value": sp[:40]})
                sp = UNKNOWN_ID
            try:
                c = max(0.0, min(1.0, float(u.get("c"))))
            except (TypeError, ValueError):
                c = 0.9
            e = _code(u.get("e"), PERF_EMOTIONS, "neutral")
            rec = {"sp": sp, "li": [x for x in (u.get("li") or []) if isinstance(x, str) and x in speakers
                                    and x != UNKNOWN_ID][:4],
                   "c": round(c, 2), "ev": _code(u.get("ev"), SPEAKER_EVIDENCE),
                   "cand": [x for x in (u.get("cand") or []) if isinstance(x, str) and x in valid_ids][:3],
                   "ex": bool(u.get("ex")), "e": e,
                   "e2": [x for x in (u.get("e2") or []) if x in PERF_EMOTIONS and x != e][:2],
                   "i": _int(u.get("i"), 0, 3, 1), "sup": _int(u.get("sup"), 0, 3, 0),
                   "hid": _code(u.get("hid"), PERF_EMOTIONS), "in": _code(u.get("in"), INTENTS),
                   "at": _code(u.get("at"), ATTITUDES), "tr": _code(u.get("tr"), TRANSITIONS, "steady"),
                   "d": str(u.get("d") or "").strip()[:80], "gap": _code(u.get("gap"), GAPS, "normal"),
                   "rv": str(u.get("rv") or "").strip()[:60] or None}
            if rec["hid"] == e:
                rec["hid"] = None
            rec["spans"], sd = compute_spans(row["text"], u.get("cut"), u.get("sg"), rec)
            for d in sd:
                out["diags"].append({"issue": d, "segment_id": u["s"]})
            out["utts"][u["s"]] = rec
    missing = [s for z in want.values() for s in z if s not in out["utts"]]
    if missing:
        raise ValidationFailed(f"acting answer omitted {len(missing)} utterance(s)", details={"missing": missing[:20]})
    return out


def suspicions(zrows: list[dict], zone: dict, utts: dict) -> list[str]:
    """Reasons to re-check a whole zone (semantic doubts; deterministic)."""
    rs = [r for r in zrows if is_speech(r)]
    recs = [(r, utts[r["segment_id"]]) for r in rs if r["segment_id"] in utts]
    out = []
    if len(recs) >= 2 and 3 * sum(1 for _, u in recs if u["c"] < 0.5) >= len(recs):
        out.append("low_confidence")
    if len(recs) >= 2 and 2 * sum(1 for _, u in recs if u["sp"] == UNKNOWN_ID) >= len(recs):
        out.append("many_unknown")
    p = set(zone.get("p") or [])
    if p and any(u["sp"] not in p and u["sp"] not in (NARRATOR_ID, UNKNOWN_ID) for _, u in recs):
        out.append("speaker_outside_participants")
    if any(u["sp"] in u["li"] and r["kind"] not in THOUGHT_KINDS for r, u in recs):
        out.append("speaker_is_listener")
    if any(r.get("locked") and u["sp"] != r.get("speaker_id") and u["c"] >= 0.7 for r, u in recs):
        out.append("locked_speaker_contradicted")
    return out


# ------------------------------------------------------------------ apply
def _apply(ctx: Ctx, book: dict, run: dict, zone_id: str, rows: list[dict], zone: dict, utts: dict,
           doubts: list[str], s3_done: bool, stats: dict) -> None:
    from app.processing.s3_review import _record_auto, auto_assign_enabled
    now = utcnow()
    auto_ok = not s3_done and auto_assign_enabled(book)
    existing = {r["segment_id"]: r for r in ctx.db.all(
        f"SELECT * FROM performance_annotations WHERE book_id=? AND segment_id IN ({','.join('?' * len(rows))})",
        (book["id"], *[r["segment_id"] for r in rows]))}
    with ctx.db.tx():
        for r in rows:
            u = utts.get(r["segment_id"])
            if not is_speech(r) or u is None:
                continue
            old = existing.get(r["segment_id"])
            cur = r["speaker_id"]
            final, suggested, reason = cur, None, None
            if r["locked"]:
                if u["sp"] not in (cur, UNKNOWN_ID) and u["c"] >= 0.7:
                    suggested, reason = u["sp"], "locked_speaker_disagree"
            elif cur in (None, UNKNOWN_ID) or (r.get("auto_assigned") and u["sp"] != cur):
                # unknown or an automatic S3 value: filled only while S3 is open AND the book allows automatic
                # assignment (strict books: every speaker by hand → suggestion)
                if u["sp"] not in (UNKNOWN_ID, NARRATOR_ID) and u["c"] >= 0.5:
                    if auto_ok:
                        _record_auto(ctx, book["id"], book["s2_snapshot_id"],
                                     {"segment_id": r["segment_id"], "text_hash": r["text_hash"], "kind": r["kind"],
                                      "emotion": r["emotion"], "delivery": r["delivery"]},
                                     {"speaker_id": u["sp"], "code": "auto_zone", "detail": zone_id}, now)
                        final = u["sp"]
                        stats["auto_applied"] = stats.get("auto_applied", 0) + 1
                    else:
                        suggested, reason = u["sp"], "zone_speaker_suggestion"
            elif u["sp"] not in (cur, UNKNOWN_ID):
                suggested, reason = u["sp"], "zone_speaker_differs"
            if doubts and not reason:
                reason = doubts[0]
            if u.get("rv") and not reason:
                reason = "model_flagged"
            if suggested:
                stats["suggestions"] = stats.get("suggestions", 0) + 1
            stats["utterances"] = stats.get("utterances", 0) + 1
            if len(u["spans"]) > 1:
                stats["multi_span"] = stats.get("multi_span", 0) + 1
            data = {k: u[k] for k in ("e", "e2", "i", "sup", "hid", "in", "at", "tr", "d", "gap", "spans", "cand", "rv")
                    if u.get(k) not in (None, [], "")}
            vals = {"run_id": run["id"], "zone_id": zone_id, "speaker_id": final, "listener_ids": jdump(u["li"]),
                    "speaker_confidence": u["c"], "speaker_evidence": u["ev"], "explicit": 1 if u["ex"] else 0,
                    "suggested_speaker": suggested, "needs_review": 1 if reason else 0, "review_reason": reason,
                    "text_hash": r["text_hash"], "updated_at": now}
            if old and old["locked"]:
                # the user's acting values stay; speaker facts and the suggestion are refreshed
                ctx.db.update("performance_annotations", {"book_id": book["id"], "segment_id": r["segment_id"]}, vals)
                continue
            ctx.db.execute("DELETE FROM performance_annotations WHERE book_id=? AND segment_id=?",
                           (book["id"], r["segment_id"]))
            ctx.db.insert("performance_annotations", {"book_id": book["id"], "segment_id": r["segment_id"],
                                                      "data": jdump(data), "origin": "model", "locked": 0, **vals})
        ctx.db.update("dialogue_zones", {"run_id": run["id"], "zone_id": zone_id},
                      {"status": "done", "participants": jdump(zone.get("p") or []),
                       "end_state": jdump(zone.get("end") or {}), "review_reason": ",".join(doubts) or None,
                       "updated_at": now})


# ------------------------------------------------------------------ runner
def _claim(ctx: Ctx, worker_id: str) -> dict | None:
    now = time.time()
    rows = ctx.db.all("SELECT * FROM performance_runs WHERE status IN ('queued','running','waiting_quota',"
                      "'waiting_credential','waiting_resource') ORDER BY created_at")
    for r in rows:
        if r["status"].startswith("waiting") and (r["next_retry_at"] or 0) > now:
            continue
        if r["lease_owner"] and r["lease_owner"] != worker_id and (r["lease_until"] or 0) > now:
            continue
        with ctx.db.tx():
            n = ctx.db.execute("UPDATE performance_runs SET lease_owner=?, lease_until=?, status='running', "
                               "updated_at=? WHERE id=? AND status=? AND (lease_owner IS NULL OR lease_owner=? OR "
                               "IFNULL(lease_until,0)<=?)",
                               (worker_id, now + LEASE_S, utcnow(), r["id"], r["status"], worker_id, now)).rowcount
        if n:
            return ctx.db.one("SELECT * FROM performance_runs WHERE id=?", (r["id"],))
    return None


def tick(ctx: Ctx, provider, worker_id: str) -> bool:
    """One scene of one open run. Returns True when something was done (the worker loop then asks again)."""
    run = _claim(ctx, worker_id)
    if not run:
        return False
    try:
        return _tick(ctx, provider, run)
    except Exception as e:  # noqa: BLE001 – an unexpected error must not spin: back off, the run resumes later
        _wait(ctx, run, "waiting_resource", 300, f"오류로 5분 뒤 재시도: {type(e).__name__}: {e}")
        ctx.log.error("performance_tick_error", e, book_id=run["book_id"], retryable=True,
                      next_action="acting analysis retried in 5 minutes")
        return True
    finally:
        with ctx.db.tx():
            ctx.db.execute("UPDATE performance_runs SET lease_owner=NULL, lease_until=NULL WHERE id=? AND lease_owner=?",
                           (run["id"], worker_id))


def _wait(ctx: Ctx, run: dict, status: str, seconds: float, detail: str) -> None:
    with ctx.db.tx():
        ctx.db.update("performance_runs", {"id": run["id"]}, {"status": status, "next_retry_at": time.time() + seconds,
                                                              "detail": detail[:300], "updated_at": utcnow()})


def _tick(ctx: Ctx, provider, run: dict) -> bool:
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (run["book_id"],))
    if not book or book["s2_snapshot_id"] != run["s2_snapshot_id"]:
        with ctx.db.tx():
            ctx.db.update("performance_runs", {"id": run["id"]}, {"status": "superseded", "finished_at": utcnow(),
                                                                  "detail": "S2 결과가 바뀌어 중단", "updated_at": utcnow()})
        return True
    pending = ctx.db.all("SELECT * FROM dialogue_zones WHERE run_id=? AND status='pending' ORDER BY first_seq",
                         (run["id"],))
    stats = jload(run["stats"], {}) or {}
    if not pending:
        failed = ctx.db.scalar("SELECT COUNT(*) FROM dialogue_zones WHERE run_id=? AND status='failed'", (run["id"],))
        with ctx.db.tx():
            ctx.db.update("performance_runs", {"id": run["id"]}, {"status": "done", "finished_at": utcnow(),
                                                                  "detail": f"실패 구역 {failed}개" if failed else None,
                                                                  "updated_at": utcnow()})
        ctx.log.app("performance_run_done", book_id=book["id"], counts=stats,
                    message=f"acting analysis finished ({failed} failed zone(s))")
        from app.processing.expression import requeue_audio
        requeue_audio(ctx, book["id"])   # finished audio follows the new acting values (changed lines only)
        return True
    group = pack(pending)[0]
    rows = source_rows(ctx, book)
    by_id = {r["segment_id"]: r for r in rows}
    # a zone whose lines changed since the run was queued (S3 edit, S1 change) is re-cut on the next run
    for z in group:
        if any(s not in by_id for s in jload(z["segment_ids"], [])):
            with ctx.db.tx():
                ctx.db.update("dialogue_zones", {"run_id": run["id"], "zone_id": z["zone_id"]},
                              {"status": "skipped", "review_reason": "source_changed", "updated_at": utcnow()})
            return True
    prev = ctx.db.one("SELECT participants, end_state FROM dialogue_zones WHERE book_id=? AND status='done' AND "
                      "first_seq<? ORDER BY first_seq DESC, updated_at DESC LIMIT 1", (book["id"], group[0]["first_seq"]))
    prev_state = jload(prev["end_state"], {}) if prev else {}
    prev_p = set(jload(prev["participants"], []) if prev else [])
    from app.domain import languages
    from app.processing.s2_analysis import registry
    valid = {c["id"] for c in registry(ctx, book["id"])}
    lang = languages.english_name(book["source_language"] or "und")
    try:
        req, zrows = build_request(ctx, book, group, rows, prev_state, prev_p)
        info = {"book_id": book["id"], "unit_id": f"{run['id']}:{group[0]['zone_id']}", "language": lang,
                "n_units": sum(1 for rs in zrows.values() for r in rs if is_speech(r))}
        ans = provider.analyze_performance(req, info, lambda d, _i: parse_answer(d, zrows, valid))
        stats["requests"] = stats.get("requests", 0) + 1
        doubts = {zid: suspicions(zrows[zid], ans["zones"].get(zid, {}), ans["utts"]) for zid in zrows}
        doubts = {k: v for k, v in doubts.items() if v}
        if doubts:   # one re-check of the doubtful zones as a whole (other zones are not asked again)
            stats["rechecks"] = stats.get("rechecks", 0) + 1
            rz = [z for z in group if z["zone_id"] in doubts]
            req2, zrows2 = build_request(ctx, book, rz, rows, prev_state, prev_p, recheck=doubts)
            info2 = {**info, "unit_id": f"{run['id']}:{rz[0]['zone_id']}:recheck"}
            try:
                ans2 = provider.analyze_performance(req2, info2, lambda d, _i: parse_answer(d, zrows2, valid))
                stats["requests"] = stats.get("requests", 0) + 1
                ans["utts"].update(ans2["utts"])
                ans["zones"].update(ans2["zones"])
                doubts = {zid: suspicions(zrows[zid], ans["zones"].get(zid, {}), ans["utts"]) for zid in doubts}
                doubts = {k: v for k, v in doubts.items() if v}
            except ValidationFailed:
                pass   # keep the first answer, flagged
    except QuotaExceeded as e:
        _wait(ctx, run, "waiting_quota", e.retry_after_s or 60, f"무료 한도 대기: {e}")
        return True
    except (CredentialMissing, CredentialInvalid) as e:
        _wait(ctx, run, "waiting_credential", 600, str(e))
        return True
    except (ValidationFailed, ProviderError) as e:
        if getattr(e, "retryable", False) and not isinstance(e, ValidationFailed):
            _wait(ctx, run, "waiting_resource", e.retry_after_s or 120, str(e))
            return True
        with ctx.db.tx():
            for z in group:
                att = z["attempts"] + 1
                ctx.db.update("dialogue_zones", {"run_id": run["id"], "zone_id": z["zone_id"]},
                              {"attempts": att, "status": "failed" if att >= MAX_ATTEMPTS else "pending",
                               "review_reason": str(e)[:200], "updated_at": utcnow()})
        ctx.log.error("performance_zone_failed", None, f"acting analysis failed for {group[0]['zone_id']}: {e}",
                      book_id=book["id"], unit_id=group[0]["zone_id"], retryable=True)
        return True
    s3_done = _s3_committed(ctx, book)
    for z in group:
        _apply(ctx, book, run, z["zone_id"], zrows[z["zone_id"]], ans["zones"].get(z["zone_id"], {}), ans["utts"],
               doubts.get(z["zone_id"], []), s3_done, stats)
    stats["done"] = stats.get("done", 0) + len(group)
    stats["diags"] = (stats.get("diags") or [])[-40:] + ans["diags"][:20]
    with ctx.db.tx():
        ctx.db.update("performance_runs", {"id": run["id"]}, {"stats": jdump(stats), "detail": None,
                                                              "next_retry_at": None, "updated_at": utcnow()})
    return True


# ------------------------------------------------------------------ read / edit
def current(ctx: Ctx, book_id: str, segment_ids: list[str] | None = None) -> dict[str, dict]:
    """Acting values per segment (rows whose text changed since are left out)."""
    book = ctx.db.one("SELECT s1_snapshot_id FROM books WHERE id=?", (book_id,))
    q = "SELECT p.*, s.text_hash AS cur_hash FROM performance_annotations p JOIN segments s ON s.snapshot_id=? AND " \
        "s.segment_id=p.segment_id WHERE p.book_id=?"
    args: list = [book["s1_snapshot_id"], book_id]
    if segment_ids is not None:
        if not segment_ids:
            return {}
        q += f" AND p.segment_id IN ({','.join('?' * len(segment_ids))})"
        args += list(segment_ids)
    out = {}
    for r in ctx.db.all(q, tuple(args)):
        if r["text_hash"] and r["cur_hash"] and r["text_hash"] != r["cur_hash"]:
            continue
        d = jload(r["data"], {}) or {}
        out[r["segment_id"]] = {"segment_id": r["segment_id"], "zone_id": r["zone_id"], "speaker_id": r["speaker_id"],
                                "listener_ids": jload(r["listener_ids"], []), "confidence": r["speaker_confidence"],
                                "evidence": r["speaker_evidence"], "explicit": bool(r["explicit"]),
                                "suggested_speaker": r["suggested_speaker"], "needs_review": bool(r["needs_review"]),
                                "review_reason": r["review_reason"], "locked": bool(r["locked"]), "origin": r["origin"],
                                **d}
    return out


def legacy_emotion(code: str | None) -> str:
    return PERF_TO_LEGACY.get(code or "", code or "neutral")


def edit(ctx: Ctx, book_id: str, segment_id: str, values: dict) -> dict:
    """User edit of the acting values of one line (S3): emotion bundle, direction, gap and spans (split / merge by
    giving new boundaries). The row becomes locked (a re-run never overwrites it)."""
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    seg = ctx.db.one("SELECT * FROM segments WHERE snapshot_id=? AND segment_id=?", (book["s1_snapshot_id"], segment_id))
    if not seg:
        raise KeyError(segment_id)
    text = seg["preprocessed_text"] or ""
    old = current(ctx, book_id, [segment_id]).get(segment_id) or {}
    data = {k: old.get(k) for k in ("e", "e2", "i", "sup", "hid", "in", "at", "tr", "d", "gap", "spans", "cand")
            if old.get(k) not in (None, [], "")}
    if "e" in values:
        data["e"] = _code(values["e"], PERF_EMOTIONS) or _bad("emotion")
    if "e2" in values:
        data["e2"] = [x for x in values["e2"] or [] if x in PERF_EMOTIONS][:2]
    for k in ("i", "sup"):
        if k in values:
            data[k] = _int(values[k], 0, 3, 1 if k == "i" else 0)
    for k, allowed in (("hid", PERF_EMOTIONS), ("in", INTENTS), ("at", ATTITUDES), ("tr", TRANSITIONS), ("gap", GAPS)):
        if k in values:
            data[k] = _code(values[k], allowed) if values[k] else None
            if values[k] and data[k] is None:
                _bad(k)
    if "d" in values:
        data["d"] = str(values["d"] or "").strip()[:80]
    base = {"e": data.get("e") or "neutral", "i": data.get("i", 1), "sup": data.get("sup", 0)}
    if "bounds" in values:   # split / merge: new boundary offsets (relative), labels kept by position
        bounds = sorted({int(b) for b in values["bounds"] if 0 < int(b) < len(text)})
        olds = data.get("spans") or []
        labels = values.get("span_labels") or []
        edges = [0, *bounds, len(text)]
        spans = []
        for k in range(len(edges) - 1):
            a, b = edges[k], edges[k + 1]
            prev = next((s for s in olds if s["a"] <= a < s["b"]), None) or base
            g = labels[k] if k < len(labels) and isinstance(labels[k], dict) else {}
            spans.append({"a": a, "b": b, "e": _code(g.get("e"), PERF_EMOTIONS, prev.get("e", base["e"])),
                          "i": _int(g.get("i", prev.get("i")), 0, 3, 1), "sup": _int(g.get("sup", prev.get("sup")), 0, 3, 0),
                          "d": str(g.get("d", prev.get("d", "")) or "").strip()[:60]})
        check_spans(text, spans)
        data["spans"] = spans
    elif "span_labels" in values and data.get("spans"):
        for s, g in zip(data["spans"], values["span_labels"]):
            if isinstance(g, dict):
                s["e"] = _code(g.get("e"), PERF_EMOTIONS, s["e"])
                s["i"] = _int(g.get("i", s["i"]), 0, 3, s["i"])
                s["sup"] = _int(g.get("sup", s.get("sup", 0)), 0, 3, 0)
                s["d"] = str(g.get("d", s.get("d", "")) or "").strip()[:60]
    if not data.get("spans"):
        data["spans"] = [{"a": 0, "b": len(text), **base, "d": ""}]
    data = {k: v for k, v in data.items() if v not in (None, [], "")}
    now = utcnow()
    from app.processing.snapshots import review_event
    with ctx.db.tx():
        ctx.db.execute(
            "INSERT INTO performance_annotations(book_id,segment_id,data,text_hash,origin,locked,needs_review,updated_at,"
            "speaker_id,zone_id,listener_ids) VALUES(?,?,?,?,'user',1,0,?,?,?,?) ON CONFLICT(book_id,segment_id) DO "
            "UPDATE SET data=excluded.data, text_hash=excluded.text_hash, origin='user', locked=1, needs_review=0, "
            "review_reason=NULL, updated_at=excluded.updated_at",
            (book_id, segment_id, jdump(data), seg["text_hash"], now, old.get("speaker_id"), old.get("zone_id"),
             jdump(old.get("listener_ids") or [])))
        review_event(ctx, book_id=book_id, stage="S3", action="edit_performance", item_type="segment",
                     item_id=segment_id, before={k: old.get(k) for k in data}, after=data)
    from app.processing.expression import requeue_audio
    requeue_audio(ctx, book_id)
    return current(ctx, book_id, [segment_id])[segment_id]


def unlock(ctx: Ctx, book_id: str, segment_id: str) -> None:
    """Give a line back to the model (the next run may overwrite its acting values)."""
    with ctx.db.tx():
        ctx.db.execute("UPDATE performance_annotations SET locked=0, origin='model', updated_at=? WHERE book_id=? AND "
                       "segment_id=?", (utcnow(), book_id, segment_id))


def accept_speaker(ctx: Ctx, book_id: str, segment_id: str) -> dict:
    """Accept the zone analysis' speaker suggestion = a product decision in S3 (source_overrides origin user)."""
    from app.processing.s3_review import set_annotation
    p = current(ctx, book_id, [segment_id]).get(segment_id)
    if not p or not p.get("suggested_speaker"):
        raise ValueError("제안된 화자가 없습니다")
    merged = set_annotation(ctx, book_id, segment_id, {"speaker_id": p["suggested_speaker"]},
                            note="zone analysis suggestion accepted")
    with ctx.db.tx():
        ctx.db.execute("UPDATE performance_annotations SET speaker_id=?, suggested_speaker=NULL, needs_review=0, "
                       "review_reason=NULL, updated_at=? WHERE book_id=? AND segment_id=?",
                       (merged["speaker_id"], utcnow(), book_id, segment_id))
    return merged


def _bad(field: str):
    raise ValueError(f"invalid {field}")


def summary(ctx: Ctx, book_id: str) -> dict:
    run = ctx.db.one("SELECT * FROM performance_runs WHERE book_id=? ORDER BY created_at DESC LIMIT 1", (book_id,))
    counts = {r["status"]: r["n"] for r in ctx.db.all(
        "SELECT status, COUNT(*) n FROM dialogue_zones WHERE run_id=? GROUP BY status", (run["id"] if run else "",))}
    rv = ctx.db.scalar("SELECT COUNT(*) FROM performance_annotations WHERE book_id=? AND needs_review=1", (book_id,))
    sug = ctx.db.scalar("SELECT COUNT(*) FROM performance_annotations WHERE book_id=? AND suggested_speaker IS NOT NULL",
                        (book_id,))
    return {"run": ({k: run[k] for k in ("id", "status", "actor", "provider", "model", "detail", "created_at",
                                         "finished_at")} | {"stats": jload(run["stats"], {}),
                                                            "next_retry_at": run["next_retry_at"]}) if run else None,
            "zones": counts, "needs_review": rv or 0, "suggestions": sug or 0}


def listing(ctx: Ctx, book_id: str, filt: str = "all", offset: int = 0, limit: int = 50) -> dict:
    """S3 acting panel: the analysed lines in book order, grouped by zone (participants), with the effective speaker,
    listeners, emotion bundle and spans (span texts cut from the source here, offsets are relative to the line)."""
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    where = ["p.book_id=?"]
    if filt == "review":
        where.append("p.needs_review=1")
    elif filt == "suggest":
        where.append("p.suggested_speaker IS NOT NULL")
    elif filt == "multi":
        where.append("json_array_length(json_extract(p.data,'$.spans'))>1")
    elif filt == "locked":
        where.append("p.locked=1")
    rows = ctx.db.all(f"SELECT p.segment_id, s.sequence, s.preprocessed_text, s.chapter_id FROM performance_annotations p "
                      f"JOIN segments s ON s.snapshot_id=? AND s.segment_id=p.segment_id WHERE {' AND '.join(where)} "
                      f"ORDER BY s.sequence LIMIT ? OFFSET ?",
                      (book["s1_snapshot_id"], book_id, min(int(limit), 200), max(0, int(offset))))
    total = ctx.db.scalar(f"SELECT COUNT(*) FROM performance_annotations p WHERE {' AND '.join(where)}", (book_id,))
    cur = current(ctx, book_id, [r["segment_id"] for r in rows])
    eff = {}
    if rows:
        from app.processing.s3_review import _overrides, effective
        ov = _overrides(ctx, book_id)
        for a in ctx.db.all(f"SELECT a.*, s.text_hash FROM source_annotations a JOIN segments s ON s.snapshot_id=? AND "
                            f"s.segment_id=a.segment_id WHERE a.snapshot_id=? AND a.segment_id IN "
                            f"({','.join('?' * len(rows))})",
                            (book["s1_snapshot_id"], book["s2_snapshot_id"] or "", *[r["segment_id"] for r in rows])):
            eff[a["segment_id"]] = effective(a, ov.get(a["segment_id"]), a["text_hash"])
    zones = {}
    zids = {p.get("zone_id") for p in cur.values() if p.get("zone_id")}
    if zids:
        for z in ctx.db.all(f"SELECT zone_id, participants, review_reason, run_id FROM dialogue_zones WHERE book_id=? AND "
                            f"zone_id IN ({','.join('?' * len(zids))}) AND status='done' ORDER BY updated_at",
                            (book_id, *zids)):
            zones[z["zone_id"]] = {"participants": jload(z["participants"], []), "review_reason": z["review_reason"]}
    items = []
    for r in rows:
        p = cur.get(r["segment_id"])
        if not p:
            continue
        t = r["preprocessed_text"] or ""
        e = eff.get(r["segment_id"]) or {}
        items.append({**p, "sequence": r["sequence"], "chapter_id": r["chapter_id"], "text": t,
                      "speaker_id": e.get("speaker_id", p.get("speaker_id")), "speaker_locked": bool(e.get("manual_override")),
                      "kind": e.get("kind"),
                      "spans": [{**s, "text": t[s["a"]:s["b"]]} for s in p.get("spans") or []],
                      "zone": zones.get(p.get("zone_id"))})
    return {"summary": summary(ctx, book_id), "total": total or 0, "items": items,
            "codes": {"emotions": PERF_EMOTIONS, "intents": INTENTS, "attitudes": ATTITUDES,
                      "transitions": TRANSITIONS, "gaps": GAPS}}
