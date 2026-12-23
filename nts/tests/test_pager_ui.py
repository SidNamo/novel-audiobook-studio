"""Common pager (TASK-082, TASK-085: 50 a page, page numbers in groups of 10): API totals/offsets of every paged list and a browser check at 1280 / 390 px
(tests/e2e/pager_ui.js)."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from tests.test_groq_truncation import _novel
from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok
from tests.test_reading_options import book_done

SCRIPT = Path(__file__).parent / "e2e" / "pager_ui.js"
SYMS = ["«", "‹", "›", "»"]
NAMES = ["맨 앞 페이지", "이전 10페이지", "다음 10페이지", "맨 뒤 페이지"]
LINES = 1200   # 24 pages of 50


def test_logs_api_pages_newest_first_with_total(ctx, monkeypatch):
    for i in range(95):
        ctx.log.progress("pager_test", f"pager line {i}")
    c = TestClient(app)
    d = c.get("/api/logs?kind=progress&q=pager line&offset=0&limit=10").json()
    assert d["total"] == 95 and [e["message"] for e in d["events"]] == [f"pager line {i}" for i in range(94, 84, -1)]
    d = c.get("/api/logs?kind=progress&q=pager line&offset=90&limit=10").json()
    assert [e["message"] for e in d["events"]] == [f"pager line {i}" for i in range(4, -1, -1)] and d["count"] == 5
    # deep page (offset+limit beyond the one-pass window) goes through the counting path: same slices
    import app.api.main as M
    one = [c.get(f"/api/logs?kind=progress&q=pager line&offset={o}&limit=10").json()["events"] for o in (0, 40, 90)]
    monkeypatch.setattr(M, "LOGS_ONE_PASS_MAX", 20)
    two = [c.get(f"/api/logs?kind=progress&q=pager line&offset={o}&limit=10").json() for o in (0, 40, 90)]
    assert [x["events"] for x in two] == one and all(x["total"] == 95 for x in two)


def test_list_apis_report_total_and_page_only(ctx, engine):
    b, ed = book_done(ctx, engine, text=_novel(80), name="novel.txt")
    c = TestClient(app)
    s2 = c.get(f"/api/books/{b['id']}/s2?offset=10&limit=10&chars=0&usage=0").json()
    assert s2["total"] >= 30 and len(s2["rows"]) == 10 and s2["offset"] == 10
    s1 = c.get(f"/api/books/{b['id']}/s1?status=&offset=0&limit=10").json()
    assert s1["total"] >= len(s1["items"]) and len(s1["items"]) <= 10
    s3 = c.get(f"/api/books/{b['id']}/s3?status=all&offset=0&limit=10&chars=0&extra=0").json()
    assert "total" in s3 and len(s3["items"]) <= 10 and s3["total"] >= len(s3["items"])
    s5 = c.get(f"/api/editions/{ed['id']}/s5?status=all&offset=0&limit=10").json()
    assert "total" in s5 and len(s5["items"]) <= 10
    s8 = c.get(f"/api/editions/{ed['id']}/s8?offset=0&limit=10&item_offset=0&item_limit=10").json()
    assert len(s8["rows"]) == 10 and s8["total_spoken"] >= 30 and "items_total" in s8 and len(s8["items"]) <= 10
    old = c.get(f"/api/editions/{ed['id']}/s8").json()   # old clients: every flagged item, as before
    assert len(old["items"]) == old["items_total"]


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_pager_ui(ctx, engine, live_server):  # noqa: F811
    ctx.settings.live_check_s = 0.3
    b, ed = book_done(ctx, engine, text=_novel(80), name="novel.txt")
    for i in range(LINES):
        ctx.log.progress("pager_test", f"pager line {i}")
    cfg = {"base": str(live_server.base_url).rstrip("/"), "book": b["id"], "logs": str(ctx.settings.logs_dir),
           "shots": os.environ.get("PAGER_UI_SHOTS", ""), "lines": LINES}
    env = {**os.environ, "PAGER_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=400, env=env, cwd=str(SCRIPT.parent))
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    total = TestClient(app).get(f"/api/books/{b['id']}/s2?limit=1&chars=0&usage=0").json()["total"]
    pages = -(-total // 50)
    assert 2 < pages <= 10, total   # S2 fixture: a few pages, all in the first group
    for width in (1280, 390):
        c = res["checks"][f"w{width}"]
        f = c["s2_first"]
        assert f and f["syms"] == SYMS and f["names"] == [[n, n] for n in NAMES] and f["jump"] == "이동", f
        assert f["first"] and f["prev"] and f["next"] and not f["last"], f      # ‹ › disabled: only one group
        assert f["info"] == f"전체 {total}개 중 1~50 (1 / {pages} 페이지)" and f["rows"] == 50 and f["cur"] == 1, f
        assert f["nums"] == list(range(1, pages + 1)), f
        assert c["s2_num2"] and "51~100" in c["s2_num2"]["info"] and c["s2_num2"]["cur"] == 2 and not c["s2_num2"]["first"], c
        last = c["s2_last"]
        assert last and last["last"] and last["next"] and not last["first"] and f"({pages} / {pages} 페이지)" in last["info"], last
        assert last["cur"] == pages and last["rows"] == total - (pages - 1) * 50, last
        assert c["s2_enter"] and c["s2_enter"]["cur"] == 2 and c["s2_back"] and c["s2_back"]["cur"] == 1, c
        assert c["s2_jump"] and c["s2_jump"]["cur"] == 3, c
        assert c["s2_bad_toast"] and c["s2_bad_stays"], c
        for k, v in c["screens"].items():
            if k.endswith("_wide"):
                assert v is False, (width, k)
            else:
                assert v and v["syms"] == SYMS and v["jump"] == "이동" and v["cur"] == 1, (width, k, v)
        # logs: LINES lines → 24 pages, groups of 10 page numbers
        lp = -(-LINES // 50)
        g = c["log_first"]
        assert g and f"전체 {LINES:,}개 중 1~50 (1 / {lp} 페이지)" == g["info"] and g["nums"] == list(range(1, 11)), g
        assert g["first"] and g["prev"] and not g["next"] and not g["last"] and g["cur"] == 1, g
        if width == 1280:
            assert g["shown"] == list(range(1, 11)) and g["ells"] == 0, g
        else:
            assert g["shown"] == [1, 2, 10] and g["ells"] == 1, g
        g2 = c["log_g2"]   # › from page 1 → first page of the next group
        assert g2 and g2["cur"] == 11 and g2["nums"] == list(range(11, 21)) and "501~550" in g2["info"], g2
        assert not g2["prev"] and not g2["first"], g2
        g23 = c["log_23"]
        assert g23 and g23["cur"] == 23 and g23["nums"] == list(range(21, lp + 1)) and g23["next"] and not g23["prev"], g23
        assert g23["shown"] == list(range(21, lp + 1)), g23   # 21..24: ends and neighbours, nothing hidden
        back = c["log_23_prev"]   # ‹ from 23 → first page of 11~20
        assert back and back["cur"] == 11 and back["nums"] == list(range(11, 21)), back
        assert c["log_12"] and c["log_12"]["cur"] == 12, c["log_12"]
        g13 = c["log_13"]
        assert g13 and g13["cur"] == 13 and g13["nums"] == list(range(11, 21)), g13
        if width == 1280:
            assert g13["shown"] == list(range(11, 21)) and g13["ells"] == 0, g13
        else:
            assert g13["shown"] == [11, 12, 13, 14, 20] and g13["ells"] == 1, g13
        end = c["log_end"]
        assert end and end["cur"] == lp and end["next"] and end["last"] and f"({lp} / {lp} 페이지)" in end["info"], end
        assert c["log_start"] and c["log_start"]["cur"] == 1, c
        assert c["log_p3"] and c["log_typed_kept"] == "7", c.get("log_typed_kept")
        live = c["log_live"]
        assert live and f"전체 {LINES + 15:,}개" in live["info"] and f"(3 / {-(-(LINES + 15) // 50)} 페이지)" in live["info"], live
        assert c["log_last"] and c["log_shrunk"] and "전체 10개 중 1~10 (1 / 1 페이지)" in c["log_shrunk"]["info"], c
        assert c["log_shrunk"]["nums"] == [1] and c["log_shrunk"]["prev"] and c["log_shrunk"]["next"], c["log_shrunk"]
        for k in ("s2_first_wide", "s2_wide", "log_first_wide", "log_13_wide", "log_wide"):
            assert c[k] is False, (width, k)
