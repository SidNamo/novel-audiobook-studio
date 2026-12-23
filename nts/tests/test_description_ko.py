"""Korean display descriptions for characters that have none (legacy S2 data): filled by the S2 chunk call
(character_updates), by the whole-book consolidation, and by the S3 "한글 설명 채우기" button – never overwriting a
user's text or the English profile, and without changing the S2 cache key."""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.api.main import app
from app.domain.model import PROMPT_VERSION
from app.storage.db import utcnow
from tests.conftest import drop_key, run_until_idle, upload
from tests.test_live import live_server  # noqa: F401  (fixture)

H = {"X-NTS-Client": "1"}
TEXT = ('Chapter 1\n\nAlice opened the door. "Hello, Bob," Alice said.\n"Hi, Alice!" Bob replied.\n'
        'Alice smiled.\n')


def _char(ctx, book_id, cid, name, desc, desc_ko=None):
    now = utcnow()
    ctx.db.execute("INSERT INTO characters(id,book_id,name,description,description_ko,role,origin,created_at,updated_at) "
                   "VALUES(?,?,?,?,?,'character','model',?,?)", (cid, book_id, name, desc, desc_ko, now, now))


def _ko(ctx, book_id, cid):
    return ctx.db.one("SELECT description, description_ko FROM characters WHERE book_id=? AND id=?", (book_id, cid))


def test_s2_chunk_and_consolidation_backfill_legacy_characters(ctx, engine, fake_groq):
    assert PROMPT_VERSION["analysis"] == 3  # display-only fields: S2 chunk cache stays valid
    book = upload(ctx, TEXT, target="ko")
    # registry from an older S2 run: English profiles only, one user-entered Korean text
    _char(ctx, book["id"], "char_001", "Alice", "Stoic swordsman, formal speech")
    _char(ctx, book["id"], "char_002", "Bob", "cheerful", desc_ko="사용자가 쓴 설명")
    _char(ctx, book["id"], "char_003", "Zed", "")  # never appears in the text
    run_until_idle(engine)
    calls = [c for c in fake_groq.calls if c["purpose"] == "analysis"]
    reg = {c["id"]: c for c in calls[0]["user"]["character_registry"]}
    assert reg["char_001"].get("needs_description_ko") and "needs_description_ko" not in reg["char_002"]
    a = _ko(ctx, book["id"], "char_001")
    assert a["description_ko"] == "청크에서 채운 설명 Alice" and a["description"] == "Stoic swordsman, formal speech"
    assert _ko(ctx, book["id"], "char_002")["description_ko"] == "사용자가 쓴 설명"  # user text kept
    assert _ko(ctx, book["id"], "char_003")["description_ko"] == "재검증에서 채운 설명 Zed"  # consolidation pass


