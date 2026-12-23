"""Text-AI provider per stage: Cloudflare Workers AI next to Groq (TASK-063), all with fake HTTP transports.

Covers: per-stage provider choice applies only to the calls of that stage (S2=cloudflare, S4=groq), a missing
Cloudflare credential stops only the Cloudflare stage (waiting_credential), secrets never reach DB/logs/API/ZIP,
usage without token counts → unknown (never 0), truncation → split / stored answer never re-sent, Cloudflare 429
daily allocation (3036) → waiting_quota (daily) vs capacity (3040) → in-place wait, stored answers re-used, the
provider change → shown as info, never stale (TASK-079; results kept), JSON-mode rejection → rebuilt request, labels, settings screen.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import zipfile

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.processing import s3_review as S3
from app.providers.base import CredentialInvalid, OutputTruncated, QuotaExceeded
from app.providers.cloudflare_client import CloudflareClient, next_utc_midnight
from app.scheduler import jobs as J
from app.scheduler.engine import Engine, Providers
from tests.conftest import GROQ_KEY, drop_key, ensure_conn, run_until_idle, set_limits, use_route
from tests.fakes import FakeCloudflare, FakeQwenRuntime
from tests.test_pipeline_e2e import drive_source

CF_TOKEN = "cf_tok_SECRET_0123456789abcdef"
CF_ACCOUNT = "acct0123456789abcdef0123456789ab"
CF_120B = "@cf/openai/gpt-oss-120b"


CF_20B = "@cf/openai/gpt-oss-20b"
CF_MODELS = {"analysis": CF_120B, "translation": CF_120B, "alignment": CF_20B}


def _route(s, purpose, conn):
    use_route(s, purpose, (conn,), models={"cloudflare": [CF_MODELS.get(purpose, CF_120B)]})


def _cf_settings(s, *, analysis=None, translation=None, creds=True):
    """TASK-092: the `cloudflare` connection in the DB (no key when creds=False) and the stages routed to it."""
    ensure_conn(s, "cloudflare", key=CF_TOKEN, account_id=CF_ACCOUNT, models=[CF_120B, CF_20B])
    if not creds:
        drop_key(s, "cloudflare")
    if analysis:
        _route(s, "analysis", analysis)
    if translation:
        for p in ("translation", "alignment"):
            _route(s, p, translation)


@pytest.fixture
def fake_cf():
    return FakeCloudflare()


@pytest.fixture
def cf_engine(ctx, fake_groq, fake_cf, clock):
    p = Providers(ctx, groq_transport=fake_groq.transport(), cf_transport=fake_cf.transport(),
                  qwen_runtime=FakeQwenRuntime(ctx.settings, ctx.log))
    for name in ("groq", "cloudflare"):
        p.client(name).now, p.client(name).sleep = clock.now, clock.sleep
    return Engine(ctx, role="all", worker_id="test-worker", providers=p)


def _commit_s3(ctx, engine, b):
    for it in ctx.db.all("SELECT * FROM source_review_items WHERE status='pending' AND book_id=?", (b["id"],)):
        S3.set_annotation(ctx, b["id"], it["segment_id"], {"speaker_id": "narrator", "kind": "narration"})
    S3.commit_s3(ctx, b["id"])
    run_until_idle(engine)
    return ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],))


def _client(ctx, fake):
    return CloudflareClient(ctx.settings, ctx.db, ctx.log, transport=fake.transport())


def _call(c, unit_id=None, model=CF_120B, n=None, max_tokens=4096):
    return c.chat_json(stage="S2", purpose="analysis", model=model, book_id="b1", unit_id=unit_id, snapshot_id=None,
                       n_units=n, max_tokens=max_tokens,
                       messages=[{"role": "system", "content": "You annotate a novel. Return JSON."},
                                 {"role": "user", "content": json.dumps({"character_registry": [], "segments": []})}])


def _stage_status(ctx, b):
    from app.api.services import book_progress
    pr = book_progress(ctx, ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],)))
    return {s["stage"]: s for s in pr["stages"]}, pr


# ------------------------------------------------------------------ pipeline
def test_s2_cloudflare_s4_groq_split_usage_secrets_and_stale(ctx, cf_engine, fake_groq, fake_cf):
    _cf_settings(ctx.settings, analysis="cloudflare")
    b = drive_source(ctx, cf_engine, fake_groq)
    b = _commit_s3(ctx, cf_engine, b)
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    assert ed["s5_snapshot_id"], J.job_for(ctx, b["id"], ed["id"])
    # S2 (and its helpers) went to Cloudflare only; S4 translation to Groq only
    assert fake_cf.count("analysis") > 0 and fake_groq.count("analysis") == 0
    assert fake_groq.count("consolidation") == 0
    assert fake_cf.count("translation") == 0 and fake_groq.count("translation") > 0
    assert {c["model"] for c in fake_cf.calls} == {CF_120B}
    assert {c["style"] for c in fake_cf.calls} == {"responses"}     # auto style: gpt-oss → Responses API
    body = fake_cf.bodies[0]
    assert body["reasoning"] == {"effort": "low"} and body["max_output_tokens"] <= 12000
    assert "response_format" not in body
    rows = ctx.db.all("SELECT stage, purpose, provider, model, neurons_est, usage_known FROM api_requests")
    assert {(r["stage"], r["provider"]) for r in rows} >= {("S2", "cloudflare"), ("S4", "groq")}
    assert all(r["provider"] == "cloudflare" for r in rows if r["stage"] == "S2")
    assert all(r["provider"] == "groq" for r in rows if r["stage"] == "S4")
    assert all(r["neurons_est"] > 0 for r in rows if r["provider"] == "cloudflare")
    assert all(r["neurons_est"] is None for r in rows if r["provider"] == "groq")
    s2 = ctx.db.one("SELECT * FROM stage_snapshots WHERE id=?", (b["s2_snapshot_id"],))
    s4 = ctx.db.one("SELECT * FROM stage_snapshots WHERE id=?", (ed["s4_snapshot_id"],))
    assert (s2["provider"], s2["model"]) == ("cloudflare", CF_120B)
    assert (s4["provider"], s4["model"]) == ("groq", "openai/gpt-oss-120b")
    stored = ctx.db.all("SELECT DISTINCT provider FROM groq_responses")
    assert {r["provider"] for r in stored} == {"cloudflare", "groq"}

    client = TestClient(app)
    usage = client.get(f"/api/books/{b['id']}/usage").json()["summary"]
    prov = {p["provider"]: p for p in usage["providers"]}
    assert set(prov) == {"cloudflare", "groq"} and prov["cloudflare"]["neurons_est"] > 0
    assert "neurons_est" not in prov["groq"]
    assert all(g["provider"] == "cloudflare" for g in usage["groups"] if g["stage"] == "S2")
    # stage ZIP usage files split by provider (S2 cloudflare with neurons, S4 groq)
    blobs = []
    for st, want in (("S2", "cloudflare"), ("S4", "groq")):
        z = zipfile.ZipFile(io.BytesIO(client.get(f"/api/books/{b['id']}/stages/{st}/zip").content))
        u = json.loads(z.read("usage.json"))
        assert {r["provider"] for r in u["requests"]} == {want}
        csv = z.read("usage.csv").decode()
        assert "neurons_est" in csv.splitlines()[0] and f",{want}," in csv
        blobs += [z.read(n) for n in z.namelist()]
    # secrets: never in DB, logs, API answers or exports
    assert CF_TOKEN in fake_cf.tokens_seen
    api = client.get("/api/settings").text + client.get("/api/dashboard").text + client.get("/api/health").text
    assert client.get("/api/settings").json()["cloudflare"]["key_configured"] is True
    dump = "\n".join(json.dumps(ctx.db.all(f"SELECT * FROM {t}"), default=str)
                     for t in ("api_requests", "groq_responses", "stage_snapshots", "jobs", "notifications",
                               "rate_limits", "app_state"))
    logs = "".join(p.read_text(errors="replace") for p in ctx.settings.logs_dir.rglob("*") if p.is_file())
    for secret in (CF_TOKEN, CF_ACCOUNT, GROQ_KEY):
        assert secret not in api and secret not in dump and secret not in logs
        assert all(secret.encode() not in x for x in blobs)

    # route change (settings screen) → nothing marked stale since TASK-079 (product decision: re-run explicitly), the change is
    # shown as information, results kept, nothing re-run by itself
    calls = len(fake_cf.calls) + len(fake_groq.calls)
    use_route(ctx, "analysis", ("groq",))
    st, pr = _stage_status(ctx, b)
    assert st["S2"]["status"] == "done" and st["S2"]["provider_change"]["from_provider"] == "cloudflare"
    assert all(st[x]["status"] != "stale" for x in ("S2", "S3", "S4", "S5"))
    assert st["S0"]["status"] == "done" and st["S1"]["status"] == "done"
    run_until_idle(cf_engine)
    assert len(fake_cf.calls) + len(fake_groq.calls) == calls
    assert ctx.db.one("SELECT s2_snapshot_id FROM books WHERE id=?", (b["id"],))["s2_snapshot_id"] == s2["id"]
    # only the translation provider changed → S4 shown as made with another provider, nothing stale
    _route(ctx, "analysis", "cloudflare")
    _route(ctx, "translation", "cloudflare")
    st, pr = _stage_status(ctx, b)
    assert st["S2"]["status"] == "done" and st["S3"]["status"] == "done"
    assert st["S4"]["status"] == "done" and st["S5"]["status"] == "done"
    assert [d["stage"] for d in pr["provider_drift"]] == ["S4"]
    # a re-run of S4 now really uses Cloudflare (new S4 version; the old one is kept as superseded)
    from app.processing import rerun
    rerun.request(ctx, b["id"], "S4")
    run_until_idle(cf_engine)
    assert fake_cf.count("translation") > 0
    ed2 = ctx.db.one("SELECT * FROM editions WHERE id=?", (ed["id"],))
    new4 = ctx.db.one("SELECT * FROM stage_snapshots WHERE id=?", (ed2["s4_snapshot_id"],))
    assert new4["provider"] == "cloudflare" and new4["id"] != s4["id"]
    assert ctx.db.one("SELECT status FROM stage_snapshots WHERE id=?", (s4["id"],))["status"] in ("superseded", "committed")


def test_missing_cloudflare_key_stops_only_that_stage(ctx, cf_engine, fake_groq, fake_cf):
    from app.config import settings_warnings
    _cf_settings(ctx.settings, translation="cloudflare", creds=False)
    assert any("연결 'Cloudflare (cloudflare)'에 API 키가 없습니다" in w for w in settings_warnings(ctx.settings))
    b = drive_source(ctx, cf_engine, fake_groq)
    b = _commit_s3(ctx, cf_engine, b)        # S2 on Groq is unaffected
    assert fake_groq.count("analysis") > 0 and b["s3_snapshot_id"]
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    ej = J.job_for(ctx, b["id"], ed["id"])
    assert ej["stage"] == "S4" and ej["state"] == "waiting_credential", ej
    assert "connection cloudflare" in ej["detail"] and not fake_cf.calls
    assert J.job_for(ctx, b["id"])["state"] == "completed"
    # the key arrives (.env + recreate) → S4 continues on Cloudflare
    _cf_settings(ctx.settings, translation="cloudflare")
    J.set_state(ctx, ej["id"], "queued")
    run_until_idle(cf_engine)
    assert fake_cf.count("translation") > 0 and fake_groq.count("translation") == 0


def test_cloudflare_daily_allocation_waits_daily_and_capacity_waits_in_place(ctx, cf_engine, fake_groq, fake_cf, clock):
    _cf_settings(ctx.settings, analysis="cloudflare")
    fake_cf.forced.append((429, {"success": False, "errors": [{"code": 3040, "message": "Capacity temporarily exceeded, "
                                                                                       "please try again."}]}, None))
    fake_cf.forced.append((429, {"success": False, "errors": [{"code": 3036, "message": "You have used up your daily "
                                                                                       "free allocation of 10,000 neurons."}]}, None))
    b = drive_source(ctx, cf_engine, fake_groq)
    j = J.job_for(ctx, b["id"])
    assert j["stage"] == "S2" and j["state"] == "waiting_quota" and j["wait_scope"] == "cf_daily", j
    # resume just after the next 00:00 UTC (the engine adds the wait to the real clock; the fake clock is ahead by
    # the in-place capacity wait)
    assert abs(j["next_retry_at"] - next_utc_midnight(clock.now()) - 60) < 5 + clock.waited
    assert 9 <= clock.waited <= 60              # the capacity 429 was waited out in place first
    from app.processing.waits import wait_info
    w = wait_info(j)
    assert w["daily"] and "Cloudflare 일일 무료 할당" in w["label"]
    n = ctx.db.all("SELECT * FROM notifications WHERE job_id=? AND read_at IS NULL", (j["id"],))
    assert len(n) == 1 and n[0]["kind"] == "warning" and "Cloudflare" in n[0]["title"]
    sent = len(fake_cf.calls)
    J.set_state(ctx, j["id"], "queued")         # resumed before the reset → refused locally, nothing sent
    run_until_idle(cf_engine)
    assert len(fake_cf.calls) == sent and J.job_for(ctx, b["id"])["state"] == "waiting_quota"


# -------------------------------------------------------------- client unit
def test_usage_missing_is_unknown_and_envelope_parsed(ctx, fake_cf):
    _cf_settings(ctx.settings)
    fake_cf.no_usage, fake_cf.envelope = True, True
    c = _client(ctx, fake_cf)
    data, info = _call(c)
    assert isinstance(data, dict) and info["usage_known"] is False
    r = ctx.db.one("SELECT * FROM api_requests")
    assert r["provider"] == "cloudflare" and r["usage_known"] == 0 and r["prompt_tokens"] is None
    assert r["neurons_est"] is None and r["estimated_tokens"] > 0
    from app.processing.exports import usage_rows, usage_summary
    with ctx.db.tx():
        ctx.db.execute("UPDATE api_requests SET book_id='bk'")
    rows = usage_rows(ctx, "bk", None, None)
    assert rows[0]["prompt_tokens"] == "unknown" and rows[0]["neurons_est"] == "unknown"
    p = usage_summary(rows)["providers"][0]
    assert p["requests_with_unknown_usage"] == 1 and p["requests_with_unknown_neurons"] == 1 and p["neurons_est"] == 0
    assert c.neurons_today()["requests_without_usage"] == 1


def test_truncation_split_and_stored_answer_reuse(ctx, fake_cf):
    _cf_settings(ctx.settings)
    c = _client(ctx, fake_cf)
    _call(c, unit_id="u1", n=4)
    n = len(fake_cf.calls)
    data, info = _call(c, unit_id="u1", n=4)          # same request → stored answer, no HTTP call
    assert info["cached"] and len(fake_cf.calls) == n
    fake_cf.truncate = True
    fake_cf.usage_fn = lambda purpose, user, body: (300, 99999)
    with pytest.raises(OutputTruncated):
        _call(c, unit_id="u2", n=8, max_tokens=1000)
    assert fake_cf.calls[-1]["finish_reason"] == "length"
    st = ctx.db.one("SELECT status, provider, finish_reason FROM groq_responses WHERE unit_id='u2'")
    assert st["status"] == "truncated" and st["provider"] == "cloudflare" and st["finish_reason"] == "length"
    n = len(fake_cf.calls)
    with pytest.raises(OutputTruncated):               # never re-sent as is: the caller splits
        _call(c, unit_id="u2", n=8, max_tokens=1000)
    assert len(fake_cf.calls) == n
    errs = (ctx.settings.logs_dir / "errors.jsonl").read_text()
    assert '"output_truncated"' in errs and '"cloudflare"' in errs


def test_errors_auth_json_mode_rebuild_budget_and_models(ctx, fake_cf):
    _cf_settings(ctx.settings)
    c = _client(ctx, fake_cf)
    fake_cf.forced.append((401, {"success": False, "errors": [{"code": 10000, "message": "Authentication error"}]}, None))
    with pytest.raises(CredentialInvalid):
        _call(c)
    # chat style + a model that rejects JSON mode → the same request is rebuilt once without response_format
    set_limits(ctx, "cloudflare", api_style="chat")
    fake_cf.reject_json_mode = True
    data, info = _call(c, model="@cf/meta/llama-3.1-8b-instruct")
    assert isinstance(data, dict)
    assert "response_format" in fake_cf.bodies[-2] and "response_format" not in fake_cf.bodies[-1]
    assert fake_cf.paths[-1].endswith("/ai/v1/chat/completions")
    assert "cloudflare_request_rebuilt" in (ctx.settings.logs_dir / "app.jsonl").read_text()
    # chat style for gpt-oss sends max_tokens (+ reasoning_effort), not max_completion_tokens
    fake_cf.reject_json_mode = False
    _call(c)
    assert fake_cf.bodies[-1]["max_tokens"] and fake_cf.bodies[-1]["reasoning_effort"] == "low"
    assert "max_completion_tokens" not in fake_cf.bodies[-1]
    # local daily neuron budget: refused before sending once today's estimate would pass it
    set_limits(ctx, "cloudflare", daily_neuron_budget=1.0)
    n = len(fake_cf.calls)
    with pytest.raises(QuotaExceeded) as e:
        _call(c, unit_id="budget")
    assert e.value.scope == "cf_budget" and e.value.daily and len(fake_cf.calls) == n
    # missing credentials → CredentialMissing naming the connection (TASK-092: no .env variable)
    from app.providers.base import CredentialMissing
    drop_key(ctx, "cloudflare")
    with pytest.raises(CredentialMissing) as e:
        _call(c)
    assert "connection cloudflare" in str(e.value) and "공급자 연결" in str(e.value)
    _cf_settings(ctx.settings, analysis="cloudflare")
    res = c.list_models()
    assert res["ok"] and res["configured"]["S2:analysis"]["available"] is True


def test_check_cloudflare_api_and_settings_have_no_secret(ctx, fake_cf):
    _cf_settings(ctx.settings, analysis="cloudflare")
    app.state.cf_transport = fake_cf.transport()
    try:
        client = TestClient(app)
        r = client.post("/api/settings/check-cloudflare", headers={"X-NTS-Client": "1"}).json()
        assert r["ok"] and r["configured"]["S2:analysis"]["available"]
        s = client.get("/api/settings").json()
        stages = {t["stage"]: t for t in s["text_ai"]}
        assert stages["S2:analysis"]["provider"] == "cloudflare" and stages["S2:analysis"]["model_available"] is True
        assert stages["S4:translation"]["provider"] == "groq"
        txt = json.dumps(s)
        assert CF_TOKEN not in txt and CF_ACCOUNT not in txt
    finally:
        app.state.cf_transport = None


def test_settings_validation_and_warnings(monkeypatch, tmp_path):
    """TASK-092: text-AI .env variables are not read any more (provider order, models, keys); the provider-neutral
    Cloudflare price table still is."""
    from app.config import load_settings, settings_warnings
    for k, v in {"ANALYSIS_PROVIDER": "cloudflare", "TRANSLATION_PROVIDER": "openai", "CF_MODEL_ANALYSIS": "openai/gpt-oss-120b",
                 "GROQ_MODEL_TRANSLATION": "@cf/openai/gpt-oss-20b", "CF_NEURON_PRICES": "@cf/x/y=10:20;bad",
                 "GROQ_API_KEY": "gsk_env_key_000000000000"}.items():
        monkeypatch.setenv(k, v)
    s = load_settings(tmp_path / "d", dotenv=False)
    assert s.text_provider("analysis") == "" and s.text_providers("translation") == ()
    assert s.text_model("analysis") == "" and s.cf_neuron_prices["@cf/x/y"] == (10.0, 20.0)
    assert "gsk_env_key_000000000000" not in s.secret_values() and not hasattr(s, "groq_api_key")
    w = " | ".join(settings_warnings(s))
    assert "CF_NEURON_PRICES 항목 'bad'" in w
    assert "PROVIDER" not in w and "CLOUDFLARE_ACCOUNT_ID" not in w


def test_new_wait_scopes_and_providers_have_korean_labels():
    from app.providers.base import WAIT_SCOPES, quota_scope
    from tests.test_labels_ko import _block
    L = _block("LABELS")
    assert set(WAIT_SCOPES) <= set(L["wait_scope"])
    assert {"groq", "cloudflare"} <= set(L["text_provider"])
    assert quota_scope("local CF_TPM_LIMIT reached") == "local_tpm"
    assert quota_scope("Cloudflare daily free allocation used up (3036): x") == "cf_daily"
    assert quota_scope("local CF_DAILY_NEURON_BUDGET reached (1 + ≈2 > 3 neurons today)") == "cf_budget"
    R = _block("REASONS")
    import re
    msgs = {"Cloudflare daily free allocation used up (3036): You have used up": "Cloudflare 일일 무료 할당",
            "Cloudflare capacity temporarily exceeded (3040): x": "처리 용량 부족",
            "Cloudflare 429 rate limited: slow down": "Cloudflare 분당 제한",
            "local CF_DAILY_NEURON_BUDGET reached (5 + ≈3 > 6 neurons today)": "neurons 예산"}
    for m, want in msgs.items():
        out = next((re.sub(rx, rep.replace("$", "\\"), m) for rx, rep in R["patterns"] if re.match(rx, m)), None)
        assert out and want in out, (m, out)
    assert "CLOUDFLARE_API_TOKEN is not configured" in R["exact"]


def test_settings_screen_shows_providers_in_browser(ctx, fake_cf):
    """Playwright 1280/390: the settings screen's '단계별 경로' lists each text stage with its connection/model/state and
    the Cloudflare connection card (masked key, no secret on the page), [연결 확인] reports success; no JS error, no
    sideways scroll. TASK-092: the old per-kind (.env) cards are gone."""
    from tests.test_live import live_server as _ls  # noqa: F401
    from tests.test_live_ui import NODE, _playwright_ok
    if not _playwright_ok():
        pytest.skip("node + playwright not available")
    import threading
    import time
    import socket
    import httpx
    import uvicorn
    _cf_settings(ctx.settings, analysis="cloudflare")
    app.state.cf_transport = fake_cf.transport()
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    t0 = time.time()
    while not srv.started and time.time() - t0 < 10:
        time.sleep(0.05)
    js = r"""
