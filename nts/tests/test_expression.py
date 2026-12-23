"""Acting analysis → TTS (TASK-077 stage 3) against the fake DashScope: the Alibaba cloud gets a natural-language
`instruction` (never inside the text) only for lines whose analysis says more than "neutral"; neutral lines keep
their old task key / cached audio; an edit of one line re-synthesizes only that line; nts-worker leaves instructed
rows to the cloud for ALIBABA_PREFER_WAIT_S; S9 pauses follow the gap codes; [연기 미리 듣기] makes the two versions.
The real Alibaba API (whether the instruction is followed, whether Korean instructions work) is NOT verified here."""
from __future__ import annotations

import datetime as dt

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.processing import expression as EX
from app.processing import performance as P
from app.processing import s3_review as S3
from app.processing import s6_voice as S6
from app.processing.s9_package import pause_for
from app.providers.tts import alibaba as AB
from app.providers.tts.remote import TaskQueue, online_workers
from app.scheduler import jobs as J
from app.storage.db import jdump, jload
from tests.conftest import run_until_idle, upload
from tests.test_alibaba import _run_cw, cloud  # noqa: F401  (fixture)
from tests.test_performance import TEXT, _s2
from tests.test_remote_tts import _until

PLUS = "qwen-audio-3.1-tts-plus"


def _synths(fake):
    """S8 / preview synthesis calls (S6 samples use the system voices with their VoiceDesign instruction)."""
    sys_voices = {"longanhuan_v3.1", "xunanchuan_v3.1"}
    return [c for c in fake.calls if c["endpoint"] == "synth" and c["voice"] not in sys_voices]


@pytest.fixture
def done_book(ctx, engine, fake_groq, cloud, monkeypatch):  # noqa: F811
    s = ctx.settings
    s.alibaba_tts_mode, s.remote_no_worker_wait_s = "only", 0.5
    monkeypatch.setattr(s, "performance_analysis", "auto")
    _run_cw(ctx, cloud)
    _until(lambda: online_workers(ctx), what="cloud online")
    fake_groq.analysis_answer = _s2
    b = upload(ctx, TEXT, target="ko", auto_speakers=False)
    run_until_idle(engine)
    chars = {c["name"]: c["id"] for c in ctx.db.all("SELECT * FROM characters WHERE book_id=? AND role='character'",
                                                    (b["id"],))}
    for it in ctx.db.all("SELECT * FROM source_review_items WHERE status='pending' AND book_id=?", (b["id"],)):
        if it["segment_id"]:
            S3.set_annotation(ctx, b["id"], it["segment_id"], {"speaker_id": chars["민수"]})
        else:
            S3.resolve_merge_item(ctx, b["id"], it["id"], "dismiss")
    S3.commit_s3(ctx, b["id"])
    run_until_idle(engine)
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],))
    ed = ctx.db.one("SELECT * FROM editions WHERE id=?", (b["active_edition_id"],))
    assert not S6.approve_all(ctx, ed["id"])["missing"]
    run_until_idle(engine)
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["state"] == "completed", (j["stage"], j["state"], j["detail"])
    return b, ctx.db.one("SELECT * FROM editions WHERE id=?", (ed["id"],))


def test_instruction_only_for_acted_lines_and_never_in_the_text(ctx, engine, cloud, done_book):  # noqa: F811
    b, ed = done_book
    syn = _synths(cloud)
    acted = [c for c in syn if c["instruction"]]
    assert len(acted) == 1, [(c["text"], c["instruction"]) for c in syn]
    a = acted[0]
    assert "하지만" in a["text"] and "'하지만" in a["instruction"] and a["instruction"].startswith("체념")
    assert "체념" not in a["text"] and all(not c["instruction"] for c in syn if "하지만" not in c["text"])
    diag = {jload(r["diagnostics"])["instruction_requested"]: jload(r["diagnostics"]) for r in ctx.db.all(
        "SELECT diagnostics FROM audio_segments WHERE edition_id=?", (ed["id"],))}
    d = diag[a["instruction"]]
    assert d["emotion_applied"].startswith("instruction (Alibaba)") and d["device"] == "remote:alibaba-cloud"
    assert "lead_ms" in d and "trail_ms" in d
    # the instructed task was marked for the cloud; neutral ones were not
    pref = {jload(r["payload"])["texts"][0]: r["prefer"] for r in ctx.db.all("SELECT * FROM tts_tasks WHERE kind='clone'")}
    assert [t for t, p in pref.items() if p == "cloud"] == [a["text"]]


def test_editing_one_line_resynthesizes_only_that_line_then_s9(ctx, engine, cloud, done_book):  # noqa: F811
    b, ed = done_book
    n0 = len(_synths(cloud))
    s9_v = ctx.db.one("SELECT version FROM stage_snapshots WHERE id=?", (ed["s9_snapshot_id"],))["version"]
    shock = next(x for x in P.current(ctx, b["id"]).values() if x["gap"] == "normal" and x["e"] == "neutral"
                 and ctx.db.one("SELECT 1 FROM segments WHERE segment_id=? AND preprocessed_text LIKE '%그랬다고%'",
                                (x["segment_id"],)))
    P.edit(ctx, b["id"], shock["segment_id"], {"e": "disbelief", "i": 3, "d": "충격으로 떨리다 폭발하듯", "gap": "shock"})
    assert J.job_for(ctx, b["id"], ed["id"])["stage"] == "S8"
    run_until_idle(engine)
    j = J.job_for(ctx, b["id"], ed["id"])
    assert j["state"] == "completed", (j["stage"], j["detail"])
    new = _synths(cloud)[n0:]
    assert len(new) == 1 and "그랬다고" in new[0]["text"] and new[0]["instruction"].startswith("충격으로")
    ed2 = ctx.db.one("SELECT * FROM editions WHERE id=?", (ed["id"],))
    assert ctx.db.one("SELECT version FROM stage_snapshots WHERE id=?", (ed2["s9_snapshot_id"],))["version"] > s9_v
    parts = ctx.db.all("SELECT * FROM audio_parts WHERE snapshot_id=?", (ed2["s9_snapshot_id"],))
    assert parts and all(p["status"] == "ok" for p in parts)


