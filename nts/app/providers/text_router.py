"""Per-purpose text-AI router (TASK-079): ordered provider list + logical on/off switches.

    route of a stage (settings screen '단계별 경로', DB): [(connection, model), …]

Each call goes to the first provider of the purpose's list that is
  * switched on (connection / worker screen switch, DB – `app.worker_toggles`),
  * not held by a free limit (a daily / long wait it reported, remembered until it ends),
  * not using a model marked unusable (404 "model not found" – free model lists change often),
  * served by a live worker when LLM_WORKERS=on (worker-<provider>),
and the call is made with that connection's model of the route. A stage with an empty route waits as
'연결 없음' (`no_connection`, waiting_resource – never a failure) until a route is saved (TASK-092). A daily limit,
a missing key, a model that is gone or a worker that disappears moves the call to the next provider; when none is
left the call stops with the reasons (waiting_quota / waiting_credential / waiting_resource – never a paid fallback:
only the providers the user listed are used).

What does NOT change with the provider actually used: the cache keys and the stage configuration hash (S2 chunk
units, S4 chunk units, S1 correction units are keyed by the prompt version, not by provider/model – see
s2_analysis.s2_config_hash). So a provider switch in the middle of S2 keeps every finished chunk and only the
remaining ones go to the other provider; which provider/model made each chunk is recorded (chunk_plans.made_by,
the usage ledger) and shown. A model change on the settings screen applies from the next call and never marks
finished stages stale (the user re-runs a stage explicitly when wanted).
"""
from __future__ import annotations

import time
from types import SimpleNamespace

from app.providers import base as B
from app.providers import overload as OV
from app.providers import transient as TR
from app.storage.db import utcnow

UNAVAILABLE_KEY = "text_ai_unavailable"     # app_state: {"<provider>|<model>": {at, reason}}
BLOCKS_KEY = "text_ai_blocks"               # app_state: {"<provider>|<model>": {until, scope, reason, at}}
SKIP_CODES = {"llm_worker_missing", "provider_disabled"}
REASON_KO = {"no_connection": "연결 없음", "user_disabled": "사용자가 끔", "quota": "무료 한도 대기", "overloaded": "업체 혼잡(503) 대기", "model_unavailable": "모델 사용 불가(목록에서 빠짐)",
             "no_worker": "워커 없음", "credential": "API 키 없음/거부", "no_model": "모델 미설정", "error": "오류"}


# ------------------------------------------------------------------ shared state helpers (also used by the API)
def unavailable(db) -> dict:
    try:
        return db.get_state(UNAVAILABLE_KEY, {}) or {}
    except Exception:  # noqa: BLE001
        return {}


def mark_unavailable(db, log, provider: str, model: str, reason: str) -> None:
    with db.tx():
        cur = db.get_state(UNAVAILABLE_KEY, {}) or {}
        cur[f"{provider}|{model}"] = {"at": utcnow(), "reason": reason[:300]}
        db.set_state(UNAVAILABLE_KEY, cur)
    log.app("text_model_unavailable", provider=provider, model=model, level="WARNING",
            message=f"{provider} model {model} marked unusable ({reason[:200]}) – calls go to the next provider; "
                    "pick another model on the settings screen")


def clear_unavailable(db, provider: str, model: str | None = None) -> None:
    with db.tx():
        cur = db.get_state(UNAVAILABLE_KEY, {}) or {}
        for k in [k for k in cur if k.startswith(f"{provider}|") and (model is None or k == f"{provider}|{model}")]:
            cur.pop(k, None)
        db.set_state(UNAVAILABLE_KEY, cur)


def blocks(db) -> dict:
    try:
        return db.get_state(BLOCKS_KEY, {}) or {}
    except Exception:  # noqa: BLE001
        return {}


def block(db, provider: str, model: str, until: float, scope: str | None, reason: str) -> None:
    with db.tx():
        cur = {k: v for k, v in (db.get_state(BLOCKS_KEY, {}) or {}).items()
               if isinstance(v, dict) and (v.get("until") or 0) > time.time()}
        cur[f"{provider}|{model}"] = {"until": until, "scope": scope, "reason": reason[:300], "at": utcnow()}
        db.set_state(BLOCKS_KEY, cur)


