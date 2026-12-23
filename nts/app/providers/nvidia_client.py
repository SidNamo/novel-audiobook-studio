"""NVIDIA build.nvidia.com (NVIDIA API Catalog / NIM, OpenAI-compatible) adapter on the shared chat client (TASK-079).

Endpoint `https://integrate.api.nvidia.com/v1` (NVIDIA_BASE_URL), `Authorization: Bearer nvapi-…`,
`POST /chat/completions` (OpenAI Chat Completions: messages, max_tokens, temperature, optional response_format) and
`GET /models` (OpenAI list – free and paid models are not told apart). Free (trial) tier, as reported 2026-12 in
secondary sources: about 40 requests/min and 10,000 requests/day per account, varying with model and load (429
beyond); development/testing use only, prompts and answers may be logged and used by NVIDIA. The list of free models
changes often – the model of each purpose is a setting (settings screen '단계별 경로'), not code.

Differences handled here (the rest – ledger, stored answers, truncation, pacing – is the shared ChatClient):
* pacing is per account (all models share NVIDIA_RPM_LIMIT) and a rolling 24 h request cap NVIDIA_DAILY_REQUEST_LIMIT
  (the provider reports no remaining quota – the app counts its own requests);
* reasoning models may answer with `<think>…</think>` before the JSON or put it in `reasoning_content` – removed;
* `response_format` (JSON mode) is not supported by every model: NVIDIA_JSON_MODE=auto sends it and, if the model
  rejects it (400/422 naming response_format / json), sends the same request once more without it (the prompt's own
  "return JSON" + tolerant extraction take over), remembered per model for this process;
* 503 / 529 / "Overloaded" (the free endpoint's own queue is full, e.g. `queue max_wait_ms limit reached`) →
  `ProviderOverloaded` in the shared client (app/providers/overload.py, TASK-080): backoff + slowed-down pacing
  per model, never a job failure; an empty `content` with the JSON in `reasoning_content` is read from there;
* 429 → per-minute wait in place (Retry-After when given); 404 / "not found" / "not available" → the model is not
  (or no longer) offered to this key: permanent `model_not_found` (the router marks it unusable and moves on);
  401/403 → credential problem; 413 → split; 5xx/408 → retryable.

Not verified against the live API (no key in the development environment): exact error bodies, usage fields of
every model, the reasoning field name. Answers without usage are recorded as estimated/unknown, never as 0.
"""
from __future__ import annotations

import re
import time

import httpx

from app.providers.base import (CredentialInvalid, CredentialMissing, PermanentError, QuotaExceeded, RequestTooLarge,
                                TransientError)
from app.providers.chat_client import ChatClient, RebuildRequest, _err_code, _err_message, normalize_usage

PROVIDER = "nvidia"
DAY_S = 86400.0
_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)


def strip_reasoning(text: str | None) -> str | None:
    """Remove a reasoning block (<think>…</think>, or an unclosed <think> before the JSON) from an answer."""
    if text is None:
        return None
    out = _THINK.sub("", text)
    low = out.lower()
    if "<think>" in low:                       # unclosed block: keep what follows the last closing / the JSON start
        i = low.rfind("</think>")
        if i != -1:
            out = out[i + len("</think>"):]
        else:
            j = out.find("{")
            out = out[j:] if j != -1 else ""
    return out.strip()


