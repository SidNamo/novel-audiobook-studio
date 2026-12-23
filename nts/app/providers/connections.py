"""Text-AI provider connections (TASK-091, opencode-style "provider connect"): several accounts of any kind.

A connection = one account at one provider: id (lower-case letters/digits/'-', never changes), kind (nvidia | groq |
cloudflare | openai = any OpenAI-compatible endpoint such as OpenRouter), display name, API key (+ Cloudflare account
id), base URL, limits, per-model options. The connection id is what the usage ledger, local limits, overload / block
/ unusable marks, worker switches (`llm:<id>`) and the LLM task queue are keyed by – so two NVIDIA accounts are
counted, paced and switched separately.

The DB is the only source of connections, models and routes (TASK-092, product decision 2026-12-23): nothing about
text AI is read from .env any more. Connections that TASK-091 imported from .env (first start after DB v24) keep
the provider name as id (`groq`, `cloudflare`, `nvidia`, origin 'env') and work like any other; a new installation
starts with no connection. Keys are stored encrypted (app/secret_store.py) and never leave the server except
masked. A value a connection does not set comes from the built-in default of its kind (`KIND_DEFAULTS`).

`ConnSettings` is the settings object a connection's client sees: the base Settings plus that kind's attributes
(`nvidia_api_key`, `nvidia_rpm_limit`, …) answered from the connection, read again every ~2 s so a screen change
applies to the next call in every process without a restart.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from app import secret_store as SS
from app.storage.db import jdump, jload, utcnow

KINDS = ("nvidia", "groq", "cloudflare", "openai")
LEGACY = ("groq", "cloudflare", "nvidia")          # kinds TASK-091 imported from .env (id = kind name)
KIND_LABEL = {"nvidia": "NVIDIA", "groq": "Groq", "cloudflare": "Cloudflare", "openai": "OpenAI 호환"}
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
TTL_S = 2.0
IMPORTED_KEY = "text_connections_imported"        # TASK-091 import record (kept in old DBs, never written again)

# generic field → Settings attribute, per kind (the OpenAI-compatible client is the NVIDIA adapter: same attributes)
_NV = {"api_key": "nvidia_api_key", "base_url": "nvidia_base_url", "rpm_limit": "nvidia_rpm_limit",
       "tpm_limit": "nvidia_tpm_limit", "daily_request_limit": "nvidia_daily_request_limit",
       "max_request_tokens": "nvidia_max_request_tokens", "pace_max_wait_s": "nvidia_pace_max_wait_s",
       "timeout_s": "nvidia_timeout_s", "json_mode": "nvidia_json_mode", "thinking": "nvidia_thinking",
       "reasoning_reserve_tokens": "nvidia_reasoning_reserve_tokens"}
FIELD_ATTR = {
    "nvidia": _NV,
    "openai": _NV,
    "groq": {"api_key": "groq_api_key", "base_url": "groq_base_url", "rpm_limit": "groq_rpm_limit",
             "tpm_limit": "groq_tpm_limit", "max_request_tokens": "groq_max_request_tokens",
             "pace_max_wait_s": "groq_pace_max_wait_s", "timeout_s": "groq_timeout_s",
             "reasoning_effort": "groq_reasoning_effort"},
    "cloudflare": {"api_key": "cloudflare_api_token", "account_id": "cloudflare_account_id", "base_url": "cf_base_url",
                   "rpm_limit": "cf_rpm_limit", "tpm_limit": "cf_tpm_limit",
                   "max_request_tokens": "cf_max_request_tokens", "pace_max_wait_s": "cf_pace_max_wait_s",
                   "timeout_s": "cf_timeout_s", "json_mode": "cf_json_mode", "api_style": "cf_api_style",
                   "reasoning_effort": "cf_reasoning_effort", "daily_neuron_budget": "cf_daily_neuron_budget"},
}
KEY_FLAG = {"nvidia": "nvidia_key_configured", "openai": "nvidia_key_configured", "groq": "groq_key_configured",
            "cloudflare": "cf_key_configured"}
OPENAI_DEFAULTS = {"base_url": "https://openrouter.ai/api/v1", "rpm_limit": 0, "tpm_limit": 0, "daily_request_limit": 0,
                   "max_request_tokens": 32000, "pace_max_wait_s": 90.0, "timeout_s": 120.0, "json_mode": "auto",
                   "thinking": "auto", "reasoning_reserve_tokens": 0}
# Built-in default of every field per kind (TASK-092: these were the .env defaults; .env is no longer read). A
# connection's own value (screen / TASK-091 import) wins.
KIND_DEFAULTS = {
    "groq": {"base_url": "https://api.groq.com/openai/v1", "timeout_s": 120.0, "rpm_limit": 0, "tpm_limit": 0,
             "max_request_tokens": 7000, "reasoning_effort": "low", "pace_max_wait_s": 90.0},
    "cloudflare": {"base_url": "https://api.cloudflare.com/client/v4", "api_style": "auto", "json_mode": "auto",
                   "timeout_s": 120.0, "rpm_limit": 0, "tpm_limit": 0, "max_request_tokens": 12000,
                   "reasoning_effort": "low", "pace_max_wait_s": 90.0, "daily_neuron_budget": 0.0},
    "nvidia": {"base_url": "https://integrate.api.nvidia.com/v1", "timeout_s": 180.0, "rpm_limit": 35,
               "daily_request_limit": 9000, "tpm_limit": 0, "max_request_tokens": 32000, "json_mode": "auto",
               "pace_max_wait_s": 90.0, "thinking": "auto", "reasoning_reserve_tokens": 8000},
    "openai": OPENAI_DEFAULTS,
}
# every kind attribute a client may read → its value when the connection is unknown / does not apply
_ATTR_DEFAULT: dict = {}
for _k in ("openai", "cloudflare", "groq", "nvidia"):     # nvidia last: the shared nvidia_* attributes keep its defaults
    for _f, _a in FIELD_ATTR[_k].items():
        _ATTR_DEFAULT[_a] = "" if _f in ("api_key", "account_id") else KIND_DEFAULTS[_k].get(_f)
for _a in KEY_FLAG.values():
    _ATTR_DEFAULT[_a] = False
KIND_ATTRS = frozenset(_ATTR_DEFAULT)

# editable fields: type and allowed values. Connection level = default of every model of the connection.
FIELD_SPEC = {
    "rpm_limit": ("int", 0, 100000), "tpm_limit": ("int", 0, 100_000_000),
    "daily_request_limit": ("int", 0, 10_000_000), "max_request_tokens": ("int", 1500, 2_000_000),
    "pace_max_wait_s": ("float", 0, 3600), "timeout_s": ("float", 5, 3600),
    "daily_neuron_budget": ("float", 0, 1e9),
    "json_mode": ("choice", ("auto", "on", "off")), "thinking": ("choice", ("auto", "off")),
    "reasoning_effort": ("choice", ("low", "medium", "high", "off")),
    "api_style": ("choice", ("auto", "chat", "responses")),
    "reasoning_reserve_tokens": ("int", 0, 200000), "max_output_tokens": ("int", 0, 1_000_000),
}
LIMIT_FIELDS = ("rpm_limit", "tpm_limit", "daily_request_limit", "max_request_tokens", "pace_max_wait_s",
                "daily_neuron_budget")
MODEL_FIELDS = ("max_output_tokens", "thinking", "reasoning_effort", "reasoning_reserve_tokens", "timeout_s",
                "json_mode", "api_style")
FIELD_KO = {"rpm_limit": "분당 요청(RPM, 0=제한 없음)", "tpm_limit": "분당 토큰(TPM, 0=제한 없음)",
            "daily_request_limit": "일일 요청(24시간, 0=앱이 세지 않음)", "max_request_tokens": "요청당 최대 토큰(입력+출력)",
            "pace_max_wait_s": "분당 한도 제자리 대기 상한(초)", "daily_neuron_budget": "일일 neuron 예산(0=없음)",
            "timeout_s": "시간 초과(초)", "json_mode": "JSON 모드", "thinking": "추론(thinking)",
            "reasoning_effort": "추론 강도", "api_style": "API 방식", "reasoning_reserve_tokens": "추론 예비 토큰",
            "max_output_tokens": "최대 출력 토큰(0=단계 기본값)"}


def kind_fields(kind: str) -> list[str]:
    """Fields that mean something for this kind (screen form)."""
    attrs = FIELD_ATTR.get(kind, {})
    return [f for f in FIELD_SPEC if f in attrs or f == "max_output_tokens"]


def validate_field(name: str, value):
    spec = FIELD_SPEC.get(name)
    if spec is None:
        raise ValueError(f"알 수 없는 설정 {name}")
    if value is None or value == "":
        return None
    if spec[0] == "choice":
        v = str(value).strip().lower()
        if v not in spec[1]:
            raise ValueError(f"{FIELD_KO.get(name, name)}: {' | '.join(spec[1])} 중 하나")
        return v
    try:
        v = int(value) if spec[0] == "int" else float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{FIELD_KO.get(name, name)}: 숫자를 넣으세요") from None
    if not (spec[1] <= v <= spec[2]):
        raise ValueError(f"{FIELD_KO.get(name, name)}: {spec[1]}~{spec[2]}")
    return v


# ------------------------------------------------------------------ the connection object
@dataclass
class Conn:
    id: str
    kind: str
    name: str
    origin: str = "ui"                  # env (imported from .env by TASK-091) | ui (added on the screen)
    base_url: str | None = None         # None = kind default (built-in)
    key_env: str | None = None
    secret_enc: str | None = None
    key_hint: str | None = None
    account_hint: str | None = None
    overrides: dict = field(default_factory=dict)
    deleted: bool = False
    created_at: str | None = None
    updated_at: str | None = None
    models: list = field(default_factory=list)      # [{"model", "options", "ordinal"}]
    _secret: dict | None = None
    _secret_read: bool = False

    def secret(self, settings) -> dict:
        if not self._secret_read:
            self._secret = SS.decrypt(settings, self.secret_enc) if self.secret_enc else None
            self._secret_read = True
        return self._secret or {}

    def secret_unreadable(self, settings) -> bool:
        return bool(self.secret_enc) and not self.secret(settings)

    def api_key(self, base) -> str:
        return self.secret(base).get("api_key") or ""

    def account_id(self, base) -> str:
        return (self.secret(base).get("account_id") or "") if self.kind == "cloudflare" else ""

    def key_configured(self, base) -> bool:
        k = self.api_key(base).strip()
        return bool(k and self.account_id(base).strip()) if self.kind == "cloudflare" else bool(k)

    def value(self, fld: str, base):
        """Effective connection-level value of a generic field."""
        if fld == "api_key":
            return self.api_key(base)
        if fld == "account_id":
            return self.account_id(base)
        if fld == "base_url" and self.base_url:
            return self.base_url
        if fld in self.overrides and self.overrides[fld] is not None:
            return self.overrides[fld]
        return KIND_DEFAULTS.get(self.kind, {}).get(fld)

    def model_options(self, model: str) -> dict:
        for m in self.models:
            if m["model"] == model:
                return m.get("options") or {}
        return {}

    def label(self) -> str:
        return self.name or f"{KIND_LABEL.get(self.kind, self.kind)}"


_MISSING = object()


class ConnSettings:
    """Settings seen by one connection's client (see module doc). A kind attribute (`nvidia_rpm_limit`, …) is
    answered from the connection (unknown / deleted connection: the built-in default, no key); any other attribute
    comes from the base Settings, and setting one sets it on the base. Kind attributes cannot be set – change the
    connection (`update`) instead."""

    def __init__(self, base, db, conn_id: str, kind: str | None = None):
        object.__setattr__(self, "_base", base)
        object.__setattr__(self, "_db", db)
        object.__setattr__(self, "conn_id", conn_id)
        object.__setattr__(self, "_kind", kind)
        object.__setattr__(self, "_c", None)
        object.__setattr__(self, "_t", 0.0)
        object.__setattr__(self, "_g", -1)

    def conn(self) -> Conn | None:
        if self._db is None:
            return None
        now = time.monotonic()
        if self._c is None or now - self._t > TTL_S or _gen.get(id(self._db), 0) != self._g:
            object.__setattr__(self, "_c", get(self._db, self._base, self.conn_id, include_deleted=True))
            object.__setattr__(self, "_t", now)
            object.__setattr__(self, "_g", _gen.get(id(self._db), 0))
        return self._c

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        if name not in KIND_ATTRS:
            return getattr(self._base, name)
        c = self.conn()
        if c is not None and not c.deleted:
            if name == KEY_FLAG.get(c.kind):
                return c.key_configured(self._base)
            fld = _ATTR_FIELD.get(c.kind, {}).get(name)
            if fld is not None:
                v = c.value(fld, self._base)
                if v is not None:
                    return v
        kind = c.kind if c is not None else (self._kind or kind_of(self._db, self.conn_id))
        fld = _ATTR_FIELD.get(kind, {}).get(name)
        if fld is not None and fld not in ("api_key", "account_id") and KIND_DEFAULTS.get(kind, {}).get(fld) is not None:
            return KIND_DEFAULTS[kind][fld]
        return _ATTR_DEFAULT[name]

    def __setattr__(self, name, value):
        if name in KIND_ATTRS:
            raise AttributeError(f"{name}: a text-AI connection setting – change the connection in the DB "
                                 "(connections.update) instead")
        setattr(self._base, name, value)

    def model_opt(self, model: str | None, fld: str):
        """Per-model option (None = not set → the connection / kind value)."""
        c = self.conn()
        if c is None or not model:
            return None
        v = c.model_options(model).get(fld)
        return v if v not in (None, "") else None


_ATTR_FIELD = {k: {a: f for f, a in m.items()} for k, m in FIELD_ATTR.items()}


# ------------------------------------------------------------------ reading
_cache: dict[int, tuple[float, int, dict]] = {}
_gen: dict[int, int] = {}


def _bump(db) -> None:
    _gen[id(db)] = _gen.get(id(db), 0) + 1
    _cache.pop(id(db), None)


def _has_table(db) -> bool:
    try:
        return bool(db.scalar("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='text_connections'"))
    except Exception:  # noqa: BLE001
        return False


def _load(db) -> dict[str, Conn]:
    now = time.monotonic()
    hit = _cache.get(id(db))
    if hit and now - hit[0] <= TTL_S and hit[1] == _gen.get(id(db), 0):
        return hit[2]
    out: dict[str, Conn] = {}
    if _has_table(db):
        try:
            rows = db.all("SELECT * FROM text_connections ORDER BY ordinal, created_at")
            mrows = db.all("SELECT * FROM text_conn_models ORDER BY conn_id, ordinal, created_at")
        except Exception:  # noqa: BLE001 – a busy / closed DB: no connection this time
            rows, mrows = [], []
        models: dict[str, list] = {}
        for m in mrows:
            models.setdefault(m["conn_id"], []).append({"model": m["model"], "options": jload(m["options"], {}) or {},
                                                       "ordinal": m["ordinal"]})
        for r in rows:
            out[r["id"]] = Conn(id=r["id"], kind=r["kind"], name=r["name"], origin=r["origin"],
                                base_url=r["base_url"] or None, key_env=r["key_env"], secret_enc=r["secret_enc"],
                                key_hint=r["key_hint"], account_hint=r["account_hint"],
                                overrides=jload(r["overrides"], {}) or {}, deleted=bool(r["deleted"]),
                                created_at=r["created_at"], updated_at=r["updated_at"], models=models.get(r["id"], []))
    _cache[id(db)] = (now, _gen.get(id(db), 0), out)
    return out


def all_connections(db, settings=None, include_deleted: bool = False) -> list[Conn]:
    return [c for c in _load(db).values() if include_deleted or not c.deleted]


def get(db, settings, conn_id: str, include_deleted: bool = False) -> Conn | None:
    c = _load(db).get(conn_id) if (db is not None and conn_id) else None
    if c is None or (c.deleted and not include_deleted):
        return None
    return c


def kind_of(db, conn_id: str | None) -> str | None:
    """Kind of a connection id; ids of deleted / unknown connections fall back to the id's prefix."""
    if not conn_id:
        return conn_id
    if db is not None:
        c = _load(db).get(conn_id)
        if c is not None:
            return c.kind
    head = conn_id.split("-")[0]
    return head if head in KINDS else conn_id


