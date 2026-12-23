"""Reading options for titles and post information (TASK-074): which chapter titles, repeated book-title lines and
post-information blocks (글 정보) the audiobook reads – applied at S8 (what is synthesized) and S9 (what is packaged),
never by re-making S1–S5.

* options are a book setting (`settings_json["reading"]`), three targets × a mode:
  - `chapter_title` (S5 kind `title`): all | first (the first chapter title of each volume) | none
  - `book_title` (a short line at the start of chapters that repeats the book title – detected, see `detect`):
    all | first (once in the book) | none
  - `metadata` (S1 run_kind `metadata`, the post-information block): keep (as S1/S3 decided per block – by default
    not read) | all | first (once in the book) | none
  The defaults are today's behaviour (all / all / keep): with them the plan is empty and S8/S9 inputs, caches and
  results are exactly as before.
* `plan_for(ctx, ed)` turns the options into, per localized segment of the edition's committed S5: `skip` (spoken in
  S5 but not read now), `add` (a not-read post-information block that is read now – narrator, neutral; only for a
  same-language edition, whose S5 text is the original) and `need_translation` (would be read but a translated
  edition has no translation for it – skipped, shown on screen). `plan.key` is part of the S8 inputs, so changing
  options re-runs only S8 (cached clips re-used, only newly read segments synthesized) and S9.
* the repeated book-title line is found with deterministic rules on the committed S1 text (no AI): among the first
  `HEAD_WINDOW` spoken lines of each chapter, a short line (≤ `MAX_LINE` chars) that is the book title (normalized:
  case, spaces, punctuation; also without [tags] / trailing numbers) or ≥ `SIMILAR` similar to it, or the same short
  line at the start of at least `max(3, 30 %)` of the chapters. The user can include / exclude a whole line (by its
  text) or single segments (`overrides`).
"""
from __future__ import annotations

import difflib
import math
import re
import threading
import unicodedata
from dataclasses import dataclass, field

from app.context import Ctx
from app.storage.db import jdump, jload, utcnow
from app.storage.files import stable_hash

TARGETS = ("chapter_title", "book_title", "metadata")
MODES = {"chapter_title": ("all", "first", "none"), "book_title": ("all", "first", "none"),
         "metadata": ("keep", "all", "first", "none")}
DEFAULTS = {"chapter_title": "all", "book_title": "all", "metadata": "keep"}
NARRATOR = "narrator"

HEAD_WINDOW = 4        # a chapter's first N spoken lines are searched for the book-title line
MAX_LINE = 60          # longer lines are never a book-title line
SIMILAR = 0.85         # difflib ratio against a title variant
REPEAT_MIN = 3         # a line repeated at the start of ≥ max(REPEAT_MIN, REPEAT_SHARE × chapters) chapters
REPEAT_SHARE = 0.3
NEAR_SIMILAR = 0.6     # shown as a candidate the user may add
MAX_GROUPS = 30


# ------------------------------------------------------------------ options
def options(book: dict) -> dict:
    st = (jload(book.get("settings_json"), {}) or {}).get("reading") or {}
    out = {t: st.get(t) if st.get(t) in MODES[t] else DEFAULTS[t] for t in TARGETS}
    ov = st.get("overrides") or {}
    out["overrides"] = {"texts": {k: bool(v) for k, v in (ov.get("texts") or {}).items()},
                        "segments": {k: bool(v) for k, v in (ov.get("segments") or {}).items()}}
    return out


def is_default(opts: dict) -> bool:
    return all(opts.get(t, DEFAULTS[t]) == DEFAULTS[t] for t in TARGETS)


def clean_options(body: dict, current: dict) -> dict:
    """Validated options from an API body (missing keys keep the current value)."""
    out = {t: current[t] for t in TARGETS}
    for t in TARGETS:
        if t in body:
            if body[t] not in MODES[t]:
                raise ValueError(f"{t} must be one of {', '.join(MODES[t])}")
            out[t] = body[t]
    ov = {"texts": dict(current["overrides"]["texts"]), "segments": dict(current["overrides"]["segments"])}
    bo = body.get("overrides")
    if isinstance(bo, dict):
        for kind in ("texts", "segments"):
            for k, v in (bo.get(kind) or {}).items():
                k = str(k)[:200]
                if v is None:
                    ov[kind].pop(k, None)
                else:
                    ov[kind][k] = bool(v)
    if len(ov["texts"]) > 500 or len(ov["segments"]) > 20000:
        raise ValueError("too many overrides")
    out["overrides"] = ov
    return out


