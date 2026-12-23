"""Independent text-AI workers (TASK-077 stage 4, LLM_WORKERS=on): the engine queues every Groq call in llm_tasks
and a separate worker (own client, own status row) makes it. Covered with the fake Groq server: a source pipeline
(S1→S3) gives the same result and the same number of HTTP calls as in-process, every call carries worker_id /
execution_id / task_id and usage_source; an invalid answer is re-sent once (MAX_SENDS) through the queue; a daily
limit reaches the job as waiting_quota; no live worker → the job waits (resource) with a Korean reason; a worker that
dies holding a call loses it to another worker after the lease and its late result is discarded (one result, usage
of each real HTTP call recorded once); the worker status row names provider, models and purposes."""
from __future__ import annotations

import threading
import time

import pytest

from app.providers import llm_queue as LQ
from app.providers.text_ai import make_client
from app.scheduler import jobs as J
from app.storage.db import jload
from tests.conftest import run_until_idle, upload
from tests.test_pipeline_e2e import drive_source


def _until(fn, timeout=20.0, what="condition"):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.05)
    raise AssertionError(f"timeout waiting for {what}")


class _Run:
    def __init__(self, ctx, fake_groq, name="w1", clock=None):
        client = make_client("groq", ctx.settings, ctx.db, ctx.log, transport=fake_groq.transport())
        if clock is not None:
            client.now, client.sleep = clock.now, clock.sleep
        self.w = LQ.LLMWorker(ctx, "groq", client=client, name=name)
        self.t = threading.Thread(target=self.w.run_forever, daemon=True)
        self.t.start()
        _until(lambda: LQ.online(ctx, "groq"), what="worker online")

    def stop(self):
        self.w.stop()
        self.t.join(timeout=10)


@pytest.fixture
def llm_on(ctx, engine, clock):
    ctx.settings.llm_workers = "on"
    ctx.settings.llm_no_worker_wait_s = 1.0
    engine.p._cache.pop("groq", None)                    # the engine fixture made an in-process client already
    engine.p.groq.now, engine.p.groq.sleep = clock.now, clock.sleep
    assert isinstance(engine.p.groq, LQ.QueuedChatClient)
    runs: list[_Run] = []
    yield runs
    for r in runs:
        r.stop()


def test_source_pipeline_through_the_worker(ctx, engine, fake_groq, llm_on, clock):
    llm_on.append(_Run(ctx, fake_groq, clock=clock))
    b = drive_source(ctx, engine, fake_groq)
    assert b["s2_snapshot_id"]
    rows = ctx.db.all("SELECT * FROM api_requests")
    assert rows and len(rows) == len(fake_groq.calls)                 # every HTTP call in the ledger, once
    assert all(r["worker_id"] == "llm:groq:w1" and r["execution_id"] and r["task_id"] for r in rows)
    assert all(r["usage_source"] == "actual" for r in rows if r["http_status"] == 200)
    tasks = ctx.db.all("SELECT * FROM llm_tasks")
    assert tasks and all(t["state"] == "done" and t["consumed_at"] for t in tasks)
    st = ctx.db.one("SELECT * FROM worker_status WHERE worker_id='llm:groq:w1'")
    info = jload(st["info"])
    assert st["role"] == "llm" and info["provider"] == "groq" and "openai/gpt-oss-120b" in info["models"]
    assert "analysis" in info["purposes"] and llm_on[0].w.counts["done"] == len(tasks)   # the row lags ≤ 5 s


def test_invalid_answer_resent_once_through_the_queue(ctx, engine, fake_groq, llm_on, clock):
    llm_on.append(_Run(ctx, fake_groq, clock=clock))
    bad = {"n": 0}

    def content(purpose, user):
        if purpose == "analysis" and bad["n"] < 1:
            bad["n"] += 1
            return '{"oops": true}'
        return None
    fake_groq.content_fn = content
    b = drive_source(ctx, engine, fake_groq)
    assert b["s2_snapshot_id"] and fake_groq.count("analysis") >= 2
    st = [r["status"] for r in ctx.db.all("SELECT status FROM groq_responses WHERE purpose='analysis'")]
    assert "invalid" not in st or st.count("invalid") <= 1


