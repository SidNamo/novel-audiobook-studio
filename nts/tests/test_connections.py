"""Text-AI provider connections (TASK-091 step 2, TASK-092): the DB is the only source (a new install starts with no
connection, .env is ignored, an install TASK-091 already imported keeps working, an empty route waits as '연결 없음'),
encrypted keys, several accounts of one kind counted separately, per-connection settings view, per-model options,
the OpenAI-compatible kind, cache keys by kind. All against fake servers (tests/fakes_nvidia.py) – no real provider
call."""
from __future__ import annotations

import json
import os
import stat

import pytest

from app import secret_store as SS
from app.config import load_settings
from app.context import build_ctx
from app.providers import base as B
from app.providers import connections as C
from app.providers import routes as RT
from app.providers.text_ai import client_for, make_client
from tests.conftest import add_conn
from tests.fakes_nvidia import NV_KEY, NV_MODEL, NV_MODEL2, FakeNvidia

KEY_B = "nvapi-ACCOUNT-B-9876543210zyxwvuSECRET"


def _call(c, model=NV_MODEL, unit_id=None, **kw):
    return c.chat_json(stage="S2", purpose="analysis", model=model, book_id="b1", unit_id=unit_id, snapshot_id=None,
                       messages=[{"role": "system", "content": "You annotate a novel. Return JSON."},
                                 {"role": "user", "content": json.dumps({"character_registry": [], "segments": []})}],
                       max_tokens=2048, **kw)


@pytest.fixture
def fake_nv():
    f = FakeNvidia()
    f.keys.add(KEY_B)
    return f


def test_new_install_starts_with_no_connection_and_ignores_env(tmp_path, env, monkeypatch):
    """TASK-092 (product decision 2026-12-23): nothing about text AI is read from .env – a new installation starts with no
    connection even when .env still has text-AI keys / models / order / limits / WORKERS_DISABLED text names."""
    from app import worker_toggles as WT
    from app.config import set_settings, settings_warnings
    for k, v in {"GROQ_API_KEY": "gsk_env_only_key_0000000000", "NVIDIA_API_KEY": NV_KEY, "NVIDIA_RPM_LIMIT": "12",
                 "ANALYSIS_PROVIDER": "nvidia,groq", "NVIDIA_MODEL_ANALYSIS": NV_MODEL, "GROQ_MODEL_ANALYSIS": "m",
                 "CLOUDFLARE_API_TOKEN": "cf-env-token-000000", "WORKERS_DISABLED": "groq,llm:nvidia,alibaba"}.items():
        monkeypatch.setenv(k, v)
    s = load_settings(tmp_path / "data", dotenv=False)
    set_settings(s)
    c = build_ctx(s, service="test", echo=False)
    try:
        assert c.db.all("SELECT * FROM text_connections") == [] and c.db.get_state(C.IMPORTED_KEY) is None
        assert C.all_connections(c.db, s) == [] and s.known_text_connections() == []
        for p in ("preprocess", "analysis", "translation", "alignment"):
            assert s.text_providers(p) == () and s.text_provider(p) == "" and s.text_model(p) == ""
        assert not s.provider_key_configured("groq") and not s.provider_key_configured("nvidia")
        assert NV_KEY not in s.secret_values() and "gsk_env_only_key_0000000000" not in s.secret_values()
        assert not hasattr(s, "groq_api_key") and not hasattr(s, "analysis_providers")
        with pytest.raises(AttributeError):
            s.nvidia_api_key = NV_KEY                                       # text AI cannot be set outside the DB
        # WORKERS_DISABLED: only the TTS part is used
        assert s.workers_disabled == ("alibaba",)
        assert WT.enabled(c, WT.llm_key("groq")) and WT.enabled(c, WT.llm_key("nvidia"))
        assert not WT.enabled(c, WT.ALIBABA)
        # the screen / warnings say to add a connection
        w = " | ".join(settings_warnings(s))
        assert "텍스트 AI 연결 없음" in w and "공급자 연결" in w
        # a client of a connection that does not exist has no key (never the .env one) and fails as 'no key'
        cl = make_client("nvidia", s, c.db, c.log)
        assert cl.s.nvidia_api_key == "" and cl.rpm_limit == 35 and not cl.key_configured()
        with pytest.raises(B.CredentialMissing):
            _call(cl)
    finally:
        c.db.close()