def save_options(ctx: Ctx, book_id: str, opts: dict) -> None:
    book = ctx.db.one("SELECT settings_json FROM books WHERE id=?", (book_id,))
    st = jload(book["settings_json"], {}) or {}
    st["reading"] = {t: opts[t] for t in TARGETS} | {"overrides": opts["overrides"]}
    with ctx.db.tx():
        ctx.db.update("books", {"id": book_id}, {"settings_json": jdump(st), "updated_at": utcnow()})


# ------------------------------------------------------------------ detection
_TAGS = re.compile(r"[\[【〔<〈《][^\]】〕>〉》]*[\]】〕>〉》]")
_ALL_BRACKETS = re.compile(r"[\[【〔<〈《(（「『{][^\]】〕>〉》)）」』}]*[\]】〕>〉》)）」』}]")
_TRAIL_NO = re.compile(r"[\s_\-~.]*(\d[\d\s~\-_.]*(권|화|부|편|회|장)?|完|완결|완|上|下|상|하)\s*$")


def norm(t: str) -> str:
    t = unicodedata.normalize("NFKC", t or "").casefold()
    return "".join(c for c in t if c.isalnum())


def title_variants(title: str) -> list[str]:
    t = (title or "").strip()
    out = []
    for v in (t, _TAGS.sub(" ", t), _ALL_BRACKETS.sub(" ", t), _TRAIL_NO.sub("", _TAGS.sub(" ", t)),
              _TRAIL_NO.sub("", _ALL_BRACKETS.sub(" ", t))):
        n = norm(v)
        if len(n) >= 2 and n not in out:
            out.append(n)
    return out


def _title_reason(n: str, variants: list[str]) -> tuple[str | None, float]:
    if n in variants:
        return "책 제목과 같음", 1.0
    best = 0.0
    for v in variants:
        if len(v) >= 3 and len(n) >= 3:
            best = max(best, difflib.SequenceMatcher(None, n, v).ratio())
    if best >= SIMILAR:
        return f"책 제목과 거의 같음(유사도 {best:.2f})", best
    return None, best


_LOCK = threading.Lock()
_DETECT_CACHE: dict[str, dict] = {}
_PLAN_CACHE: dict[str, "Plan"] = {}


def _cache_put(cache: dict, key: str, val) -> None:
    with _LOCK:
        if len(cache) > 32:
            cache.pop(next(iter(cache)))
        cache[key] = val