def label_of(db, conn_id: str | None) -> str:
    if not conn_id:
        return "-"
    c = _load(db).get(conn_id) if db is not None else None
    return c.label() if c is not None else KIND_LABEL.get(conn_id, conn_id)


def secret_values(db, settings) -> list[str]:
    out = []
    for c in all_connections(db, settings, include_deleted=True):
        sec = c.secret(settings) if c.secret_enc else {}
        out += [v for v in (sec.get("api_key"), sec.get("account_id")) if v]
    return out


# ------------------------------------------------------------------ writing (settings screen)
def _clean_id(kind: str, want: str | None, db) -> str:
    if want:
        cid = want.strip().lower()
        if not ID_RE.match(cid):
            raise ValueError("연결 ID는 영문 소문자·숫자·'-'만(첫 글자는 영문/숫자, 40자까지)")
        if db.one("SELECT 1 FROM text_connections WHERE id=? AND deleted=0", (cid,)):
            raise ValueError(f"이미 있는 연결 ID입니다: {cid}")
        if cid in KINDS and cid != kind:
            raise ValueError(f"연결 ID '{cid}'는 {KIND_LABEL[cid]} 연결에만 쓸 수 있습니다")
        return cid
    n = 1 if kind == "openai" else 2
    while True:
        cid = f"{kind}-{n}"
        if not db.one("SELECT 1 FROM text_connections WHERE id=?", (cid,)):
            return cid
        n += 1