def test_fill_button_endpoint_fills_only_empty_and_needs_key(ctx, engine, fake_groq):
    book = upload(ctx, TEXT, target="ko")
    run_until_idle(engine)
    ids = [r["id"] for r in ctx.db.all("SELECT id FROM characters WHERE book_id=? AND role='character' ORDER BY id",
                                       (book["id"],))]
    assert len(ids) >= 2
    with ctx.db.tx():  # legacy state: no Korean text; the second one was written by the user
        ctx.db.execute("UPDATE characters SET description_ko=NULL WHERE book_id=?", (book["id"],))
        ctx.db.execute("UPDATE characters SET description_ko='내가 쓴 설명' WHERE book_id=? AND id=?", (book["id"], ids[1]))
        ctx.db.execute("UPDATE characters SET description='' WHERE book_id=? AND id=?", (book["id"], ids[0]))
    eng_before = _ko(ctx, book["id"], ids[1])["description"]
    n_calls = len(fake_groq.calls)
    app.state.groq_transport = fake_groq.transport()
    try:
        c = TestClient(app)
        r = c.post(f"/api/books/{book['id']}/characters/fill-description-ko", headers=H)
        assert r.status_code == 200, r.text
        assert r.json()["filled"] == len(ids) - 1 and r.json()["remaining"] == 0 and r.json()["requests"] == 1
        new = [c for c in fake_groq.calls[n_calls:]]
        assert [x["purpose"] for x in new] == ["description_ko"]
        assert {e["id"] for e in new[0]["user"]["characters"]} == set(ids) - {ids[1]}
        first = _ko(ctx, book["id"], ids[0])
        assert first["description_ko"].startswith("버튼으로 채운 설명") and first["description"].endswith("(filled)")
        assert _ko(ctx, book["id"], ids[1]) == {"description": eng_before, "description_ko": "내가 쓴 설명"}
        u = ctx.db.one("SELECT stage, purpose FROM api_requests WHERE purpose='description_ko'")
        assert u == {"stage": "S3", "purpose": "description_ko"}
        # nothing left → no request
        r = c.post(f"/api/books/{book['id']}/characters/fill-description-ko", headers=H)
        assert r.json()["requested"] == 0 and len(fake_groq.calls) == n_calls + 1
        drop_key(ctx)   # the connection has no key
        r = c.post(f"/api/books/{book['id']}/characters/fill-description-ko", headers=H)
        assert r.status_code == 409 and r.json()["type"] == "waiting_credential"
    finally:
        app.state.groq_transport = None


def test_s3_fill_button_in_browser(ctx, engine, fake_groq, live_server):
    """Playwright: the S3 button fills the empty Korean descriptions and the table shows them (no JS errors)."""
    import json
    import os
    import subprocess

    from tests.test_live_ui import NODE, _playwright_ok
    import pytest
    if not _playwright_ok():
        pytest.skip("node + playwright not available")
    book = upload(ctx, TEXT, target="ko")
    run_until_idle(engine)
    with ctx.db.tx():
        ctx.db.execute("UPDATE characters SET description_ko=NULL WHERE book_id=?", (book["id"],))
    app.state.groq_transport = fake_groq.transport()
    js = r"""
const {chromium}=require('playwright');const c=JSON.parse(process.env.CFG);
(async()=>{const b=await chromium.launch();const errs=[];
 for(const [w,hh] of [[1280,900],[390,844]]){const p=await (await b.newContext({viewport:{width:w,height:hh}})).newPage();
  p.on('pageerror',e=>errs.push(e.message));p.on('console',m=>{if(m.type()==='error')errs.push(m.text());});
  await p.goto(c.base+'/#/book/'+c.book+'/review/S3');await p.waitForSelector('#fill-ko, .small.muted');
  if(w===1280){const label=await p.$eval('#fill-ko',e=>e.textContent);await p.click('#fill-ko');
   await p.waitForFunction(()=>[...document.querySelectorAll('tr[data-k] td:nth-child(4) input')].some(i=>i.value.startsWith('버튼으로 채운 설명')),null,{timeout:15000});
   const vals=await p.$$eval('tr[data-k] td:nth-child(4) input',t=>t.map(i=>i.value));
   if(c.shot)await p.screenshot({path:c.shot});
   console.log(JSON.stringify({label,vals,btn:await p.$('#fill-ko')!==null}));}
  await p.close();}
 await b.close();console.log(JSON.stringify({errs}));})();
"""
    cfg = {"base": str(live_server.base_url).rstrip("/"), "book": book["id"], "shot": os.environ.get("KO_SHOT", "")}
    try:
        p = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=120,
                           env={**os.environ, "CFG": json.dumps(cfg), "NO_PROXY": "127.0.0.1"},
                           cwd=os.path.dirname(__file__))
    finally:
        app.state.groq_transport = None
    assert p.returncode == 0, p.stderr[-2000:]
    out = [json.loads(x) for x in p.stdout.strip().splitlines()]
    assert out[0]["label"].startswith("한글 설명 채우기") and not out[0]["btn"]  # button gone once all are filled
    assert out[0]["vals"] and all(v.startswith("버튼으로 채운 설명") for v in out[0]["vals"])
    assert out[1]["errs"] == []
