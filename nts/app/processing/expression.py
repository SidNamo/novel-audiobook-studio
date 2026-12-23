"""Acting analysis → what the TTS engine can really use (TASK-077 stage 3).

Engine abilities (declared, not assumed):
  * nts-worker (Qwen3-TTS Base voice clone): no instruction control → nothing is sent; only S9 pauses follow the
    analysis.
  * Alibaba Cloud qwen-audio-3.1-tts-plus: a natural-language `instruction` per request (ALIBABA_EXPRESSION=
    instruction, default). The instruction is a request parameter, never part of the text → it cannot be read aloud.
    Inline emotion tags are NOT used (syntax not verified).

The instruction is written in the language of the text (the documents do not say a different language works):
Korean from the analysis' own Korean directions for a same-language edition (spans become "처음엔 …, '하지만'부터 …"),
otherwise a template from the codes (Korean or English only; other languages get none). A neutral line without a
direction gets none, so its cached audio stays valid.
"""
from __future__ import annotations

import re

from app.storage.db import jload
from app.storage.files import stable_hash

MAX_LEN = 150

KO_ADV = {"neutral": "담담하게", "happy": "기쁘게", "sad": "슬프게", "angry": "화난 목소리로", "fearful": "겁에 질려",
          "surprised": "놀라서", "disgusted": "역겹다는 듯", "tender": "다정하게", "excited": "들떠서",
          "calm": "차분하게", "tense": "긴장한 채", "sarcastic": "비꼬듯", "playful": "장난스럽게", "serious": "진지하게",
          "worried": "걱정스럽게", "embarrassed": "당황해서", "resigned": "체념한 듯", "contempt": "비웃듯",
          "hesitant": "망설이며", "determined": "단호하게", "hurt": "상처받은 목소리로", "disbelief": "믿기지 않는다는 듯",
          "menacing": "위협적으로", "relieved": "안도하며", "ashamed": "부끄러운 듯", "longing": "그리운 듯"}
EN_ADV = {"neutral": "plainly", "happy": "happily", "sad": "sadly", "angry": "angrily", "fearful": "fearfully",
          "surprised": "in surprise", "disgusted": "with disgust", "tender": "tenderly", "excited": "excitedly",
          "calm": "calmly", "tense": "tensely", "sarcastic": "sarcastically", "playful": "playfully",
          "serious": "seriously", "worried": "worriedly", "embarrassed": "embarrassed", "resigned": "resignedly",
          "contempt": "with contempt", "hesitant": "hesitantly", "determined": "firmly", "hurt": "sounding hurt",
          "disbelief": "in disbelief", "menacing": "menacingly", "relieved": "with relief", "ashamed": "ashamed",
          "longing": "longingly"}
KO_INT = {0: "살짝 ", 1: "", 2: "", 3: "아주 강하게 "}
EN_INT = {0: "slightly ", 1: "", 2: "", 3: "very strongly, "}


def active(s) -> bool:
    return bool(s.alibaba_tts_enabled) and getattr(s, "alibaba_expression", "instruction") == "instruction"


def _base(lang: str | None) -> str:
    return (lang or "").lower().split("-")[0]


def _head(text: str, n: int = 8) -> str:
    """First word of a span ('하지만...' → '하지만') – a pointer for the voice, not text to read."""
    t = re.sub(r"^[\s\"'“”‘’「」『』]+", "", text or "")
    w = (t.split() or [""])[0][:n]
    return re.sub(r"[\W_]+$", "", w) or w


def _neutral(p: dict) -> bool:
    spans = p.get("spans") or []
    return (p.get("e") or "neutral") == "neutral" and int(p.get("i", 1)) <= 1 and not p.get("sup") and \
        not p.get("d") and not p.get("hid") and len(spans) <= 1


def ko_instruction(p: dict, text: str | None) -> str | None:
    if _neutral(p):
        return None
    e, i = p.get("e") or "neutral", int(p.get("i", 1))
    head = p.get("d") or (KO_INT.get(i, "") + KO_ADV.get(e, "담담하게"))
    extra = []
    if int(p.get("sup") or 0) >= 2 and not p.get("d"):
        extra.append("감정을 억누르며")
    if p.get("hid"):
        extra.append(f"속으로는 {KO_ADV.get(p['hid'], '')} 느낌을 감춘 채".replace("  ", " "))
    out = ", ".join([head, *extra])
    spans = p.get("spans") or []
    if len(spans) > 1 and text:
        parts = []
        for k, s in enumerate(spans):
            ph = s.get("d") or (KO_INT.get(int(s.get("i", 1)), "") + KO_ADV.get(s.get("e") or "neutral", "담담하게"))
            if int(s.get("sup") or 0) >= 2 and not s.get("d"):
                ph += " 눌러 담아"
            parts.append(f"처음엔 {ph}" if k == 0 else f"'{_head(text[s['a']:s['b']])}'부터 {ph}")
        out += ". " + ", ".join(parts)
    return out[:MAX_LEN].rstrip(", ") + "."


