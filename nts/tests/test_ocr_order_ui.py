"""Browser check (Node + Playwright) of the S0 '읽을 순서' card of an image-ZIP book (TASK-088) at 390 / 1280 px –
see tests/e2e/ocr_order_ui.js."""
from __future__ import annotations

import io
import json
import os
import subprocess
import zipfile
from pathlib import Path

import pytest

from tests.conftest import upload
from tests.ocr_fixtures import page_image, png_bytes
from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok

SCRIPT = Path(__file__).parent / "e2e" / "ocr_order_ui.js"


def _book(ctx, n: int):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for folder in ("권1", "권2"):
            for i in (1, 2, 10):
                im = page_image([f"{folder} {i}"], size=(300, 420), fs=30, top=60, left=40)
                zf.writestr(f"{folder}/{i}.png", png_bytes(im))
    return upload(ctx, buf.getvalue(), name=f"scans{n}.zip")


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_ocr_order_ui(ctx, engine, live_server):  # noqa: F811
    ctx.settings.live_check_s = 0.3
    books = [_book(ctx, 1)["id"], _book(ctx, 2)["id"]]   # one per width (the 1280 run confirms its book)
    cfg = {"base": str(live_server.base_url).rstrip("/"), "books": books, "shots": os.environ.get("REVIEW_UI_SHOTS", "")}
    env = {**os.environ, "OCR_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=300, env=env, cwd=str(SCRIPT.parent))
    assert p.returncode == 0, p.stderr[-3000:]
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert not res["errors"], res["errors"][:10]
    for width in (390, 1280):
        c = res["checks"][f"w{width}"]
        assert c["names"] == ["1. 권1/1.png", "2. 권1/2.png", "3. 권1/10.png", "4. 권2/1.png"], c
        assert c["thumbs_loaded"] >= 4, c
        assert c["reverse_first"] == "1. 권1/10.png", c
        assert c["moved"] == "1. 권1/2.png" and c["sort_after_move"] == "manual", c
        assert c["excluded"] and "포함 5쪽" in c["counts_after_exclude"], c
        assert c["folder_off"] and "포함 2쪽" in c["counts_after_folder"], c
        assert not c["wide"], c
    c = res["checks"]["w1280"]
    assert c["confirmed"] and "순서 확정" in c["confirmed"], c