def _clean_overrides(kind: str, data: dict | None) -> dict:
    out = {}
    allowed = set(kind_fields(kind))
    for k, v in (data or {}).items():
        if k not in allowed or k == "max_output_tokens":
            continue
        v = validate_field(k, v)
        if v is not None:
            out[k] = v
    return out


def _clean_url(url: str | None) -> str | None:
    u = (url or "").strip().rstrip("/")
    if not u:
        return None
    if not re.match(r"^https?://[^\s/]+", u) or len(u) > 300:
        raise ValueError("base URL은 http(s)://로 시작하는 주소")
    return u


def create(db, settings, log, *, kind: str, name: str = "", conn_id: str | None = None, api_key: str = "",
           account_id: str = "", base_url: str | None = None, limits: dict | None = None,
           enabled: bool = True) -> Conn:
    if kind not in KINDS:
        raise ValueError(f"종류는 {' | '.join(KINDS)} 중 하나")
    api_key, account_id = (api_key or "").strip(), (account_id or "").strip()
    if not api_key:
        raise ValueError("API 키를 넣으세요")
    if kind == "cloudflare" and not account_id:
        raise ValueError("Cloudflare는 계정 ID가 필요합니다")
    url = _clean_url(base_url)
    if kind == "openai" and not url:
        url = OPENAI_DEFAULTS["base_url"]
    ov = _clean_overrides(kind, limits)
    now = utcnow()
    with db.tx():
        cid = _clean_id(kind, conn_id, db)
        # a connection deleted before TASK-092 left a 'deleted' row: the same id starts again (its usage history,
        # kept by id, continues)
        db.execute("DELETE FROM text_conn_models WHERE conn_id=? AND conn_id IN "
                   "(SELECT id FROM text_connections WHERE deleted=1)", (cid,))
        db.execute("DELETE FROM text_connections WHERE id=? AND deleted=1", (cid,))
        sec = {"api_key": api_key, **({"account_id": account_id} if account_id else {})}
        ordn = int(db.scalar("SELECT IFNULL(MAX(ordinal),0)+1 FROM text_connections") or 1)
        db.insert("text_connections", {
            "id": cid, "kind": kind, "name": (name or "").strip()[:80] or f"{KIND_LABEL[kind]} ({cid})",
            "origin": "ui", "base_url": url, "key_env": None, "secret_enc": SS.encrypt(settings, sec),
            "key_hint": SS.mask(api_key), "account_hint": SS.mask(account_id), "overrides": jdump(ov),
            "ordinal": ordn, "deleted": 0, "created_at": now, "updated_at": now})
    _bump(db)
    _remember_secret(log, api_key, account_id)
    if not enabled:
        from app import worker_toggles as WT
        WT.set_enabled(_ctx(db, settings, log), WT.llm_key(cid), False, actor="user")
    if log is not None:
        log.app("text_connection_added", conn=cid, kind=kind, message=f"text-AI connection {cid} ({kind}) added")
    return get(db, settings, cid)


