"""Cloudflare Workers AI adapter on the shared chat client (text AI, a connection of kind cloudflare).

Endpoints (OpenAI-compatible, `https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1`, Bearer API token
with the "Workers AI" permission):
* `/chat/completions` – OpenAI Chat Completions (`messages`, `max_tokens`, `response_format` json_object);
* `/responses` – OpenAI Responses API, documented only for `@cf/openai/gpt-oss-120b|20b` (non-streaming), the only
  documented way to set the gpt-oss reasoning effort (`reasoning.effort`, low|medium|high, cannot be disabled).

CF_API_STYLE=auto uses `responses` for gpt-oss models and `chat` for the others. JSON mode (`response_format`) is
sent only on chat requests (Cloudflare's JSON-mode model list does not include gpt-oss); if a model rejects an
optional field (JSON mode, reasoning_effort) the request is rebuilt once without it, and the prompt's own "return
JSON" instruction plus the tolerant JSON extraction of the shared client take over.

Errors (Cloudflare docs, Workers AI errors table): 3036/429 "used up your daily free allocation of 10,000 neurons"
→ waiting_quota until the next 00:00 UTC (daily); 3040/429 "Capacity temporarily exceeded" and other 429 → short
in-place wait; 413/3006 → split; 5007/3042/5028 → model unavailable (permanent); 401 / auth error 10000 → waiting
_credential; 408 → retryable. Usage: token counts when the answer reports them, otherwise unknown (never 0). The
neurons figure is an estimate from the configured price table, not Cloudflare's bill.

Response shapes beyond the documented request schemas (exact usage fields, error envelopes of the /ai/v1 endpoints)
were not verified against the live API (no account in the development environment).
"""
from __future__ import annotations

import datetime as _dt
import time

import httpx

from app.providers.base import (CredentialInvalid, CredentialMissing, PermanentError, QuotaExceeded, RequestTooLarge,
                                TransientError)
from app.providers.chat_client import ChatClient, RebuildRequest, _err_code, _err_message, normalize_usage

PROVIDER = "cloudflare"
DAILY_CODES = {"3036"}
CAPACITY_CODES = {"3040"}
MODEL_CODES = {"5007", "3042", "5028"}
AUTH_CODES = {"10000", "10001", "9109"}
TOO_LARGE_CODES = {"3006"}


def next_utc_midnight(now: float) -> float:
    d = _dt.datetime.fromtimestamp(now, _dt.timezone.utc).date() + _dt.timedelta(days=1)
    return _dt.datetime(d.year, d.month, d.day, tzinfo=_dt.timezone.utc).timestamp()


def neurons_for(prices: dict, model: str, prompt_tokens: int | None, completion_tokens: int | None) -> float | None:
    """Neurons estimate from the price table (neurons per 1M input/output tokens); None if unknown."""
    rate = prices.get(model)
    if rate is None or prompt_tokens is None or completion_tokens is None:
        return None
    return round(prompt_tokens * rate[0] / 1e6 + completion_tokens * rate[1] / 1e6, 3)


