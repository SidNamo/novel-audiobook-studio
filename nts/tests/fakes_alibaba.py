"""A fake Alibaba Cloud DashScope (Model Studio, Singapore) for tests (TASK-072) – no network.

Implements what app/providers/tts/alibaba.py uses, in the documented / official-SDK request and response shapes:
  HTTP  POST /api/v1/services/audio/tts/customization  (an httpx transport)
        model voice-enrollment, input.action create_voice (target_model, prefix, audio data URI, language_hints)
        → output.voice_id · query_voice → status DEPLOYING (the first `deploying_polls` queries) → OK (or
        `final_status`) · list_voice · delete_voice; errors as {code, message} with an HTTP status
  WS    wss://…/api-ws/v1/inference  (`ws_connect`, a fake sync websocket): run-task (task_group audio, task tts,
        function SpeechSynthesizer, model, parameters voice / format pcm / sample_rate / language_hints /
        instruction) → task-started → continue-task {text} → finish-task → binary PCM16 frames → task-finished, or
        task-failed {error_code}
Errors are injected per endpoint (`fail(...)`). The synthesized "voice" is a sine: system voices by name
(xunanchuan_v3.1 male 120 Hz, others female 215 Hz), registered voices keep the pitch of the enrolled clip – so the
F0 gender check of S6/S8 sees what it would see for real.
"""
from __future__ import annotations

import base64
import io
import json
import re
import threading
import time
import wave

import httpx
import numpy as np

KEY = "sk-test-alibaba-0123456789abcdef"
SYSTEM_F0 = {"xunanchuan_v3.1": 120.0, "longanhuan_v3.1": 215.0, "longanlingxin_v3.1": 215.0}


