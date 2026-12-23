"""Usage dashboard (TASK-077 stage 5): /api/usage sums text-AI calls by period and by worker / provider / model /
purpose – tokens only from provider-reported usage, estimates and unknown apart (unknown never 0), re-requests of the
same unit counted, rows older than the period left out; TTS by engine with characters, audio seconds and throughput;
the free-limit list says where each number comes from; /api/workers shows text-AI workers with provider, models,
purposes, the call in progress and 24 h numbers. Browser check of the worker page at 1280 / 390 px."""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.providers import llm_queue as LQ
from app.storage.db import jdump, new_id, utcnow
from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok

SCRIPT = Path(__file__).parent / "e2e" / "usage_ui.js"


def _req(ctx, *, provider="groq", worker=None, source="actual", status="ok", unit="u1", purpose="analysis",
         started=None, tokens=(100, 50), est=None, neurons=None, model="openai/gpt-oss-120b"):
    with ctx.db.tx():
        ctx.db.insert("api_requests", {
            "id": new_id("req"), "book_id": "b1", "stage": "S2", "purpose": purpose, "provider": provider,
            "model": model, "unit_id": unit, "snapshot_id": "s2", "started_at": started or utcnow(), "finished_at": utcnow(),
            "status": status, "http_status": 200 if status == "ok" else 429, "latency_ms": 1000,
            "prompt_tokens": tokens[0] if source == "actual" else None,
            "completion_tokens": tokens[1] if source == "actual" else None,
            "total_tokens": sum(tokens) if source == "actual" else None, "usage_known": 1 if source == "actual" else 0,
            "estimated_tokens": est, "usage_source": source, "worker_id": worker, "neurons_est": neurons})


def _seed(ctx):
    _req(ctx, worker="llm:groq:a")
    _req(ctx, worker="llm:groq:a", unit="u1")                                # same unit again = re-request
    _req(ctx, worker="llm:groq:a", status="http_429", source="unknown", unit="u2")
    _req(ctx, worker=None, source="estimated", est=777, unit="u3")
    _req(ctx, provider="cloudflare", worker="llm:cloudflare:b", neurons=12.5, model="@cf/openai/gpt-oss-120b")
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3)).isoformat(timespec="milliseconds")
    _req(ctx, worker="llm:groq:a", started=old, unit="old")


def test_text_usage_rules(ctx):
    _seed(ctx)
    api = TestClient(app, headers={"X-NTS-Client": "1"})
    d = api.get("/api/usage", params={"period": "today", "group": "worker"}).json()
    by = {r["key"]: r for r in d["text"]}
    a = by["llm:groq:a"]
    assert a["requests"] == 3 and a["ok"] == 2 and a["failed"] == 1 and a["resends"] == 1
    assert a["total_tokens"] == 300 and a["usage_actual"] == 2 and a["usage_unknown"] == 1   # unknown is not 0 tokens
    inproc = by["worker (서버 안)"]
    assert inproc["usage_estimated"] == 1 and inproc["estimated_tokens"] == 777 and inproc["total_tokens"] == 0
    assert by["llm:cloudflare:b"]["neurons_est"] == 12.5 and by["llm:cloudflare:b"]["usd_est"] > 0
    d7 = api.get("/api/usage", params={"period": "7d", "group": "provider"}).json()
    assert {r["key"]: r["requests"] for r in d7["text"]} == {"groq": 5, "cloudflare": 1}
    assert api.get("/api/usage", params={"period": "year"}).status_code == 400
    assert any("0으로 보지 않음" in n for n in d["notes"])