def en_instruction(p: dict) -> str | None:
    """Translated edition: codes only (the Korean directions are not in the text's language)."""
    if _neutral(p) and not p.get("in"):
        return None
    e, i = p.get("e") or "neutral", int(p.get("i", 1))
    if e == "neutral" and i <= 1 and not p.get("sup") and not p.get("hid"):
        return None
    out = f"Speak {EN_INT.get(i, '')}{EN_ADV.get(e, 'plainly')}"
    if int(p.get("sup") or 0) >= 2:
        out += ", holding the feeling back"
    if p.get("hid"):
        out += f", hiding that you feel {EN_ADV.get(p['hid'], '').replace('ly', '')}".rstrip()
    spans = p.get("spans") or []
    if len(spans) > 1:
        out += f", then turn {EN_ADV.get(spans[-1].get('e') or 'neutral', 'plainly')} toward the end"
    return out[:MAX_LEN] + "."


def ko_template(p: dict) -> str | None:
    """Korean edition of a book in another language: codes only (no source-language spans)."""
    q = {k: v for k, v in p.items() if k not in ("d", "spans")}
    if p.get("spans") and len(p["spans"]) > 1:
        last = p["spans"][-1]
        s = ko_instruction(q, None)
        tail = KO_ADV.get(last.get("e") or "neutral", "담담하게")
        return ((s or "").rstrip(".") + f", 끝으로 갈수록 {tail}.") if s else f"끝으로 갈수록 {tail}."
    return ko_instruction(q, None)


class Expr:
    """Instruction per localized segment of one edition (perf map loaded once)."""

    def __init__(self, ctx, ed: dict):
        from app.processing import performance as PF
        self.on = active(ctx.settings)
        self.lang = _base(ed.get("target_language"))
        book = ctx.db.one("SELECT source_language FROM books WHERE id=?", (ed["book_id"],))
        self.same = _base(book["source_language"] if book else None) == self.lang
        self.perf: dict = PF.current(ctx, ed["book_id"])   # also for S9 pauses, whatever the engine

    def instruction(self, r: dict) -> str | None:
        if not self.on or not self.perf:
            return None
        ids = jload(r.get("source_segment_ids"), []) if isinstance(r.get("source_segment_ids"), str) \
            else (r.get("source_segment_ids") or [])
        ps = [self.perf[i] for i in ids if i in self.perf]
        if not ps:
            return None
        if self.same and self.lang == "ko" and len(ps) == 1 and len(ids) == 1:
            return ko_instruction(ps[0], r.get("localized_text"))
        p = max(ps, key=lambda x: (int(x.get("i", 1)), x.get("e") != "neutral"))
        if self.lang == "ko":
            return ko_template(p)
        if self.lang == "en":
            return en_instruction(p)
        return None   # no verified template for this language: nothing is sent

    def gap(self, r: dict) -> str | None:
        """Pause code before this line (S9) – independent of the engine."""
        ids = jload(r.get("source_segment_ids"), []) if isinstance(r.get("source_segment_ids"), str) \
            else (r.get("source_segment_ids") or [])
        for i in ids[:1]:
            p = self.perf.get(i)
            if p:
                return p.get("gap")
        return None


def fingerprint(ctx, ed: dict) -> str | None:
    """Changes when acting values of the book change (S8 inputs) – None while expression is off."""
    if not active(ctx.settings):
        return None
    r = ctx.db.one("SELECT COUNT(*) n, MAX(updated_at) m FROM performance_annotations WHERE book_id=?", (ed["book_id"],))
    if not r or not r["n"]:
        return None
    return stable_hash([r["n"], r["m"], ctx.settings.alibaba_expression])


_cache: dict = {}


def for_edition(ctx, ed: dict) -> Expr:
    """Cached Expr per (context, edition, acting fingerprint) – S9 / exports ask once per segment."""
    r = ctx.db.one("SELECT COUNT(*) n, MAX(updated_at) m FROM performance_annotations WHERE book_id=?", (ed["book_id"],))
    key = (id(ctx), ed["id"], r["n"], r["m"], active(ctx.settings))
    ex = _cache.get(key)
    if ex is None:
        if len(_cache) > 16:
            _cache.clear()
        ex = _cache[key] = Expr(ctx, ed)
    return ex


def acting_key(ctx, book_id: str) -> str | None:
    """Changes when any acting value of the book changes (S9 pauses follow the analysis whatever the engine)."""
    r = ctx.db.one("SELECT COUNT(*) n, MAX(updated_at) m FROM performance_annotations WHERE book_id=?", (book_id,))
    return stable_hash([r["n"], r["m"]]) if r and r["n"] else None


