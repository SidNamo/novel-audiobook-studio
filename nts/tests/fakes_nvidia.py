"""HTTP-level fake of NVIDIA build.nvidia.com's OpenAI-compatible API (tests only, TASK-079): `/v1/chat/completions`
and `/v1/models`. Answers come from the FakeGroq scripted model; knobs for the cases the router must handle:
`unavailable` (404 – the model left the free list), `no_json_mode` (400 when response_format is sent), `think`
(reasoning block before the JSON), `forced` (status, payload, headers) queue, `bad_key` (401), `no_usage`."""
from __future__ import annotations

import json

import httpx

from tests.fakes import FakeGroq

NV_KEY = "nvapi-TESTKEY-0123456789abcdefSECRET"
NV_MODEL = "deepseek-ai/deepseek-v4.1-flash"
NV_MODEL2 = "z-ai/glm-5.3-flash"


class FakeNvidia(FakeGroq):
    def __init__(self):
        super().__init__()
        self.models = [NV_MODEL, NV_MODEL2, "openai/gpt-oss-20b", "google/gemma-4-31b-it"]
        self.unavailable: set[str] = set()
        self.no_json_mode: set[str] = set()
        self.think = False
        self.bad_key = False
        self.no_usage = False
        self.paths: list[str] = []
        self.on_call = None            # optional callable(body) run before answering (e.g. flip a switch)
        self.keys = {NV_KEY}           # TASK-091: several accounts (connections) – every accepted key
        self.hosts = {"integrate.api.nvidia.com"}
        self.used_keys: list[str] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.paths.append(path)
        assert request.url.host in self.hosts and path.startswith("/v1/"), request.url
        auth = request.headers.get("authorization", "")
        self.used_keys.append(auth.removeprefix("Bearer "))
        if self.bad_key or auth.removeprefix("Bearer ") not in self.keys:
            return httpx.Response(401, json={"status": 401, "title": "Unauthorized", "detail": "Authentication failed"})
        if path.endswith("/models"):
            return httpx.Response(200, json={"object": "list", "data": [{"id": m, "object": "model"} for m in self.models]})
        assert path.endswith("/chat/completions"), path
        body = json.loads(request.content)
        self.bodies.append({k: v for k, v in body.items() if k != "messages"})
        if self.on_call:
            self.on_call(body)
        model = body["model"]
        if model in self.unavailable:
            return httpx.Response(404, json={"status": 404, "title": "Not Found",
                                             "detail": f"Function '{model}': Not found for account"})
        if model in self.no_json_mode and "response_format" in body:
            return httpx.Response(400, json={"error": {"message": "response_format json_object is not supported for "
                                                                  "this model", "type": "invalid_request_error"}})
        system = body["messages"][0]["content"]
        user_raw = body["messages"][1]["content"]
        try:
            user = json.loads(user_raw)
        except ValueError:
            user = {"raw": user_raw}
        purpose = self.purpose(system)
        self.calls.append({"purpose": purpose, "model": model, "user": user, "json_mode": "response_format" in body})
        if self.forced:
            status, payload, extra = self.forced.popleft()
            return httpx.Response(status, json=payload, headers=extra or {})
        if purpose == "other":
            content = '{"ok": true}'
        else:
            content = self.content_fn(purpose, user) if self.content_fn else None
            if content is None:
                content = getattr(self, f"_{purpose}")(user, system)
        pt, ct = len(user_raw) // 4, len(content) // 4
        if self.think:
            content = "<think>Let me reason about the speakers first…</think>\n" + content
        out = {"id": "chatcmpl-nv", "object": "chat.completion", "model": model,
               "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}]}
        if not self.no_usage:
            out["usage"] = {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct}
        self.calls[-1]["finish_reason"] = "stop"
        return httpx.Response(200, json=out)