class CloudflareClient(ChatClient):
    PROVIDER = "cloudflare"
    LABEL = "Cloudflare"
    LIMIT_PREFIX = "CF"
    EVENT = "cloudflare"
    DAILY_SCOPE = "cf_daily"
    MINUTE_SCOPE = "cf_rpm"

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._dropped: dict[str, set] = {}   # model → optional features the API rejected (json_mode, reasoning, style)

    # ------------------------------------------------------------- settings
    @property
    def rpm_limit(self) -> int:
        return self.s.cf_rpm_limit

    @property
    def tpm_limit(self) -> int:
        return self.s.cf_tpm_limit

    @property
    def max_request_tokens(self) -> int:
        return self.s.cf_max_request_tokens

    @property
    def pace_max_wait_s(self) -> float:
        return self.s.cf_pace_max_wait_s

    def key_configured(self) -> bool:
        return self.s.cf_key_configured

    def credential_missing(self) -> CredentialMissing:
        return CredentialMissing(f"Cloudflare: API token / account id is not configured (connection {self.PROVIDER}) – "
                                 "화면 '공급자 연결'에서 키를 넣으세요")

    def _client(self) -> httpx.Client:
        base = f"{self.s.cf_base_url}/accounts/{self.s.cloudflare_account_id}/ai"
        return httpx.Client(base_url=base, timeout=self.s.cf_timeout_s, transport=self._transport)

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.s.cloudflare_api_token}", "Content-Type": "application/json"}

    # -------------------------------------------------------------- request
    def style(self, model: str) -> str:
        dropped = self._dropped.get(model, set())
        st = self.opt(model, "api_style", "cf_api_style")
        if st == "auto":
            st = "responses" if "gpt-oss" in model and "responses" not in dropped else "chat"
        return st

    def _build(self, model, messages, max_tokens, temperature):
        dropped = self._dropped.get(model, set())
        eff = self.opt(model, "reasoning_effort", "cf_reasoning_effort")
        effort = eff if eff in ("low", "medium", "high") else None
        json_mode = self.opt(model, "json_mode", "cf_json_mode")
        if self.style(model) == "responses":
            body = {"model": model, "input": [{"role": m["role"], "content": m.get("content", "")} for m in messages],
                    "max_output_tokens": max_tokens}
            if effort and "reasoning" not in dropped:
                body["reasoning"] = {"effort": effort}
            if json_mode == "on" and "json_mode" not in dropped:
                body["text"] = {"format": {"type": "json_object"}}
            return "/v1/responses", body
        body = {"model": model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens}
        if json_mode in ("auto", "on") and "json_mode" not in dropped:
            body["response_format"] = {"type": "json_object"}
        if effort and "gpt-oss" in model and "reasoning" not in dropped:
            body["reasoning_effort"] = effort
        return "/v1/chat/completions", body

    def _request_key(self, body, model, messages, max_tokens, temperature):
        # independent of the transport variant (style / dropped optional fields): a rebuilt request is the same request
        return {"provider": PROVIDER, "model": model, "messages": messages, "max_tokens": max_tokens,
                "temperature": temperature, "effort": self.opt(model, "reasoning_effort", "cf_reasoning_effort")}

    # ------------------------------------------------------------- response
    def _parse_ok(self, payload):
        if not isinstance(payload, dict):
            return None, None, None, None
        res = payload.get("result")
        if isinstance(res, dict) and ("output" in res or "choices" in res or "response" in res):  # /ai/run envelope
            payload = {**res, "usage": res.get("usage") or payload.get("usage")}
        usage = normalize_usage(payload.get("usage"))
        rid = payload.get("id") if isinstance(payload.get("id"), str) else None
        if isinstance(payload.get("choices"), list) and payload["choices"]:
            ch = payload["choices"][0]
            try:
                msg = ch.get("message") or {}
                content = msg.get("content")
                if isinstance(content, list):
                    content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
                return content if content is not None else None, ch.get("finish_reason"), usage, rid
            except AttributeError:
                return None, None, usage, rid
        if isinstance(payload.get("output"), list):
            texts = []
            for item in payload["output"]:
                if not isinstance(item, dict) or item.get("type") not in ("message", None):
                    continue
                for part in item.get("content") or []:
                    if isinstance(part, dict) and part.get("type") in ("output_text", "text") and part.get("text"):
                        texts.append(part["text"])
            finish = None
            if payload.get("status") == "incomplete":
                reason = (payload.get("incomplete_details") or {}).get("reason")
                finish = "length" if reason in ("max_output_tokens", "max_tokens", "length") else (reason or "incomplete")
            elif payload.get("status") == "completed":
                finish = "stop"
            if not texts and isinstance(payload.get("output_text"), str):
                texts = [payload["output_text"]]
            return ("".join(texts) if texts or finish else None), finish, usage, rid
        if isinstance(payload.get("output_text"), str):
            return payload["output_text"], None, usage, rid
        if isinstance(payload.get("response"), (str, dict)):
            r = payload["response"]
            import json as _json
            return (r if isinstance(r, str) else _json.dumps(r, ensure_ascii=False)), None, usage, rid
        return None, None, usage, rid

    def _ledger_extra(self, model, usage):
        if not usage:
            return {}
        n = neurons_for(self.s.cf_neuron_prices, model, usage.get("prompt_tokens"), usage.get("completion_tokens"))
        return {"neurons_est": n} if n is not None else {}

    # --------------------------------------------------------------- errors
    def _raise_error(self, http_status, payload, text, retry_after, limits, model):
        msg = _err_message(payload) or text[:300]
        code = _err_code(payload) or ""
        low = msg.lower()
        if http_status == 401 or code in AUTH_CODES or "authentication error" in low:
            raise CredentialInvalid(f"Cloudflare {http_status}: API token / account rejected ({msg[:200]})")
        if http_status == 429 or code in DAILY_CODES | CAPACITY_CODES:
            now = self.now()
            if code in DAILY_CODES or "daily free allocation" in low or "neurons" in low and "daily" in low:
                wait = max(60.0, next_utc_midnight(now) - now + 60)
                self._block(model, wait)
                raise QuotaExceeded(f"Cloudflare daily free allocation used up (3036): {msg}", wait, scope="cf_daily")
            if code in CAPACITY_CODES or "capacity" in low:
                raise QuotaExceeded(f"Cloudflare capacity temporarily exceeded (3040): {msg}",
                                    max(1.0, retry_after or 10.0), scope="cf_capacity")
            wait = max(1.0, retry_after or 60.0)
            if retry_after:
                self._block(model, wait)
            raise QuotaExceeded(f"Cloudflare 429 rate limited: {msg}", wait,
                                scope="cf_daily" if wait > 3600 else "cf_rpm")
        if http_status == 413 or code in TOO_LARGE_CODES:
            raise RequestTooLarge(f"Cloudflare request too large (split and retry): {msg}")
        if code in MODEL_CODES or http_status in (404, 410) or "no such model" in low:
            raise PermanentError(f"Cloudflare model unavailable '{model}': {msg}", code="model_not_found")
        if http_status in (400, 422):
            dropped = self._dropped.setdefault(model, set())
            feature = None
            for f, words in (("json_mode", ("response_format", "json mode", "json_object", "text.format")),
                             ("reasoning", ("reasoning",))):
                if f not in dropped and any(w in low for w in words):
                    feature = f
                    break
            if feature is None and self.opt(model, "api_style", "cf_api_style") == "auto" and \
                    self.style(model) == "responses":
                feature = "responses"      # auto: fall back to Chat Completions once
            if feature is not None:
                dropped.add(feature)
                self.log.app("cloudflare_request_rebuilt", provider=self.PROVIDER, model=model, dropped=feature,
                             level="WARNING", message=f"Cloudflare rejected '{feature}' – the request is sent again "
                                                      f"without it ({msg[:200]})")
                raise RebuildRequest(msg)
            raise PermanentError(f"Cloudflare rejected request ({http_status}): {msg}", code="bad_request")
        if http_status == 403:
            raise PermanentError(f"Cloudflare 403 (permission / plan / model access): {msg}", code="forbidden")
        if http_status == 408 or code in ("3007", "3008"):
            raise TransientError(f"Cloudflare timeout: {msg}", retry_after_s=retry_after or 15, code="timeout")
        if http_status and http_status >= 500:
            raise TransientError(f"Cloudflare server error {http_status}: {msg}", retry_after_s=retry_after or 30,
                                 code=f"http_{http_status}")
        raise TransientError(f"Cloudflare unexpected status {http_status}: {msg}", retry_after_s=60,
                             code=f"http_{http_status}")

    def _block(self, model: str, wait: float) -> None:
        """Remember a long wait so other requests to this model do not hit Cloudflare again before it ends."""
        self._store_limits(model, httpx.Headers(), wait)

    # ------------------------------------------------------- daily budget
    def neurons_today(self) -> dict:
        """Neurons used since 00:00 UTC (Cloudflare's free allocation is daily): estimates from reported usage, and
        for requests without usage a conservative estimate (all estimated tokens at the output rate)."""
        now = self.now()
        day = _dt.datetime.fromtimestamp(now, _dt.timezone.utc).strftime("%Y-%m-%dT00:00:00")
        used, unknown = 0.0, 0
        for r in self.db.all("SELECT model, status, neurons_est, estimated_tokens, usage_known FROM api_requests "
                             "WHERE provider=? AND started_at>=?", (self.PROVIDER, day)):
            if r["neurons_est"] is not None:
                used += float(r["neurons_est"])
            elif r["status"] in ("ok", "started", "network_error") or (r["status"] or "").startswith("http_5"):
                rate = self.s.cf_neuron_prices.get(r["model"])
                if rate and r["estimated_tokens"]:
                    used += r["estimated_tokens"] * rate[1] / 1e6
                unknown += 1
        return {"neurons": round(used, 1), "requests_without_usage": unknown, "since": day + "Z",
                "reset_at": next_utc_midnight(now)}

    def _pre_send(self, model, prompt_est, max_tokens):
        budget = self.s.cf_daily_neuron_budget
        if not budget:
            return
        rate = self.s.cf_neuron_prices.get(model)
        if not rate:
            return
        # this request: its prompt + half of the reserved answer (answers rarely use the whole reservation)
        need = prompt_est * rate[0] / 1e6 + (max_tokens / 2) * rate[1] / 1e6
        today = self.neurons_today()
        if today["neurons"] + need > budget:
            now = self.now()
            raise QuotaExceeded(f"local CF_DAILY_NEURON_BUDGET reached ({today['neurons']:.0f} + ≈{need:.0f} > "
                                f"{budget:.0f} neurons today)", max(60.0, today["reset_at"] - now + 60),
                                scope="cf_budget")

    # ---------------------------------------------------------- diagnostics
    def list_models(self) -> dict:
        """Connection + model check: Workers AI model search (Text Generation). Shape {result:[{name}]} – not verified
        against the live API; when the listing fails, the result says so and nothing else is assumed."""
        if not self.s.cf_key_configured:
            return {"ok": False, "provider": self.PROVIDER, "state": "waiting_credential",
                    "error": self.credential_missing().args[0]}
        ids: list[str] = []
        try:
            with httpx.Client(base_url=f"{self.s.cf_base_url}/accounts/{self.s.cloudflare_account_id}",
                              timeout=self.s.cf_timeout_s, transport=self._transport) as c:
                page = 1
                while page <= 10:
                    r = c.get("/ai/models/search", headers=self._headers(),
                              params={"task": "Text Generation", "per_page": 100, "page": page})
                    if r.status_code != 200:
                        break
                    res = (r.json() or {}).get("result") or []
                    ids.extend(m.get("name") for m in res if isinstance(m, dict) and m.get("name"))
                    if len(res) < 100:
                        break
                    page += 1
        except (httpx.TimeoutException, httpx.TransportError) as e:
            return {"ok": False, "provider": self.PROVIDER, "state": "network_error", "error": type(e).__name__}
        except ValueError:
            return {"ok": False, "provider": self.PROVIDER, "state": "bad_response", "error": "model list is not JSON"}
        if r.status_code in (401, 403):
            return {"ok": False, "provider": self.PROVIDER, "state": "credential_invalid",
                    "error": f"{r.status_code}: {(_err_message(_safe_json(r)) or '')[:200]} – the API token needs "
                             "the Workers AI permission for this account"}
        if r.status_code != 200 and not ids:
            return {"ok": False, "provider": self.PROVIDER, "state": f"http_{r.status_code}",
                    "error": (_err_message(_safe_json(r)) or r.text[:200])}
        ids = sorted(set(ids))
        configured = {k: v for k, v in self.s.stage_models().items()
                      if self.s.stage_providers().get(k) == self.PROVIDER}
        return {"ok": True, "provider": self.PROVIDER, "models": ids,
                "configured": {k: {"model": v, "available": v in ids, "neurons_priced": v in self.s.cf_neuron_prices}
                               for k, v in configured.items()},
                "neurons_today": self.neurons_today(), "checked_at_epoch": time.time()}


def _safe_json(r):
    try:
        return r.json()
    except ValueError:
        return None
