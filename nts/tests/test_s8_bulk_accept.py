"""S8 '자동 검사에서 표시된 구간' bulk accept (TASK-073) and the Korean S6 names on screen.

Fake Qwen3-TTS only (tests/fakes.py: a sentence with '∞' never stops → '길이 이상' flag). Checked: the button's counts
cover every pending item (not one page), accept-all = per item the same as the single accept (item + clip accepted,
one review event each) in one call, excluded: already accepted / regenerating / failed items without a clip, refused
(409) while S8 is still running, idempotent (second call accepts 0), request guard (X-NTS-Client), S8 → S9 once nothing
is pending. Plus: no 'VoiceDesign' / 'VoiceClone' left in user-facing texts (model IDs excepted)."""
from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi.testclient import TestClient

from app.api.main import app
from app.domain import model as M
from app.processing import s8_tts as S8
from app.scheduler import jobs as J
from app.storage.db import new_id, utcnow
from tests.conftest import run_until_idle
from tests.test_tts_progress import _at_s8, _spoken

H = {"X-NTS-Client": "1"}
ROOT = Path(__file__).resolve().parent.parent
MODEL_ID = re.compile(r"Qwen3-TTS-12Hz-[0-9.]+B-(VoiceDesign|Base)")


def flagged_book(ctx, engine, fake_groq, n=3):
    """Edition whose S8 waits for review with `n` '길이 이상' clips (segments 1..n)."""
    b, ed = _at_s8(ctx, engine, fake_groq)
    rows = _spoken(ctx, ed)[1:1 + n]
    with ctx.db.tx():
        for i, r in enumerate(rows):
            ctx.db.execute("UPDATE localized_segments SET localized_text=? WHERE snapshot_id=? AND localized_segment_id=?",
                           (f"끝나지 않는 문장 ∞ {i}번", ed["s5_snapshot_id"], r["localized_segment_id"]))
    run_until_idle(engine)
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["stage"] == "S8" and j["state"] == "waiting_review" and j["waiting_reason"] == "waiting_audio_review", j
    return b, ed, _spoken(ctx, ed)[1:1 + n]


def _pending(ctx, ed):
    return [it for it in S8.review_items(ctx, ed["id"]) if it["status"] == "pending"]


def test_accept_all_rules_idempotent_and_s9(ctx, engine, fake_groq):
    b, ed, rows = flagged_book(ctx, engine, fake_groq)
    c = TestClient(app)
    eid = ed["id"]
    v = c.get(f"/api/editions/{eid}/s8").json()
    assert v["flags"] == {"acceptable": 3, "failed": 0, "pending": 3, "accepted": 0}, v["flags"]
    assert len(v["items"]) == 3
    # the counts cover every flagged item, not the page that is on screen
    assert c.get(f"/api/editions/{eid}/s8?offset=0&limit=1").json()["flags"]["acceptable"] == 3
    # request guard: a state change without the app header is refused
    assert c.post(f"/api/editions/{eid}/s8/items/accept-all").status_code == 403

    # [재생성] on one item → S8 runs again: bulk accept is refused while it runs (409), nothing changed
    a_item = next(it for it in _pending(ctx, ed) if it["localized_segment_id"] == rows[0]["localized_segment_id"])
    S8.regenerate_audio(ctx, eid, rows[0]["localized_segment_id"])
    assert J.job_for(ctx, b["id"], eid)["state"] != "waiting_review"
    r = c.post(f"/api/editions/{eid}/s8/items/accept-all", headers=H)
    assert r.status_code == 409 and "진행 중" in r.json()["error"], r.text
    assert len(_pending(ctx, ed)) == 2
    run_until_idle(engine)  # the regenerated clip is flagged again (new item), back to the review
    j = J.job_for(ctx, b["id"], eid)
    assert j["state"] == "waiting_review" and j["waiting_reason"] == "waiting_audio_review", j
    assert ctx.db.one("SELECT status FROM tts_review_items WHERE id=?", (a_item["id"],))["status"] == "regenerating"

    # a failed segment (no clip, '음성 생성 실패') and an already accepted item are not touched
    d = S8._latest_s8(ctx, eid)
    fail_loc = _spoken(ctx, ed)[5]["localized_segment_id"]
    fid = new_id("tri")
    with ctx.db.tx():
        ctx.db.insert("tts_review_items", {"id": fid, "edition_id": eid, "s8_snapshot_id": d["id"],
                                           "localized_segment_id": fail_loc, "audio_segment_id": None,
                                           "reason": "음성 생성 실패: 테스트", "status": "pending", "created_at": utcnow()})
    single = next(it for it in _pending(ctx, ed) if it["localized_segment_id"] == rows[1]["localized_segment_id"])
    c.post(f"/api/editions/{eid}/s8/items/{single['id']}/accept", headers=H).raise_for_status()
    v = c.get(f"/api/editions/{eid}/s8").json()
    assert v["flags"] == {"acceptable": 2, "failed": 1, "pending": 3, "accepted": 1}, v["flags"]
    assert single["id"] not in [it["id"] for it in v["items"]]  # accepted rows leave the table
    ev0 = ctx.db.scalar("SELECT COUNT(*) FROM review_events WHERE edition_id=? AND action='accept_audio'", (eid,))

    r = c.post(f"/api/editions/{eid}/s8/items/accept-all", headers=H)
    assert r.status_code == 200, r.text
    assert r.json() == {"accepted": 2, "failed_left": 1, "pending_left": 1}, r.json()
    left = _pending(ctx, ed)
    assert [it["id"] for it in left] == [fid]
    assert ctx.db.scalar("SELECT COUNT(*) FROM review_events WHERE edition_id=? AND action='accept_audio'",
                         (eid,)) == ev0 + 2
    for row in rows:
        a = S8.segment_audio(ctx, ed, row, S8.current_voice_map(ctx, eid))
        assert a["status"] == "accepted", a
    v = c.get(f"/api/editions/{eid}/s8").json()
    assert [it["id"] for it in v["items"] if it["status"] == "pending"] == [fid]
    # still waiting: the failed segment needs [재생성] (same rule as the single accept)
    assert J.job_for(ctx, b["id"], eid)["waiting_reason"] == "waiting_audio_review"
    # idempotent
    r = c.post(f"/api/editions/{eid}/s8/items/accept-all", headers=H)
    assert r.json() == {"accepted": 0, "failed_left": 1, "pending_left": 1}, r.json()
    assert ctx.db.scalar("SELECT COUNT(*) FROM review_events WHERE edition_id=? AND action='accept_audio'",
                         (eid,)) == ev0 + 2

    # [재생성] of the failed one → S8 finishes without new flags for the accepted clips → S9
    S8.regenerate_audio(ctx, eid, fail_loc)
    run_until_idle(engine)
    assert S8._latest_s8(ctx, eid)["status"] == "committed"
    j = J.job_for(ctx, b["id"], eid)
    assert j["stage"] == "S9" and j["state"] in ("completed", "waiting_review"), j


