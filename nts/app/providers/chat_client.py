"""Provider-neutral JSON chat client shared by S1/S2/S4 (§5.4, §9.2). Groq and Cloudflare Workers AI adapters
(`groq_client.GroqClient`, `cloudflare_client.CloudflareClient`) only supply the HTTP details.

* credentials come only from the environment; they are never logged / stored;
* every call is recorded in `api_requests` (usage ledger) with stage, purpose, provider,
  model and real `usage` – or `usage_known=0` (unknown) when the response did not report it;
* every 200 answer is stored (`groq_responses`, all providers) and re-used for the same request;
  truncated answers (finish_reason "length") are split by the caller, never re-sent;
* per-minute limits are waited out in place (pacing), daily limits → waiting_quota;
  5xx → retryable; 401 → waiting_credential; 403/404/model errors → permanent (no infinite retry).
"""
from __future__ import annotations

import json
import re
import time
from typing import Any

import httpx

from app.providers import overload as OV
from app.providers import transient as TR
from app.providers.base import (CredentialInvalid, CredentialMissing, Interrupted, OutputTruncated, PermanentError,
                                ProviderOverloaded, QuotaExceeded, RequestTooLarge, TransientError, ValidationFailed,
                                quota_scope)
from app.storage.db import Database, jdump, jload, new_id, utcnow
from app.storage.files import stable_hash

MAX_PACE_ROUNDS = 6             # in-place waits (pacing / short 429) per call before the wait is handed to the job
MAX_PACE_TOTAL_S = 300.0        # … and at most this long in total
MAX_SENDS = 2                    # the same request is sent at most twice (first answer + one re-send if invalid)
RESPONSE_TTL_S = 14 * 86400      # stored answers older than this are pruned
_DUR = re.compile(r"(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m(?!s))?(?:(\d+(?:\.\d+)?)s)?(?:(\d+(?:\.\d+)?)ms)?$")


def parse_reset(v: str | None) -> float | None:
    """Parse Groq reset durations like '2m59.56s', '7.66s', '120ms', '1h2m3s' → seconds."""
    if not v:
        return None
    v = v.strip()
    try:
        return float(v)
    except ValueError:
        pass
    m = _DUR.match(v)
    if not m or not any(m.groups()):
        return None
    h, mi, s, ms = (float(x) if x else 0.0 for x in m.groups())
    return h * 3600 + mi * 60 + s + ms / 1000.0


def _int(v) -> int | None:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _iso(ts: float) -> str:
    import datetime as _dt
    return _dt.datetime.fromtimestamp(ts, _dt.timezone.utc).isoformat(timespec="milliseconds")


def _age_out(started_at: str, now: float) -> float:
    """Seconds until a request started at `started_at` (ISO UTC) leaves the 60 s window (+1 s margin)."""
    import datetime as _dt
    try:
        t = _dt.datetime.fromisoformat(started_at).timestamp()
    except (TypeError, ValueError):
        return 20.0
    return t + 61.0 - now


def estimate_tokens(text: str) -> int:
    # Conservative heuristic; real usage from the response always wins.
    cjk = sum(1 for c in text if ord(c) > 0x2E80)
    return int((len(text) - cjk) / 3.5 + cjk * 1.1) + 16


_REASON_BLOCK = re.compile(r"<(think|thinking|reasoning|reflection)>.*?</\1>", re.S | re.I)
_REASON_OPEN = re.compile(r"<(think|thinking|reasoning|reflection)>", re.I)
_REASON_CLOSE = re.compile(r"</(think|thinking|reasoning|reflection)>", re.I)
_FENCE = re.compile(r"```[a-zA-Z0-9_-]*[ \t]*\n?(.*?)```", re.S)
FORMAT_REMINDER = ("Your previous answer could not be used: it was not ONE valid JSON object in the required format. "
                   "Answer again with ONLY that JSON object – no explanation, no markdown, no reasoning text – using "
                   "exactly the keys the instructions require.")


def strip_reasoning_tags(text: str | None) -> str:
    """Remove reasoning blocks (<think>…</think>, <reasoning>…) a reasoning model may put around the JSON; an unclosed
    block keeps what follows its closing tag or, without one, the text from the first '{' (TASK-080: all providers)."""
    if not text:
        return ""
    out = _REASON_BLOCK.sub("", text)
    closes = list(_REASON_CLOSE.finditer(out))
    if closes:                       # a closing tag without its opening one: the answer follows the last close
        out = out[closes[-1].end():]
    m = _REASON_OPEN.search(out)
    if m:                            # opened, never closed: the JSON (if any) starts at the first brace after it
        rest = out[m.end():]
        j = rest.find("{")
        out = out[:m.start()] + (rest[j:] if j != -1 else "")
    return out.strip()


def _scan_json(s: str) -> Any:
    """The largest JSON object (else array) anywhere in the text – explanation before / after it is ignored."""
    dec = json.JSONDecoder()
    best, best_len, best_is_dict = None, -1, False
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if ch in "{[":
            try:
                obj, end = dec.raw_decode(s, i)
            except json.JSONDecodeError:
                i += 1
                continue
            is_dict = isinstance(obj, dict)
            if (is_dict, end - i) > (best_is_dict, best_len):
                best, best_len, best_is_dict = obj, end - i, is_dict
            i = end
            continue
        i += 1
    if best_len < 0:
        raise ValueError("no JSON value")
    return best


