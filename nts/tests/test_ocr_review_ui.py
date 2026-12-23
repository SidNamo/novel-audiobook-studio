"""Browser check (Node + Playwright) of the OCR page review (TASK-088 step 4) at 390 / 1280 px – see
tests/e2e/ocr_review_ui.js. A fake engine read the pages; one page (English in a Korean book) came out with low
confidence: the S0 '확인 필요' card lists it, [쪽 검토] opens the picture with the low lines outlined next to the text,
[이 쪽만 언어 다시 판별] reads it again as English, the corrected text is saved and the card empties."""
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
from tests.fakes_ocr import FakeOCR, fingerprint
from tests.test_live import live_server  # noqa: F401  (fixture)
from tests.test_live_ui import NODE, _playwright_ok
from tests.test_ocr_engine import EN, KO1, KO2, H, _book

SCRIPT = Path(__file__).parent / "e2e" / "ocr_review_ui.js"


@pytest.mark.skipif(not _playwright_ok(), reason="node + playwright not available")
def test_ocr_review_ui(ctx, engine, live_server):  # noqa: F811
    ctx.settings.live_check_s = 0.3
    fake = FakeOCR()
    OCR.set_engine(fake)
    try:
        c = TestClient(app)
        books = []
        for _ in range(2):
            b, pages = _book(ctx, fake, [("1.png", KO1 + KO2, "Korean"), ("2.png", EN + EN, "Latin"),
                                         ("3.png", KO2 + KO1, "Korean")])
            fake.pages[fingerprint(pages[1][1])]["conf"] = 40.0
            c.post(f"/api/books/{b['id']}/ocr/confirm", headers=H)
            books.append(b["id"])
        run_until_idle(engine)
        for bid in books:
            c.post(f"/api/books/{bid}/ocr/language", json={"language": "ko"}, headers=H)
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
            assert k["card_kind"] and "인식 신뢰도 낮은 쪽" in k["card_kind"], k
            assert k["opened"] and "2. 2.png" in k["opened"] and k["low_boxes"] >= 1 and k["low_lines"] >= 1, k
            assert k["img_loaded"] and k["text_value"].startswith("He opened the door"), k
            assert k["nav_next"] and "3. 3.png" in k["nav_next"], k
            assert not k["wide"], k
        k = res["checks"]["w1280"]
        assert k["redetected"] and "eng" in k["redetected"], k
        assert k["saved_badge"] and k["card_after"] == 0, k
        s = c.get(f"/api/books/{books[1]}/ocr/pages/p00002").json()
        assert s["user_text"] and s["user_text"].startswith("Corrected") and s["page"]["lang"] == "eng"
    finally:
        OCR.set_engine(None)