const {chromium}=require('playwright');const c=JSON.parse(process.env.CFG);
(async()=>{const b=await chromium.launch();const out={};const errs=[];
 for(const w of [1280,390]){const p=await b.newPage({viewport:{width:w,height:900}});
  p.on('pageerror',e=>errs.push(String(e)));p.on('console',m=>{if(m.type()==='error')errs.push(m.text())});
  await p.goto(c.base+'/#/settings');await p.waitForSelector('#route-card [data-purpose="analysis"] .route-row');
  const rows=await p.$$eval('#route-card .route-block',rs=>rs.map(r=>r.dataset.purpose+' '+r.innerText.replace(/\s+/g,' ')));
  const cf=await p.$eval('[data-conn="cloudflare"]',e=>e.innerText);
  const legacy=await p.$$eval('#text-ai, #cf-card, #nvidia-card, #text-routes, #text-ai-legacy',x=>x.length);
  await p.click('[data-conn-check="cloudflare"]');await p.waitForFunction(()=>document.body.innerText.includes('연결 확인 성공'),null,{timeout:5000}).catch(()=>{});
  await p.waitForTimeout(400);const body=await p.evaluate(()=>document.body.innerText);
  if(c.shots)await p.screenshot({path:c.shots+'/settings_'+w+'.png',fullPage:true});
  out[w]={rows,cf,legacy,html:await p.content(),ok:body.includes('연결 확인 성공'),scroll:await p.evaluate(()=>document.documentElement.scrollWidth-window.innerWidth)};
  await p.close();}
 await b.close();console.log(JSON.stringify(out));console.log(JSON.stringify({errs}));})();
