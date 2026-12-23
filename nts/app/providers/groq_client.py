"""Groq (OpenAI-compatible) adapter on the shared chat client (§5.4, §9.2).

Groq specifics only: endpoint/auth, `max_completion_tokens` + `reasoning_effort` for gpt-oss, the
x-ratelimit-* headers (persisted in `rate_limits`), and the error mapping (429 → waiting_quota with the server's
retry time, 401 → waiting_credential, 403/404/model errors → permanent, 413 → split, 5xx → retryable).
"""
from __future__ import annotations

import httpx

from app.providers.base import (CredentialInvalid, CredentialMissing, PermanentError, QuotaExceeded, RequestTooLarge,
                                TransientError, quota_scope)
from app.providers.chat_client import (MAX_SENDS, ChatClient, _err_code, _err_message, _int, estimate_tokens,  # noqa: F401
                                       extract_json, normalize_usage, parse_reset)

PROVIDER = "groq"


class GroqClient(ChatClient):
    PROVIDER = "groq"
    LABEL = "Groq"
    LIMIT_PREFIX = "GROQ"
    EVENT = "groq"
    DAILY_SCOPE = "groq_tpd"
    MINUTE_SCOPE = "groq_429"

    @property
    def rpm_limit(self) -> int:
        return self.s.groq_rpm_limit

    @property
    def tpm_limit(self) -> int:
        return self.s.groq_tpm_limit

    @property
    def max_request_tokens(self) -> int:
        return self.s.groq_max_request_tokens

    @property
    def pace_max_wait_s(self) -> float:
        return self.s.groq_pace_max_wait_s

    def key_configured(self) -> bool:
        return self.s.groq_key_configured

    def credential_missing(self) -> CredentialMissing:
        return CredentialMissing(f"Groq: API key is not configured (connection {self.PROVIDER}) – 화면 '공급자 연결'에서 키를 넣으세요")

    def _client(self) -> httpx.Client:
        return httpx.Client(base_url=self.s.groq_base_url, timeout=self.s.groq_timeout_s, transport=self._transport)

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.s.groq_api_key}", "Content-Type": "application/json"}

    def _build(self, model, messages, max_tokens, temperature):
        body = {"model": model, "messages": messages, "temperature": temperature,
                "max_completion_tokens": max_tokens, "response_format": {"type": "json_object"}}
        effort = self.opt(model, "reasoning_effort", "groq_reasoning_effort")
        if model.startswith("openai/gpt-oss") and effort in ("low", "medium", "high"):
            body["reasoning_effort"] = effort
        return "/chat/completions", body

    def _parse_ok(self, payload):
        if not isinstance(payload, dict):
            return None, None, None, None
        usage = normalize_usage(payload.get("usage"))
        try:
            choice = payload["choices"][0]
            return (choice["message"]["content"] or ""), choice.get("finish_reason"), usage, payload.get("id")
        except (KeyError, IndexError, TypeError, AttributeError):
            return None, None, usage, payload.get("id")

    def _limit_values(self, headers: httpx.Headers) -> dict:
        now = self.now()
        rr = parse_reset(headers.get("x-ratelimit-reset-requests"))
        rt = parse_reset(headers.get("x-ratelimit-reset-tokens"))
        return {
            "limit_requests": _int(headers.get("x-ratelimit-limit-requests")),
            "remaining_requests": _int(headers.get("x-ratelimit-remaining-requests")),
            "reset_requests_at": now + rr if rr is not None else None,
            "limit_tokens": _int(headers.get("x-ratelimit-limit-tokens")),
            "remaining_tokens": _int(headers.get("x-ratelimit-remaining-tokens")),
            "reset_tokens_at": now + rt if rt is not None else None,
        }

    def _raise_error(self, http_status, payload, text, retry_after, limits, model):
        msg = _err_message(payload) or text[:300]
        code = _err_code(payload) or ""
        if http_status == 401:
            raise CredentialInvalid(f"Groq 401: {msg}")
        if http_status == 429:
            wait = retry_after or (limits.get("reset_requests_at") or self.now() + 60) - self.now()
            raise QuotaExceeded(f"Groq 429 rate limited: {msg}", max(1.0, wait),
                                scope=quota_scope(msg, wait) if msg else None)
        if http_status in (403,):
            raise PermanentError(f"Groq 403 (permission / model access): {msg}", code="forbidden")
        if http_status == 404 or "model_not_found" in code or "decommissioned" in code or "does not exist" in msg:
            raise PermanentError(f"Groq model unavailable '{model}': {msg}", code="model_not_found")
        if http_status == 413:
            raise RequestTooLarge(f"Groq request too large (split and retry): {msg}")
        if http_status in (400, 422):
            raise PermanentError(f"Groq rejected request ({http_status}): {msg}", code="bad_request")
        if http_status and (http_status >= 500 or http_status == 498):
            raise TransientError(f"Groq server error {http_status}: {msg}", retry_after_s=retry_after or 30,
                                 code=f"http_{http_status}")
        raise TransientError(f"Groq unexpected status {http_status}: {msg}", retry_after_s=60, code=f"http_{http_status}")

    # ------------------------------------------------------------ diagnostics
    def list_models(self) -> dict:
        if not self.s.groq_key_configured:
            return {"ok": False, "provider": self.PROVIDER, "state": "waiting_credential", "error": "API key not configured"}
        try:
            with self._client() as c:
                r = c.get("/models", headers=self._headers())
        except (httpx.TimeoutException, httpx.TransportError) as e:
            return {"ok": False, "provider": self.PROVIDER, "state": "network_error", "error": type(e).__name__}
        if r.status_code == 401:
            return {"ok": False, "provider": self.PROVIDER, "state": "credential_invalid", "error": "401 invalid API key"}
        if r.status_code != 200:
            return {"ok": False, "provider": self.PROVIDER, "state": f"http_{r.status_code}", "error": r.text[:200]}
        ids = sorted(m.get("id") for m in (r.json().get("data") or []) if m.get("id"))
        configured = {k: v for k, v in self.s.stage_models().items()
                      if k in self.s.stage_providers() and self.s.stage_providers()[k] == self.PROVIDER}
        return {"ok": True, "provider": self.PROVIDER, "models": ids,
                "configured": {k: {"model": v, "available": v in ids} for k, v in configured.items()}}