class NvidiaClient(ChatClient):
    PROVIDER = "nvidia"
    LABEL = "NVIDIA"
    LIMIT_PREFIX = "NVIDIA"
    EVENT = "nvidia"
    DAILY_SCOPE = "nvidia_daily"
    MINUTE_SCOPE = "nvidia_rpm"
    PER_ACCOUNT_LIMITS = True       # the free tier counts requests per account, not per model
    KIND_DEFAULT = "nvidia"

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._dropped: dict[str, set] = {}   # model → optional features the API rejected (json_mode)

    # ------------------------------------------------------------- settings
    @property
    def rpm_limit(self) -> int:
        return self.s.nvidia_rpm_limit

    @property
    def tpm_limit(self) -> int:
        return self.s.nvidia_tpm_limit

    @property
    def max_request_tokens(self) -> int:
        return self.s.nvidia_max_request_tokens

    @property
    def pace_max_wait_s(self) -> float:
        return self.s.nvidia_pace_max_wait_s

    def key_configured(self) -> bool:
        return self.s.nvidia_key_configured

    def credential_missing(self) -> CredentialMissing:
        return CredentialMissing(f"{self.LABEL}: API key is not configured (connection {self.PROVIDER}) – "
                                 "화면 '공급자 연결'에서 키를 넣으세요")

    def _client(self) -> httpx.Client:
        return httpx.Client(base_url=self.s.nvidia_base_url, timeout=self.s.nvidia_timeout_s, transport=self._transport)

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.s.nvidia_api_key}", "Content-Type": "application/json",
                "Accept": "application/json"}

    # -------------------------------------------------------------- request
    def _build(self, model, messages, max_tokens, temperature):
        body = {"model": model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens,
                "stream": False}
        dropped = self._dropped.get(model, set())
        if self.opt(model, "json_mode", "nvidia_json_mode") in ("auto", "on") and "json_mode" not in dropped:
            body["response_format"] = {"type": "json_object"}
        if self.opt(model, "thinking", "nvidia_thinking", "auto") == "off" and "thinking" not in dropped:
            # TASK-080: ask the model not to think (chat-template switches used by GLM / Qwen / DeepSeek-style
            # templates on NIM – NOT verified per model; a model that rejects it gets the request once more without)
            body["chat_template_kwargs"] = {"thinking": False, "enable_thinking": False}
        return "/chat/completions", body

    def output_reserve(self, model) -> int:
        """Completion tokens reserved for thinking on top of the answer (NVIDIA_REASONING_RESERVE_TOKENS; 0 when
        NVIDIA_THINKING=off). Keeps a reasoning model from spending the whole answer budget on its reasoning."""
        if self.opt(model, "thinking", "nvidia_thinking", "auto") == "off":
            return 0
        return int(self.opt(model, "reasoning_reserve_tokens", "nvidia_reasoning_reserve_tokens", 0) or 0)

    def _request_key(self, body, model, messages, max_tokens, temperature):
        # a request rebuilt without JSON mode is the same request (same stored-answer key)
        return {"provider": self.KIND or PROVIDER, "model": model, "messages": messages, "max_tokens": max_tokens,
                "temperature": temperature}

    # ------------------------------------------------------------- response
    def _parse_ok(self, payload):
        if not isinstance(payload, dict):
            return None, None, None, None
        usage = normalize_usage(payload.get("usage"))
        rid = payload.get("id") if isinstance(payload.get("id"), str) else None
        try:
            ch = payload["choices"][0]
            msg = ch.get("message") or {}
            content = msg.get("content")
            if isinstance(content, list):
                content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
            content = strip_reasoning(content)
            rc0 = msg.get("reasoning_content") or msg.get("reasoning")
            self._reasoning_chars = len(rc0) if isinstance(rc0, str) else None
            if not content:
                # TASK-080: some reasoning models leave `content` empty and put everything (reasoning + the JSON at
                # the end) in a separate field – the tolerant JSON search looks there instead
                rc = msg.get("reasoning_content") or msg.get("reasoning")
                if isinstance(rc, str) and "{" in rc:
                    content = rc
            return content, ch.get("finish_reason"), usage, rid
        except (KeyError, IndexError, TypeError, AttributeError):
            return None, None, usage, rid

    # ------------------------------------------------------------- limits
    def requests_last_day(self) -> dict:
        """Requests sent to NVIDIA in the last 24 h (all models; the app's own count – NVIDIA reports nothing)."""
        now = self.now()
        since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - DAY_S))
        # 429 and overload rejections (503 Overloaded, TASK-080) are not counted against the app's daily cap –
        # whether NVIDIA counts them is unknown; they are shown separately
        cond = "IFNULL(http_status,0)!=429 AND IFNULL(error_code,'')!='provider_overloaded'"
        n = int(self.db.scalar(f"SELECT COUNT(*) FROM api_requests WHERE provider=? AND started_at>=? AND {cond}",
                               (self.PROVIDER, since)) or 0)
        oldest = self.db.scalar(f"SELECT MIN(started_at) FROM api_requests WHERE provider=? AND started_at>=? AND {cond}",
                                (self.PROVIDER, since))
        over = int(self.db.scalar("SELECT COUNT(*) FROM api_requests WHERE provider=? AND started_at>=? AND "
                                  "error_code='provider_overloaded'", (self.PROVIDER, since)) or 0)
        return {"requests": n, "since": since + "Z", "oldest": oldest, "limit": self.s.nvidia_daily_request_limit,
                "overload_rejected": over}

    def _pre_send(self, model, prompt_est, max_tokens):
        cap = self.s.nvidia_daily_request_limit
        if not cap:
            return
        d = self.requests_last_day()
        if d["requests"] >= cap:
            import datetime as _dt
            try:
                t = _dt.datetime.fromisoformat(d["oldest"]).timestamp() if d["oldest"] else self.now()
            except ValueError:
                t = self.now()
            wait = max(60.0, t + DAY_S - self.now() + 60)
            raise QuotaExceeded(f"local {self.LIMIT_PREFIX}_DAILY_REQUEST_LIMIT reached ({d['requests']} requests in 24 h ≥ {cap})",
                                wait, scope=self.DAILY_SCOPE)

    # --------------------------------------------------------------- errors
    def _raise_error(self, http_status, payload, text, retry_after, limits, model):
        msg = _err_message(payload) or (payload.get("detail") if isinstance(payload, dict) and
                                        isinstance(payload.get("detail"), str) else None) or text[:300]
        code = (_err_code(payload) or "").lower()
        low = (msg or "").lower()
        if http_status == 401 or (http_status == 403 and ("auth" in low or "key" in low or "token" in low)):
            raise CredentialInvalid(f"{self.LABEL} {http_status}: API key rejected ({msg[:200]})")
        if http_status == 429:
            wait = max(1.0, retry_after or 60.0)
            if retry_after and retry_after > 3600:
                self._store_limits(model, httpx.Headers(), retry_after)
            raise QuotaExceeded(f"{self.LABEL} 429 rate limited: {msg}", wait,
                                scope=self.DAILY_SCOPE if wait > 3600 else self.MINUTE_SCOPE)
        if http_status == 413:
            raise RequestTooLarge(f"{self.LABEL} request too large (split and retry): {msg}")
        if http_status in (404, 410) or "not found" in low or "not available" in low or "model_not_found" in code \
                or "does not exist" in low or "unknown model" in low:
            raise PermanentError(f"{self.LABEL} model unavailable '{model}': {msg}", code="model_not_found")
        if http_status == 403:
            raise PermanentError(f"{self.LABEL} 403 (no access to model '{model}'): {msg}", code="model_not_found")
        if http_status in (400, 422):
            dropped = self._dropped.setdefault(model, set())
            if "thinking" not in dropped and self.opt(model, "thinking", "nvidia_thinking", "auto") == "off" and \
                    any(w in low for w in ("chat_template", "thinking", "unexpected keyword", "extra fields")):
                dropped.add("thinking")
                self.log.app(f"{self.EVENT}_request_rebuilt", provider=self.PROVIDER, model=model, dropped="thinking",
                             level="WARNING", message=f"{self.LABEL} rejected the thinking switch for {model} – sent again "
                                                      f"without chat_template_kwargs ({msg[:200]})")
                raise RebuildRequest(msg)
            if self.opt(model, "json_mode", "nvidia_json_mode") == "auto" and "json_mode" not in dropped and \
                    any(w in low for w in ("response_format", "json mode", "json_object", "guided", "json")):
                dropped.add("json_mode")
                self.log.app(f"{self.EVENT}_request_rebuilt", provider=self.PROVIDER, model=model, dropped="json_mode",
                             level="WARNING", message=f"{self.LABEL} rejected JSON mode for {model} – the request is sent "
                                                      f"again without response_format ({msg[:200]})")
                raise RebuildRequest(msg)
            raise PermanentError(f"{self.LABEL} rejected request ({http_status}): {msg}", code="bad_request")
        if http_status == 408:
            raise TransientError(f"{self.LABEL} timeout: {msg}", retry_after_s=retry_after or 15, code="timeout")
        if http_status and http_status >= 500:
            raise TransientError(f"{self.LABEL} server error {http_status}: {msg}", retry_after_s=retry_after or 30,
                                 code=f"http_{http_status}")
        raise TransientError(f"{self.LABEL} unexpected status {http_status}: {msg}", retry_after_s=60,
                             code=f"http_{http_status}")

    # ---------------------------------------------------------- diagnostics
    def list_models(self) -> dict:
        """Key check + GET /models (the list does not say which models are free); which configured models it lists."""
        if not self.s.nvidia_key_configured:
            return {"ok": False, "provider": self.PROVIDER, "state": "waiting_credential",
                    "error": "API key not configured"}
        try:
            with self._client() as c:
                r = c.get("/models", headers=self._headers())
        except (httpx.TimeoutException, httpx.TransportError) as e:
            return {"ok": False, "provider": self.PROVIDER, "state": "network_error", "error": type(e).__name__}
        if r.status_code in (401, 403):
            return {"ok": False, "provider": self.PROVIDER, "state": "credential_invalid",
                    "error": f"{r.status_code}: API key rejected"}
        if r.status_code != 200:
            return {"ok": False, "provider": self.PROVIDER, "state": f"http_{r.status_code}", "error": r.text[:200]}
        try:
            data = r.json().get("data") or []
        except (ValueError, AttributeError):
            return {"ok": False, "provider": self.PROVIDER, "state": "bad_response", "error": "model list is not JSON"}
        ids = sorted({m.get("id") for m in data if isinstance(m, dict) and m.get("id")})
        from app.config import TEXT_PURPOSES
        configured = {p: self.s.text_model(p, self.PROVIDER) for p in TEXT_PURPOSES}
        return {"ok": True, "provider": self.PROVIDER, "models": ids,
                "configured": {p: {"model": m, "available": m in ids} for p, m in configured.items()},
                "requests_last_day": self.requests_last_day(), "checked_at_epoch": time.time(),
                "note": "목록에 있어도 무료가 아니거나 이 키로 호출이 안 될 수 있습니다(404) – [시험 호출]로 확인하세요"}

    def test_call(self, model: str) -> dict:
        """One very short request (counts against the free limit like any other; recorded in the usage ledger)."""
        from app.providers.base import ProviderError
        try:
            data, info = self.chat_json(stage="settings", purpose="model_test", model=model,
                                        messages=[{"role": "system", "content": "Return ONLY JSON."},
                                                  {"role": "user", "content": 'Reply with {"ok": true}'}],
                                        book_id=None, max_tokens=64, temperature=0.0, reuse=False)
        except ProviderError as e:
            return {"ok": False, "provider": self.PROVIDER, "model": model, "error_type": type(e).__name__,
                    "code": getattr(e, "code", None), "error": str(e)[:300]}
        return {"ok": True, "provider": self.PROVIDER, "model": model, "answer": data if isinstance(data, dict) else None,
                "usage": info.get("usage"), "usage_known": info.get("usage_known")}
