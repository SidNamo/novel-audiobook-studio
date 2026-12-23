"""Quota waits that looked like "stopped" (server 2026-11-25 04:34/04:36, TASK-062).

The local GROQ_TPM_LIMIT (8000) pacing used to turn the job into `waiting_quota` with an English notification
("local GROQ_TPM_LIMIT reached") after nearly every request, so the user paused jobs that would have resumed within
a minute. Now per-minute waits are waited out in place (job stays running, the same chunk continues), only daily /
long / stalled waits notify (one notification per job and reason), omissions that need no speaker judgement are
filled by rule, and the screens show a Korean reason with the real resume time."""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import time

import pytest

from app.api import services
from app.processing import notify
from app.processing.s2_analysis import omitted_fill, retry_context
from app.processing.waits import wait_info
from app.providers.groq_client import GroqClient
from app.scheduler import jobs as J
from app.storage.db import utcnow
from tests.conftest import SAMPLE_EN, run_until_idle, set_limits, upload
from tests.fakes import FakeClock
from tests.test_groq_truncation import _log, _patch_estimate, _segments_in
from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_pipeline_e2e import drive_source


def _novel(n_lines: int, sfx_every: int = 0) -> str:
    out = []
    for i in range(n_lines):
        if sfx_every and i % sfx_every == sfx_every - 1:
            out.append("[Bang!]")
        elif i % 3 == 0:
            out.append(f'"Line number {i} is here," Alice said.')
        else:
            out.append(f"Bob walked {i} steps across the room.")
    return "\n".join(out) + "\n"


def _omit_first_dialogue_once(fake):
    """Scripted model: the first S2 answer leaves out one dialogue line (exactly what the server log showed:
    200 ok, finish=stop, then validation_failed "analysis omitted 1 segment(s)")."""
    state = {"n": 0, "omitted": None}

    def content(purpose, user):
        if purpose != "analysis":
            return None
        state["n"] += 1
        if state["n"] > 1:
            return None
        ans = json.loads(fake._analysis(user, ""))
        hit = next(a for a in ans["annotations"] if a["kind"] == "dialogue")
        state["omitted"] = hit["segment_id"]
        ans["annotations"] = [a for a in ans["annotations"] if a is not hit]
        return json.dumps(ans)
    return state, content


def _server_0436(ctx, fake, monkeypatch):
    """GROQ_TPM_LIMIT 8000; first answer 3670+2118 = 5788 tokens; the re-request for the omitted line no longer
    fits in the same minute (5788 + ≈2000 prompt + 550 reserved > 8000)."""
    set_limits(ctx, "groq", tpm_limit=8000)
    set_limits(ctx, "groq", max_request_tokens=7000)
    _patch_estimate(monkeypatch, 2000, 20)
    first = {"done": False}

    def usage(purpose, user, body):
        if purpose == "analysis" and not first["done"]:
            first["done"] = True
            return 3670, 2118
        return 1500, 150
    fake.usage_fn = usage