def test_accept_all_requeues_s8_when_nothing_left(ctx, engine, fake_groq):
    b, ed, rows = flagged_book(ctx, engine, fake_groq, n=2)
    r = S8.accept_all_flagged(ctx, ed["id"])
    assert r == {"accepted": 2, "failed_left": 0, "pending_left": 0}
    assert J.job_for(ctx, b["id"], ed["id"])["state"] == "queued"
    run_until_idle(engine)
    assert S8._latest_s8(ctx, ed["id"])["status"] == "committed"
    assert J.job_for(ctx, b["id"], ed["id"])["stage"] == "S9"
    assert S8.accept_all_flagged(ctx, ed["id"])["accepted"] == 0  # after S8 is done: nothing, no error


# ------------------------------------------------------------------ S6 names in Korean
def _leftover(text: str) -> list[str]:
    text = MODEL_ID.sub("", text)
    return re.findall(r"[^\n]{0,40}Voice(?:Design|Clone)[^\n]{0,40}", text)


def test_no_voicedesign_voiceclone_in_user_texts():
    assert M.STAGE_NAMES["S6"] == "캐릭터 목소리 설계"
    app_js = (ROOT / "app/web/static/app.js").read_text(encoding="utf-8")
    assert 'S6:"캐릭터 목소리 설계"' in app_js
    assert not _leftover(app_js), _leftover(app_js)
    src = (ROOT / "app/web/static/labels.js").read_text(encoding="utf-8")
    labels = json.loads(re.search(r"/\*LABELS-JSON-BEGIN\*/(.*?)/\*LABELS-JSON-END\*/", src, re.S).group(1))
    reasons = json.loads(re.search(r"/\*REASONS-JSON-BEGIN\*/(.*?)/\*REASONS-JSON-END\*/", src, re.S).group(1))
    shown = json.dumps(labels, ensure_ascii=False) + json.dumps([out for _rx, out in reasons["patterns"]],
                                                                ensure_ascii=False)
    shown += json.dumps({k: v for k, v in reasons.items() if k != "patterns"}, ensure_ascii=False)
    assert not _leftover(shown), _leftover(shown)
    assert labels["tts_task_kind"]["design"] == "목소리 샘플 만들기"
    assert labels["tts_task_kind"]["clone"] == "목소리 복제 합성"
    # Korean server texts that reach the screen (stage names, rerun notes, the S6 emotion note)
    assert not _leftover(json.dumps(M.STAGE_NAMES, ensure_ascii=False))
    for p in ("app/processing/rerun.py", "app/processing/s6_voice.py", "app/processing/notify.py",
              "app/scheduler/activity.py", "app/api/workers_view.py", "app/api/services.py"):
        f = ROOT / p
        if not f.exists():
            continue
        # Korean string literals only (comments / docstrings / English log text stay as they are)
        for lit in re.findall(r'"([^"\n]*[가-힣][^"\n]*)"', f.read_text(encoding="utf-8")):
            assert not _leftover(lit), (p, lit)