"""
    try:
        cfg = {"base": f"http://127.0.0.1:{port}", "shots": os.environ.get("CF_SHOTS", "")}
        p = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=180,
                           env={**os.environ, "CFG": json.dumps(cfg), "NO_PROXY": "127.0.0.1"},
                           cwd=os.path.dirname(__file__))
    finally:
        srv.should_exit = True
        th.join(10)
        app.state.cf_transport = None
    assert p.returncode == 0, p.stderr[-3000:]
    out, errs = [json.loads(x) for x in p.stdout.strip().splitlines()]
    assert errs["errs"] == []
    for w in ("1280", "390"):
        o = out[w]
        s2 = [r for r in o["rows"] if r.startswith("analysis ")][0]
        assert "Cloudflare" in s2 and CF_120B in s2 and "사용 가능" in s2
        s4 = [r for r in o["rows"] if r.startswith("translation ")][0]
        assert "Groq" in s4 and "openai/gpt-oss-120b" in s4
        assert "키 cf_t…cdef" in o["cf"] and "DB에 저장됨" not in o["cf"] and "neurons" in o["cf"] and o["legacy"] == 0
        assert CF_TOKEN not in o["html"] and CF_ACCOUNT not in o["html"]
        assert o["ok"], o
        assert o["scroll"] <= 0, o["scroll"]