# ------------------------------------------------------------------ 04:36 regression (fake Groq + fake clock)
def test_0436_omitted_line_waits_in_place_then_only_that_line_is_asked(ctx, engine, fake_groq, clock, monkeypatch):
    _server_0436(ctx, fake_groq, monkeypatch)
    state, fake_groq.content_fn = _omit_first_dialogue_once(fake_groq)
    seen = []

    def during_wait(c):  # what the job/screens look like in the middle of the wait
        if not seen:
            j = ctx.db.one("SELECT * FROM jobs WHERE scope_type='book'")
            b = ctx.db.one("SELECT * FROM books WHERE id=?", (j["book_id"],))
            seen.append({"job": j, "wait": wait_info(j, now=c.now()), "summary": services.book_summary(ctx, b),
                         "progress": services.book_progress(ctx, b)})
    clock.on_sleep = during_wait
    b = drive_source(ctx, engine, fake_groq, text=_novel(60))
    j = J.job_for(ctx, b["id"])
    assert j["stage"] != "S2", j                                    # S2 finished: chunk 1, then chunk 2
    assert 55 <= clock.waited <= 200                                # waited for the TPM window, in place
    # never left `running`, no quota notification, no rate_limited error in errors.jsonl
    assert not [e for e in _log(ctx, "progress") if e.get("state_to") == "waiting_quota"]
    bad = ctx.db.all("SELECT title, dedupe_key FROM notifications WHERE dedupe_key LIKE '%quota%' OR title LIKE '%한도%'")
    assert not bad, bad
    assert not [e for e in _log(ctx, "errors") if e.get("error_code") == "rate_limited"]
    assert any(e.get("event_type") == "groq_pacing" and e.get("scope") == "local_tpm" for e in _log(ctx, "app"))
    # during the wait: running + Korean reason + real resume time
    w = seen[0]
    assert w["job"]["state"] == "running" and w["job"]["wait_scope"] == "local_tpm" and w["job"]["pace_until"]
    assert w["wait"]["mode"] == "pacing" and not w["wait"]["daily"]
    assert w["wait"]["text"].startswith("분당 토큰 한도 조절 중 – 약") and w["wait"]["text"].endswith("후 자동 진행")
    assert w["summary"]["current"]["wait"]["until"] == w["job"]["pace_until"]
    assert "분당 토큰 한도 조절 중" in w["progress"]["now"]["title"]
    # only the omitted line was asked again, with a small context; the first answer was bought once
    calls = [c for c in fake_groq.calls if c["purpose"] == "analysis"]
    retry = [c for c in calls if [s["segment_id"] for s in c["user"]["segments"]] == [state["omitted"]]]
    assert len(retry) == 1
    ru = retry[0]["user"]
    assert ru["recent_scenes"] == [] and len(ru["previous_segments"]) <= 5 and len(ru["following_segments_read_only"]) <= 4
    assert len([c for c in calls if _segments_in(c["user"]) > 1]) == 2   # chunk 1 (partial) + chunk 2, none twice
    sends = ctx.db.all("SELECT sends, status FROM groq_responses WHERE purpose='analysis'")
    assert all(r["sends"] == 1 for r in sends) and "partial" in {r["status"] for r in sends}
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],))
    a = ctx.db.one("SELECT * FROM source_annotations WHERE snapshot_id=? AND segment_id=?",
                   (b["s2_snapshot_id"], state["omitted"]))
    assert a["kind"] == "dialogue" and a["speaker_id"] not in ("unknown", None)
    assert j["pace_until"] is None and j["wait_since"] is None   # progress cleared the wait


def test_pause_during_pacing_is_immediate_and_resume_reuses_the_answer(ctx, engine, fake_groq, clock, monkeypatch):
    _server_0436(ctx, fake_groq, monkeypatch)
    state, fake_groq.content_fn = _omit_first_dialogue_once(fake_groq)

    def pause_now(c):
        if c.on_sleep is pause_now:
            c.on_sleep = None
            J.pause_book(ctx, ctx.db.one("SELECT book_id FROM jobs")["book_id"])
    clock.on_sleep = pause_now
    b = drive_source(ctx, engine, fake_groq, text=_novel(60))
    j = J.job_for(ctx, b["id"])
    assert j["state"] == "paused" and j["stage"] == "S2" and j["pace_until"] is None
    assert clock.waited <= 1.0                                     # the pause cut the 60 s wait after one tick
    n_before = fake_groq.count("analysis")
    assert n_before == 1                                           # only the partial first answer was bought
    J.resume_book(ctx, b["id"])
    run_until_idle(engine)
    assert J.job_for(ctx, b["id"])["stage"] != "S2"
    big = [c for c in fake_groq.calls if c["purpose"] == "analysis" and _segments_in(c["user"]) > 1]
    assert len(big) == 2                                           # resume re-used the stored first answer
    assert any(e.get("event_type") == "groq_response_reused" for e in _log(ctx, "app"))