def requeue_audio(ctx, book_id: str) -> str | None:
    """After a re-analysis or an edit of acting values: the active edition's finished audio stages run again –
    S8 when instructions reach the engine (only lines whose instruction changed are synthesized), else S9 (pauses).
    Nothing happens before S8 (the values are read when S8 gets there) or while the job is paused/cancelled."""
    from app.scheduler import jobs as J
    b = ctx.db.one("SELECT active_edition_id FROM books WHERE id=?", (book_id,))
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", ((b or {}).get("active_edition_id") or "",))
    if not ed or not ed.get("s8_snapshot_id"):
        return None
    j = J.job_for(ctx, book_id, ed["id"])
    if not j or j["state"] in ("paused", "cancelled", "running") or j["stage"] not in ("S8", "S9"):
        return None
    stage = "S8" if active(ctx.settings) else "S9"
    if stage == "S9" and not ed.get("s9_snapshot_id"):
        return None
    J.ensure_job(ctx, book_id, ed["id"], stage)
    return stage


# ------------------------------------------------------------------ S3 [연기 미리 듣기]
def preview(ctx, book_id: str, segment_id: str) -> dict:
    """The same line twice on the Alibaba cloud – with the acting instruction and without – for listening (a few
    characters of the daily cloud limit; usage is counted like any S8 sentence). Needs the cloud and an approved
    voice of the speaker in the active edition."""
    from app.domain import languages
    from app.processing.s6_voice import current_voice_map
    from app.providers.tts.remote import TaskQueue
    s = ctx.settings
    if not s.alibaba_tts_enabled:
        raise ValueError("Alibaba 클라우드 TTS가 꺼져 있어 미리 들을 수 없습니다 – 로컬 nts-worker(Qwen3-TTS 목소리 복제)는 "
                         "연기 지시를 지원하지 않습니다")
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"] or "",))
    if not ed or not ed.get("s5_snapshot_id"):
        raise ValueError("활성 언어판의 확정 번역문(S5)이 아직 없습니다")
    r = next((x for x in ctx.db.all("SELECT * FROM localized_segments WHERE snapshot_id=? AND source_segment_ids LIKE ?",
                                    (ed["s5_snapshot_id"], f'%"{segment_id}"%'))
              if segment_id in (jload(x["source_segment_ids"], []) or [])), None)
    if not r:
        raise ValueError("이 대사의 언어판 문장을 찾지 못했습니다")
    v = current_voice_map(ctx, ed["id"]).get(r["speaker_id"])
    if not v:
        raise ValueError("이 화자의 승인된 목소리가 아직 없습니다(S7)")
    ex = Expr(ctx, ed)
    ex.on = True          # the comparison is asked for explicitly, also while ALIBABA_EXPRESSION=off
    instr = ex.instruction(r)
    if not instr:
        raise ValueError("이 대사에는 연기 지시가 없습니다(보통·강도 1·지시 없음) – 비교할 것이 없습니다")
    q = TaskQueue(ctx)
    lang = (languages.english_name(ed["target_language"]) or ed["target_language"]).title()
    ref_rel = v["ref_audio_path"]
    ref = {"id": v["id"], "ref_text": v["ref_text"], "ref_sha256": q.ref_sha256(ref_rel)}
    out = {}
    for mode, ins in (("instruction", [instr]), ("off", None)):
        payload = {"texts": [r["localized_text"]], "seed": None, "max_new_tokens": None,
                   "voice": {**ref, "ref_path": ref_rel}, "preview": True, **({"instructions": ins} if ins else {})}
        key = {"texts": [r["localized_text"]], "voice": ref, "preview": True, **({"instructions": ins} if ins else {})}
        out[mode] = q.submit("clone", s.qwen_tts_model, "base", payload, key_fields=key, voice_id=v["id"],
                             language=lang, urgent=True, prefer="cloud")
    return {"tasks": out, "instruction": instr, "text": r["localized_text"]}


def preview_audio(ctx, task_id: str) -> tuple[str, bytes | None, str | None]:
    """(state, wav bytes when done, error)."""
    from app.providers.audio.wav import wav_bytes
    from app.providers.tts.remote import TaskQueue
    row = ctx.db.one("SELECT * FROM tts_tasks WHERE id=? AND kind='clone'", (task_id,))
    if not row or '"preview": true' not in (row["payload"] or ""):
        raise KeyError(task_id)
    if row["state"] != "done":
        return row["state"], None, row["error"]
    wavs, sr = TaskQueue(ctx).result(row)
    meta = jload(row["result_meta"], {}) or {}
    return ("done" if meta.get("device") == "alibaba-cloud" else "done_without_instruction"), wav_bytes(wavs[0], sr), None