def _imported_install(c, s):
    """The DB state TASK-091's first-start import left behind (keys encrypted, a non-default limit, models, routes by
    import, the text WORKERS_DISABLED item as a DB switch, the import record)."""
    from app.storage.db import jdump, utcnow
    now = utcnow()
    with c.db.tx():
        for i, (cid, key) in enumerate((("groq", "gsk_imported_key_000000000"), ("nvidia", NV_KEY), ("cloudflare", None))):
            c.db.insert("text_connections", {
                "id": cid, "kind": cid, "name": C.KIND_LABEL[cid], "origin": "env", "key_env": f"{cid.upper()}_API_KEY",
                "secret_enc": SS.encrypt(s, {"api_key": key}) if key else None, "key_hint": SS.mask(key) if key else None,
                "overrides": jdump({"rpm_limit": 12} if cid == "nvidia" else {}), "ordinal": i, "deleted": 0,
                "created_at": now, "updated_at": now})
        c.db.insert("text_conn_models", {"conn_id": "nvidia", "model": NV_MODEL, "options": "{}", "ordinal": 0,
                                         "created_at": now, "updated_at": now})
        c.db.insert("text_conn_models", {"conn_id": "groq", "model": "openai/gpt-oss-120b", "options": "{}",
                                         "ordinal": 0, "created_at": now, "updated_at": now})
        c.db.set_state(RT.STATE_KEY, {"analysis": {"entries": [{"conn": "nvidia", "model": NV_MODEL},
                                                               {"conn": "groq", "model": "openai/gpt-oss-120b"}],
                                                   "at": now, "by": "import"}})
        c.db.set_state("worker_toggles", {"llm:cloudflare": {"enabled": False, "at": now, "by": "import"}})
        c.db.set_state(C.IMPORTED_KEY, {"at": now, "ids": ["groq", "cloudflare", "nvidia"], "keys": ["groq", "nvidia"],
                                        "routes": ["analysis"]})
    C._bump(c.db)


def test_already_imported_install_keeps_working(tmp_path, env, monkeypatch, fake_nv):
    """An installation TASK-091 already imported (app_state text_connections_imported) works the same after the
    update: same connection ids, keys from the DB, its limits / models / routes / switches – and .env text-AI lines
    (kept or deleted) change nothing."""
    from app import worker_toggles as WT
    from app.config import set_settings
    s1 = load_settings(tmp_path / "data", dotenv=False)
    set_settings(s1)
    c1 = build_ctx(s1, service="test", echo=False)
    _imported_install(c1, s1)
    _call(make_client("nvidia", s1, c1.db, c1.log, transport=fake_nv.transport()), unit_id="before")
    c1.db.close()
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-OTHER-env-key-000000000000")     # a stale .env line is ignored
    monkeypatch.setenv("NVIDIA_RPM_LIMIT", "99")
    monkeypatch.setenv("ANALYSIS_PROVIDER", "groq")
    s2 = load_settings(tmp_path / "data", dotenv=False)                          # restart
    set_settings(s2)
    c2 = build_ctx(s2, service="test", echo=False)
    try:
        assert {r["id"] for r in c2.db.all("SELECT id FROM text_connections")} == {"groq", "nvidia", "cloudflare"}
        assert s2.text_providers("analysis") == ("nvidia", "groq") and s2.text_model("analysis") == NV_MODEL
        assert s2.text_providers("translation") == ()                          # no route → '연결 없음'
        assert s2.provider_key_configured("nvidia") and s2.provider_key_configured("groq")
        assert not s2.provider_key_configured("cloudflare")
        assert not WT.enabled(c2, WT.llm_key("cloudflare"))                    # the imported switch stays
        cl = make_client("nvidia", s2, c2.db, c2.log, transport=fake_nv.transport())
        assert cl.rpm_limit == 12                                              # the imported limit, not .env 99
        data, info = _call(cl, unit_id="after")
        assert isinstance(data, dict)
        rows = c2.db.all("SELECT provider, unit_id, status FROM api_requests ORDER BY started_at")
        assert [(r["provider"], r["unit_id"], r["status"]) for r in rows] == [("nvidia", "before", "ok"),
                                                                             ("nvidia", "after", "ok")]
        assert fake_nv.used_keys == [NV_KEY, NV_KEY]
        pub = C.public(C.get(c2.db, s2, "nvidia"), s2)
        assert not {"key_source", "base_url_source", "origin", "key_env"} & set(pub) and pub["base_url_custom"] is None
        assert c2.db.get_state(C.IMPORTED_KEY)["ids"] == ["groq", "cloudflare", "nvidia"]    # record kept, not redone
    finally:
        c2.db.close()


