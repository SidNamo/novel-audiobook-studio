"""OpenAI-compatible text-AI endpoint (TASK-091 kind `openai`): OpenRouter, Together, a local vLLM / llama.cpp server –
any `base URL` + Bearer key with `POST /chat/completions` and (optionally) `GET /models`.

Built on the NVIDIA adapter, which is already a plain OpenAI Chat Completions client: JSON mode `auto` (sent, dropped
once if the model rejects it), `<think>` / `reasoning_content` handling, 429 → per-minute wait (Retry-After), 404 →
model unusable, 401/403 → credential, 413 → split, 5xx/408 → transient, 503/529 → overload (TASK-080). Differences:
no default limits (RPM / daily requests 0 = the app does not count – set them on the connection screen when the
service has free-tier limits), no reasoning reserve by default, no "free tier" notes.

Not verified against any live service (no keys in the development environment).
"""
from __future__ import annotations

from app.providers.nvidia_client import NvidiaClient


class OpenAICompatClient(NvidiaClient):
    PROVIDER = "openai"
    KIND = "openai"
    KIND_DEFAULT = "openai"
    LABEL = "OpenAI 호환"
    LIMIT_PREFIX = "OPENAI"
    EVENT = "openai"