def wav_of(x: np.ndarray, sr: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
    return buf.getvalue()


def sine(text: str, sr: int, f0: float, minimum: float = 3.5) -> np.ndarray:
    dur = max(minimum, 0.07 * len(text) + 0.3)
    t = np.arange(int(sr * dur)) / sr
    return (0.2 * np.sin(2 * np.pi * f0 * t)).astype(np.float32)


class InvalidStatus(Exception):
    """Like websockets.exceptions.InvalidStatus: the handshake was refused with an HTTP status."""

    def __init__(self, status: int):
        super().__init__(f"server rejected WebSocket connection: HTTP {status}")
        self.response = type("R", (), {"status_code": status})()


class FakeWS:
    def __init__(self, server: "FakeDashScope"):
        self.server = server
        self.out: list = []
        self.task: dict | None = None
        self.text = ""
        self.closed = False

    def send(self, msg: str) -> None:
        ev = json.loads(msg)
        hd, pl = ev["header"], ev.get("payload") or {}
        act = hd["action"]
        if act == "run-task":
            self.task = {"id": hd["task_id"], **pl}
            q = self.server.failures.get("synth")
            if q:
                st, code, _ = q.pop(0)
                self.out.append(json.dumps({"header": {"event": "task-failed", "task_id": hd["task_id"],
                                                       "error_code": code, "error_message": f"fake {code}"}}))
                return
            self.out.append(json.dumps({"header": {"event": "task-started", "task_id": hd["task_id"]}, "payload": {}}))
        elif act == "continue-task":
            self.text += (pl.get("input") or {}).get("text") or ""
        elif act == "finish-task":
            self.out.extend(self.server.synth(self.task, self.text))

    def recv(self, timeout=None):
        t0 = time.time()
        while not self.out:
            if timeout is not None and time.time() - t0 > timeout:
                raise TimeoutError()
            time.sleep(0.001)
        return self.out.pop(0)

    def close(self) -> None:
        self.closed = True


class FakeDashScope:
    def __init__(self, *, latency_s: float = 0.0, deploying_polls: int = 1, sample_rate: int = 24000):
        self.latency_s, self.deploying_polls, self.sample_rate = latency_s, deploying_polls, sample_rate
        self.final_status = "OK"
        self.voices: dict[str, dict] = {}
        self.deleted: list[str] = []
        self.calls: list[dict] = []          # every request (endpoint, model, voice, …) – never the key
        self.auth_headers: list[str] = []
        self.urls: list[str] = []
        self.failures: dict[str, list] = {}  # endpoint → [(status, code, headers)]
        self.ws_refuse: list[int] = []       # next WebSocket handshakes refused with these statuses
        self.enroll_usage: dict | None = None
        self._lock = threading.Lock()
        self._n = 0

    # -------------------------------------------------------------- control
    def fail(self, endpoint: str, status: int, code: str, times: int = 1, headers: dict | None = None) -> None:
        """endpoint: enroll | query | list | delete | synth (synth → a task-failed event)."""
        self.failures.setdefault(endpoint, []).extend([(status, code, headers or {})] * times)

    def count(self, endpoint: str) -> int:
        return sum(1 for c in self.calls if c["endpoint"] == endpoint)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def ws_connect(self, url: str, headers: dict, timeout: float):
        if self.latency_s:
            time.sleep(self.latency_s)
        self.urls.append(url)
        self.auth_headers.append(headers.get("Authorization", ""))
        if self.ws_refuse:
            raise InvalidStatus(self.ws_refuse.pop(0))
        if headers.get("Authorization") != f"Bearer {KEY}":
            raise InvalidStatus(401)
        return FakeWS(self)

    # -------------------------------------------------------------- server
    def _id(self, prefix: str) -> str:
        with self._lock:
            self._n += 1
            return f"{prefix}-{self._n:04d}"

    def _err(self, status, code, headers=None):
        return httpx.Response(status, json={"code": code, "message": f"fake {code}", "request_id": "rq"},
                              headers=headers or {})

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.latency_s:
            time.sleep(self.latency_s)
        url = str(request.url)
        self.urls.append(url)
        auth = request.headers.get("authorization", "")
        self.auth_headers.append(auth)
        if not url.endswith("/api/v1/services/audio/tts/customization"):
            return httpx.Response(404, json={"code": "NotFound"})
        body = json.loads(request.content or b"{}")
        model, inp = body.get("model"), body.get("input") or {}
        endpoint = {"create_voice": "enroll", "query_voice": "query", "list_voice": "list",
                    "delete_voice": "delete"}.get(inp.get("action"), inp.get("action"))
        self.calls.append({"endpoint": endpoint, "model": model, "voice": inp.get("voice_id"),
                           "target_model": inp.get("target_model"), "prefix": inp.get("prefix"),
                           "language_hints": inp.get("language_hints")})
        if auth != f"Bearer {KEY}":
            return self._err(401, "InvalidApiKey")
        if model != "voice-enrollment":
            return self._err(400, "Model.NotExist")
        q = self.failures.get(endpoint)
        if q:
            st, code, hd = q.pop(0)
            return self._err(st, code, hd)
        if endpoint == "enroll":
            data = inp.get("audio") or ""
            if not re.fullmatch(r"[a-z0-9]{1,10}", inp.get("prefix") or "") or not inp.get("target_model") \
                    or not data.startswith("data:audio/wav;base64,"):
                return self._err(400, "InvalidParameter")
            raw = base64.b64decode(data.split(",", 1)[1])
            with wave.open(io.BytesIO(raw), "rb") as w:
                sr = w.getframerate()
                x = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768
            from app.providers.audio.pitch import f0_stats
            f0 = f0_stats(x, sr)["f0_hz"] or 220.0
            v = self._id(f"{inp['target_model']}-{inp['prefix']}")
            self.voices[v] = {"target_model": inp["target_model"], "f0": f0, "polls": 0}
            out = {"output": {"voice_id": v}, "request_id": "rq"}
            if self.enroll_usage is not None:
                out["usage"] = self.enroll_usage
            return httpx.Response(200, json=out)
        if endpoint == "query":
            v = self.voices.get(inp.get("voice_id"))
            if v is None:
                return self._err(404, "VoiceNotFound")
            v["polls"] += 1
            st = "DEPLOYING" if v["polls"] <= self.deploying_polls else self.final_status
            return httpx.Response(200, json={"output": {"voice_id": inp["voice_id"], "status": st,
                                                        "target_model": v["target_model"]}, "request_id": "rq"})
        if endpoint == "delete":
            v = inp.get("voice_id")
            if v not in self.voices:
                return self._err(404, "VoiceNotFound")
            self.voices.pop(v)
            self.deleted.append(v)
            return httpx.Response(200, json={"output": {}, "request_id": "rq"})
        if endpoint == "list":
            return httpx.Response(200, json={"output": {"voice_list": [{"voice_id": k} for k in list(self.voices)[:1]]},
                                             "request_id": "rq"})
        return self._err(400, "InvalidParameter")

    def synth(self, task: dict, text: str) -> list:
        """Frames answering finish-task: binary PCM16 chunks + task-finished (or task-failed)."""
        p = task.get("parameters") or {}
        voice, model = p.get("voice"), task.get("model")
        self.calls.append({"endpoint": "synth", "model": model, "voice": voice, "text": text,
                           "language_hints": p.get("language_hints"), "instruction": p.get("instruction"),
                           "format": p.get("format"), "function": task.get("function"),
                           "task_group": task.get("task_group")})
        tid = task["id"]
        if task.get("function") != "SpeechSynthesizer" or task.get("task_group") != "audio" or p.get("format") != "pcm":
            return [json.dumps({"header": {"event": "task-failed", "task_id": tid, "error_code": "InvalidParameter"}})]
        if voice in SYSTEM_F0:
            f0, minimum = SYSTEM_F0[voice], 3.5
        elif voice in self.voices and self.voices[voice]["target_model"] == model:
            f0, minimum = self.voices[voice]["f0"], 0.4
        else:
            return [json.dumps({"header": {"event": "task-failed", "task_id": tid, "error_code": "InvalidParameter"}})]
        pcm = (np.clip(sine(text, self.sample_rate, f0, minimum), -1, 1) * 32767).astype("<i2").tobytes()
        frames = [pcm[i:i + 4801] for i in range(0, len(pcm), 4801)]      # odd sizes: frames split samples
        return frames + [json.dumps({"header": {"event": "task-finished", "task_id": tid},
                                     "payload": {"usage": {"characters": len(text)}}})]