def extract_json(content: str) -> Any:
    """Parse a model answer as JSON, tolerating what reasoning / chatty models add around it (TASK-080): reasoning
    blocks, a ```json fence anywhere, explanation text before / after. Never guesses inside broken JSON."""
    s = strip_reasoning_tags(content)
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\n?", "", s)
        s = re.sub(r"\n?```$", "", s)
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        pass
    for block in _FENCE.findall(content or ""):
        try:
            return json.loads(strip_reasoning_tags(block))
        except json.JSONDecodeError:
            continue
    a, b = s.find("{"), s.rfind("}")
    if a != -1 and b > a:
        try:
            return json.loads(s[a:b + 1])
        except json.JSONDecodeError:
            pass
    try:
        return _scan_json(s)
    except ValueError:
        pass
    raise ValidationFailed("model output is not valid JSON", format_error=True)


class RebuildRequest(Exception):
    """The provider rejected an optional request feature (JSON mode, reasoning field, API style): build the request
    again without it and send once more (same logical request, same stored-answer key)."""


class ChatClient:
    PROVIDER = ""          # connection id since TASK-091 (= the provider name for connections imported from .env)
    KIND = ""              # provider kind (groq | cloudflare | nvidia | openai); empty = PROVIDER
    LABEL = ""             # display name in messages
    LIMIT_PREFIX = ""      # label of the local caps in messages (GROQ / CF / NVIDIA – connection limits since TASK-092)
    EVENT = ""             # app.jsonl event prefix (<EVENT>_request, <EVENT>_pacing, <EVENT>_response_reused)
    DAILY_SCOPE = "groq_tpd"
    MINUTE_SCOPE = "groq_429"
    PER_ACCOUNT_LIMITS = False   # local RPM/TPM windows per model (False) or per provider account (True)

    def __init__(self, settings, db: Database, log, transport: httpx.BaseTransport | None = None):
        from app.providers.connections import ConnSettings
        if not isinstance(settings, ConnSettings):   # built directly (not make_client): the connection of PROVIDER
            settings = ConnSettings(settings, db, self.PROVIDER, kind=self.KIND or self.PROVIDER)
        self.s = settings
        self.db = db
        self.log = log
        self._transport = transport
        # injectable clock (tests use a fake clock: pacing waits then take no real time)
        self.now = time.time
        self.sleep = time.sleep
        # set by the worker around a job: wait_hook(event, scope, until, message) -> bool. With a hook, per-minute
        # limits are waited out in place ("start"/"tick"/"end"); returning False (user paused/cancelled) aborts.
        self.wait_hook = None

    # ------------------------------------------------- per-model options (TASK-091)
    @property
    def kind(self) -> str:
        return self.KIND or self.PROVIDER

    def opt(self, model: str | None, fld: str, attr: str | None = None, default=None):
        """A model option set on the model-management screen, else the connection / kind default value (`attr`)."""
        fn = getattr(type(self.s), "model_opt", None)
        if fn is not None:
            v = self.s.model_opt(model, fld)
            if v is not None:
                return v
        return getattr(self.s, attr, default) if attr else default

    def timeout_for(self, model: str | None) -> float | None:
        v = self.opt(model, "timeout_s")
        return float(v) if v else None

    # ------------------------------------------------- provider specifics
    # Subclasses implement these; everything else (ledger, stored answers, truncation, pacing, logs) is shared.
    @property
    def rpm_limit(self) -> int:
        raise NotImplementedError

    @property
    def tpm_limit(self) -> int:
        raise NotImplementedError

    @property
    def max_request_tokens(self) -> int:
        raise NotImplementedError

    @property
    def pace_max_wait_s(self) -> float:
        raise NotImplementedError

    def key_configured(self) -> bool:
        raise NotImplementedError

    def credential_missing(self) -> CredentialMissing:
        raise NotImplementedError

    def _client(self) -> httpx.Client:
        raise NotImplementedError

    def _headers(self) -> dict:
        raise NotImplementedError

    def _build(self, model: str, messages: list[dict], max_tokens: int, temperature: float) -> tuple[str, dict]:
        """(path, JSON body) of one request."""
        raise NotImplementedError

    def _request_key(self, body: dict, model: str, messages: list[dict], max_tokens: int, temperature: float):
        """What identifies "the same request" for the stored-answer store."""
        return body

    def _parse_ok(self, payload) -> tuple[str | None, str | None, dict | None, str | None]:
        """(content, finish_reason, usage{prompt,completion,total}|None, provider_request_id) of a 200 answer."""
        raise NotImplementedError

    def _limit_values(self, headers: httpx.Headers) -> dict:
        return {}

    def _raise_error(self, http_status: int | None, payload, text: str, retry_after: float | None, limits: dict,
                     model: str):
        raise NotImplementedError

    def _pre_send(self, model: str, prompt_est: int, max_tokens: int) -> None:
        """Provider-specific budget check before a request is sent (QuotaExceeded to wait)."""

    def _ledger_extra(self, model: str, usage: dict | None) -> dict:
        """Extra api_requests columns for a finished request (e.g. Cloudflare neurons estimate)."""
        return {}

    BUDGET_SAFETY = 0.9   # share of a TPM limit one request may use (estimates are approximate)
    MIN_BUDGET = 600

    def request_budget(self, model: str) -> int:
        """Effective per-request token budget (prompt + reserved completion): the smallest of
        GROQ_MAX_REQUEST_TOKENS, the local GROQ_TPM_LIMIT and the model's own TPM reported by Groq
        (x-ratelimit-limit-tokens, stored per model) – the latter two with a safety margin. A request above a TPM
        limit could never be sent (it would wait forever); with this budget it is split by the caller instead."""
        caps = [self.max_request_tokens]
        if self.tpm_limit:
            caps.append(int(self.tpm_limit * self.BUDGET_SAFETY))
        r = self.db.one("SELECT limit_tokens FROM rate_limits WHERE provider=? AND model=?", (self.PROVIDER, model))
        if r and r["limit_tokens"]:
            caps.append(int(r["limit_tokens"] * self.BUDGET_SAFETY))
        return max(self.MIN_BUDGET, min(caps))

    def check_limits(self, model: str, est_tokens: int) -> None:
        now = self.now()
        # a request larger than a per-minute limit itself never fits any window: split, do not wait (forever)
        P = self.LIMIT_PREFIX
        caps = [(f"TPM limit of connection {self.PROVIDER}", self.tpm_limit)]
        lim = self.db.one("SELECT limit_tokens FROM rate_limits WHERE provider=? AND model=?", (self.PROVIDER, model))
        if lim and lim["limit_tokens"]:
            caps.append((f"{self.LABEL} TPM of {model}", lim["limit_tokens"]))
        for name, cap in caps:
            if cap and est_tokens > cap:
                raise RequestTooLarge(f"request ≈{est_tokens} tokens exceeds {name}={cap} – split instead of waiting")
        rpm, tpm = self.rpm_limit, self.tpm_limit
        if rpm or tpm:  # optional local caps, shared across processes via the DB
            since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - 60))
            # a rejected request (429) consumed no tokens at Groq
            # per model (Groq / Cloudflare) or per account (NVIDIA free tier: PER_ACCOUNT_LIMITS)
            by_model = "" if self.PER_ACCOUNT_LIMITS else " AND model=?"
            rows = self.db.all("SELECT started_at, CASE WHEN http_status=429 THEN 0 ELSE "
                               "COALESCE(total_tokens, estimated_tokens, 0) END AS t FROM api_requests "
                               f"WHERE provider=?{by_model} AND started_at>=? ORDER BY started_at",
                               (self.PROVIDER, *(() if self.PER_ACCOUNT_LIMITS else (model,)), since))
            if rpm and len(rows) >= rpm:
                # until the oldest request of the window ages out
                wait = _age_out(rows[len(rows) - rpm]["started_at"], now)
                raise QuotaExceeded(f"local {P}_RPM_LIMIT reached", max(1.0, min(60.0, wait)), scope="local_rpm")
            used = sum(int(r["t"] or 0) for r in rows)
            if tpm and used + est_tokens > tpm:
                # wait until enough of the last minute's tokens have aged out (not a fixed poll interval)
                excess, wait = used + est_tokens - tpm, 60.0
                for r in rows:
                    excess -= int(r["t"] or 0)
                    if excess <= 0:
                        wait = _age_out(r["started_at"], now)
                        break
                raise QuotaExceeded(f"local {P}_TPM_LIMIT reached", max(1.0, min(61.0, wait)), scope="local_tpm")
        r = self.db.one("SELECT * FROM rate_limits WHERE provider=? AND model=?", (self.PROVIDER, model))
        if not r:
            return
        if r["retry_after_until"] and r["retry_after_until"] > now:
            wait = r["retry_after_until"] - now
            raise QuotaExceeded(f"{self.LABEL} asked to retry later (429 Retry-After)", wait,
                                scope=self.DAILY_SCOPE if wait > 3600 else self.MINUTE_SCOPE)
        if r["remaining_requests"] is not None and r["remaining_requests"] <= 0 and r["reset_requests_at"] \
                and r["reset_requests_at"] > now:
            raise QuotaExceeded("Groq request quota exhausted (RPD)", r["reset_requests_at"] - now, scope="groq_rpd")
        if r["remaining_tokens"] is not None and r["reset_tokens_at"] and r["reset_tokens_at"] > now \
                and r["remaining_tokens"] < est_tokens:
            raise QuotaExceeded("Groq token quota insufficient for request (TPM)", r["reset_tokens_at"] - now,
                                scope="groq_tpm")

    def _store_limits(self, model: str, headers: httpx.Headers, retry_after: float | None) -> dict:
        now = self.now()
        vals = {k: None for k in ("limit_requests", "remaining_requests", "reset_requests_at", "limit_tokens",
                                  "remaining_tokens", "reset_tokens_at")}
        vals.update(self._limit_values(headers))
        vals["retry_after_until"] = now + retry_after if retry_after else None
        if any(v is not None for v in vals.values()):
            with self.db.tx():
                self.db.execute(
                    "INSERT INTO rate_limits(provider,model,limit_requests,remaining_requests,reset_requests_at,"
                    "limit_tokens,remaining_tokens,reset_tokens_at,retry_after_until,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(provider,model) DO UPDATE SET "
                    "limit_requests=COALESCE(excluded.limit_requests,limit_requests),"
                    "remaining_requests=COALESCE(excluded.remaining_requests,remaining_requests),"
                    "reset_requests_at=COALESCE(excluded.reset_requests_at,reset_requests_at),"
                    "limit_tokens=COALESCE(excluded.limit_tokens,limit_tokens),"
                    "remaining_tokens=COALESCE(excluded.remaining_tokens,remaining_tokens),"
                    "reset_tokens_at=COALESCE(excluded.reset_tokens_at,reset_tokens_at),"
                    "retry_after_until=excluded.retry_after_until, updated_at=excluded.updated_at",
                    (self.PROVIDER, model, vals["limit_requests"], vals["remaining_requests"], vals["reset_requests_at"],
                     vals["limit_tokens"], vals["remaining_tokens"], vals["reset_tokens_at"],
                     vals["retry_after_until"], utcnow()))
        return vals

    # --------------------------------------------------------------- calls
    def chat_json(self, *, stage: str, purpose: str, model: str, messages: list[dict], book_id: str | None,
                  edition_id: str | None = None, unit_id: str | None = None, snapshot_id: str | None = None,
                  max_tokens: int = 8192, temperature: float = 0.2, validate=None, n_units: int | None = None,
                  reuse: bool | None = None) -> tuple[Any, dict]:
        """One JSON chat request. `validate(data, info)` (optional) turns the parsed JSON into the caller's result;
        its ValidationFailed is logged here (errors.jsonl) before any retry can hide it.

        Every 200 answer is stored before validation (`groq_responses`). For unit-scoped pipeline calls (`unit_id` or
        `snapshot_id` given, not S3/S5 user actions) the same request is answered from that store instead of Groq:
        a valid/partial answer is re-used, a truncated one raises OutputTruncated without a call (the caller splits),
        an invalid one is re-sent at most MAX_SENDS times in total."""
        if not self.key_configured():
            raise self.credential_missing()
        if not model:
            raise PermanentError(f"no {self.LABEL} model configured for {stage}:{purpose} (route of connection "
                                 f"{self.PROVIDER})",
                                 code="model_not_configured")
        prompt_text = "".join(m.get("content", "") for m in messages)
        prompt_est = estimate_tokens(prompt_text)
        # Per-request budget (prompt + reserved completion) must stay below the model's TPM, otherwise Groq answers
        # 413 "Request too large". Oversized units are split by the caller instead of failing the job.
        budget = self.request_budget(model)
        reserve = self.output_reserve(model)     # TASK-080: room a reasoning model spends on thinking (NVIDIA)
        if prompt_est + 512 + reserve > budget:
            raise RequestTooLarge(f"prompt ≈{prompt_est} tokens (+{reserve} reasoning reserve) exceeds the request "
                                  f"budget {budget} (max request tokens / TPM of connection {self.PROVIDER})")
        cap = int(self.opt(model, "max_output_tokens") or 0)    # TASK-091: per-model cap (0 = the stage value)
        if cap:
            max_tokens = min(max_tokens, max(256, cap - reserve))
        max_tokens = max(512, min(max_tokens + reserve, budget - prompt_est))
        est = prompt_est + max_tokens
        path, body = self._build(model, messages, max_tokens, temperature)
        rkey = self._request_key(body, model, messages, max_tokens, temperature)
        rhash = stable_hash({"body": rkey, "scope": [stage, purpose, book_id, edition_id, snapshot_id, unit_id]})
        if reuse is None:
            reuse = bool(unit_id or snapshot_id) and stage not in ("S3", "S5")
        meta = {"stage": stage, "purpose": purpose, "model": model, "book_id": book_id, "edition_id": edition_id,
                "unit_id": unit_id, "snapshot_id": snapshot_id, "n_units": n_units, "max_tokens": max_tokens,
                "prompt_est": prompt_est, "rhash": rhash, "path": path}
        prev = self.db.one("SELECT * FROM groq_responses WHERE request_hash=?", (rhash,))
        if reuse and prev is not None:
            if prev["status"] == "truncated":
                self.log.app(f"{self.EVENT}_response_reused", stage_id=stage, purpose=purpose, provider=self.PROVIDER,
                             model=model, book_id=book_id, edition_id=edition_id, unit_id=unit_id, status="truncated",
                             finish_reason=prev["finish_reason"], max_completion_tokens=prev["max_completion_tokens"],
                             message="stored answer was truncated – not re-sent, the unit is split")
                u = jload(prev["usage_json"], {}) or {}
                raise OutputTruncated(f"stored {self.LABEL} answer was truncated at {prev['max_completion_tokens']} tokens",
                                      completion_tokens=_int(u.get("completion_tokens")),
                                      max_completion_tokens=prev["max_completion_tokens"])
            if prev["status"] != "invalid" or prev["sends"] >= MAX_SENDS:
                self.log.app(f"{self.EVENT}_response_reused", stage_id=stage, purpose=purpose, provider=self.PROVIDER,
                             model=model, book_id=book_id, edition_id=edition_id, unit_id=unit_id,
                             status=prev["status"], sends=prev["sends"],
                             message=f"answer re-used from the response store (no {self.LABEL} call)")
                usage = jload(prev["usage_json"], None)
                info = {"request_id": prev["request_id"], "usage": usage, "usage_known": usage is not None,
                        "model": model, "cached": True, "finish_reason": prev["finish_reason"], "rhash": rhash}
                return self._finish_answer(prev["content"] or "", info, meta, validate, fresh=False)
        send_messages = messages
        if prev is not None and prev["status"] == "invalid" and prev["sends"] < MAX_SENDS:
            # the one re-send after an unusable answer asks briefly for the format (same stored-answer key, TASK-080)
            send_messages = list(messages) + [{"role": "user", "content": FORMAT_REMINDER}]
            meta["path"], body = self._build(model, send_messages, max_tokens, temperature)
        paced = {"rounds": 0, "total": 0.0}
        rebuilds = 0
        while True:
            try:
                self.check_limits(model, est)
                self._pre_send(model, prompt_est, max_tokens)
                self._overload_gate(model)
                return self._send(body, meta, prev, validate, est)
            except QuotaExceeded as q:
                if not self._pace(q, paced, meta):
                    raise
            except RebuildRequest as rb:
                rebuilds += 1
                if rebuilds > 3:
                    raise PermanentError(f"{self.LABEL} rejected the request: {rb}", code="bad_request") from None
                meta["path"], body = self._build(model, send_messages, max_tokens, temperature)

    # ----------------------------------------------------------- overload (TASK-080)
    @property
    def request_timeout_s(self) -> float:
        k = self.kind
        return float(getattr(self.s, {"cloudflare": "cf_timeout_s", "openai": "nvidia_timeout_s"}.get(k, f"{k}_timeout_s"),
                             120.0) or 120.0)

    def _overload_gate(self, model: str) -> None:
        """Within the fixed retry interval after an overload of this model the request is not sent yet:
        ProviderOverloaded(sent=False) with the seconds left (the router waits them out in place)."""
        wait, st = OV.wait_left(self.db, self.PROVIDER, model, self.now())
        if wait > 0:
            raise ProviderOverloaded(OV.status_text(self.PROVIDER, model, st, self.now()), max(0.5, wait),
                                     provider=self.PROVIDER, model=model, streak=int(st.get("streak") or 0),
                                     sent=False, why="retry_interval")

    # ------------------------------------------------------------- pacing
    def _pace(self, q: QuotaExceeded, paced: dict, meta: dict) -> bool:
        """Wait out a per-minute limit in place (local RPM/TPM pacing, Groq TPM/RPM 429, short Retry-After) so the
        unit in progress – and the answers it already bought – simply continues. Only inside a worker job (a wait
        hook is set); daily limits and long waits are handed to the scheduler (waiting_quota) instead. The hook is
        asked every second, so a user pause/cancel takes effect during the wait (Interrupted)."""
        hook = self.wait_hook
        wait = max(0.0, float(q.retry_after_s or 0.0))
        if hook is None or q.daily or wait > self.pace_max_wait_s or paced["rounds"] >= MAX_PACE_ROUNDS \
                or paced["total"] + wait > MAX_PACE_TOTAL_S:
            return False
        paced["rounds"] += 1
        paced["total"] += wait
        until = self.now() + wait
        self.log.app(f"{self.EVENT}_pacing", stage_id=meta["stage"], purpose=meta["purpose"], provider=self.PROVIDER,
                     model=meta["model"],
                     book_id=meta["book_id"], edition_id=meta["edition_id"], unit_id=meta["unit_id"], scope=q.scope,
                     wait_s=round(wait, 1), resume_at=_iso(until), round=paced["rounds"],
                     message=f"{q} – waiting {wait:.0f}s in place, then the same request continues")
        if not hook("start", q.scope, until, str(q)):
            raise Interrupted("paused/cancelled by the user")
        try:
            while True:
                left = until - self.now()
                if left <= 0:
                    break
                self.sleep(min(1.0, left))
                if not hook("tick", q.scope, until, str(q)):
                    raise Interrupted("paused/cancelled by the user during a quota wait")
        finally:
            hook("end", q.scope, until, str(q))
        return True

    def _send(self, body: dict, meta: dict, prev: dict | None, validate, est: int):
        stage, purpose, model = meta["stage"], meta["purpose"], meta["model"]
        book_id, edition_id, unit_id, snapshot_id = meta["book_id"], meta["edition_id"], meta["unit_id"], meta["snapshot_id"]
        n_units, max_tokens = meta["n_units"], meta["max_tokens"]
        req_id = new_id("req")
        started = _iso(self.now())
        with self.db.tx():
            self.db.insert("api_requests", {
                "id": req_id, "book_id": book_id, "edition_id": edition_id, "stage": stage, "purpose": purpose,
                "provider": self.PROVIDER, "model": model, "unit_id": unit_id, "snapshot_id": snapshot_id,
                "started_at": started, "status": "started", "usage_known": 0, "estimated_tokens": est,
                "usage_source": "estimated", **self.attribution,
            })
        t0 = time.monotonic()
        http_status = None
        try:
            tmo = self.timeout_for(model)
            with self._client() as c:
                resp = c.post(meta["path"], headers=self._headers(), json=body, **({"timeout": tmo} if tmo else {}))
            http_status = resp.status_code
        except (httpx.TimeoutException, httpx.TransportError) as e:
            self._finish(req_id, "network_error", None, t0, None, code=type(e).__name__)
            self._log_call(stage, purpose, model, book_id, edition_id, unit_id, "network_error", None, t0, None,
                           max_completion_tokens=max_tokens)
            raise TransientError(f"{self.LABEL} network error: {type(e).__name__}", retry_after_s=15,
                                 code="network_error") from None
        retry_after = None
        if resp.headers.get("retry-after"):
            retry_after = parse_reset(resp.headers.get("retry-after"))
        limits = self._store_limits(model, resp.headers, retry_after if http_status == 429 else None)
        payload = None
        try:
            payload = resp.json()
        except ValueError:
            payload = None
        finish_reason = content = usage = preq_id = None
        self._reasoning_chars = None
        if http_status == 200:
            content, finish_reason, usage, preq_id = self._parse_ok(payload)
        elif isinstance(payload, dict) and isinstance(payload.get("usage"), dict):
            usage = normalize_usage(payload["usage"])
        status = "ok" if http_status == 200 else f"http_{http_status}"
        overloaded = http_status != 200 and OV.is_overload(http_status, payload, resp.text)
        self._finish(req_id, status, http_status, t0, usage, provider_request_id=preq_id,
                     code=None if http_status == 200 else "provider_overloaded" if overloaded else _err_code(payload),
                     extra=self._ledger_extra(model, usage))
        self._log_call(stage, purpose, model, book_id, edition_id, unit_id, status, http_status, t0, usage, limits,
                       finish_reason=finish_reason, max_completion_tokens=max_tokens)
        if overloaded:
            st = OV.record_overload(self.db, self.log, self.s, self.PROVIDER, model, self.now(),
                                    OV.message_of(payload, resp.text), retry_after)
            raise ProviderOverloaded(OV.status_text(self.PROVIDER, model, st, self.now()) +
                                     f" · {OV.message_of(payload, resp.text)[:200]}", st["wait_s"],
                                     provider=self.PROVIDER, model=model, streak=st["streak"], sent=True)
        if http_status == 200:
            OV.record_success(self.db, self.s, self.PROVIDER, model, self.now())
            TR.record_success(self.db, self.PROVIDER, model)       # TASK-084: the transient-error episode ends
            completion = _int((usage or {}).get("completion_tokens"))
            truncated = finish_reason == "length" or (finish_reason is None and completion is not None
                                                      and completion >= max_tokens)
            # TASK-080: a reasoning model that spent the whole output budget thinking answers content=None with
            # finish_reason "length" – that is a cut answer (split the unit), not a response-shape error
            if content is None and not truncated:
                raise ValidationFailed(f"unexpected {self.LABEL} response shape", format_error=True)
            self._store_answer(meta, req_id, content or "", usage, finish_reason,
                               "truncated" if truncated else "pending",
                               sends=(prev["sends"] + 1) if prev is not None else 1)
            info = {"request_id": req_id, "usage": usage, "usage_known": usage is not None, "model": model,
                    "cached": False, "finish_reason": finish_reason, "rhash": meta["rhash"]}
            if truncated:
                self.log.error("output_truncated", None,
                               f"{self.LABEL} answer cut at max_completion_tokens={max_tokens} – not re-sent, unit is split",
                               error_code="output_truncated", retryable=True, book_id=book_id, edition_id=edition_id,
                               stage_id=stage, purpose=purpose, provider=self.PROVIDER, model=model, unit_id=unit_id,
                               request_id=req_id, finish_reason=finish_reason, completion_tokens=completion,
                               prompt_tokens=_int((usage or {}).get("prompt_tokens")),
                               max_completion_tokens=max_tokens, n_units=n_units,
                               split=bool(n_units is None or n_units > 1),
                               next_action="split the unit in halves and request each half")
                raise OutputTruncated(f"{self.LABEL} answer truncated at max_completion_tokens={max_tokens}",
                                      completion_tokens=completion, max_completion_tokens=max_tokens)
            return self._finish_answer(content, info, meta, validate, fresh=True)
        self._raise_error(http_status, payload, resp.text, retry_after, limits, model)
        raise TransientError(f"{self.LABEL} unexpected status {http_status}", retry_after_s=60,
                             code=f"http_{http_status}")

    # ------------------------------------------------------ stored answers
    def _store_answer(self, meta: dict, req_id: str, content: str, usage: dict | None, finish_reason: str | None,
                      status: str, sends: int) -> None:
        now = utcnow()
        with self.db.tx():
            self.db.execute(
                "INSERT INTO groq_responses(request_hash,stage,purpose,model,book_id,edition_id,unit_id,snapshot_id,"
                "n_units,request_id,content,usage_json,finish_reason,max_completion_tokens,prompt_estimate,status,sends,"
                "created_at,updated_at,provider) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(request_hash) DO UPDATE "
                "SET request_id=excluded.request_id, content=excluded.content, usage_json=excluded.usage_json, "
                "finish_reason=excluded.finish_reason, status=excluded.status, sends=excluded.sends, "
                "n_units=excluded.n_units, updated_at=excluded.updated_at",
                (meta["rhash"], meta["stage"], meta["purpose"], meta["model"], meta["book_id"], meta["edition_id"],
                 meta["unit_id"], meta["snapshot_id"], meta["n_units"], req_id, content, jdump(usage) if usage else None,
                 finish_reason, meta["max_tokens"], meta["prompt_est"], status, sends, now, now, self.PROVIDER))
            cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - RESPONSE_TTL_S))
            self.db.execute("DELETE FROM groq_responses WHERE updated_at<?", (cutoff,))

    def _set_answer_status(self, rhash: str, status: str) -> None:
        with self.db.tx():
            self.db.execute("UPDATE groq_responses SET status=?, updated_at=? WHERE request_hash=?",
                            (status, utcnow(), rhash))

    def _finish_answer(self, content: str, info: dict, meta: dict, validate, *, fresh: bool):
        try:
            data = extract_json(content)
            result = validate(data, info) if validate is not None else data
        except ValidationFailed as e:
            partial = isinstance(e.details, dict) and bool(e.details.get("partial"))
            self._set_answer_status(meta["rhash"], "partial" if partial else "invalid")
            if fresh and getattr(e, "format_error", False):
                self.mark_format_error(info.get("request_id"))
            row = self.db.one("SELECT sends FROM groq_responses WHERE request_hash=?", (meta["rhash"],))
            sends = row["sends"] if row else 1
            u = info.get("usage") or {}
            self.log.error("validation_failed", None, str(e)[:500], error_code="validation_failed",
                           retryable=True, book_id=meta["book_id"], edition_id=meta["edition_id"],
                           stage_id=meta["stage"], purpose=meta["purpose"], provider=self.PROVIDER, model=meta["model"],
                           unit_id=meta["unit_id"], request_id=info.get("request_id"), reused=not fresh,
                           finish_reason=info.get("finish_reason"), completion_tokens=_int(u.get("completion_tokens")),
                           max_completion_tokens=meta["max_tokens"], n_units=meta["n_units"], split=False,
                           partial=partial, sends=sends,
                           next_action=("request only the missing segments" if partial else
                                        "re-send once" if sends < MAX_SENDS else "unit fails (resend cap reached)"))
            raise
        self._set_answer_status(meta["rhash"], "ok")
        return result, info

    # ------------------------------------------------------ request sizing
    def completion_per_unit(self, purpose: str, model: str) -> float | None:
        """Moving average of completion tokens per unit (segment) of recent complete answers for this purpose/model.
        A truncated answer is a lower bound (it needed more than it got) and raises the estimate."""
        rows = self.db.all("SELECT usage_json, n_units, status FROM groq_responses WHERE purpose=? AND model=? AND "
                           "n_units>0 AND usage_json IS NOT NULL AND status IN ('ok','partial','truncated') ORDER BY updated_at DESC "
                           "LIMIT 12", (purpose, model))
        if not rows:
            rows = self.db.all("SELECT usage_json, n_units, status FROM groq_responses WHERE purpose=? AND n_units>0 "
                               "AND IFNULL(provider,'groq')=? AND usage_json IS NOT NULL "
                               "AND status IN ('ok','partial','truncated') ORDER BY updated_at DESC "
                               "LIMIT 12", (purpose, self.PROVIDER))
        done, cut = [0, 0], [0, 0]   # [completion tokens, units]
        for r in rows:
            c = _int((jload(r["usage_json"], {}) or {}).get("completion_tokens"))
            if not c:
                continue
            if r["status"] != "truncated":
                done[0], done[1] = done[0] + c, done[1] + r["n_units"]
            elif r["n_units"] >= 4:  # a cut answer of a tiny request is an outlier, not a rate
                cut[0], cut[1] = cut[0] + c, cut[1] + r["n_units"]
        per = done[0] / done[1] if done[1] else None
        if cut[1]:
            per = max(per or 0.0, cut[0] / cut[1] * 1.15)
        return per

    def completion_room(self, messages: list[dict], max_tokens: int, model: str | None = None) -> int:
        """Answer tokens this request would get (after the per-request budget and a reasoning reserve)."""
        prompt_est = estimate_tokens("".join(m.get("content", "") for m in messages))
        budget = self.request_budget(model) if model else self.max_request_tokens
        return max(0, min(max_tokens, budget - prompt_est - self.output_reserve(model)))

    def output_reserve(self, model: str | None) -> int:
        """Extra completion tokens reserved for a reasoning model's thinking (0 here; NVIDIA overrides)."""
        return 0

    def _finish(self, req_id: str, status: str, http_status: int | None, t0: float, usage: dict | None, *,
                provider_request_id: str | None = None, code: str | None = None, extra: dict | None = None) -> None:
        vals = {"finished_at": utcnow(), "status": status, "http_status": http_status,
                "latency_ms": int((time.monotonic() - t0) * 1000), "error_code": code,
                "provider_request_id": provider_request_id, **(extra or {})}
        if usage is not None:
            vals.update({"prompt_tokens": _int(usage.get("prompt_tokens")),
                         "completion_tokens": _int(usage.get("completion_tokens")),
                         "total_tokens": _int(usage.get("total_tokens")), "usage_known": 1, "usage_source": "actual",
                         **({"cached_tokens": _int(usage["cached_tokens"])} if usage.get("cached_tokens") is not None
                            else {})})
        elif status not in ("ok",) and http_status is None:
            vals["usage_source"] = "unknown"     # no answer at all: what was used is not known (never shown as 0)
        with self.db.tx():
            self.db.update("api_requests", {"id": req_id}, vals)

    def _log_call(self, stage, purpose, model, book_id, edition_id, unit_id, status, http_status, t0, usage,
                  limits: dict | None = None, *, finish_reason: str | None = None,
                  max_completion_tokens: int | None = None) -> None:
        self.log.app(f"{self.EVENT}_request", stage_id=stage, purpose=purpose, provider=self.PROVIDER, model=model,
                     book_id=book_id, edition_id=edition_id, unit_id=unit_id, status=status, http_status=http_status,
                     latency_ms=int((time.monotonic() - t0) * 1000),
                     usage=({"prompt_tokens": usage.get("prompt_tokens"), "completion_tokens": usage.get("completion_tokens"),
                             "total_tokens": usage.get("total_tokens"),
                             **({"reasoning_tokens": usage["reasoning_tokens"]} if usage.get("reasoning_tokens")
                                is not None else {})} if usage else "unknown"),
                     # TASK-080: length of a separate reasoning field (reasoning models), when the answer had one
                     reasoning_chars=getattr(self, "_reasoning_chars", None),
                     rate_limit=({k: v for k, v in (limits or {}).items() if v is not None} or None),
                     finish_reason=finish_reason, max_completion_tokens=max_completion_tokens,
                     level="INFO" if status == "ok" else "WARNING")

    def mark_format_error(self, req_id: str | None) -> None:
        """A 200 answer that broke the JSON format: counted per model (settings screen '최근 형식 오류 k/10')."""
        if req_id:
            with self.db.tx():
                self.db.execute("UPDATE api_requests SET error_code='format_invalid' WHERE id=? AND status='ok'",
                                (req_id,))

    def mark_last_unknown(self, req_id: str) -> None:
        with self.db.tx():
            self.db.update("api_requests", {"id": req_id}, {"usage_known": 0, "usage_source": "unknown"})

    # TASK-077: who made the call (set by an independent text-AI worker for the task it executes)
    @property
    def attribution(self) -> dict:
        return dict(getattr(self, "_attribution", None) or {})

    def set_attribution(self, **kw) -> None:
        self._attribution = {k: v for k, v in kw.items() if v is not None}