def update(db, settings, log, conn_id: str, *, name: str | None = None, api_key: str | None = None,
           account_id: str | None = None, base_url: str | None = None, limits: dict | None = None) -> Conn:
    c = get(db, settings, conn_id, include_deleted=True)
    if c is None or c.deleted:
        raise KeyError(conn_id)
    vals: dict = {"updated_at": utcnow()}
    if name is not None:
        vals["name"] = name.strip()[:80] or c.label()
    if base_url is not None:
        vals["base_url"] = _clean_url(base_url)
    if limits is not None:
        ov = dict(c.overrides)
        for k, v in limits.items():
            if k not in kind_fields(c.kind) or k == "max_output_tokens":
                continue
            v = validate_field(k, v)
            if v is None:
                ov.pop(k, None)           # empty = back to the kind default
            else:
                ov[k] = v
        vals["overrides"] = jdump(ov)
    sec = dict(c.secret(settings)) if c.secret_enc else {}
    changed_secret = False
    if api_key is not None and api_key.strip():
        sec["api_key"], changed_secret = api_key.strip(), True
    if account_id is not None and account_id.strip() and c.kind == "cloudflare":
        sec["account_id"], changed_secret = account_id.strip(), True
    if changed_secret:
        if c.kind == "cloudflare" and not (sec.get("api_key") and sec.get("account_id")):
            raise ValueError("Cloudflare는 API 토큰과 계정 ID가 모두 필요합니다 – 없는 쪽도 넣으세요")
        vals["secret_enc"] = SS.encrypt(settings, sec)
        vals["key_hint"] = SS.mask(sec.get("api_key"))
        if c.kind == "cloudflare":
            vals["account_hint"] = SS.mask(sec.get("account_id"))
    with db.tx():
        db.update("text_connections", {"id": conn_id}, vals)
    _bump(db)
    _remember_secret(log, sec.get("api_key"), sec.get("account_id"))
    if log is not None:
        log.app("text_connection_changed", conn=conn_id, fields=sorted(k for k in vals if k not in ("updated_at",
                                                                                                    "secret_enc")),
                key_changed=changed_secret, message=f"text-AI connection {conn_id} changed (next call)")
    return get(db, settings, conn_id)


