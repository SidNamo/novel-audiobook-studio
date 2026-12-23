"""Test doubles: an HTTP-level fake Groq server and a fake qwen_tts/torch pair.

These are used ONLY by tests (network-free CI, §16). They exercise the real
Groq adapter (request/headers/usage/error parsing) and the real Qwen runtime
wrapper; they are never wired into the application.
"""
from __future__ import annotations

import json
import re
from collections import deque

import httpx
import numpy as np

from app.providers.tts.qwen import QwenRuntime

NAMES = ["Alice", "Bob", "alien"]
FAKE_GENDERS = {"Alice": "female", "Bob": "male", "alien": "male"}   # what the scripted model "reads" in the text


def pseudo(text: str, target: str) -> str:
    """Deterministic fake 'translation' in the target script; keeps placeholders, digits, punctuation."""
    out = []
    i = 0
    while i < len(text):
        m = re.match(r"⟦P\d+⟧", text[i:])
        if m:
            out.append(m.group(0))
            i += len(m.group(0))
            continue
        c = text[i]
        if c.isascii() and c.isalpha():
            k = ord(c.lower()) - 97
            if target.startswith("ko"):
                out.append(chr(0xAC00 + k * 400))
            elif target.startswith("ja"):
                out.append(chr(0x30A2 + k))
            elif target.startswith("zh"):
                out.append(chr(0x4E00 + k * 50))
            elif target.startswith("ar"):
                out.append(chr(0x0628 + k))
            else:
                out.append(c)
        else:
            out.append(c)
        i += 1
    s = "".join(out)
    if not (target.startswith(("ko", "ja", "zh", "ar"))):
        s = f"[{target}] " + s
    return s


class FakeClock:
    """Test clock for the Groq client: `sleep` advances time instantly (pacing waits take no real time).
    Starts at the real time, so rows written with the real clock stay comparable."""

    def __init__(self):
        import time as _t
        self._t = _t
        self.offset = 0.0
        self.slept: list[float] = []
        self.on_sleep = None   # optional callable(clock) run after each sleep (e.g. a user pause in the middle)

    def now(self) -> float:
        return self._t.time() + self.offset

    def sleep(self, s: float) -> None:
        self.offset += s
        self.slept.append(s)
        if self.on_sleep:
            self.on_sleep(self)

    @property
    def waited(self) -> float:
        return sum(self.slept)