def normalize_usage(u) -> dict | None:
    """OpenAI chat (prompt/completion_tokens) or Responses (input/output_tokens) usage → prompt/completion/total.
    None when the answer reported no token counts (recorded as unknown, never 0)."""
    if not isinstance(u, dict):
        return None
    p = _int(u.get("prompt_tokens", u.get("input_tokens")))
    c = _int(u.get("completion_tokens", u.get("output_tokens")))
    t = _int(u.get("total_tokens"))
    if p is None and c is None and t is None:
        return None
    if t is None and p is not None and c is not None:
        t = p + c
    out = {"prompt_tokens": p, "completion_tokens": c, "total_tokens": t}
    r = (u.get("completion_tokens_details") or u.get("output_tokens_details") or {})
    if isinstance(r, dict) and _int(r.get("reasoning_tokens")) is not None:
        out["reasoning_tokens"] = _int(r.get("reasoning_tokens"))
    pd = u.get("prompt_tokens_details") or u.get("input_tokens_details") or {}
    if isinstance(pd, dict) and _int(pd.get("cached_tokens")) is not None:   # prompt caching, when reported
        out["cached_tokens"] = _int(pd.get("cached_tokens"))
    return out


def _err_message(payload) -> str | None:
    """OpenAI-style {"error": {...}} or Cloudflare {"errors": [{"code", "message"}]}."""
    if isinstance(payload, dict):
        e = payload.get("error")
        if isinstance(e, dict):
            return str(e.get("message") or "")[:500]
        if isinstance(e, str):
            return e[:500]
        es = payload.get("errors")
        if isinstance(es, list) and es:
            return "; ".join(str(x.get("message") if isinstance(x, dict) else x) for x in es)[:500]
    return None


def _err_code(payload) -> str | None:
    if isinstance(payload, dict):
        e = payload.get("error")
        if isinstance(e, dict):
            return str(e.get("code") or e.get("type") or "") or None
        es = payload.get("errors")
        if isinstance(es, list) and es and isinstance(es[0], dict) and es[0].get("code") is not None:
            return str(es[0]["code"])
    return None