def test_long_wait_is_handed_to_the_scheduler(ctx, engine, fake_groq, clock, monkeypatch):
    """A wait longer than GROQ_PACE_MAX_WAIT_S still becomes waiting_quota (resumes automatically)."""
    _server_0436(ctx, fake_groq, monkeypatch)
    set_limits(ctx, "groq", pace_max_wait_s=30)
    _, fake_groq.content_fn = _omit_first_dialogue_once(fake_groq)
    b = drive_source(ctx, engine, fake_groq, text=_novel(60))
    j = J.job_for(ctx, b["id"])
    assert j["state"] == "waiting_quota" and j["wait_scope"] == "local_tpm" and clock.waited == 0
    w = wait_info(j)
    assert w["mode"] == "waiting" and "분당 토큰 한도 조절 중" in w["text"]
    assert not ctx.db.one("SELECT 1 FROM notifications WHERE dedupe_key LIKE '%quota%'")  # < 3 min: silent


# ------------------------------------------------------------------ omitted segments filled by rule
def test_omitted_sound_effect_is_filled_by_rule_without_a_request(ctx, engine, fake_groq):
    def content(purpose, user):
        if purpose != "analysis":
            return None
        ans = json.loads(fake_groq._analysis(user, ""))
        sfx = {s["segment_id"] for s in user["segments"] if s.get("hint") == "sound_effect"}
        ans["annotations"] = [a for a in ans["annotations"] if a["segment_id"] not in sfx]
        return json.dumps(ans)
    fake_groq.content_fn = content
    b = drive_source(ctx, engine, fake_groq, text=_novel(30, sfx_every=7))
    assert J.job_for(ctx, b["id"])["stage"] != "S2"
    calls = [c for c in fake_groq.calls if c["purpose"] == "analysis"]
    sfx_ids = {s["segment_id"] for c in calls for s in c["user"]["segments"] if s.get("hint") == "sound_effect"}
    sent = [s["segment_id"] for c in calls for s in c["user"]["segments"]]
    assert sfx_ids and len(sent) == len(set(sent))                 # no segment was asked twice (no re-request)
    for sid in sfx_ids:
        a = ctx.db.one("SELECT * FROM source_annotations WHERE snapshot_id=? AND segment_id=?", (b["s2_snapshot_id"], sid))
        assert (a["kind"], a["speaker_id"], a["needs_review"]) == ("sound_effect", "narrator", 0)
        assert json.loads(a["model_values"])["source"] == "rule:omitted_fill"
    ev = [e for e in _log(ctx, "app") if e.get("event_type") == "s2_omitted_filled"]
    assert ev and ev[0]["counts"]["re_requested"] == 0


def test_omitted_fill_rules_and_small_retry_context():
    f = omitted_fill
    assert f({"segment_id": "a", "hint": "title", "text": "Chapter 2"})["kind"] == "title"
    assert f({"segment_id": "a", "hint": "system", "text": "[Level up]"})["speaker_id"] == "system"
    br = f({"segment_id": "a", "hint": "bracket", "text": "[author's note]"})
    assert br["kind"] == "narration" and br["confidence"] == 0.6 and not br["needs_review"]
    assert f({"segment_id": "a", "hint": "dialogue", "text": "\"Hi.\""}) is None
    assert f({"segment_id": "a", "hint": "thought", "text": "Hmm"}) is None
    assert f({"segment_id": "a", "hint": "bracket", "text": "[“Who?”]"}) is None    # quote → speaker needed
    segs = [{"segment_id": f"s{i}", "text": "x" * 400, "hint": None} for i in range(20)]
    ctx = {"previous": [{"segment_id": "p", "text": "y" * 300}], "following": [{"segment_id": "f", "text": "z"}],
           "recent_scenes": [{"summary": "s"}], "scene_summary": "chapter"}
    r = retry_context(ctx, segs, {"s10"}, {"s9": {"speaker_id": "char_001", "kind": "dialogue"}})
    assert [p["segment_id"] for p in r["previous"]] == ["s7", "s8", "s9"] and r["previous"][-1]["speaker_id"] == "char_001"
    assert [x["segment_id"] for x in r["following"]] == ["s11", "s12"] and r["recent_scenes"] == []
    assert all(len(p["text"]) <= 200 for p in r["previous"]) and r["scene_summary"] == "chapter"
    r0 = retry_context(ctx, segs, {"s0"}, {})
    assert r0["previous"][0]["segment_id"] == "p"                  # chunk start: one step into the previous chunk


