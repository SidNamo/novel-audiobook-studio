"""Korean display labels (UI only) and the Korean character description field.

* Every code the backend can emit for kind / emotion / delivery / speaker / entity type / non-spoken reason /
  review item types / risk types / run states / waiting reasons / audio issues / reassignment log has a Korean label
  in app/web/static/labels.js (one dictionary). Codes themselves stay English everywhere else.
* Fixed English review reasons are translated by the UI rules (checked by running labels.js in node).
* S2 stores `description_ko` from the same Groq call, keeps it through merges and the S2 cache key is unchanged.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from app.domain import model as M
from app.processing import s2_analysis as S2
from app.processing import s3_review as S3
from app.providers.analysis.groq_analysis import GroqAnalysisProvider, system_prompt
from app.storage.files import stable_hash
from tests.test_pipeline_e2e import drive_source

ROOT = Path(__file__).resolve().parent.parent
LABELS_JS = ROOT / "app/web/static/labels.js"
APP_JS = ROOT / "app/web/static/app.js"


def _block(name: str) -> dict:
    src = LABELS_JS.read_text(encoding="utf-8")
    m = re.search(rf"/\*{name}-JSON-BEGIN\*/(.*?)/\*{name}-JSON-END\*/", src, re.S)
    assert m, name
    return json.loads(m.group(1))


def _codes(path: str, pattern: str) -> set[str]:
    return set(re.findall(pattern, (ROOT / path).read_text(encoding="utf-8")))


def _assert_labeled(cat: str, codes, labels=None):
    labels = labels or _block("LABELS")
    missing = sorted(c for c in codes if c not in labels[cat] or not labels[cat][c])
    assert not missing, f"{cat}: no Korean label for {missing}"
    for c in codes:
        assert re.search(r"[가-힣]", labels[cat][c]) or labels[cat][c] in ("Groq", "CPU", "TTS", "GPU", "1:1"), (cat, c)


def test_every_backend_code_has_a_korean_label():
    L = _block("LABELS")
    _assert_labeled("kind", M.KINDS, L)
    _assert_labeled("emotion", M.EMOTIONS, L)
    _assert_labeled("delivery", M.DELIVERIES, L)
    _assert_labeled("speaker", [M.NARRATOR_ID, M.SYSTEM_ID, M.UNKNOWN_ID], L)
    _assert_labeled("run_state", M.RUN_STATES, L)
    _assert_labeled("waiting_reason", [*M.WAITING_REVIEW.values(), "waiting_upstream"], L)
    _assert_labeled("entity_type", ["individual", "group"], L)
    _assert_labeled("non_spoken", _codes("app/providers/preprocessing/rules.py",
                                         r'spoken, reason = 0, "([a-z_]+)"') |
                    _codes("app/processing/s1_preprocess.py", r'"(no_pronounceable_content|post_metadata)"'), L)
    # S1 hints: every possible_kind value the rules can produce
    hints = _codes("app/providers/preprocessing/rules.py", r'"(?:quote|thought|title|title_line|metadata)": "([a-z_]+)"')
    hints |= _codes("app/providers/preprocessing/rules.py", r'return "([a-z_]+)"\n') & {"bracket", "sound_effect", "system"}
    assert {"dialogue", "bracket"} <= hints
    _assert_labeled("possible_kind", hints, L)
    _assert_labeled("s1_item_type", _codes("app/providers/preprocessing/rules.py", r'"item_type": "([a-z_]+)"') |
                    {"edit", "coverage"}, L)
    _assert_labeled("risk", _codes("app/providers/preprocessing/rules.py", r'"risk": "([a-z_]+)"'), L)
    s3_types = _codes("app/processing/s3_review.py", r'itype, reasons = "([a-z_]+)"') | \
        _codes("app/processing/s3_review.py", r'"item_type": "([a-z_]+)"') | {"character_merge"}
    assert "speaker_auto" in s3_types
    _assert_labeled("trait_category", __import__("app.processing.traits", fromlist=["x"]).CATEGORIES, L)
    _assert_labeled("trait_origin", ["model", "rule", "user"], L)
    assert {"speaker_unknown", "needs_review", "low_confidence", "kind_conflict"} <= s3_types
    _assert_labeled("s3_item_type", s3_types, L)
    s5_types = set()
    for f in ("app/providers/translation/groq_translation.py", "app/processing/annotation_transfer.py",
              "app/processing/s4_translate.py", "app/processing/s5_review.py"):
        s5_types |= _codes(f, r'"type": "([a-z_]+)"')
    s5_types |= _codes("app/processing/s5_review.py", r'"item_type": "([a-z_]+)"')
    assert {"number_mismatch", "multi_speaker_merge", "translation_failed"} <= s5_types
    _assert_labeled("s5_item_type", s5_types, L)
    _assert_labeled("audio_issue", _codes("app/providers/audio/wav.py", r'issues"\]\.append\("([a-z_]+)"\)'), L)
    purposes = set()
    for p in (ROOT / "app").rglob("*.py"):
        purposes |= set(re.findall(r'purpose(?:: str)? ?= ?"([a-z_]+)"', p.read_text(encoding="utf-8")))
    assert {"analysis", "translation"} <= purposes
    _assert_labeled("purpose", purposes, L)
    _assert_labeled("reassign_action", ["merge", "rename", "conflict", "repoint"], L)
    _assert_labeled("reassign_status", _codes("app/processing/s2_consolidate.py", r'status="([a-z_]+)"') | {"applied"}, L)
    _assert_labeled("reassign_origin", _codes("app/processing/s2_consolidate.py", r'origin="([a-z_]+)"') | {"chunk"}, L)
    _assert_labeled("step_status", ["done", "running", "action", "waiting", "blocked", "paused", "cancelled", "failed",
                                    "todo", "stale"], L)
    _assert_labeled("snapshot_status", ["draft", "committed", "superseded", "no data yet"], L)
    _assert_labeled("style", M.STYLES, L)
    _assert_labeled("review_reason", M.REVIEW_CODES, L)
    # S2P acting analysis (TASK-077)
    _assert_labeled("perf_emotion", M.PERF_EMOTIONS, L)
    _assert_labeled("intent", M.INTENTS, L)
    _assert_labeled("attitude", M.ATTITUDES, L)
    _assert_labeled("transition", M.TRANSITIONS, L)
    _assert_labeled("gap", M.GAPS, L)
    _assert_labeled("speaker_evidence", M.SPEAKER_EVIDENCE, L)
    assert set(M.MODEL_REVIEW_CODES) <= set(M.REVIEW_CODES)


def test_ui_code_lists_match_backend_and_selects_submit_codes():
    js = APP_JS.read_text(encoding="utf-8")
    for name, codes in (("KINDS", M.KINDS), ("EMOTIONS", M.EMOTIONS), ("DELIVERIES", M.DELIVERIES)):
        m = re.search(rf"const {name}=(\[.*?\]);", js)
        assert m and json.loads(m.group(1)) == codes, name
    # editing selects show labels but keep the code as the option value
    assert 'sel(Lopts("kind",KINDS)' in js and 'sel(Lopts("emotion",EMOTIONS)' in js and \
        'sel(Lopts("delivery",DELIVERIES)' in js
    assert "sel(KINDS" not in js and "sel(EMOTIONS" not in js and "sel(DELIVERIES" not in js
    html = (ROOT / "app/web/static/index.html").read_text(encoding="utf-8")
    assert html.index("labels.js") < html.index("app.js")


NODE = shutil.which("node")


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_reason_rules_translate_fixed_backend_phrases():
    cases = {
        "speaker not identified": "화자 미확인",
        "speaker undetermined": "화자 미확인",
        "speaker could not be determined; model confidence 0.42": "화자를 판단하지 못함; 모델 신뢰도 0.42",
        "characters char_001 and char_004 share name/alias '사내'": "인물 char_001·char_004가 같은 이름/별칭 '사내' 사용",
        "duration outlier (31.0 chars/s vs median 9.5)": "길이 이상 (초당 31.0자, 중앙값 9.5자)",
        "silent; clipping": "무음; 클리핑(소리 깨짐)",
        "evidence_other_quote: 근거 서술 s36는 다른 대사 s35의 화자를 가리킴 (모델 추정 char_001)":
            "근거 서술이 다른 대사를 가리킴 – 근거 서술 s36는 다른 대사 s35의 화자를 가리킴 (모델 추정 char_001)",
        "low_confidence: 0.42": "낮은 신뢰도 – 0.42",
        "no_speaker": "화자 미확인",
        "model_flagged: cannot determine speaker": "모델이 검토 필요로 표시 – cannot determine speaker",
        "화자 근거 검증 실패: 대사 속 이름 (모델 추정 char_002)": "화자 근거 검증 실패: 대사 속 이름 (모델 추정 char_002)",
    }
    script = (LABELS_JS.read_text(encoding="utf-8") +
              "\nconst cases=" + json.dumps(list(cases)) + ";\n"
              "console.log(JSON.stringify(cases.map(Lreason)));\n"
              "console.log(JSON.stringify([L('kind','title'),L('kind','new_code'),L('speaker','narrator'),"
              "Lspeaker('char_001',[{id:'char_001',name:'강도현'}]),Lopts('delivery',['shout'])]));")
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30, check=True).stdout.splitlines()
    assert json.loads(out[0]) == list(cases.values())
    assert json.loads(out[1]) == ["제목", "new_code", "내레이터", "강도현 (char_001)", [["shout", "외침"]]]
    # every fixed English reason string the backend writes for S1/S3 review has an exact or pattern rule
    fixed = ["missing space after sentence punctuation", "low-confidence chapter heading (kept as spoken title)",
             "re-translated on request – confirm"]
    for f in fixed:
        assert any(f in (ROOT / p).read_text(encoding="utf-8") for p in
                   ("app/processing/s3_review.py", "app/providers/preprocessing/rules.py",
                    "app/providers/analysis/groq_analysis.py", "app/processing/s2_analysis.py",
                    "app/processing/s5_review.py")), f
    assert set(fixed) <= set(_block("REASONS")["exact"])


def test_s2_prompt_asks_korean_display_fields_and_cache_key_follows_prompt_version():
    p = GroqAnalysisProvider(client=None, model="m")
    # the cache key is the prompt VERSION: v3 (attribution rules, speaker guesses, reason codes) invalidates the
    # S2 chunk/consolidation caches made with v2 on purpose; display-only additions alone would not bump it
    assert M.PROMPT_VERSION["analysis"] == 3 and M.PROMPT_VERSION["consolidation"] == 1
    assert p.config_hash() == stable_hash({"provider": "groq", "model": "m", "prompt": 3})
    sp = system_prompt("Korean")
    assert '"description_ko"' in sp and "Keep every code value in English" in sp
    # code lists sent to the model stay English
    assert str(M.KINDS) in sp and str(M.EMOTIONS) in sp and str(M.DELIVERIES) in sp
    v = p.validate({"annotations": [{"segment_id": "s1", "kind": "dialogue", "speaker_id": "new_1", "emotion": "angry",
                                     "delivery": "shout", "evidence_segment_ids": []}],
                    "new_characters": [{"temp_id": "new_1", "name": "흑의 사내", "provisional": True,
                                        "description": "Stoic swordsman, formal speech",
                                        "description_ko": "과묵한 검객, 격식 있는 말투"},
                                       {"temp_id": "new_2", "name": "Old", "description": "Old style answer"}]},
                   [{"segment_id": "s1"}], [], {"usage_known": False, "usage": None}, {})
    nc = {c["temp_id"]: c for c in v.characters if "temp_id" in c}
    assert nc["new_1"]["description"] == "Stoic swordsman, formal speech"
    assert nc["new_1"]["description_ko"] == "과묵한 검객, 격식 있는 말투"
    assert nc["new_2"]["description_ko"] is None


def test_description_ko_stored_kept_on_merge_and_edit_is_display_only(ctx, engine, fake_groq):
    b = drive_source(ctx, engine, fake_groq)
    chars = {c["name"]: c for c in S3.characters_with_stats(ctx, b["id"])}
    alice, bob = chars["Alice"], chars["Bob"]
    assert alice["description"] == "Alice from the story" and alice["description_ko"] == "이야기 속 인물 Alice"
    # S3 edit of the Korean description: English profile (S4/S6 input) and the manual flag are untouched
    S3.update_character(ctx, b["id"], alice["id"], name=alice["name"], description_ko="밝고 솔직한 소녀")
    a2 = ctx.db.one("SELECT * FROM characters WHERE book_id=? AND id=?", (b["id"], alice["id"]))
    assert a2["description_ko"] == "밝고 솔직한 소녀" and a2["description"] == "Alice from the story"
    assert not a2["manual"]
    # a later model text never overwrites an existing Korean description
    S2.fill_description_ko(ctx, b["id"], alice["id"], "다른 설명")
    assert ctx.db.scalar("SELECT description_ko FROM characters WHERE id=? AND book_id=?",
                         (alice["id"], b["id"])) == "밝고 솔직한 소녀"
    # merge keeps a Korean description when the target has none
    with ctx.db.tx():
        ctx.db.execute("UPDATE characters SET description_ko=NULL WHERE book_id=? AND id=?", (b["id"], bob["id"]))
    S2.merge_character(ctx, b["id"], alice["id"], bob["id"])
    assert ctx.db.scalar("SELECT description_ko FROM characters WHERE id=? AND book_id=?",
                         (bob["id"], b["id"])) == "밝고 솔직한 소녀"
    # user-created character: the entered text is the display description and the profile text
    c = S3.create_character(ctx, b["id"], "새 인물", description_ko="조용한 노인")
    assert c["description_ko"] == "조용한 노인" and c["description"] == "조용한 노인"
    # exported S2 characters.json carries both fields; annotations JSONL codes stay English
    snap = ctx.db.one("SELECT * FROM books WHERE id=?", (b["id"],))["s2_snapshot_id"]
    rows = ctx.db.all("SELECT kind, emotion, delivery FROM source_annotations WHERE snapshot_id=?", (snap,))
    assert all(r["kind"] in M.KINDS and r["emotion"] in M.EMOTIONS and r["delivery"] in M.DELIVERIES for r in rows)