class FakeGroq:
    def __init__(self):
        self.calls: list[dict] = []
        self.forced: deque = deque()   # queue of (status, body_dict, headers)
        self.merge_marker = "MERGE_ME"
        self.break_placeholders = False
        self.max_user_chars = None   # simulate Groq 413 "Request too large ... TPM" above this user-content size
        self.bodies: list[dict] = []
        self.consolidation_answer: dict | None = None
        self.analysis_answer = None   # optional callable(user) -> response dict (scripted model)
        # Groq-like answer length limit: when `truncate` is on, an answer needing more completion tokens than the
        # request's max_completion_tokens is cut there (finish_reason "length", completion = the limit).
        self.truncate = False
        self.usage_fn = None          # optional callable(purpose, user, body) -> (prompt_tokens, needed_completion)
        self.content_fn = None        # optional callable(purpose, user) -> str | None (raw content override)
        self.performance_answer = None  # optional callable(user) -> response dict (S2P acting analysis)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def purpose(self, system: str) -> str:
        if "You direct the voice acting" in system:
            return "performance"
        if "You annotate a novel" in system:
            return "analysis"
        if "professional literary translator" in system:
            return "translation"
        if "Localize character profiles" in system:
            return "profiles"
        if "You align a" in system:
            return "alignment"
        if "conservative proofreading" in system:
            return "preprocess"
        if "You consolidate the character registry" in system:
            return "consolidation"
        if "Korean display profiles" in system:
            return "description_ko"
        if "gender and age group" in system:
            return "gender"
        return "other"

    def count(self, purpose: str) -> int:
        return sum(1 for c in self.calls if c["purpose"] == purpose)

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "openai/gpt-oss-120b"}, {"id": "openai/gpt-oss-20b"}]})
        assert request.headers["authorization"].startswith("Bearer ")
        body = json.loads(request.content)
        self.bodies.append({k: v for k, v in body.items() if k != "messages"})
        if self.max_user_chars and len(body["messages"][1]["content"]) > self.max_user_chars:
            return httpx.Response(413, json={"error": {"message": "Request too large for model on tokens per minute "
                                                                 "(TPM): Limit 8000, Requested 9500", "type": "tokens",
                                                      "code": "rate_limit_exceeded"}})
        system = body["messages"][0]["content"]
        user = json.loads(body["messages"][1]["content"])
        purpose = self.purpose(system)
        self.calls.append({"purpose": purpose, "model": body["model"], "user": user})
        headers = {"x-ratelimit-limit-requests": "1000", "x-ratelimit-remaining-requests": "999",
                   "x-ratelimit-reset-requests": "1m26.4s", "x-ratelimit-limit-tokens": "200000",
                   "x-ratelimit-remaining-tokens": "199000", "x-ratelimit-reset-tokens": "7.66s"}
        if self.forced:
            status, payload, extra = self.forced.popleft()
            return httpx.Response(status, json=payload, headers={**headers, **(extra or {})})
        content = self.content_fn(purpose, user) if self.content_fn else None
        if content is None:
            content = getattr(self, f"_{purpose}")(user, system)
        pt, ct = len(body["messages"][1]["content"]) // 4, len(content) // 4
        if self.usage_fn:
            pt, ct = self.usage_fn(purpose, user, body)
        finish = "stop"
        cap = body.get("max_completion_tokens")
        if self.truncate and cap and ct > cap:
            content, ct, finish = content[:max(1, len(content) * cap // ct)], cap, "length"
        self.calls[-1]["finish_reason"] = finish
        usage = {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct}
        return httpx.Response(200, json={"id": "req_fake", "choices": [{"message": {"content": content},
                                                                         "finish_reason": finish}], "usage": usage},
                              headers=headers)

    # ---------------------------------------------------------- analysis
    def _analysis(self, user: dict, system: str) -> str:
        if self.analysis_answer is not None:
            return json.dumps(self.analysis_answer(user), ensure_ascii=False)
        reg = {c["name"]: c["id"] for c in user["character_registry"]}
        segs = user["segments"]
        new_chars, temp = [], {}
        anns = []
        for i, s in enumerate(segs):
            hint = s.get("hint")
            text = s["text"]
            if hint in ("dialogue", "thought"):
                name = None
                ev = []
                for j in (i + 1, i - 1):
                    if 0 <= j < len(segs) and segs[j].get("hint") is None:
                        for n in NAMES:
                            if n in segs[j]["text"]:
                                name = n
                                ev = [segs[j]["segment_id"]]
                                break
                    if name:
                        break
                if name is None:
                    anns.append({"segment_id": s["segment_id"], "kind": "dialogue", "speaker_id": "unknown",
                                 "speaker_candidates": list(reg.values())[:2], "emotion": "neutral", "delivery": "normal",
                                 "confidence": 0.3, "needs_review": True, "review_reason": "no attribution"})
                    continue
                if name in reg:
                    sid = reg[name]
                else:
                    if name not in temp:
                        temp[name] = f"new_{len(temp) + 1}"
                        new_chars.append({"temp_id": temp[name], "name": name, "aliases": [],
                                          "gender": FAKE_GENDERS.get(name, "unknown"),
                                          "age": "adult", "description": f"{name} from the story",
                                          "description_ko": f"이야기 속 인물 {name}"})
                    sid = temp[name]
                emo = "happy" if "!" in text else ("calm" if "night" in text.lower() else "neutral")
                dlv = "whisper" if "night" in text.lower() else "normal"
                anns.append({"segment_id": s["segment_id"], "kind": "thought" if hint == "thought" else "dialogue",
                             "speaker_id": sid, "speaker_candidates": [sid], "emotion": emo, "delivery": dlv,
                             "confidence": 0.9, "needs_review": False, "review_reason": None,
                             "evidence_segment_ids": ev, "evidence_type": "adjacent_narration"})
            elif hint == "system":
                anns.append({"segment_id": s["segment_id"], "kind": "system", "speaker_id": "system", "emotion": "neutral",
                             "delivery": "normal", "confidence": 0.95, "needs_review": False})
            else:
                anns.append({"segment_id": s["segment_id"], "kind": "narration", "speaker_id": "narrator",
                             "emotion": "neutral", "delivery": "normal", "confidence": 0.95, "needs_review": False})
        # registry entries without a Korean display profile that appear in this chunk → description_ko update
        texts = " ".join(s["text"] for s in segs)
        updates = [{"id": c["id"], "add_aliases": [], "description_ko": f"청크에서 채운 설명 {c['name']}"}
                   for c in user["character_registry"] if c.get("needs_description_ko") and c["name"] in texts]
        return json.dumps({"new_characters": new_chars, "character_updates": updates, "annotations": anns,
                           "scene_summary": "test scene"})

    # ---------------------------------------------------- S2P acting analysis
    def _performance(self, user: dict, system: str) -> str:
        """Scripted acting director: keeps the current speaker (or the first sheet entry for unknown), splits a line at
        "하지만"/"But" into two spans, everything else one span."""
        if self.performance_answer is not None:
            return json.dumps(self.performance_answer(user), ensure_ascii=False)
        sheet = [c["id"] for c in user.get("chars", [])]
        zones = []
        for z in user["zones"]:
            us = []
            for sg in z["segs"]:
                if sg["k"] != "u":
                    continue
                sp = sg["sp"] if sg["sp"] not in (None, "unknown") else (sheet[0] if sheet else "unknown")
                u = {"s": sg["id"], "sp": sp, "c": 0.8, "e": "neutral", "in": "inform"}
                for marker in ("하지만", "But"):
                    k = sg["t"].find(marker)
                    if k > 0:
                        u.update(e="resigned", cut=[sg["t"][:k]],
                                 sg=[{"e": "resigned", "i": 1, "d": "체념하듯"},
                                     {"e": "determined", "i": 2, "sup": 2, "d": "눌러 담아 단호하게"}])
                        break
                us.append(u)
            zones.append({"id": z["id"], "p": sorted({u["sp"] for u in us if u["sp"] != "unknown"}), "u": us})
        return json.dumps({"z": zones}, ensure_ascii=False)

    # -------------------------------------------------------- translation
    def _translation(self, user: dict, system: str) -> str:
        tgt = re.search(r"\(([A-Za-z\-]+)\)\. ", system).group(1)
        segs = user["segments"]
        out = []
        i = 0
        while i < len(segs):
            s = segs[i]
            text = pseudo(s["text"], tgt)
            if self.break_placeholders:
                text = re.sub(r"⟦P\d+⟧", "", text)
            if self.merge_marker in s["text"] and i + 1 < len(segs):
                n = segs[i + 1]
                out.append({"source_ids": [s["id"], n["id"]], "text": text + " " + pseudo(n["text"], tgt)})
                i += 2
                continue
            out.append({"source_ids": [s["id"]], "text": text})
            i += 1
        return json.dumps({"segments": out}, ensure_ascii=False)

    def _profiles(self, user: dict, system: str) -> str:
        tgt = re.search(r"\(([A-Za-z\-]+)\)\. ", system).group(1)
        return json.dumps({"profiles": [{"id": p["id"], "display_name": pseudo(p["name"], tgt), "aliases": [],
                                         "description": pseudo(p.get("description") or "", tgt)} for p in user["profiles"]]},
                          ensure_ascii=False)

    def _alignment(self, user: dict, system: str) -> str:
        text = user["translation"]
        n = len(user["sources"])
        # split at sentence-ish boundaries evenly
        parts = re.split(r"(?<=[.!?\"”])\s+", text)
        if len(parts) < n:
            return json.dumps({"pieces": [text]})
        head = parts[: n - 1]
        tail = " ".join(parts[n - 1:])
        return json.dumps({"pieces": head + [tail]}, ensure_ascii=False)

    def _preprocess(self, user: dict, system: str) -> str:
        props = []
        for s in user["segments"]:
            if "teh" in s["text"]:
                props.append({"segment_id": s["segment_id"], "original": "teh", "proposed": "the",
                              "reason": "typo", "confidence": 0.9})
        return json.dumps({"proposals": props})

    def _consolidation(self, user: dict, system: str) -> str:
        if self.consolidation_answer is not None:
            ans = self.consolidation_answer(user) if callable(self.consolidation_answer) else self.consolidation_answer
            return json.dumps(ans, ensure_ascii=False)
        return json.dumps({"merges": [], "renames": [], "speaker_conflicts": [],
                           "descriptions": [{"id": c["id"], "description_ko": f"재검증에서 채운 설명 {c['name']}"}
                                            for c in user["registry"] if c.get("needs_description_ko")]},
                          ensure_ascii=False)

    def _description_ko(self, user: dict, system: str) -> str:
        return json.dumps({"descriptions": [{"id": c["id"], "description_ko": f"버튼으로 채운 설명 {c['name']}",
                                             **({} if c.get("description") else {"description": f"{c['name']} (filled)"})}
                                            for c in user["characters"]]}, ensure_ascii=False)

    def _gender(self, user: dict, system: str) -> str:
        """S3 gender button: genders the scripted model 'reads' (FAKE_GENDERS), unknown otherwise."""
        return json.dumps({"genders": [{"id": c["id"], "gender": FAKE_GENDERS.get(c["name"], "unknown"),
                                        "age": "adult", "confidence": 0.7, "quote": c["name"], "reason": "테스트"}
                                       for c in user["characters"]]}, ensure_ascii=False)

    def _other(self, user, system):
        return "{}"


# ---------------------------------------------------------------- qwen
class _FakeOOM(Exception):
    pass


class FakeTorch:
    bfloat16 = "bf16"
    float16 = "fp16"
    float32 = "fp32"

    class cuda:  # noqa: N801
        OutOfMemoryError = _FakeOOM

        @staticmethod
        def is_available():
            return False

        @staticmethod
        def empty_cache():
            pass

    seeds: list = []
    threads: list = []
    inference_depth = 0          # > 0 while a generation runs under torch.inference_mode()

    @staticmethod
    def manual_seed(s):
        FakeTorch.seeds.append(s)

    @staticmethod
    def set_num_threads(n):
        FakeTorch.threads.append(n)

    @staticmethod
    def inference_mode():
        import contextlib

        @contextlib.contextmanager
        def cm():
            FakeTorch.inference_depth += 1
            try:
                yield
            finally:
                FakeTorch.inference_depth -= 1
        return cm()


class _Inner:
    def __init__(self, t):
        self.tts_model_type = t


class FakeQwenModel:
    LANGS = ["auto", "chinese", "english", "japanese", "korean", "german", "french", "russian", "portuguese",
             "spanish", "italian"]
    calls: list = []
    fail_next: list = []
    # memory bookkeeping (TASK-065): models alive in this process when another one is loaded, max_new_tokens seen
    live = None                 # weakref.WeakSet of instances (set on first use)
    alive_at_load: list = []
    clone_kwargs: list = []
    in_inference: list = []
    load_hook = None            # callable(model_id) run inside from_pretrained (e.g. a simulated crash)
    generate_hook = None        # callable(kind) run at the start of every generate call (e.g. a long synthesis)

    def __init__(self, model_id):
        import weakref
        self.model = _Inner("voice_design" if "VoiceDesign" in model_id else "base")
        self.model_id = model_id
        if FakeQwenModel.live is None:
            FakeQwenModel.live = weakref.WeakSet()
        FakeQwenModel.live.add(self)

    @classmethod
    def from_pretrained(cls, model_id, **kw):
        import gc
        import weakref
        if FakeQwenModel.live is None:
            FakeQwenModel.live = weakref.WeakSet()
        gc.collect()
        FakeQwenModel.alive_at_load.append((model_id, sorted(m.model_id for m in FakeQwenModel.live)))
        if FakeQwenModel.load_hook:
            FakeQwenModel.load_hook(model_id)
        if "missing" in model_id:
            raise OSError("not found")
        return cls(model_id)

    def get_supported_languages(self):
        return list(self.LANGS)

    # pitch of the fake voice: VoiceDesign follows the gender at the start of the instruction (male 120 Hz,
    # female 215 Hz, otherwise 220 Hz); `design_f0` / `clone_f0` force the next calls' pitch (gender-check tests);
    # a clone keeps the pitch of its reference clip
    design_f0: list = []
    clone_f0: list = []
    instructs: list = []

    @staticmethod
    def _wave(text: str, sr: int, minimum: float, f0: float = 220.0) -> np.ndarray:
        dur = max(minimum, 0.07 * len(text) + 0.3)
        t = np.arange(int(sr * dur)) / sr
        return (0.2 * np.sin(2 * np.pi * f0 * t)).astype(np.float32)

    def generate_voice_design(self, text, instruct, language=None, **kw):
        assert self.model.tts_model_type == "voice_design"
        if FakeQwenModel.generate_hook:
            FakeQwenModel.generate_hook("design")
        FakeQwenModel.calls.append(("design", list(text), list(language)))
        ins = (instruct[0] if isinstance(instruct, list) else instruct) or ""
        FakeQwenModel.instructs.append(ins)
        f0 = 215.0 if ins.startswith("A female") else 120.0 if ins.startswith("A male") else 220.0
        if FakeQwenModel.design_f0:
            f0 = FakeQwenModel.design_f0.pop(0)
        return [self._wave(t, 24000, 3.5, f0) for t in text], 24000

    def create_voice_clone_prompt(self, ref_audio, ref_text=None, x_vector_only_mode=False):
        assert self.model.tts_model_type == "base" and ref_text
        f0 = 220.0
        try:
            from pathlib import Path

            from app.providers.audio.pitch import f0_stats
            from app.providers.audio.wav import read_wav
            if Path(ref_audio).exists():
                a, sr = read_wav(Path(ref_audio))
                f0 = f0_stats(a, sr)["f0_hz"] or 220.0
        except Exception:  # noqa: BLE001
            pass
        return [{"ref": ref_audio, "text": ref_text, "f0": f0}]

    def generate_voice_clone(self, text, language=None, voice_clone_prompt=None, max_new_tokens=None, **kw):
        assert self.model.tts_model_type == "base" and voice_clone_prompt
        if FakeQwenModel.fail_next:
            raise FakeQwenModel.fail_next.pop(0)
        if FakeQwenModel.generate_hook:
            FakeQwenModel.generate_hook("clone")
        FakeQwenModel.calls.append(("clone", list(text), list(language)))
        FakeQwenModel.clone_kwargs.append({"n": len(text), "max_new_tokens": max_new_tokens})
        FakeQwenModel.in_inference.append(FakeTorch.inference_depth > 0)
        f0 = voice_clone_prompt[0].get("f0", 220.0) if isinstance(voice_clone_prompt, list) else 220.0
        if FakeQwenModel.clone_f0:
            f0 = FakeQwenModel.clone_f0.pop(0)
        out = []
        for t in text:
            if "∞" in t:  # a generation that never emits its stop token: runs until max_new_tokens (or ~5 min)
                dur = (max_new_tokens / 12.5) if max_new_tokens else 300.0
                n = int(24000 * dur)
                out.append((0.2 * np.sin(2 * np.pi * f0 * np.arange(n) / 24000)).astype(np.float32))
            else:
                w = self._wave(t, 24000, 0.4, f0)
                if max_new_tokens:
                    w = w[:int(24000 * max_new_tokens / 12.5)]
                out.append(w)
        return out, 24000


class FakeQwenRuntime(QwenRuntime):
    def _imports(self):
        return FakeTorch, FakeQwenModel


class FakeCloudflare(FakeGroq):
    """HTTP-level fake of Cloudflare Workers AI's OpenAI-compatible endpoints (tests only): `/ai/v1/chat/completions`
    (OpenAI chat shape) and `/ai/v1/responses` (Responses shape: output[].content[].output_text, usage input/output
    tokens, status incomplete on max_output_tokens), `/ai/models/search`, and Cloudflare error envelopes
    ({"success": false, "errors": [{"code", "message"}]}). Answers come from the FakeGroq scripted model."""

    def __init__(self):
        super().__init__()
        self.paths: list[str] = []
        self.no_usage = False          # answers without any usage block (→ unknown in the ledger)
        self.reject_json_mode = False  # 400 when response_format is sent
        self.envelope = False          # wrap answers in {"result": …, "success": true}
        self.models = ["@cf/openai/gpt-oss-120b", "@cf/openai/gpt-oss-20b", "@cf/meta/llama-3.1-8b-instruct"]
        self.tokens_seen: set[str] = set()

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.paths.append(path)
        auth = request.headers.get("authorization", "")
        assert auth.startswith("Bearer ")
        self.tokens_seen.add(auth[7:])
        assert "/accounts/" in path
        if path.endswith("/ai/models/search"):
            return httpx.Response(200, json={"success": True, "errors": [], "result": [{"name": m} for m in self.models]})
        body = json.loads(request.content)
        self.bodies.append({k: v for k, v in body.items() if k not in ("messages", "input")})
        responses = path.endswith("/ai/v1/responses")
        assert responses or path.endswith("/ai/v1/chat/completions"), path
        msgs = body["input"] if responses else body["messages"]
        if self.reject_json_mode and "response_format" in body:
            return httpx.Response(400, json={"success": False, "errors": [
                {"code": 5006, "message": "response_format is not supported for this model"}]})
        system = msgs[0]["content"]
        user = json.loads(msgs[1]["content"])
        purpose = self.purpose(system)
        self.calls.append({"purpose": purpose, "model": body["model"], "user": user,
                           "style": "responses" if responses else "chat"})
        if self.forced:
            status, payload, extra = self.forced.popleft()
            return httpx.Response(status, json=payload, headers=extra or {})
        content = self.content_fn(purpose, user) if self.content_fn else None
        if content is None:
            content = getattr(self, f"_{purpose}")(user, system)
        pt, ct = len(msgs[1]["content"]) // 4, len(content) // 4
        if self.usage_fn:
            pt, ct = self.usage_fn(purpose, user, body)
        cap = body.get("max_output_tokens" if responses else "max_tokens")
        finish = "stop"
        if self.truncate and cap and ct > cap:
            content, ct, finish = content[:max(1, len(content) * cap // ct)], cap, "length"
        self.calls[-1]["finish_reason"] = finish
        if responses:
            out = {"id": "resp_fake", "object": "response",
                   "status": "incomplete" if finish == "length" else "completed",
                   "output": [{"type": "reasoning", "content": [{"type": "reasoning_text", "text": "thinking"}]},
                              {"type": "message", "role": "assistant",
                               "content": [{"type": "output_text", "text": content}]}]}
            if finish == "length":
                out["incomplete_details"] = {"reason": "max_output_tokens"}
            if not self.no_usage:
                out["usage"] = {"input_tokens": pt, "output_tokens": ct, "total_tokens": pt + ct}
        else:
            out = {"id": "chatcmpl_fake", "choices": [{"message": {"role": "assistant", "content": content},
                                                       "finish_reason": finish}]}
            if not self.no_usage:
                out["usage"] = {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct}
        if self.envelope:
            out = {"success": True, "errors": [], "messages": [], "result": out}
        return httpx.Response(200, json=out)