# ------------------------------------------------------------------ client: short Groq 429 waited in place
def test_groq_minute_429_is_waited_in_place_and_resent(ctx, fake_groq):
    c = GroqClient(ctx.settings, ctx.db, ctx.log, transport=fake_groq.transport())
    clk = FakeClock()
    c.now, c.sleep = clk.now, clk.sleep
    events = []
    c.wait_hook = lambda ev, scope, until, msg: events.append((ev, scope)) or True
    fake_groq.forced.append((429, {"error": {"message": "Rate limit reached for model `m` on tokens per minute (TPM): "
                                             "Limit 8000, Used 7000, Requested 2000."}}, {"retry-after": "7"}))
    data, info = c.chat_json(stage="S2", purpose="analysis", model="m", book_id="b",
                             messages=[{"role": "system", "content": "You annotate a novel"},
                                       {"role": "user", "content": json.dumps({"character_registry": [],
                                                                               "segments": []})}])
    assert info["cached"] is False and 6.5 <= clk.waited <= 8
    assert events[0] == ("start", "groq_tpm") and events[-1][0] == "end"
    # without a hook (API request, not a worker job) the same 429 is raised as before
    c.wait_hook = None
    fake_groq.forced.append((429, {"error": {"message": "slow down"}}, {"retry-after": "7"}))
    from app.providers.base import QuotaExceeded
    with pytest.raises(QuotaExceeded) as e:
        c.chat_json(stage="S2", purpose="analysis", model="m2", book_id="b",
                    messages=[{"role": "system", "content": "x"}, {"role": "user", "content": "{}"}])
    assert e.value.scope == "groq_429" and not e.value.daily
    # a daily limit is never waited in place
    c.wait_hook = lambda *a: True
    fake_groq.forced.append((429, {"error": {"message": "Rate limit reached on tokens per day (TPD)"}},
                             {"retry-after": "20"}))
    with pytest.raises(QuotaExceeded) as e:
        c.chat_json(stage="S2", purpose="analysis", model="m3", book_id="b",
                    messages=[{"role": "system", "content": "x"}, {"role": "user", "content": "{}"}])
    assert e.value.scope == "groq_tpd" and e.value.daily


# ------------------------------------------------------------------ notification policy
def _quota(ctx, jid, scope, wait_s):
    J.set_state(ctx, jid, "waiting_quota", waiting_reason="waiting_quota", detail=f"{scope} wait",
                next_retry_at=time.time() + wait_s, wait_scope=scope)


def _qn(ctx):
    return ctx.db.all("SELECT * FROM notifications WHERE dedupe_key LIKE '%:quota:%' ORDER BY id")


def test_quota_notifications_only_for_daily_long_or_stalled_and_deduplicated(ctx):
    book = upload(ctx, SAMPLE_EN)
    jid = J.job_for(ctx, book["id"])["id"]
    for scope in ("local_tpm", "local_rpm", "groq_tpm", "groq_429"):    # short per-minute waits: silent
        _quota(ctx, jid, scope, 45)
        with ctx.db.tx():
            ctx.db.execute("UPDATE jobs SET state='running' WHERE id=?", (jid,))
    assert _qn(ctx) == []
    _quota(ctx, jid, "groq_429", 600)                                  # long wait: one notification
    _quota(ctx, jid, "groq_429", 540)                                  # same reason again: updated, not added
    n = _qn(ctx)
    assert len(n) == 1 and n[0]["kind"] == "info" and "약 9분" in n[0]["title"] and n[0]["read_at"] is None
    # repeated short waits without progress for > 10 min → one "stalled" notification
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=11)).isoformat(timespec="milliseconds")
    with ctx.db.tx():
        ctx.db.execute("UPDATE jobs SET wait_since=? WHERE id=?", (old, jid))
    _quota(ctx, jid, "local_tpm", 40)
    _quota(ctx, jid, "local_tpm", 40)
    n = _qn(ctx)
    assert len(n) == 2 and n[1]["dedupe_key"].endswith(":quota:stalled") and "11분째" in n[1]["message"]
    _quota(ctx, jid, "groq_tpd", 3 * 3600)                             # daily limit: warning
    n = _qn(ctx)
    assert n[-1]["kind"] == "warning" and "일일 토큰 한도 소진" in n[-1]["title"] and "재설정까지 약 3시간" in n[-1]["message"]
    assert not any("GROQ_TPM_LIMIT reached" in (x["message"] or "") for x in n)   # no raw English text
    J.pause_book(ctx, book["id"])                                       # the situation ended → resolved
    assert all(x["read_at"] for x in _qn(ctx))
    assert J.job_for(ctx, book["id"])["wait_since"] is None