def test_nts_worker_leaves_instructed_rows_to_the_cloud_for_a_while(ctx, cloud):  # noqa: F811
    from app.api.worker_api import do_claim
    s = ctx.settings
    s.tts_backend = "remote"
    cw = AB.CloudWorker(ctx, transport=cloud.transport(), ws_connect=cloud.ws_connect)
    cw._hello()
    q = TaskQueue(ctx)
    ref = {"id": "vv", "ref_text": "x", "ref_sha256": "a" * 64}
    pay = {"texts": ["하지만 안 돼."], "seed": None, "max_new_tokens": 99, "voice": {**ref, "ref_path": "refs/x.wav"},
           "instructions": ["단호하게."]}
    tid = q.submit("clone", s.qwen_tts_model, "base", pay, key_fields=pay, voice_id="vv", language="Korean", prefer="cloud")
    body = {"worker_id": "pc", "kinds": ["clone"], "models": [s.qwen_tts_model]}
    assert do_claim(ctx, body, None)["tasks"] == []                  # fresh + cloud up → wait for the cloud
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=s.alibaba_prefer_wait_s + 5)).isoformat()
    with ctx.db.tx():
        ctx.db.update("tts_tasks", {"id": tid}, {"created_at": old})
    got = do_claim(ctx, body, None)["tasks"]
    assert [t["id"] for t in got] == [tid]                         # waited long enough → the worker may take it
    s.alibaba_expression = "off"
    assert AB.prefer_cutoff(ctx) is None                            # instruction off → no hold at all


def test_pauses_follow_the_gap_codes_and_edge_silence():
    assert pause_for(400, "quick", 0, 0) == 200 and pause_for(400, "cut", 0, 0) == 100
    assert pause_for(400, "hesitate", 300, 300) == 640                # emotional pause: never shortened
    assert pause_for(400, "shock", 0, 0) == 900
    assert pause_for(400, "normal", 150, 100) == 160                  # 400 − 250, floor 40 % = 160
    assert pause_for(400, None, 0, 50) == 350


def test_instruction_texts():
    p = {"e": "resigned", "i": 1, "spans": [{"a": 0, "b": 4, "e": "resigned", "i": 1, "d": "한숨 섞어"},
                                             {"a": 4, "b": 12, "e": "angry", "i": 2, "sup": 3, "d": ""}]}
    t = '"그래, 하지만 안 돼."'
    s = EX.ko_instruction(p, t)
    assert s.startswith("체념한 듯") and "처음엔 한숨 섞어" in s and "'하지만'부터 화난 목소리로 눌러 담아" in s
    assert EX.ko_instruction({"e": "neutral", "i": 1, "spans": [{"a": 0, "b": 3}]}, "abc") is None
    assert EX.en_instruction({"e": "contempt", "i": 3, "sup": 2}) == \
        "Speak very strongly, with contempt, holding the feeling back."
    assert len(EX.ko_instruction({"e": "angry", "d": "가" * 400}, "x")) <= EX.MAX_LEN + 1


def test_preview_makes_both_versions_on_the_cloud(ctx, engine, cloud, done_book):  # noqa: F811
    b, ed = done_book
    api = TestClient(app, headers={"X-NTS-Client": "1"})
    seg = next(x for x in P.current(ctx, b["id"]).values() if len(x["spans"]) > 1)
    r = api.post(f"/api/books/{b['id']}/performance/segments/{seg['segment_id']}/preview").json()
    assert set(r["tasks"]) == {"instruction", "off"} and "'하지만" in r["instruction"]
    n0 = len(_synths(cloud))
    _until(lambda: all(api.get(f"/api/tts-preview/{t}").headers["content-type"].startswith("audio/")
                       for t in r["tasks"].values()), 20, "preview synthesized")
    new = _synths(cloud)[n0:]
    assert sorted(bool(c["instruction"]) for c in new) == [False, True]
    a = api.get(f"/api/tts-preview/{r['tasks']['instruction']}")
    assert a.headers["X-Preview-State"] == "done" and a.content[:4] == b"RIFF"
    neutral = next(x for x in P.current(ctx, b["id"]).values() if x["e"] == "neutral" and len(x["spans"]) == 1)
    assert api.post(f"/api/books/{b['id']}/performance/segments/{neutral['segment_id']}/preview").status_code == 400
    ctx.settings.alibaba_tts_enabled = False
    x = api.post(f"/api/books/{b['id']}/performance/segments/{seg['segment_id']}/preview")
    assert x.status_code == 400 and "지원하지 않습니다" in x.json()["error"]
