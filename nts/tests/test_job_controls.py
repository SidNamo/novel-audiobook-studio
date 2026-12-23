"""Job control toggle (TASK-062, user: "시작, 일시정지, 취소 버튼 뭐가 눌린 건지, 지금 상태가 뭔지 헷갈려").

The current mode looks pressed ([▶ 진행] / [⏸ 일시정지] / [■ 취소]), a large Korean status line says what is happening,
and a pause/cancel asked while a worker still holds the job shows "요청됨" (pending) until the worker lets go."""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time

import pytest

from app.api import services
from app.scheduler import jobs as J
from app.storage.db import Database
from tests.conftest import SAMPLE_EN, upload
from tests.test_live import live_server  # noqa: F401  (fixture)


def _hold(db, jid, owner="w1"):
    """A worker holds the job (lease) and is processing a unit."""
    with db.tx():
        db.execute("UPDATE jobs SET state='running', stage='S2', lease_owner=?, lease_until=?, completed_units=3, "
                   "total_units=14, unit_type='chunk', last_completed_unit_id='s2_prep_v01_000003' WHERE id=?",
                   (owner, time.time() + 300, jid))


def test_control_info_pending_and_queue(ctx):
    book = upload(ctx, SAMPLE_EN)
    jid = J.job_for(ctx, book["id"])["id"]
    _hold(ctx.db, jid)
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],))
    cur = services.book_summary(ctx, b)["current"]
    assert cur["control"] == {"mode": "run", "pending": None, "lease_active": True, "queue_pos": None}
    J.pause_book(ctx, book["id"])                     # the worker is mid-unit → requested, not yet applied
    cur = services.book_summary(ctx, b)["current"]
    assert cur["state"] == "paused" and cur["control"]["mode"] == "pause" and cur["control"]["pending"] == "pause"
    J.release(ctx, jid, "w1")                         # unit finished → applied
    cur = services.book_summary(ctx, b)["current"]
    assert cur["control"]["pending"] is None and cur["control"]["mode"] == "pause"
    J.resume_book(ctx, book["id"])
    cur = services.book_summary(ctx, b)["current"]
    assert cur["control"]["mode"] == "run" and cur["control"]["queue_pos"] == 1 and cur["link"].endswith("/review/S2")
    # no worker holds it → a pause applies at once (nothing pending)
    J.pause_book(ctx, book["id"])
    assert services.book_summary(ctx, b)["current"]["control"]["pending"] is None
    J.resume_book(ctx, book["id"])
    _hold(ctx.db, jid)
    J.cancel_book(ctx, book["id"])
    c = services.book_summary(ctx, b)["current"]["control"]
    assert (c["mode"], c["pending"]) == ("cancel", "cancel")
    from app.api import main
    row = [r for r in main.jobs_view() if r["id"] == jid][0]
    assert row["control"]["pending"] == "cancel"