def delete(db, settings, log, conn_id: str) -> dict:
    """The connection and its models are removed (TASK-092: imported ones too – nothing re-imports them). Routes that
    used it lose those entries (a stage left without any waits as '연결 없음'). The usage ledger stays."""
    c = get(db, settings, conn_id, include_deleted=True)
    if c is None or c.deleted:
        raise KeyError(conn_id)
    from app.providers import routes as RT
    left = RT.drop_connection(db, conn_id)
    with db.tx():
        db.execute("DELETE FROM text_conn_models WHERE conn_id=?", (conn_id,))
        db.execute("DELETE FROM text_connections WHERE id=?", (conn_id,))
    _bump(db)
    if log is not None:
        log.app("text_connection_deleted", conn=conn_id, routes_changed=left,
                message=f"text-AI connection {conn_id} deleted (usage history kept)")
    return {"deleted": conn_id, "routes_changed": left}


# ------------------------------------------------------------------ models of a connection
def _clean_model_id(model: str) -> str:
    m = (model or "").strip()
    if not m or len(m) > 200 or any(ch.isspace() for ch in m) or "," in m:
        raise ValueError("모델 ID 형식이 올바르지 않습니다(공백·쉼표 없이)")
    return m


def _clean_model_options(kind: str, options: dict | None, base: dict | None = None) -> dict:
    out = dict(base or {})
    allowed = set(kind_fields(kind)) & set(MODEL_FIELDS)
    for k, v in (options or {}).items():
        if k not in allowed:
            continue
        v = validate_field(k, v)
        if v is None:
            out.pop(k, None)
        else:
            out[k] = v
    return out