def test_daily_limit_reaches_the_job_as_waiting_quota(ctx, engine, fake_groq, llm_on, clock):
    llm_on.append(_Run(ctx, fake_groq, clock=clock))
    fake_groq.forced.append((429, {"error": {"message": "Rate limit reached on tokens per day (TPD): Limit 1, Used 1",
                                             "code": "rate_limit_exceeded"}}, {"retry-after": "7200"}))
    b = upload(ctx, "Chapter 1\n\nAlice opened the door.\n\"Hi,\" Bob said.\n", target="ko")
    run_until_idle(engine)
    j = J.job_for(ctx, b["id"])
    assert j["state"] == "waiting_quota", (j["stage"], j["state"], j["detail"])


def test_no_worker_means_waiting_resource_with_a_reason(ctx, engine, fake_groq, llm_on):
    b = upload(ctx, "Chapter 1\n\nAlice opened the door.\n\"Hi,\" Bob said.\n", target="ko")
    run_until_idle(engine)
    j = J.job_for(ctx, b["id"])
    assert j["state"] == "waiting_resource" and "worker-llm" in (j["detail"] or ""), (j["state"], j["detail"])
    assert not fake_groq.calls                                        # nobody called Groq in-process


def test_dead_worker_loses_the_call_and_its_late_result_is_discarded(ctx, fake_groq):
    ctx.settings.llm_task_lease_s = 0.3
    real = make_client("groq", ctx.settings, ctx.db, ctx.log, transport=fake_groq.transport())
    q = LQ.QueuedChatClient(real, ctx)
    msgs = [{"role": "system", "content": "conservative proofreading"},
            {"role": "user", "content": '{"segments": [{"segment_id": "s1", "text": "teh cat"}]}'}]
    kw = dict(stage="S1", purpose="preprocess", model="openai/gpt-oss-20b", messages=msgs, book_id="b1",
              unit_id="u1", max_tokens=600)
    a = LQ.LLMWorker(ctx, "groq", client=make_client("groq", ctx.settings, ctx.db, ctx.log,
                                                    transport=fake_groq.transport()), name="a")
    a.heartbeat()
    res: dict = {}
    th = threading.Thread(target=lambda: res.setdefault("v", q.chat_json(**kw)), daemon=True)
    th.start()
    t1 = _until(lambda: a.claim(), what="a claims")                 # a takes the call … and dies before answering
    time.sleep(0.4)                                                  # its lease runs out
    b = LQ.LLMWorker(ctx, "groq", client=make_client("groq", ctx.settings, ctx.db, ctx.log,
                                                    transport=fake_groq.transport()), name="b")
    b.heartbeat()
    _until(lambda: b.step(), what="b finishes it")
    th.join(timeout=10)
    data, info = res["v"]
    assert data["proposals"][0]["proposed"] == "the"
    row = ctx.db.one("SELECT * FROM llm_tasks WHERE id=?", (t1["id"],))
    assert row["worker_id"] == "llm:groq:b" and row["attempts"] == 2 and row["execution_id"] != t1["execution_id"]
    # a comes back with its (late) result: it is not stored over b's
    a.current = None
    with ctx.db.tx():
        n = ctx.db.execute("UPDATE llm_tasks SET state='done', result='{}' WHERE id=? AND execution_id=? AND "
                           "state='running'", (t1["id"], t1["execution_id"])).rowcount
    assert n == 0 and jload(ctx.db.one("SELECT result FROM llm_tasks WHERE id=?", (t1["id"],))["result"])["data"]
    assert ctx.db.scalar("SELECT COUNT(*) FROM api_requests") == len(fake_groq.calls) == 1


def test_off_by_default_changes_nothing(ctx, engine, fake_groq):
    assert ctx.settings.llm_workers == "off"
    drive_source(ctx, engine, fake_groq)
    assert not ctx.db.all("SELECT 1 FROM llm_tasks")
    assert all(r["worker_id"] is None and r["usage_source"] in ("actual", "estimated", "unknown")
               for r in ctx.db.all("SELECT * FROM api_requests"))