def test_job_control_flow_in_browser(ctx, live_server):  # noqa: F811
    """Playwright 1280/390: running → 일시정지 요청됨 → 일시정지됨 → ▶ 진행 → 대기 → 진행 중, and the cancel flow.
    A fake worker thread (own DB connection) applies a pause/cancel 1.5 s after it was asked and claims a queued
    job, like the real worker does at the end of its unit."""
    from tests.test_live_ui import NODE, _playwright_ok
    if not _playwright_ok():
        pytest.skip("node + playwright not available")
    book = upload(ctx, SAMPLE_EN)
    jid = J.job_for(ctx, book["id"])["id"]
    _hold(ctx.db, jid)
    db2 = Database(ctx.db.path)
    stop = threading.Event()

    def worker():
        while not stop.wait(0.3):
            j = db2.one("SELECT * FROM jobs WHERE id=?", (jid,))
            if j["pending_action"] and j["pending_at"]:
                time.sleep(1.5)                        # the current unit finishes
                with db2.tx():
                    db2.execute("UPDATE jobs SET lease_owner=NULL, lease_until=NULL WHERE id=?", (jid,))
                    db2.execute("UPDATE jobs SET pending_action=NULL, pending_at=NULL WHERE id=?", (jid,))
            elif j["state"] == "queued":
                time.sleep(1.5)                        # the worker picks it up
                _hold(db2, jid)
    t = threading.Thread(target=worker, daemon=True)
    t.start()
    js = r"""
const {chromium}=require('playwright');const c=JSON.parse(process.env.CFG);
const snap=async(p)=>p.$eval('.jobctl',el=>({mode:el.dataset.mode,
  pressed:[...el.querySelectorAll('.seg')].filter(b=>b.getAttribute('aria-pressed')==='true').map(b=>b.className.replace('seg ','')),
  disabled:[...el.querySelectorAll('.seg')].filter(b=>b.disabled).map(b=>b.className.split(' ')[1]),
  status:el.querySelector('.jobstatus').textContent}));
const waitStatus=async(p,txt)=>p.waitForFunction(t=>{const s=document.querySelector('.jobctl .jobstatus');return s&&s.textContent.includes(t);},txt,{timeout:20000});
(async()=>{const b=await chromium.launch();const errs=[];const out={};
 for(const [w,hh] of [[1280,900],[390,844]]){const p=await (await b.newContext({viewport:{width:w,height:hh}})).newPage();
  p.on('pageerror',e=>errs.push(w+': '+e.message));p.on('console',m=>{if(m.type()==='error')errs.push(w+': '+m.text());});
  p.on('dialog',d=>d.accept());
  const shot=async n=>{if(c.shots)await p.screenshot({path:`${c.shots}/ctl_${w}_${n}.png`});};
  const page=w===1280?'#/book/'+c.book:'#/book/'+c.book+'/review/S2';
  await p.goto(c.base+'/'+page);await waitStatus(p,'진행 중');const steps=[];
  steps.push(['running',await snap(p)]);await shot('1_running');
  await p.click('.jobctl .seg.pause');await waitStatus(p,'일시정지 요청됨');steps.push(['pause_requested',await snap(p)]);await shot('2_pause_requested');
  await waitStatus(p,'일시정지됨');steps.push(['paused',await snap(p)]);await shot('3_paused');
  await p.click('.jobctl .seg.run');await waitStatus(p,'진행 중');steps.push(['resumed',await snap(p)]);await shot('4_resumed');
  await p.click('.jobctl .seg.cancel');await waitStatus(p,'취소 요청됨');steps.push(['cancel_requested',await snap(p)]);
  await waitStatus(p,'취소됨');steps.push(['cancelled',await snap(p)]);await shot('5_cancelled');
  await p.click('.jobctl .seg.run');await waitStatus(p,'진행 중');
  steps.push(['scroll',await p.evaluate(()=>document.documentElement.scrollWidth-window.innerWidth)]);
  // job list: the same status line per row
  await p.goto(c.base+'/#/jobs');await p.waitForSelector('td .jobstatus');
  steps.push(['jobs_row',await p.$eval('td .jobstatus',e=>e.textContent)]);await shot('6_jobs');
  out[w]=steps;await p.close();}
 await b.close();console.log(JSON.stringify(out));console.log(JSON.stringify({errs}));})();
"""
    cfg = {"base": str(live_server.base_url).rstrip("/"), "book": book["id"], "shots": os.environ.get("CTL_SHOTS", "")}
    try:
        p = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=240,
                           env={**os.environ, "CFG": json.dumps(cfg), "NO_PROXY": "127.0.0.1"},
                           cwd=os.path.dirname(__file__))
    finally:
        stop.set()
        t.join(5)
    assert p.returncode == 0, p.stderr[-3000:]
    out, errs = [json.loads(x) for x in p.stdout.strip().splitlines()]
    assert errs["errs"] == []
    for w in ("1280", "390"):
        st = dict(out[w])
        assert st["running"]["pressed"] == ["run on"] and "run" in st["running"]["disabled"]
        assert "S2 원문 화자 분석 · 3/14 청크 · 21%" in st["running"]["status"]
        assert st["pause_requested"]["pressed"] == ["pause pending"] and "지금 처리 중인 단위가 끝나면" in st["pause_requested"]["status"]
        assert st["paused"]["pressed"] == ["pause on"] and "마지막 체크포인트 s2_prep_v01_000003" in st["paused"]["status"]
        assert "pause" in st["paused"]["disabled"] and "run" not in st["paused"]["disabled"]
        assert st["resumed"]["pressed"] == ["run on"]
        assert st["cancel_requested"]["pressed"] == ["cancel pending"]
        assert st["cancelled"]["pressed"] == ["cancel on"] and "파일은 보존" in st["cancelled"]["status"]
        assert st["scroll"] <= 0
        assert "진행 중" in st["jobs_row"]