def test_tts_usage_and_limits(ctx):
    now = utcnow()
    for dev, wid, lens in (("alibaba-cloud", "alibaba-cloud", [24000 * 3]), ("cpu", "pc", [24000, 24000])):
        with ctx.db.tx():
            ctx.db.insert("tts_tasks", {"id": new_id("tt"), "task_key": new_id("k"), "kind": "clone", "model": "m",
                                        "model_type": "base", "payload": jdump({"texts": ["가나다"] * len(lens),
                                                                                **({"instructions": ["x"]} if dev != "cpu" else {})}),
                                        "state": "done", "attempts": 1, "worker_id": wid, "created_at": now,
                                        "updated_at": now, "done_at": now,
                                        "result_meta": jdump({"lengths": lens, "sample_rate": 24000, "wall_ms": 1500,
                                                              "device": dev, "worker_name": wid})})
        with ctx.db.tx():
            ctx.db.execute("INSERT INTO rate_limits(provider, model, limit_requests, remaining_requests, limit_tokens, "
                           "remaining_tokens, updated_at) VALUES('groq','openai/gpt-oss-120b',1000,990,8000,7000,?) "
                           "ON CONFLICT(provider, model) DO NOTHING", (now,))
    api = TestClient(app, headers={"X-NTS-Client": "1"})
    d = api.get("/api/usage", params={"group": "provider"}).json()
    tts = {r["key"]: r for r in d["tts"]}
    assert tts["alibaba"]["audio_s"] == 3.0 and tts["alibaba"]["throughput"] == 2.0 and tts["alibaba"]["with_instruction"] == 1
    assert tts["nts-worker"]["texts"] == 2 and tts["nts-worker"]["chars"] == 6
    lim = d["limits"]
    assert lim[0]["source"] == "provider_headers" and lim[0]["remaining_tokens"] == 7000 and "확인 불가" in lim[0]["note"]


def test_workers_view_shows_text_ai_workers(ctx):
    w = LQ.LLMWorker(ctx, "groq", client=object(), name="w9")
    w.current = {"task_id": "lt_1", "execution_id": "ex_1", "stage": "S2", "purpose": "analysis", "book_id": "b1",
                 "unit_id": "s2_0001", "model": "openai/gpt-oss-120b", "since": utcnow()}
    w.heartbeat()
    _req(ctx, worker=w.id)
    _req(ctx, worker=w.id, status="http_429", source="unknown", unit="u9")
    with ctx.db.tx():
        ctx.db.insert("llm_tasks", {"id": "lt_1", "task_key": "k1", "provider": "groq", "spec": "{}", "state": "queued",
                                    "created_at": utcnow(), "updated_at": utcnow()})
    d = TestClient(app, headers={"X-NTS-Client": "1"}).get("/api/workers").json()
    card = next(x for x in d["workers"] if x["kind"] == "llm")
    assert card["state"] == "online" and card["phase"] == "requesting" and card["busy"]
    l = card["llm"]
    assert l["provider"] == "groq" and "analysis" in l["purposes"] and l["current"]["unit_id"] == "s2_0001"
    assert l["day"]["requests"] == 2 and l["day"]["failed"] == 1 and l["day"]["unknown_usage"] == 1
    assert l["recent_errors"][0]["status"] == "http_429"
    assert d["queue"]["llm"]["groq"]["queued"] == 1
    w.heartbeat(stopped=True)
    d = TestClient(app, headers={"X-NTS-Client": "1"}).get("/api/workers").json()
    assert next(x for x in d["workers"] if x["kind"] == "llm")["state"] == "gone"


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_usage_panel_and_llm_card_ui(ctx, live_server):  # noqa: F811
    ctx.settings.live_check_s = 0.3
    _seed(ctx)
    w = LQ.LLMWorker(ctx, "groq", client=object(), name="w9")
    w.heartbeat()
    cfg = {"base": str(live_server.base_url).rstrip("/"), "shots": os.environ.get("US_UI_SHOTS", "")}
    env = {**os.environ, "US_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=300, env=env, cwd=str(SCRIPT.parent))
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    for x in (1280, 390):
        c = res["checks"][f"w{x}"]
        assert c and "사용량" in c["usage"] and "llm:groq:a" in c["usage_worker"] and "확인 불가" in c["usage"], c
        assert "텍스트 AI 워커" in c["cards"] and "Groq" in c["cards"] and c["wide"] is False, c