def test_pacing_stall_notifies_once(ctx, engine, fake_groq, clock, monkeypatch):
    """In-place pacing for 10+ minutes without progress also tells the user (once)."""
    book = upload(ctx, SAMPLE_EN)
    jid = J.job_for(ctx, book["id"])["id"]
    hook = engine._wait_hook(J.job_for(ctx, book["id"]))
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=12)).isoformat(timespec="milliseconds")
    with ctx.db.tx():
        ctx.db.execute("UPDATE jobs SET state='running', wait_since=? WHERE id=?", (old, jid))
    for _ in range(3):
        assert hook("start", "local_tpm", time.time() + 40, "local GROQ_TPM_LIMIT reached")
        assert hook("end", "local_tpm", time.time(), "")
    n = _qn(ctx)
    assert len(n) == 1 and n[0]["dedupe_key"] == f"{jid}:quota:stalled"


def test_v9_marks_old_short_wait_notifications_read(tmp_path):
    from app.storage.db import SCHEMA_V9, Database, _split_sql
    db = Database(tmp_path / "x.db")
    db.migrate()
    now = utcnow()
    with db.tx():
        for key, msg in (("j1:waiting_quota:waiting_quota:S2", "local GROQ_TPM_LIMIT reached · 한도가 회복되면 …"),
                         ("j1:waiting_quota:waiting_quota:S4", "Groq 429 rate limited: … tokens per day (TPD) …"),
                         ("j1:waiting_review:x:S3", "확인 필요")):
            db.insert("notifications", {"kind": "info", "title": "t", "message": msg, "dedupe_key": key,
                                        "created_at": now, "updated_at": now})
        db.execute(_split_sql(SCHEMA_V9)[-1])
    rows = {r["dedupe_key"]: r["read_at"] for r in db.all("SELECT * FROM notifications")}
    assert rows["j1:waiting_quota:waiting_quota:S2"] and not rows["j1:waiting_quota:waiting_quota:S4"]
    assert not rows["j1:waiting_review:x:S3"]


# ------------------------------------------------------------------ API + screens
def test_wait_shown_in_api_and_not_a_todo(ctx):
    from app.api import main
    book = upload(ctx, SAMPLE_EN)
    with ctx.db.tx():
        ctx.db.execute("UPDATE jobs SET stage='S2', state='running', pace_until=?, wait_scope='local_tpm' WHERE book_id=?",
                       (time.time() + 42, book["id"]))
    row = [r for r in main.jobs_view() if r["book_id"] == book["id"]][0]
    assert row["wait"]["mode"] == "pacing" and row["wait"]["label"] == "분당 토큰 한도 조절 중"
    d = main.dashboard()
    assert d["books"][0]["current"]["wait"]["scope"] == "local_tpm" and d["todo"] == []
    with ctx.db.tx():
        ctx.db.execute("UPDATE jobs SET state='waiting_quota', waiting_reason='waiting_quota', pace_until=NULL, "
                       "wait_scope='groq_rpd', next_retry_at=? WHERE book_id=?", (time.time() + 7200, book["id"]))
    d = main.dashboard()
    w = d["books"][0]["current"]["wait"]
    assert w["daily"] and "일일 요청 한도 소진" in w["text"] and len(d["todo"]) == 1   # daily: shown as to-do