def detect(ctx: Ctx, book: dict, opts: dict | None = None) -> dict:
    """Repeated book-title lines of the committed S1 (groups by normalized text, with the rule that matched)."""
    s1 = book.get("s1_snapshot_id")
    opts = opts or options(book)
    ov = opts["overrides"]
    if not s1:
        return {"groups": [], "candidates": [], "selected": [], "chapters": 0, "title": book.get("title"),
                "variants": []}
    ck = stable_hash([s1, book.get("title"), ov])
    hit = _DETECT_CACHE.get(ck)
    if hit is not None:
        return hit
    variants = title_variants(book.get("title") or "")
    n_ch = int(ctx.db.scalar("SELECT COUNT(DISTINCT chapter_id) FROM segments WHERE snapshot_id=? AND spoken=1",
                             (s1,)) or 0)
    lines = ctx.db.all(
        "SELECT segment_id, chapter_id, volume_id, sequence, run_kind, text, rn FROM ("
        " SELECT segment_id, chapter_id, volume_id, sequence, run_kind, preprocessed_text AS text,"
        " ROW_NUMBER() OVER (PARTITION BY chapter_id ORDER BY sequence) AS rn FROM segments"
        " WHERE snapshot_id=? AND spoken=1 AND IFNULL(run_kind,'') NOT IN ('metadata','separator','quote','thought'))"
        " WHERE rn<=? AND length(text)<=? ORDER BY sequence", (s1, HEAD_WINDOW, MAX_LINE))
    by: dict[str, dict] = {}
    for r in lines:
        n = norm(r["text"])
        if len(n) < 2:
            continue
        g = by.setdefault(n, {"key": n, "text": r["text"].strip(), "segments": [], "chapters": set(),
                              "kinds": set()})
        g["segments"].append(r["segment_id"])
        g["chapters"].add(r["chapter_id"])
        g["kinds"].add(r["run_kind"])
    need = max(REPEAT_MIN, math.ceil(REPEAT_SHARE * n_ch)) if n_ch else REPEAT_MIN
    groups, cands = [], []
    for n, g in by.items():
        why, sim = _title_reason(n, variants)
        repeat = len(g["chapters"])
        if not why and repeat >= need and g["kinds"] != {"title"}:
            why = f"{repeat}개 화의 첫머리에 같은 줄이 반복됨(기준 {need}개 화 이상)"
        auto = why is not None
        tov = ov["texts"].get(n)
        item = {"key": n, "text": g["text"], "count": len(g["segments"]), "chapters": repeat, "auto": auto,
                "reason": why or (f"{repeat}개 화의 첫머리에 반복" if repeat >= 2 else f"책 제목과 유사도 {sim:.2f}"),
                "selected": tov if tov is not None else auto, "override": tov,
                "segments": [{"segment_id": s, "selected": ov["segments"].get(s, tov if tov is not None else auto),
                              "override": ov["segments"].get(s)} for s in g["segments"]]}
        if auto or tov is not None or any(ov["segments"].get(s) is not None for s in g["segments"]):
            groups.append(item)
        elif repeat >= 2 or sim >= NEAR_SIMILAR:
            cands.append(item)
    groups.sort(key=lambda x: (-x["count"], x["key"]))
    cands.sort(key=lambda x: (-x["chapters"], x["key"]))
    selected = sorted(s["segment_id"] for g in groups + cands for s in g["segments"] if s["selected"])
    res = {"groups": groups[:MAX_GROUPS], "candidates": cands[:MAX_GROUPS], "selected": selected, "chapters": n_ch,
           "title": book.get("title"), "variants": variants, "repeat_need": need}
    _cache_put(_DETECT_CACHE, ck, res)
    return res


# ------------------------------------------------------------------ plan
@dataclass
class Plan:
    skip: dict = field(default_factory=dict)              # loc id → target (spoken in S5, not read now)
    add: dict = field(default_factory=dict)               # loc id → target (not spoken in S5, read now)
    need_translation: dict = field(default_factory=dict)  # loc id → target (would be read; no translation)
    read: dict = field(default_factory=dict)              # loc id → target (spoken in S5 and read – for the screens)
    key: str | None = None
    groups: dict = field(default_factory=dict)            # target → summary for the screens

    @property
    def empty(self) -> bool:
        return not self.skip and not self.add


EMPTY = Plan()


def _pronounceable(t: str | None) -> bool:
    return any(c.isalnum() for c in (t or ""))


