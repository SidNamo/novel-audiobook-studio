"""Browser check (Node + Playwright) of the S0 OCR language panel (TASK-088 step 3) at 390 / 1280 px – see
tests/e2e/ocr_lang_ui.js. A fake OCR engine has already read the sample pages; the panel shows the detected language,
the samples and the skipped cover, the user picks the language (1280: changes it to English) and starts reading."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.processing import ocr_import as OCR
from tests.conftest import run_until_idle
from tests.fakes_ocr import FakeOCR
from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok
from tests.test_ocr_engine import KO1, KO2, H, _book

SCRIPT = Path(__file__).parent / "e2e" / "ocr_lang_ui.js"


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_ocr_lang_ui(ctx, engine, live_server):  # noqa: F811
    ctx.settings.live_check_s = 0.3
    fake = FakeOCR()
    OCR.set_engine(fake)
    try:
        c = TestClient(app)
        books = []
        for _ in range(2):
            b, _ = _book(ctx, fake, [("01.png", ["표지"], "Korean"), ("02.png", KO1 + KO2, "Korean"),
                                     ("03.png", KO2 + KO1, "Korean")])
            c.post(f"/api/books/{b['id']}/ocr/confirm", headers=H)
            books.append(b["id"])
        run_until_idle(engine)
        cfg = {"base": str(live_server.base_url).rstrip("/"), "books": books, "shots": os.environ.get("REVIEW_UI_SHOTS", "")}
        env = {**os.environ, "OCR_UI": json.dumps(cfg), "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
        p = subprocess.run([NODE, str(SCRIPT)], capture_output=True, text=True, timeout=300, env=env,
                           cwd=str(SCRIPT.parent))
        assert p.returncode == 0, p.stderr[-3000:]
        res = json.loads(p.stdout.strip().splitlines()[-1])
        assert not res["errors"], res["errors"][:10]
        for width in (390, 1280):
            k = res["checks"][f"w{width}"]
            assert "감지된 언어: 한국어" in k["detected"] and "kor+eng" in k["detected"], k
            assert k["samples"] == 2 and "표지" in k["skipped"] and k["select"] == "ko", k
            assert "OCR 언어: 영어" in k["confirmed"] if width == 1280 else "OCR 언어: 한국어" in k["confirmed"], k
            assert not k["wide"], k
        run_until_idle(engine)
        for bid, lang in zip(books, ("ko", "en")):
            s = c.get(f"/api/books/{bid}/ocr").json()
            assert s["counts"]["done"] == 3 and s["ocr_lang"]["language"] == lang, s["ocr_lang"]
    finally:
        OCR.set_engine(None)