def test_wait_display_in_browser(ctx, live_server):  # noqa: F811
    """Playwright 1280/390 px: job controls, job list, dashboard and overview show the Korean reason with a live
    countdown; per-minute pacing and the daily limit look different; no JS errors, no horizontal scroll."""
    from tests.test_live_ui import NODE, _playwright_ok
    if not _playwright_ok():
        pytest.skip("node + playwright not available")
    book = upload(ctx, SAMPLE_EN)
    js = r"""
const {chromium}=require('playwright');const c=JSON.parse(process.env.CFG);
(async()=>{const b=await chromium.launch();const errs=[];const out={};
 for(const [w,hh] of [[1280,900],[390,844]]){const ctx=await b.newContext({viewport:{width:w,height:hh}});const p=await ctx.newPage();
  p.on('pageerror',e=>errs.push(w+': '+e.message));p.on('console',m=>{if(m.type()==='error')errs.push(w+': '+m.text());});
  const res={};
  for(const [name,hash] of [['overview','#/book/'+c.book],['review','#/book/'+c.book+'/review/S2'],['jobs','#/jobs'],['dashboard','#/']]){
   await p.goto(c.base+'/'+hash);await p.waitForSelector('.waitline',{timeout:15000});
   const t1=await p.$$eval('.waitline',els=>els.map(e=>[e.className,e.textContent]));await p.waitForTimeout(2100);
   const t2=await p.$$eval('.waitline .wt',els=>els.map(e=>e.textContent));
   res[name]={t1,t2,scroll:await p.evaluate(()=>document.documentElement.scrollWidth-window.innerWidth)};
   if(c.shots&&name==='overview')await p.screenshot({path:c.shots+'/wait_'+name+'_'+w+'.png'});}
  out['minute_'+w]=res;await ctx.close();}
 console.log(JSON.stringify(out));
 await b.close();console.log(JSON.stringify({errs}));})();
"""
    jid = J.job_for(ctx, book["id"])["id"]
    with ctx.db.tx():
        ctx.db.execute("UPDATE jobs SET stage='S2', state='running', pace_until=?, wait_scope='local_tpm', "
                       "completed_units=3, total_units=16 WHERE id=?", (time.time() + 50, jid))
    cfg = {"base": str(live_server.base_url).rstrip("/"), "book": book["id"], "shots": os.environ.get("WAIT_SHOTS", "")}
    env = {**os.environ, "CFG": json.dumps(cfg), "NO_PROXY": "127.0.0.1"}
    p = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=180, env=env,
                       cwd=os.path.dirname(__file__))
    assert p.returncode == 0, p.stderr[-2000:]
    res, errs = [json.loads(x) for x in p.stdout.strip().splitlines()]
    assert errs["errs"] == []
    for w in ("minute_1280", "minute_390"):
        for name, r in res[w].items():
            assert r["t1"], (w, name)
            cls, txt = r["t1"][0]
            assert "minute" in cls and txt.startswith("분당 토큰 한도 조절 중 – 약") and "초 후 자동 진행" in txt, (w, name, txt)
            assert "재개 예정" in txt and r["t2"][0] != txt.split(" · ")[0]   # the countdown moved
            assert r["scroll"] <= 0, (w, name, r["scroll"])
    # daily limit: a different, prominent line
    with ctx.db.tx():
        ctx.db.execute("UPDATE jobs SET state='waiting_quota', waiting_reason='waiting_quota', pace_until=NULL, "
                       "wait_scope='groq_tpd', next_retry_at=?, detail=? WHERE id=?",
                       (time.time() + 3 * 3600, "Groq 429 rate limited: Rate limit reached on tokens per day (TPD)", jid))
    js2 = r"""
const {chromium}=require('playwright');const c=JSON.parse(process.env.CFG);
(async()=>{const b=await chromium.launch();const errs=[];const out={};
 for(const [w,hh] of [[1280,900],[390,844]]){const p=await (await b.newContext({viewport:{width:w,height:hh}})).newPage();
  p.on('pageerror',e=>errs.push(e.message));p.on('console',m=>{if(m.type()==='error')errs.push(m.text());});
  for(const hash of ['#/jobs','#/book/'+c.book]){await p.goto(c.base+'/'+hash);await p.waitForSelector('.waitline');
   out[w+hash]=await p.$$eval('.waitline',els=>els.map(e=>[e.className,e.textContent]));
   if(c.shots)await p.screenshot({path:c.shots+'/wait_daily_'+w+'_'+(hash.length>8?'book':'jobs')+'.png'});}}
 console.log(JSON.stringify(out));await b.close();console.log(JSON.stringify({errs}));})();
"""
    p = subprocess.run([NODE, "-e", js2], capture_output=True, text=True, timeout=180, env=env,
                       cwd=os.path.dirname(__file__))
    assert p.returncode == 0, p.stderr[-2000:]
    res, errs = [json.loads(x) for x in p.stdout.strip().splitlines()]
    assert errs["errs"] == []
    for k, lines in res.items():
        cls, txt = lines[0]
        assert "daily" in cls and txt.startswith("Groq 일일 토큰 한도 소진 – 재설정까지 약 3시간"), (k, txt)