def plan_for(ctx: Ctx, ed: dict, opts: dict | None = None, book: dict | None = None, *, summary: bool = False) -> Plan:
    """The reading plan of the edition's committed S5 under the (given or saved) options."""
    s5 = ed.get("s5_snapshot_id")
    if not s5:
        return EMPTY
    book = book or ctx.db.one("SELECT * FROM books WHERE id=?", (ed["book_id"],))
    opts = opts or options(book)
    if is_default(opts) and not summary:
        return EMPTY
    s1 = book.get("s1_snapshot_id")
    ck = stable_hash([s5, s1, book.get("title"), {t: opts[t] for t in TARGETS}, opts["overrides"], ed.get("identity"),
                      summary])
    hit = _PLAN_CACHE.get(ck)
    if hit is not None:
        return hit
    need_bt = summary or opts["chapter_title"] != "all" or opts["book_title"] != "all"
    bt = set(detect(ctx, book, opts)["selected"]) if need_bt else set()
    meta_src = {r["segment_id"] for r in ctx.db.all("SELECT segment_id FROM segments WHERE snapshot_id=? AND "
                                                    "run_kind='metadata'", (s1 or "",))}
    identity = bool(ed.get("identity"))
    # candidates per target, in order, grouped by source segment (a source split into parts counts once)
    cand: dict[str, list] = {t: [] for t in TARGETS}
    last_src: dict[str, str | None] = {t: None for t in TARGETS}
    for r in ctx.db.iter("SELECT localized_segment_id AS id, sequence, volume_id, spoken, non_spoken_reason, kind, "
                         "json_extract(source_segment_ids,'$[0]') AS src, "
                         "CASE WHEN spoken=0 OR kind='title' OR length(localized_text)<=80 THEN localized_text END AS t "
                         "FROM localized_segments WHERE snapshot_id=? ORDER BY sequence", (s5,)):
        src = r["src"]
        if src in bt:
            t = "book_title"
        elif src in meta_src:
            t = "metadata"
        elif r["kind"] == "title":
            t = "chapter_title"
        else:
            continue
        if t != "metadata" and not r["spoken"]:
            continue
        if t == "metadata" and not r["spoken"] and r["non_spoken_reason"] != "post_metadata":
            continue
        if last_src[t] == src:
            cand[t][-1]["rows"].append(r)
        else:
            cand[t].append({"src": src, "volume_id": r["volume_id"], "rows": [r]})
            last_src[t] = src
    p = Plan()
    for t in TARGETS:
        mode = opts[t]
        items = cand[t]
        if mode == "first":
            if t == "chapter_title":
                seen, read = set(), set()
                for i, it in enumerate(items):
                    if it["volume_id"] not in seen:
                        seen.add(it["volume_id"])
                        read.add(i)
            else:
                read = {0} if items else set()
        elif mode == "none":
            read = set()
        elif mode == "all":
            read = set(range(len(items)))
        else:  # keep (metadata): as S5 has it
            read = {i for i, it in enumerate(items) if it["rows"][0]["spoken"]}
        n_read = n_add = n_skip = n_tr = 0
        examples = []
        for i, it in enumerate(items):
            for r in it["rows"]:
                if i in read:
                    if r["spoken"]:
                        p.read[r["id"]] = t
                        n_read += 1
                    elif identity and _pronounceable(r["t"]):
                        p.add[r["id"]] = t
                        n_add += 1
                    elif not identity:
                        p.need_translation[r["id"]] = t
                        n_tr += 1
                elif r["spoken"]:
                    p.skip[r["id"]] = t
                    n_skip += 1
            if len(examples) < 3 and it["rows"][0]["t"]:
                examples.append({"text": (it["rows"][0]["t"] or "")[:120], "read": i in read,
                                 "localized_segment_id": it["rows"][0]["id"]})
        p.groups[t] = {"mode": mode, "items": len(items), "segments": sum(len(it["rows"]) for it in items),
                       "read": n_read + n_add, "added": n_add, "skipped": n_skip, "need_translation": n_tr,
                       "examples": examples}
    if not p.empty:
        p.key = stable_hash({"skip": sorted(p.skip), "add": sorted(p.add)})
    _cache_put(_PLAN_CACHE, ck, p)
    return p


def adjust(r: dict, p: Plan) -> dict | None:
    """The row as S8/S9 read it (None = not read): a skipped row is dropped, an added post-information block becomes a
    spoken narrator segment (neutral)."""
    lid = r["localized_segment_id"]
    if lid in p.skip:
        return None
    if not r["spoken"]:
        if lid not in p.add:
            return None
        return {**r, "spoken": 1, "speaker_id": NARRATOR, "kind": "metadata", "emotion": "neutral",
                "delivery": "normal", "non_spoken_reason": None}
    return r


def iter_read(ctx: Ctx, ed: dict, after: int = -1, p: Plan | None = None, page: int = 500):
    """S5 rows S8/S9 read aloud under the reading options, in sequence order (paged queries, bounded memory)."""
    p = p if p is not None else plan_for(ctx, ed)
    s5 = ed["s5_snapshot_id"]
    cond = "spoken=1" if not p.add else "(spoken=1 OR non_spoken_reason='post_metadata')"
    last = after
    while True:
        rows = ctx.db.all(f"SELECT * FROM localized_segments WHERE snapshot_id=? AND {cond} AND sequence>? "
                          "ORDER BY sequence LIMIT ?", (s5, last, page))
        if not rows:
            return
        for r in rows:
            last = r["sequence"]
            x = adjust(r, p)
            if x is not None:
                yield x


def count_read(ctx: Ctx, ed: dict, p: Plan | None = None) -> int:
    p = p if p is not None else plan_for(ctx, ed)
    n = int(ctx.db.scalar("SELECT COUNT(*) FROM localized_segments WHERE snapshot_id=? AND spoken=1",
                          (ed["s5_snapshot_id"],)) or 0)
    return n - len(p.skip) + len(p.add)


def s8_input(p: Plan) -> dict:
    """The S8 input entry: nothing for the default options (unchanged inputs = unchanged caches and results)."""
    return {"reading": p.key} if p.key else {}