def no_connection(purpose: str) -> B.ResourceUnavailable:
    """TASK-092: the stage's route is empty (a new installation starts with no connection) – the job waits, it does
    not fail, and goes on by itself once a route is saved."""
    from app.config import PURPOSE_STAGE
    return B.ResourceUnavailable(f"텍스트 AI 연결 없음 – {PURPOSE_STAGE.get(purpose, purpose)} 단계별 경로가 비어 있습니다. "
                                 "설정 화면 '공급자 연결'에서 연결을 추가하고 '단계별 경로'에 넣으면 자동으로 이어 갑니다.",
                                 retry_after_s=60, code="no_text_connection")


class RoutedChatClient:
    """Same `chat_json` signature as a ChatClient; the `model` argument of the caller is replaced by the model of the
    provider the call is routed to. Sizing helpers answer for the provider the next call would go to."""
    ROUTED = True

    def __init__(self, ctx, purpose: str, factory, *, settings=None, db=None, log=None):
        self._ctx = ctx if ctx is not None else SimpleNamespace(settings=settings, db=db, log=log)
        self.purpose = purpose
        self._factory = factory            # provider → its client (ChatClient, or QueuedChatClient when LLM_WORKERS=on)
        self.last_route: tuple[str, str] | None = None
        self.last_skipped: list[dict] = []

    # ------------------------------------------------------------ attributes
    @property
    def s(self):
        return self._ctx.settings

    @property
    def chain(self) -> tuple[str, ...]:
        return self.s.text_providers(self.purpose)

    @property
    def PROVIDER(self) -> str:   # noqa: N802 – same attribute name as ChatClient
        return self._current()[0]

    @property
    def model(self) -> str:
        return self._current()[1]

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        prov, _ = self._current()
        if not prov:                       # no connection: nothing to delegate to (getattr defaults apply)
            raise AttributeError(name)
        return getattr(self._factory(prov), name)

    # ------------------------------------------------------- sizing helpers
    # The caller passes the model it was built with; the answer must be for the provider/model the next call uses.
    def _sized(self) -> tuple[str, str]:
        prov, m = self._current()
        if not prov:
            raise no_connection(self.purpose)
        return prov, m

    def completion_room(self, messages, max_tokens, model=None):
        prov, m = self._sized()
        return self._factory(prov).completion_room(messages, max_tokens, m)

    def completion_per_unit(self, purpose, model=None):
        prov, m = self._sized()
        return self._factory(prov).completion_per_unit(purpose, m)

    def request_budget(self, model=None):
        prov, m = self._sized()
        return self._factory(prov).request_budget(m)

    # -------------------------------------------------------------- choice
    def _now(self, prov: str) -> float:
        """The clock of that provider's client (tests inject a fake one), else wall time."""
        try:
            c = self._factory(prov)
            return float(c.now()) if c is not None and callable(getattr(c, "now", None)) else time.time()
        except Exception:  # noqa: BLE001
            return time.time()

    def _why_not(self, prov: str, model: str, *, toggles: dict, unav: dict, blk: dict, check_worker: bool) -> dict | None:
        from app import worker_toggles as WT
        ctx = self._ctx
        if not WT.enabled(ctx, WT.llm_key(prov), ui=toggles):
            return {"provider": prov, "model": model, "code": "user_disabled", "message": WT.OFF_REASON}
        # holds and '사용 불가' marks only steer a list of several providers – a single provider keeps its own
        # waits / errors exactly as before TASK-079
        multi = len(self.chain) > 1
        b = blk.get(f"{prov}|{model}")
        if multi and isinstance(b, dict) and (b.get("until") or 0) > self._now(prov):
            return {"provider": prov, "model": model, "code": "quota", "until": b["until"], "scope": b.get("scope"),
                    "message": b.get("reason") or "free limit"}
        if multi:
            o = OV.all_states(ctx.db).get(f"{prov}|{model}")
            if isinstance(o, dict) and (o.get("next_at") or 0) > self._now(prov):
                return {"provider": prov, "model": model, "code": "overloaded", "until": o["next_at"],
                        "message": OV.status_text(prov, model, o, self._now(prov))}
        u = unav.get(f"{prov}|{model}")
        if multi and isinstance(u, dict):
            return {"provider": prov, "model": model, "code": "model_unavailable", "message": u.get("reason") or ""}
        if check_worker and getattr(self.s, "llm_workers", "off") == "on":
            from app.providers import llm_queue as LQ
            if not LQ.online(ctx, prov):
                return {"provider": prov, "model": model, "code": "no_worker",
                        "message": f"worker-{prov} 이 실행 중이 아님(LLM_WORKERS=on)"}
        return None

    def _state(self) -> tuple[dict, dict, dict]:
        from app import worker_toggles as WT
        db = self._ctx.db
        return WT.ui_state(self._ctx), unavailable(db), blocks(db)

    def model_for(self, prov: str) -> str:
        """The model of `prov` for this purpose (TASK-080): the first of its model list; with the 'same-provider
        backup model' option on, the first one that is not cooling down after repeated overloads (then the first
        model again once its cool-down ends)."""
        models = self.s.text_models(self.purpose, prov)
        if not models:
            return ""
        db = self._ctx.db
        if len(models) == 1 or not OV.fallback_enabled(db, self.s):
            return models[0]
        now = self._now(prov)
        states, unav = OV.all_states(db), unavailable(db)
        for m in models:
            st = states.get(f"{prov}|{m}") or {}
            if (st.get("cool_until") or 0) > now or f"{prov}|{m}" in unav:
                continue
            return m
        return min(models, key=lambda m: (states.get(f"{prov}|{m}") or {}).get("cool_until") or 0)

    def _current(self) -> tuple[str, str]:
        """(provider, model) the next call would most likely use (sizing helpers, display); ("", "") = no
        connection in the stage's route."""
        if not self.chain:
            return "", ""
        toggles, unav, blk = self._state()
        for prov in self.chain:
            model = self.model_for(prov)
            if self._why_not(prov, model, toggles=toggles, unav=unav, blk=blk, check_worker=False) is None:
                return prov, model
        prov = self.chain[0]
        return prov, self.model_for(prov)

    def candidates(self) -> list[dict]:
        """Every provider of the list with its model and why it would be skipped now (settings / worker screens)."""
        toggles, unav, blk = self._state()
        out = []
        for prov in self.chain:
            model = self.model_for(prov)
            why = self._why_not(prov, model, toggles=toggles, unav=unav, blk=blk, check_worker=True)
            if why is None and not self.s.provider_key_configured(prov):   # display only (the call skips it too)
                why = {"provider": prov, "model": model, "code": "credential", "message": "API 키 없음"}
            if why is None and not model:
                why = {"provider": prov, "model": model, "code": "no_model", "message": "모델이 설정되지 않음"}
            out.append({"provider": prov, "model": model, "usable": why is None, "skip": why})
        return out

    # ---------------------------------------------------------------- calls
    def chat_json(self, **kw):
        """Route the call; inside a worker job (wait hook set) two kinds of failure are retried IN PLACE at a fixed
        interval without a limit (the job stays running; pause / cancel work during the wait):
          * an overload of every usable choice (503 / 529, TASK-080) – every TEXT_AI_OVERLOAD_RETRY_S;
          * a transient error (network error, ReadTimeout, 408, 5xx, unexpected status – TASK-084) – every
            `retry_after` of the error (TEXT_TRANSIENT_RETRY_S if set). The same call timing out
            TEXT_TIMEOUT_SPLIT_AFTER times in a row raises ResponseTimeout instead when the caller can split the
            unit (multi-unit S2 analysis / S1 / S4), so the halves need shorter answers.
        Without a wait hook (screen requests) or past TEXT_OVERLOAD_INPLACE_MAX_S (> 0) the error goes to the
        caller / the job as before."""
        waited = {"total": 0.0}
        timeouts = 0
        while True:
            try:
                return self._route(**kw)
            except B.ProviderOverloaded as o:
                if not self._overload_wait(o, waited):
                    raise
            except B.TransientError as t:
                timeouts = timeouts + 1 if TR.is_timeout(t) else 0
                if not self._transient_wait(t, kw, timeouts):
                    raise

    def _hook_of(self, prov: str):
        client = self._factory(prov)
        return client, (getattr(client, "wait_hook", None) if client is not None else None)

    def _hold(self, client, hook, scope: str, until: float, msg: str) -> None:
        """Wait until `until` asking the job hook every second (pause / cancel → Interrupted)."""
        now, sleep = getattr(client, "now", time.time), getattr(client, "sleep", time.sleep)
        if not hook("start", scope, until, msg):
            raise B.Interrupted("paused/cancelled by the user")
        try:
            while True:
                left = until - now()
                if left <= 0:
                    break
                sleep(min(1.0, left))
                if not hook("tick", scope, until, msg):
                    raise B.Interrupted(f"paused/cancelled by the user during a {scope} wait")
        finally:
            hook("end", scope, until, msg)

    def _overload_wait(self, o: B.ProviderOverloaded, waited: dict) -> bool:
        prov = o.provider if o.provider in self.chain else self.chain[0]
        client, hook = self._hook_of(prov)
        wait = max(0.5, float(o.retry_after_s or 1.0))
        cap = float(getattr(self.s, "text_overload_inplace_max_s", 0.0) or 0.0)   # 0 = no limit (product decision)
        if hook is None or (cap > 0 and waited["total"] + wait > cap):
            return False
        waited["total"] += wait
        now = getattr(client, "now", time.time)
        self._hold(client, hook, "overloaded", now() + wait, str(o))
        return True

    def _transient_wait(self, t: B.TransientError, kw: dict, timeouts: int) -> bool:
        """TASK-084: no attempt limit, fixed interval. False = no job around this call (screen request): the error
        goes to the caller as before."""
        prov = getattr(t, "provider", None)
        prov = prov if prov in self.chain else self.chain[0]
        model = getattr(t, "model", None) or self.model_for(prov)
        client, hook = self._hook_of(prov)
        if hook is None:
            return False
        now = getattr(client, "now", time.time)
        st = TR.record(self._ctx.db, self._ctx.log, self.s, prov, model, now(), t, stage_id=kw.get("stage"),
                       purpose=self.purpose, book_id=kw.get("book_id"), unit_id=kw.get("unit_id"),
                       call_timeouts=timeouts)
        n = TR.split_after(self.s)
        if TR.is_timeout(t) and n > 0 and timeouts >= n and TR.splittable(kw):
            self._ctx.log.app("text_timeout_split", provider=prov, model=model, stage_id=kw.get("stage"),
                              purpose=kw.get("purpose"), book_id=kw.get("book_id"), unit_id=kw.get("unit_id"),
                              n_units=kw.get("n_units"), timeouts=timeouts, level="WARNING",
                              message=f"no answer in time {timeouts} times in a row – the unit "
                                      f"({kw.get('n_units')} parts) is split in halves (shorter answers)")
            raise B.ResponseTimeout(f"{TR.LABEL.get(prov, prov)} gave no answer in time {timeouts} times in a row "
                                    f"({t}) – split the unit", timeouts=timeouts) from None
        self._hold(client, hook, "transient", now() + float(st["wait_s"]), TR.status_text(prov, model, st, now()))
        return True

    def _route(self, **kw):
        chain = self.chain
        if not chain:
            raise no_connection(self.purpose)
        toggles, unav, blk = self._state()
        skipped: list[dict] = []
        errors: list[tuple[dict, BaseException]] = []
        tried = 0
        for i, prov in enumerate(chain):
            model = self.model_for(prov)
            first = (self.s.text_models(self.purpose, prov) or [model])[0]
            if model != first:
                self._ctx.log.app("text_model_fallback", purpose=self.purpose, provider=prov, model=model,
                                  primary=first, stage_id=kw.get("stage"), unit_id=kw.get("unit_id"),
                                  message=f"{prov} {first} 혼잡이 계속되어 예비 모델 {model}로 보냄(같은 업체)")
            why = self._why_not(prov, model, toggles=toggles, unav=unav, blk=blk,
                                check_worker=i < len(chain) - 1)
            if why is not None:
                skipped.append(why)
                continue
            tried += 1
            client = self._factory(prov)
            try:
                data, info = client.chat_json(**{**kw, "model": model})
            except B.QuotaExceeded as q:          # daily / long wait (per-minute waits were paced in place)
                until = self._now(prov) + float(q.retry_after_s or 60.0)
                if len(chain) > 1:
                    block(self._ctx.db, prov, model, until, q.scope, str(q))
                errors.append(({"provider": prov, "model": model, "code": "quota", "until": until, "scope": q.scope,
                                "message": str(q)[:300]}, q))
                continue
            except B.ProviderOverloaded as e:
                errors.append(({"provider": prov, "model": model, "code": "overloaded", "message": str(e)[:300],
                                "until": self._now(prov) + float(e.retry_after_s or 30.0)}, e))
                continue
            except (B.CredentialMissing, B.CredentialInvalid) as e:
                errors.append(({"provider": prov, "model": model, "code": "credential", "message": str(e)[:300]}, e))
                continue
            except B.PermanentError as e:
                if e.code == "model_not_found":
                    mark_unavailable(self._ctx.db, self._ctx.log, prov, model, str(e))
                    errors.append(({"provider": prov, "model": model, "code": "model_unavailable",
                                    "message": str(e)[:300]}, e))
                    continue
                if e.code == "model_not_configured":
                    errors.append(({"provider": prov, "model": model, "code": "no_model", "message": str(e)[:300]}, e))
                    continue
                raise
            except B.TransientError as e:      # TASK-084: tell chat_json which provider/model to wait for
                if not isinstance(e, B.ProviderOverloaded):
                    e.provider, e.model = prov, model
                raise
            except B.ResourceUnavailable as e:
                if e.code in SKIP_CODES:
                    errors.append(({"provider": prov, "model": model, "code": "no_worker" if e.code ==
                                    "llm_worker_missing" else "user_disabled", "message": str(e)[:300]}, e))
                    continue
                raise
            info = {**(info or {}), "provider": prov, "model": model}
            if (skipped or errors) or (self.last_route and self.last_route[0] != prov):
                self._ctx.log.app("text_ai_routed", purpose=self.purpose, provider=prov, model=model,
                                  stage_id=kw.get("stage"), book_id=kw.get("book_id"), unit_id=kw.get("unit_id"),
                                  skipped=[{k: v for k, v in s.items() if k in ("provider", "model", "code")}
                                           for s in skipped + [e for e, _ in errors]],
                                  message=f"{self.purpose} call sent to {prov} ({model})")
            self.last_route = (prov, model)
            self.last_skipped = skipped + [e for e, _ in errors]
            return data, info
        raise self._nothing_left(chain, skipped, errors, tried)

    def _nothing_left(self, chain, skipped: list[dict], errors: list, tried: int) -> BaseException:
        if len(chain) == 1 and errors:            # a single provider behaves exactly as before TASK-079
            return errors[0][1]
        reasons = skipped + [e for e, _ in errors]
        self.last_skipped = reasons
        txt = " · ".join(f"{r['provider']}({r.get('model') or '-'}): {REASON_KO.get(r['code'], r['code'])}"
                         for r in reasons)
        if reasons and all(r["code"] == "user_disabled" for r in reasons):
            return B.ResourceUnavailable(f"켜진 텍스트 AI 워커가 없습니다 – {txt}. 워커 화면에서 하나 이상을 [사용 중]으로 "
                                         "켜면 자동으로 이어 갑니다.", retry_after_s=60, code="no_enabled_worker")
        over = [(r, e) for r, e in errors if r["code"] == "overloaded"]
        over_skip = [r for r in skipped if r["code"] == "overloaded"]
        if (over or over_skip) and all(r["code"] in ("overloaded", "quota", "user_disabled", "credential",
                                                     "model_unavailable", "no_model") for r in reasons):
            # every usable choice is overloaded: wait for the one that comes back first (never a job failure)
            cand = [(r.get("until") or 0, e) for r, e in over] + \
                   [(r.get("until") or 0, None) for r in over_skip]
            until, exc = min(cand, key=lambda x: x[0])
            first = min([r for r, _ in over] + over_skip, key=lambda r: r.get("until") or 0)
            wait = max(0.5, until - self._now(first["provider"]))
            return B.ProviderOverloaded(exc and str(exc) or first.get("message") or f"텍스트 AI 업체 혼잡 – {txt}", wait,
                                        provider=first["provider"], model=first.get("model"),
                                        streak=getattr(exc, "streak", 0), sent=getattr(exc, "sent", False))
        quota = [r for r in reasons if r["code"] == "quota"]
        if quota and all(r["code"] in ("quota", "user_disabled", "credential", "model_unavailable", "no_model")
                         for r in reasons):
            first = min(quota, key=lambda r: r.get("until") or 0)
            now = self._now(first["provider"])
            wait = max(1.0, (first.get("until") or now + 60) - now)
            q = B.QuotaExceeded(f"모든 텍스트 AI 업체가 한도 대기 중 – {txt}", wait, scope=first.get("scope"))
            return q
        creds = [e for r, e in errors if r["code"] == "credential"]
        if creds and len(creds) == len(reasons):
            return creds[0]
        waits = [r["until"] - self._now(r["provider"]) for r in reasons if r.get("until")]
        return B.ResourceUnavailable(f"쓸 수 있는 텍스트 AI 업체가 없습니다 – {txt}. 업체를 켜거나 모델을 바꾸면(설정 화면) "
                                     "자동으로 이어 갑니다.", retry_after_s=max(30.0, min(waits)) if waits else 120,
                                     code="no_text_provider")