def add_model(db, settings, log, conn_id: str, model: str, options: dict | None = None) -> Conn:
    c = get(db, settings, conn_id)
    if c is None:
        raise KeyError(conn_id)
    m = _clean_model_id(model)
    opts = _clean_model_options(c.kind, options)
    now = utcnow()
    with db.tx():
        if db.one("SELECT 1 FROM text_conn_models WHERE conn_id=? AND model=?", (conn_id, m)):
            db.update("text_conn_models", {"conn_id": conn_id, "model": m}, {"options": jdump(opts), "updated_at": now})
        else:
            ordn = int(db.scalar("SELECT IFNULL(MAX(ordinal),-1)+1 FROM text_conn_models WHERE conn_id=?",
                                 (conn_id,)) or 0)
            db.insert("text_conn_models", {"conn_id": conn_id, "model": m, "options": jdump(opts), "ordinal": ordn,
                                           "created_at": now, "updated_at": now})
    _bump(db)
    if log is not None:
        log.app("text_model_registered", conn=conn_id, model=m, options=opts,
                message=f"model {m} registered on {conn_id}")
    return get(db, settings, conn_id)


def update_model(db, settings, log, conn_id: str, model: str, options: dict) -> Conn:
    c = get(db, settings, conn_id)
    if c is None or not any(x["model"] == model for x in c.models):
        raise KeyError(f"{conn_id}/{model}")
    opts = _clean_model_options(c.kind, options, c.model_options(model))
    with db.tx():
        db.update("text_conn_models", {"conn_id": conn_id, "model": model}, {"options": jdump(opts),
                                                                             "updated_at": utcnow()})
    _bump(db)
    if log is not None:
        log.app("text_model_options_changed", conn=conn_id, model=model, options=opts,
                message=f"options of {conn_id}/{model} changed (next call)")
    return get(db, settings, conn_id)