def test_empty_route_waits_as_no_connection_then_goes_on(ctx, engine, fake_groq):
    """A stage with no connection waits ('연결 없음', waiting_resource) – no failure, no call – and goes on when a route
    is saved on the screen."""
    from fastapi.testclient import TestClient
    from app.api.main import app
    from app.processing import s1_preprocess as S1
    from app.scheduler import jobs as J
    from tests.conftest import SAMPLE_EN, confirm_import, run_until_idle, set_route, upload
    book = upload(ctx, SAMPLE_EN, target="ko")
    run_until_idle(engine)
    confirm_import(ctx, book["id"])
    run_until_idle(engine)
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],))
    S1.bulk_approve_safe(ctx, b["s1_draft_id"])
    S1.commit_s1(ctx, book["id"])
    set_route(ctx, "analysis")                                                 # emptied on the screen
    n = len(fake_groq.calls)
    J.ensure_job(ctx, book["id"], None, "S2")
    run_until_idle(engine)
    j = J.job_for(ctx, book["id"])
    assert j["stage"] == "S2" and j["state"] == "waiting_resource" and "텍스트 AI 연결 없음" in j["detail"], j
    assert ctx.db.scalar("SELECT COUNT(*) FROM jobs WHERE state='failed'") == 0
    assert not [x for x in fake_groq.calls[n:] if x["purpose"] == "analysis"]
    st = {r["purpose"]: r for r in TestClient(app).get("/api/text-ai/routes").json()["purposes"]}
    assert st["analysis"]["no_connection"] and st["analysis"]["entries"] == []
    dash = {t["purpose"]: t for t in TestClient(app).get("/api/dashboard").json()["text_ai"]}
    assert dash["analysis"]["no_connection"] and not dash["translation"]["no_connection"]
    r = TestClient(app).put("/api/text-ai/routes/analysis", headers={"X-NTS-Client": "1"},
                            json={"entries": [{"conn": "groq", "model": "openai/gpt-oss-120b"}]})
    assert r.status_code == 200
    assert J.job_for(ctx, book["id"])["next_retry_at"] is None                 # goes on now, not at the next retry
    run_until_idle(engine)
    j = J.job_for(ctx, book["id"])
    assert j["stage"] == "S3" and j["waiting_reason"] == "waiting_speaker_review", j


def test_unreadable_key_needs_reentry(ctx):
    s = ctx.settings
    (s.data_dir / SS.KEY_FILE).write_bytes(b"")          # key file lost / replaced
    SS._cache.clear()
    from cryptography.fernet import Fernet
    (s.data_dir / SS.KEY_FILE).write_bytes(Fernet.generate_key())
    C._bump(ctx.db)
    g = C.get(ctx.db, s, "groq")
    assert g.secret_unreadable(s) and not g.key_configured(s)
    assert C.public(g, s)["key_unreadable"] is True
    with pytest.raises(B.CredentialMissing):
        _call(make_client("groq", s, ctx.db, ctx.log))
    C.update(ctx.db, s, ctx.log, "groq", api_key="gsk_reentered_key_1234567890")
    assert C.get(ctx.db, s, "groq").key_configured(s)


def test_upgrade_from_v23_backs_up_and_imports_nothing(tmp_path, env, monkeypatch):
    """TASK-092: the v24 tables are created (backup first, as every migration) – nothing is imported from .env."""
    from app.storage.db import MIGRATIONS, Database
    monkeypatch.setenv("GROQ_API_KEY", "gsk_env_only_key_0000000000")
    s = load_settings(tmp_path / "data", dotenv=False)
    s.ensure_dirs()
    db = Database(s.db_path)
    db.conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, name TEXT, applied_at TEXT)")
    import app.storage.db as D
    monkeypatch.setattr(D, "MIGRATIONS", [m for m in MIGRATIONS if m[0] <= 23])
    db.migrate(s.backups_dir)
    db.close()
    monkeypatch.setattr(D, "MIGRATIONS", MIGRATIONS)
    c = build_ctx(s, service="test", echo=False)
    try:
        assert c.db.current_version() >= 24
        assert list(s.backups_dir.glob("pre_migrate_v23_*.db"))
        assert c.db.all("SELECT id FROM text_connections") == [] and c.db.get_state(C.IMPORTED_KEY) is None
    finally:
        c.db.close()


