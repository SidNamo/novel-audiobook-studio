"""TASK-091 step 3 / TASK-092: settings-screen API for text-AI connections, models and per-stage routes (the DB is the
only source – no .env import / re-import / restore / 'back to .env'). Keys are only ever written and shown masked – no
response, log line or notification carries one. Fake servers only."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app import worker_toggles as WT
from app.api.main import app
from app.providers import connections as C
from tests.fakes_nvidia import NV_KEY, NV_MODEL, NV_MODEL2, FakeNvidia
from tests.conftest import GROQ_KEY, add_conn

H = {"X-NTS-Client": "1"}
KEY_B = "nvapi-ACCOUNT-B-9876543210zyxwvuSECRET"


@pytest.fixture
def api(ctx):
    fake = FakeNvidia()
    fake.keys.add(KEY_B)
    app.state.nvidia_transport = fake.transport()
    yield TestClient(app), fake
    app.state.nvidia_transport = None


def _all_text(ctx, *responses) -> str:
    logs = "".join(p.read_text(errors="replace") for p in ctx.settings.logs_dir.rglob("*") if p.is_file())
    notes = json.dumps(ctx.db.all("SELECT * FROM notifications"), default=str)
    return logs + notes + "".join(json.dumps(r) for r in responses)


def test_connections_crud_masked_and_no_key_read(ctx, api):
    cl, fake = api
    add_conn(ctx, "cloudflare", "cloudflare")
    r = cl.get("/api/text-ai/connections").json()
    ids = [x["id"] for x in r["connections"]]
    assert ids == ["groq", "cloudflare"] and r["kinds"]["openai"]["base_url"].startswith("https://")
    assert r["kinds"]["cloudflare"]["needs_account_id"] and r["kinds"]["nvidia"]["settings"]["rpm_limit"] == 35
    assert not {"env_keys_present", "deleted", "import_record"} & set(r)
    groq = r["connections"][0]
    assert groq["key_hint"] == "gsk_…mnop" and "api_key" not in groq
    assert not {"key_source", "origin", "base_url_source"} & set(groq)           # no source labels (DB only)
    # add NVIDIA account B (switched off at first)
    a = cl.post("/api/text-ai/connections", headers=H, json={"kind": "nvidia", "name": "NVIDIA 계정 B",
                                                             "api_key": KEY_B, "limits": {"rpm_limit": 20},
                                                             "enabled": False}).json()
    assert a["id"] == "nvidia-2" and a["key_hint"] == "nvap…CRET" and a["settings"]["rpm_limit"] == 20
    assert a["switch"]["enabled"] is False and not WT.enabled(ctx, "llm:nvidia-2")
    bad = cl.post("/api/text-ai/connections", headers=H, json={"kind": "nvidia", "api_key": ""})
    assert bad.status_code == 400 and "API 키" in bad.json()["error"]
    assert cl.post("/api/text-ai/connections", json={"kind": "nvidia", "api_key": "x"}).status_code in (400, 403)
    # change: name / limits / switch; an empty key keeps the stored one
    p = cl.patch("/api/text-ai/connections/nvidia-2", headers=H, json={"name": "B", "api_key": "",
                                                                        "limits": {"daily_request_limit": 100},
                                                                        "enabled": True}).json()
    assert p["name"] == "B" and p["settings"]["daily_request_limit"] == 100 and p["switch"]["enabled"]
    assert C.get(ctx.db, ctx.settings, "nvidia-2").api_key(ctx.settings) == KEY_B
    assert cl.patch("/api/text-ai/connections/nvidia-2", headers=H,
                    json={"limits": {"rpm_limit": -1}}).status_code == 400
    # check: model list with the stored key; models registered from it, options per model
    chk = cl.post("/api/text-ai/connections/nvidia-2/check", headers=H).json()
    assert chk["ok"] and NV_MODEL in chk["models"] and fake.used_keys[-1] == KEY_B
    m = cl.post("/api/text-ai/connections/nvidia-2/models", headers=H,
                json={"model": NV_MODEL, "options": {"json_mode": "off", "max_output_tokens": 4000}}).json()
    assert m["models"] == [{"model": NV_MODEL, "options": {"json_mode": "off", "max_output_tokens": 4000}}]
    assert NV_MODEL in m["listed_models"] and m["check"]["ok"]
    m = cl.patch("/api/text-ai/connections/nvidia-2/models", headers=H,
                 json={"model": NV_MODEL, "options": {"json_mode": ""}}).json()
    assert m["models"][0]["options"] == {"max_output_tokens": 4000}
    t = cl.post("/api/text-ai/connections/nvidia-2/test", headers=H, json={"model": NV_MODEL}).json()
    assert t["ok"] and t["provider"] == "nvidia-2"
    lst = cl.get("/api/text-ai/connections").json()
    b = [x for x in lst["connections"] if x["id"] == "nvidia-2"][0]
    assert b["usage"]["requests_24h"] == 1 and b["usage"]["daily_request_limit"] == 100
    # a key for the bad case: rejected → check says so, nothing leaks
    cl.patch("/api/text-ai/connections/nvidia-2", headers=H, json={"api_key": "nvapi-WRONG-KEY-000000000000"})
    chk2 = cl.post("/api/text-ai/connections/nvidia-2/check", headers=H).json()
    assert not chk2["ok"] and chk2["state"] == "credential_invalid"
    txt = _all_text(ctx, r, a, p, chk, m, t, lst, chk2)
    for secret in (KEY_B, "nvapi-WRONG-KEY-000000000000", GROQ_KEY):
        assert secret not in txt
    # there is no endpoint that returns a key
    paths = {getattr(rt, "path", "") for rt in app.routes}
    assert not any("key" in p_.lower() and "text-ai" in p_ for p_ in paths)
    # delete: routes using it lose those entries; removing a model works the same way
    cl.put("/api/text-ai/routes/analysis", headers=H, json={"entries": [{"conn": "nvidia-2", "model": NV_MODEL},
                                                                          {"conn": "groq", "model": "openai/gpt-oss-120b"}]})
    d = cl.delete("/api/text-ai/connections/nvidia-2", headers=H).json()
    assert d["routes_changed"] == ["analysis"] and ctx.settings.text_providers("analysis") == ("groq",)
    assert ctx.db.scalar("SELECT COUNT(*) FROM api_requests WHERE provider='nvidia-2'") >= 1   # history kept
    # any connection is simply deleted (nothing re-imports or restores it); clear_key is gone
    cl.delete("/api/text-ai/connections/cloudflare", headers=H)
    lst = cl.get("/api/text-ai/connections").json()
    assert [x["id"] for x in lst["connections"]] == ["groq"]
    assert cl.post("/api/text-ai/connections/cloudflare/restore", headers=H).status_code in (404, 405)
    assert cl.post("/api/text-ai/connections/reimport", headers=H, json={}).status_code in (404, 405)
    cl.patch("/api/text-ai/connections/groq", headers=H, json={"clear_key": True})
    assert C.get(ctx.db, ctx.settings, "groq").key_configured(ctx.settings)


def test_routes_save_regroup_status_and_empty(ctx, api):
    cl, fake = api
    s = ctx.settings
    add_conn(ctx, "nvidia", "nvidia", key=NV_KEY)
    cl.post("/api/text-ai/connections", headers=H, json={"kind": "nvidia", "api_key": KEY_B})
    r = cl.put("/api/text-ai/routes/analysis", headers=H, json={"entries": [
        {"conn": "nvidia", "model": NV_MODEL}, {"conn": "groq", "model": "openai/gpt-oss-120b"},
        {"conn": "nvidia", "model": NV_MODEL2}, {"conn": "nvidia-2", "model": NV_MODEL}]}).json()
    assert r["regrouped"] is True
    a = [x for x in r["purposes"] if x["purpose"] == "analysis"][0]
    assert a["saved_by"] == "user" and not a["no_connection"] and "source" not in a and "env_var" not in a
    assert [(e["conn"], e["model"], e["backup"]) for e in a["entries"]] == [
        ("nvidia", NV_MODEL, False), ("nvidia", NV_MODEL2, True), ("groq", "openai/gpt-oss-120b", False),
        ("nvidia-2", NV_MODEL, False)]
    assert s.text_providers("analysis") == ("nvidia", "groq", "nvidia-2")
    assert s.text_models("analysis", "nvidia") == [NV_MODEL, NV_MODEL2]
    # status of an entry: switched off → "user_disabled"
    WT.set_enabled(ctx, "llm:groq", False)
    a = [x for x in cl.get("/api/text-ai/routes").json()["purposes"] if x["purpose"] == "analysis"][0]
    st = {(e["conn"], e["model"]): e for e in a["entries"]}
    assert st[("groq", "openai/gpt-oss-120b")]["skip"]["code"] == "user_disabled"
    assert st[("nvidia", NV_MODEL)]["usable"]
    # unknown connection / bad model / bad stage → 400
    assert cl.put("/api/text-ai/routes/analysis", headers=H, json={"entries": [{"conn": "nope", "model": "m"}]}
                  ).status_code == 400
    assert cl.put("/api/text-ai/routes/analysis", headers=H, json={"entries": [{"conn": "groq", "model": "a b"}]}
                  ).status_code == 400
    assert cl.put("/api/text-ai/routes/bogus", headers=H, json={"entries": []}).status_code == 400
    # an empty route is allowed = '연결 없음'; there is no 'back to .env' (DELETE)
    r = cl.put("/api/text-ai/routes/analysis", headers=H, json={"entries": []}).json()
    a = [x for x in r["purposes"] if x["purpose"] == "analysis"][0]
    assert a["no_connection"] and a["entries"] == [] and s.text_providers("analysis") == ()
    assert cl.delete("/api/text-ai/routes/analysis", headers=H).status_code == 405
    # the TASK-079 per-provider model endpoint edits a stored route (an empty model – the old '.env 값으로' – is refused)
    cl.put("/api/text-ai/routes/translation", headers=H, json={"entries": [{"conn": "groq", "model": "x-1"}]})
    cl.post("/api/text-ai/models", headers=H, json={"provider": "groq", "purpose": "translation", "model": "y-2,z-3"})
    assert s.text_models("translation", "groq") == ["y-2", "z-3"]
    assert cl.post("/api/text-ai/models", headers=H, json={"provider": "groq", "purpose": "translation",
                                                           "model": ""}).status_code == 400


def test_entering_a_key_resumes_credential_waits(ctx, api):
    cl, _ = api
    from tests.conftest import drop_key, upload
    b = upload(ctx, "Chapter 1\nHello.\n")
    drop_key(ctx, "groq")
    with ctx.db.tx():
        ctx.db.execute("UPDATE jobs SET state='waiting_credential', next_retry_at=? WHERE book_id=?", (9e12, b["id"]))
    cl.patch("/api/text-ai/connections/groq", headers=H, json={"api_key": GROQ_KEY})
    assert ctx.db.one("SELECT next_retry_at FROM jobs WHERE book_id=?", (b["id"],))["next_retry_at"] is None