# ------------------------------------------------------------------ request budget vs TPM (no endless wait)
def test_request_larger_than_tpm_is_split_not_waited_forever(ctx, engine, fake_groq, clock, monkeypatch):
    """GROQ_TPM_LIMIT 6000 with GROQ_MAX_REQUEST_TOKENS 7000 (e.g. a smaller-TPM model): before, a 7000-token
    request waited for a window that can never hold it. Now the budget shrinks to 0.9 × TPM and S2 splits."""
    from app.config import settings_warnings
    set_limits(ctx, "groq", tpm_limit=6000)
    set_limits(ctx, "groq", max_request_tokens=7000)
    _patch_estimate(monkeypatch, 2457, 50)
    fake_groq.usage_fn = lambda purpose, user, body: (2210 + 50 * _segments_in(user), 40 * _segments_in(user) + 50) \
        if purpose == "analysis" else (300, 200)
    b = drive_source(ctx, engine, fake_groq, text=_novel(60))
    assert J.job_for(ctx, b["id"])["stage"] != "S2", J.job_for(ctx, b["id"])
    est = [r["estimated_tokens"] for r in ctx.db.all("SELECT estimated_tokens FROM api_requests WHERE stage='S2'")]
    assert est and max(est) <= 5400                                # every request fits 0.9 × TPM
    assert clock.waited < 3600                                     # paced, finite
    assert any(e.get("event_type") == "s2_request_split" for e in _log(ctx, "app"))
    w = settings_warnings(ctx.settings)
    assert any("요청당 최대 토큰(7000) ≥ 분당 토큰(TPM 6000)" in x for x in w)
    from app.api import main
    assert main.get_settings_view()["warnings"] == w                # shown on the settings screen


def test_budget_follows_the_models_groq_tpm_and_oversized_request_raises_split(ctx, fake_groq):
    from app.providers.base import RequestTooLarge
    c = GroqClient(ctx.settings, ctx.db, ctx.log, transport=fake_groq.transport())
    assert c.request_budget("m") == 7000
    with ctx.db.tx():  # Groq reported a 2K TPM for this model (x-ratelimit-limit-tokens)
        ctx.db.execute("INSERT INTO rate_limits(provider,model,limit_tokens,updated_at) VALUES('groq','small',2000,?)",
                       (utcnow(),))
    assert c.request_budget("small") == 1800 and c.request_budget("m") == 7000
    with pytest.raises(RequestTooLarge):
        c.check_limits("small", 2500)                              # never fits a window → split, not QuotaExceeded
    set_limits(ctx, "groq", tpm_limit=3000)
    with pytest.raises(RequestTooLarge):
        c.check_limits("m", 3200)
    with pytest.raises(RequestTooLarge):                           # prompt alone above the shrunken budget
        c.chat_json(stage="S2", purpose="analysis", model="small", book_id="b",
                    messages=[{"role": "system", "content": "x" * 6000}, {"role": "user", "content": "{}"}])
    assert fake_groq.calls == []