def test_key_encrypted_masked_and_unreadable_with_other_secret(ctx):
    s = ctx.settings
    conn = C.create(ctx.db, s, ctx.log, kind="nvidia", name="NVIDIA 계정 B", api_key=KEY_B,
                    limits={"rpm_limit": 20, "daily_request_limit": 500})
    assert conn.id == "nvidia-2" and conn.origin == "ui"
    row = ctx.db.one("SELECT * FROM text_connections WHERE id='nvidia-2'")
    assert KEY_B not in json.dumps(row) and row["key_hint"] == "nvap…CRET"
    keyfile = s.data_dir / SS.KEY_FILE
    assert keyfile.exists() and stat.S_IMODE(os.stat(keyfile).st_mode) == 0o600
    assert C.get(ctx.db, s, "nvidia-2").api_key(s) == KEY_B
    pub = C.public(C.get(ctx.db, s, "nvidia-2"), s)
    assert KEY_B not in json.dumps(pub) and pub["key_hint"] == "nvap…CRET" and pub["key_configured"]
    assert pub["settings"]["rpm_limit"] == 20 and pub["settings"]["daily_request_limit"] == 500
    # the key is scrubbed from logs once known
    ctx.log.app("x", message=f"oops {KEY_B}")
    assert KEY_B not in (s.logs_dir / "app.jsonl").read_text()
    assert KEY_B in s.secret_values()
    # another NTS_SECRET_KEY cannot read it → "no key" (the router moves on), never a crash
    s.nts_secret_key = "a completely different secret value"
    C._bump(ctx.db)
    c2 = C.get(ctx.db, s, "nvidia-2")
    assert c2.api_key(s) == "" and not c2.key_configured(s) and c2.secret_unreadable(s)
    assert not s.provider_key_configured("nvidia-2")
    with pytest.raises(B.CredentialMissing):
        _call(make_client("nvidia-2", s, ctx.db, ctx.log))


def test_two_nvidia_accounts_counted_and_limited_separately(ctx, fake_nv, clock):
    s = ctx.settings
    add_conn(ctx, "nvidia", "nvidia", key=NV_KEY, limits={"daily_request_limit": 2})
    C.create(ctx.db, s, ctx.log, kind="nvidia", name="B", api_key=KEY_B)
    RT.save(ctx.db, "analysis", [{"conn": "nvidia", "model": NV_MODEL}, {"conn": "nvidia-2", "model": NV_MODEL}])
    assert s.text_providers("analysis") == ("nvidia", "nvidia-2") and s.text_model("analysis") == NV_MODEL
    r = client_for(s, ctx.db, ctx.log, "analysis", transport=fake_nv.transport())
    for i in range(4):
        data, info = r.chat_json(stage="S2", purpose="analysis", model="ignored", book_id="b1", unit_id=f"u{i}",
                                 messages=[{"role": "system", "content": "You annotate a novel. Return JSON."},
                                           {"role": "user", "content": json.dumps({"character_registry": [],
                                                                                   "segments": []})}],
                                 max_tokens=1024)
    per = {x["provider"]: x["n"] for x in ctx.db.all("SELECT provider, COUNT(*) n FROM api_requests GROUP BY provider")}
    assert per == {"nvidia": 2, "nvidia-2": 2}, per                # account A hit its daily cap → B
    assert fake_nv.used_keys.count(NV_KEY) == 2 and fake_nv.used_keys.count(KEY_B) == 2
    assert "nvidia|" + NV_MODEL in ctx.db.get_state("text_ai_blocks")
    assert r.last_route == ("nvidia-2", NV_MODEL)
    # the same request already answered by A is re-used by B (stored-answer key has no connection id)
    rows = ctx.db.all("SELECT provider FROM groq_responses")
    assert {x["provider"] for x in rows} <= {"nvidia", "nvidia-2"}