# ------------------------------------------------------------------ screens
def new_synthesis(ctx: Ctx, ed: dict, p: Plan) -> int:
    """Title / post-information segments the plan reads that have no re-usable clip yet (what S8 would synthesize
    for these options; every other segment is unaffected by the options)."""
    from app.processing.s6_voice import current_voice_map
    from app.processing.s8_tts import _reusable_hashes, audio_hash
    if not ed.get("s5_snapshot_id"):
        return 0
    vm = current_voice_map(ctx, ed["id"])
    have = _reusable_hashes(ctx, ed)
    n = 0
    for lid in [*p.read, *p.add]:
        r = ctx.db.one("SELECT * FROM localized_segments WHERE snapshot_id=? AND localized_segment_id=?",
                       (ed["s5_snapshot_id"], lid))
        x = adjust(r, p) if r else None
        v = vm.get(x["speaker_id"]) if x else None
        if x is None or not v or audio_hash(ctx, ed, x, v) not in have:
            n += 1
    return n


def view(ctx: Ctx, book: dict, ed: dict | None, opts: dict | None = None) -> dict:
    """Data of the '제목·글 정보 읽기' card: options, detection evidence, per target counts/examples, impact."""
    saved = options(book)
    opts = opts or saved
    det = detect(ctx, book, opts)
    out = {"options": {t: opts[t] for t in TARGETS}, "overrides": opts["overrides"], "defaults": DEFAULTS,
           "modes": MODES, "is_default": is_default(opts), "detection": det, "edition": None}
    if ed and ed.get("s5_snapshot_id"):
        p = plan_for(ctx, ed, opts, book, summary=True)
        cur = plan_for(ctx, ed, saved, book)
        s8 = ctx.db.one("SELECT input_snapshot_ids, status FROM stage_snapshots WHERE id=?",
                        (ed.get("s8_snapshot_id") or "",))
        s8_key = (jload(s8["input_snapshot_ids"], {}) or {}).get("reading") if s8 else None
        key = p.key
        out["edition"] = {
            "id": ed["id"], "identity": bool(ed.get("identity")), "target_language": ed["target_language"],
            "groups": p.groups, "skip": len(p.skip), "add": len(p.add), "need_translation": len(p.need_translation),
            "key": key, "saved_key": cur.key,
            "s8_committed": bool(s8 and s8["status"] == "committed"),
            # the committed S8 was made with these options (or there is no S8 yet)
            "applied": (not s8) or s8_key == key,
            "changes_s8": (bool(s8) and s8_key != key),
            "synth_new": new_synthesis(ctx, ed, p),
        }
    return out


def requeue_after_change(ctx: Ctx, book_id: str) -> dict:
    """After the options changed: the active edition's S8/S9 are re-derived (S1–S5 untouched). Only when the
    edition already reached S8 – an earlier stage picks the options up when it gets there. A user pause is kept
    (the stage pointer moves)."""
    from app.scheduler import jobs as J
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    ed = ctx.db.one("SELECT * FROM editions WHERE id=? AND status='active'", (book["active_edition_id"] or "",))
    if not ed or not ed["s5_snapshot_id"]:
        return {"requeued": False, "reason": "no_s5"}
    p = plan_for(ctx, ed, None, book)
    s8 = ctx.db.one("SELECT input_snapshot_ids FROM stage_snapshots WHERE edition_id=? AND stage='S8' AND "
                    "status IN ('draft','committed') ORDER BY version DESC LIMIT 1", (ed["id"],))
    j = J.job_for(ctx, book_id, ed["id"])
    at_s8 = j is not None and (j["state"] == "completed" or j["stage"] in ("S8", "S9"))
    same = s8 is not None and (jload(s8["input_snapshot_ids"], {}) or {}).get("reading") == p.key
    if not at_s8 or same:
        return {"requeued": False, "reason": "not_at_s8" if not at_s8 else "unchanged"}
    J.ensure_job(ctx, book_id, ed["id"], "S8")
    ctx.log.app("reading_options_changed", book_id=book_id, edition_id=ed["id"], stage_id="S8",
                message="읽기 옵션 변경 – S8/S9만 다시 진행(S1~S5 그대로, 기존 음성 재사용)",
                counts={"skip": len(p.skip), "add": len(p.add), "need_translation": len(p.need_translation)})
    return {"requeued": True}