def remove_model(db, settings, log, conn_id: str, model: str) -> dict:
    from app.providers import routes as RT
    left = RT.drop_connection(db, conn_id, model=model)
    with db.tx():
        n = db.execute("DELETE FROM text_conn_models WHERE conn_id=? AND model=?", (conn_id, model)).rowcount
    _bump(db)
    if not n:
        raise KeyError(f"{conn_id}/{model}")
    if log is not None:
        log.app("text_model_removed", conn=conn_id, model=model, routes_changed=left,
                message=f"model {model} removed from {conn_id}")
    return {"removed": model, "routes_changed": left}


# ------------------------------------------------------------------ helpers
def _remember_secret(log, *values) -> None:
    add = getattr(log, "add_secret", None)
    if add is None:
        return
    for v in values:
        if v:
            add(v)


def _ctx(db, settings, log):
    from types import SimpleNamespace
    return SimpleNamespace(db=db, settings=settings, log=log)


def public(c: Conn, settings, db=None) -> dict:
    """What the screen / API may see of a connection: never a key, only its mask."""
    base = settings
    key = c.api_key(base)
    return {"id": c.id, "kind": c.kind, "kind_label": KIND_LABEL.get(c.kind, c.kind), "name": c.label(),
            "deleted": c.deleted,
            "key_configured": c.key_configured(base), "key_hint": SS.mask(key) if key else None,
            "key_unreadable": c.secret_unreadable(base),
            "account_hint": SS.mask(c.account_id(base)) if c.kind == "cloudflare" else None,
            # TASK-092: no source fields (origin / key_source / base_url_source) – the DB is the only source;
            # base_url_custom = the connection's own base URL (None = the kind default), for the edit form
            "base_url": c.value("base_url", base), "base_url_custom": c.base_url or None,
            "settings": {f: c.value(f, base) for f in kind_fields(c.kind) if f != "max_output_tokens"},
            "overrides": dict(c.overrides),
            "models": [{"model": m["model"], "options": m.get("options") or {}} for m in c.models],
            "created_at": c.created_at, "updated_at": c.updated_at}


def kind_defaults(settings) -> dict:
    """Built-in base URL / limits per kind for the 'add connection' form."""
    out = {}
    for k in KINDS:
        c = Conn(id=f"{k}-x", kind=k, name="", origin="ui")
        vals = {f: c.value(f, settings) for f in kind_fields(k) if f != "max_output_tokens"}
        out[k] = {"label": KIND_LABEL[k], "base_url": c.value("base_url", settings), "settings": vals,
                  "fields": [f for f in kind_fields(k)], "needs_account_id": k == "cloudflare",
                  "model_fields": [f for f in MODEL_FIELDS if f in kind_fields(k)]}
    return {"kinds": out, "field_ko": FIELD_KO, "limit_fields": list(LIMIT_FIELDS),
            "choices": {k: list(v[1]) for k, v in FIELD_SPEC.items() if v[0] == "choice"}}