def test_per_model_options_and_settings_view(ctx, fake_nv):
    s = ctx.settings
    C.create(ctx.db, s, ctx.log, kind="nvidia", name="B", api_key=KEY_B)
    C.add_model(ctx.db, s, ctx.log, "nvidia-2", NV_MODEL, {"json_mode": "off", "max_output_tokens": 900,
                                                           "thinking": "off", "timeout_s": 33})
    C.add_model(ctx.db, s, ctx.log, "nvidia-2", NV_MODEL2, {})
    with pytest.raises(ValueError):
        C.add_model(ctx.db, s, ctx.log, "nvidia-2", "bad model", {})
    with pytest.raises(ValueError):
        C.update_model(ctx.db, s, ctx.log, "nvidia-2", NV_MODEL, {"json_mode": "maybe"})
    cl = make_client("nvidia-2", s, ctx.db, ctx.log, transport=fake_nv.transport())
    assert cl.timeout_for(NV_MODEL) == 33.0 and cl.timeout_for(NV_MODEL2) is None
    _call(cl, unit_id="a")
    b = fake_nv.bodies[-1]
    assert "response_format" not in b and b["max_tokens"] <= 900 and b["chat_template_kwargs"]["thinking"] is False
    _call(cl, model=NV_MODEL2, unit_id="b")
    b2 = fake_nv.bodies[-1]
    assert b2["response_format"] == {"type": "json_object"} and "chat_template_kwargs" not in b2
    # account A is untouched by B's options
    add_conn(ctx, "nvidia", "nvidia", key=NV_KEY)
    cl_a = make_client("nvidia", s, ctx.db, ctx.log, transport=fake_nv.transport())
    _call(cl_a, unit_id="c")
    assert fake_nv.bodies[-1]["response_format"] == {"type": "json_object"}
    # a connection value wins over the kind default, field by field; empty = back to the built-in default
    C.update(ctx.db, s, ctx.log, "nvidia", limits={"rpm_limit": 3, "daily_request_limit": 123})
    assert make_client("nvidia", s, ctx.db, ctx.log).rpm_limit == 3
    assert make_client("nvidia", s, ctx.db, ctx.log).s.nvidia_daily_request_limit == 123
    C.update(ctx.db, s, ctx.log, "nvidia", limits={"rpm_limit": ""})
    assert make_client("nvidia", s, ctx.db, ctx.log).rpm_limit == C.KIND_DEFAULTS["nvidia"]["rpm_limit"] == 35
    with pytest.raises(AttributeError):
        make_client("nvidia", s, ctx.db, ctx.log).s.nvidia_rpm_limit = 7    # only through the connection


def test_openai_compatible_connection(ctx, fake_nv):
    s = ctx.settings
    fake_nv.hosts.add("openrouter.example")
    conn = C.create(ctx.db, s, ctx.log, kind="openai", name="OpenRouter", api_key=KEY_B,
                    base_url="https://openrouter.example/v1/")
    assert conn.id == "openai-1" and conn.value("base_url", s) == "https://openrouter.example/v1"
    cl = make_client("openai-1", s, ctx.db, ctx.log, transport=fake_nv.transport())
    assert cl.KIND == "openai" and cl.rpm_limit == 0 and cl.output_reserve(NV_MODEL) == 0
    data, info = _call(cl, unit_id="o1")
    assert isinstance(data, dict)
    r = ctx.db.one("SELECT * FROM api_requests WHERE unit_id='o1'")
    assert r["provider"] == "openai-1" and r["status"] == "ok"
    res = cl.list_models()
    assert res["ok"] and NV_MODEL in res["models"] and res["provider"] == "openai-1"
    with pytest.raises(ValueError):
        C.create(ctx.db, s, ctx.log, kind="openai", api_key="k", base_url="ftp://x")
    with pytest.raises(ValueError):
        C.create(ctx.db, s, ctx.log, kind="cloudflare", api_key="tok-123456")     # account id missing


def test_cache_keys_use_kind_and_delete(ctx):
    s = ctx.settings
    add_conn(ctx, "nvidia", "nvidia", key=NV_KEY)
    C.create(ctx.db, s, ctx.log, kind="nvidia", api_key=KEY_B, conn_id="work-acct")
    assert s.text_kind("work-acct") == "nvidia" and s.text_kind("nvidia") == "nvidia"
    assert s.text_kind("groq") == "groq" and C.kind_of(None, "cloudflare-3") == "cloudflare"
    with pytest.raises(ValueError):
        C.create(ctx.db, s, ctx.log, kind="nvidia", api_key=KEY_B, conn_id="work-acct")
    with pytest.raises(ValueError):
        C.create(ctx.db, s, ctx.log, kind="nvidia", api_key=KEY_B, conn_id="Bad ID")
    with pytest.raises(ValueError):
        C.create(ctx.db, s, ctx.log, kind="openai", api_key=KEY_B, conn_id="groq")       # kind names stay with their kind
    # S1 correction key: a route on another NVIDIA account gives the same key as the `nvidia` connection
    from app.processing.s1_preprocess import s1_config
    book = {"settings_json": json.dumps({"preprocess_mode": "rules+groq"})}
    RT.save(ctx.db, "preprocess", [{"conn": "nvidia", "model": "m1"}])
    k1 = s1_config(ctx, book)
    RT.save(ctx.db, "preprocess", [{"conn": "work-acct", "model": "m1"}])
    k2 = s1_config(ctx, book)
    assert k1 == k2 and k1["ai_provider"] == "nvidia"
    # deleting a connection drops its route entries (an empty route = '연결 없음') and keeps the ledger
    out = C.delete(ctx.db, s, ctx.log, "work-acct")
    assert out["routes_changed"] == ["preprocess"] and s.text_providers("preprocess") == ()
    RT.save(ctx.db, "analysis", [{"conn": "nvidia", "model": "m"}, {"conn": "groq", "model": "openai/gpt-oss-120b"}])
    assert s.text_providers("analysis") == ("nvidia", "groq")
    C.delete(ctx.db, s, ctx.log, "nvidia")
    assert s.text_providers("analysis") == ("groq",) and C.get(ctx.db, s, "nvidia") is None
    assert ctx.db.one("SELECT 1 FROM text_connections WHERE id='nvidia'") is None      # removed, nothing to restore
    # the same id can be added again (its usage history, kept by id, continues)
    add_conn(ctx, "nvidia", "nvidia", key=NV_KEY)
    assert C.get(ctx.db, s, "nvidia").key_configured(s)
    # a 'deleted' row TASK-091 left behind does not block the id either
    with ctx.db.tx():
        ctx.db.update("text_connections", {"id": "nvidia"}, {"deleted": 1})
    C._bump(ctx.db)
    assert C.get(ctx.db, s, "nvidia") is None
    add_conn(ctx, "nvidia", "nvidia", key=KEY_B)
    assert C.get(ctx.db, s, "nvidia").api_key(s) == KEY_B


def test_route_normalize_groups_connection_entries(ctx):
    ent = RT.normalize([{"conn": "a", "model": "m1"}, {"conn": "b", "model": "x"}, {"conn": "a", "model": "m2"},
                        {"conn": "a", "model": "m1"}, {"conn": "", "model": "z"}])
    assert ent == [{"conn": "a", "model": "m1"}, {"conn": "a", "model": "m2"}, {"conn": "b", "model": "x"}]
    assert RT.save(ctx.db, "analysis", []) == [] and ctx.settings.text_providers("analysis") == ()   # = no connection
    assert not hasattr(RT, "reset")                                         # no 'back to .env'


def test_cloudflare_key_needs_both_values(ctx):
    add_conn(ctx, "cloudflare", "cloudflare", key="cf-token-0123456789", account_id="acct-0123456789")
    C.update(ctx.db, ctx.settings, ctx.log, "cloudflare", api_key="cf-token-NEW-0123456789")     # account id kept
    c = C.get(ctx.db, ctx.settings, "cloudflare")
    assert c.api_key(ctx.settings) == "cf-token-NEW-0123456789" and c.account_id(ctx.settings) == "acct-0123456789"
    from tests.conftest import drop_key
    drop_key(ctx, "cloudflare")
    with pytest.raises(ValueError):
        C.update(ctx.db, ctx.settings, ctx.log, "cloudflare", api_key="cf-token-only-0123456789")
