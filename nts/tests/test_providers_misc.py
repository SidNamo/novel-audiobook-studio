"""Provider contracts: Qwen3-TTS capability/compatibility (with test doubles), languages, VTT, S1 Groq proposals,
translation validation (AT-11, AT-18, AT-26, AT-28, AT-31, AT-35)."""
from __future__ import annotations

import pytest

from app.domain import languages as L
from app.processing import vtt
from app.providers.base import PermanentError, ResourceUnavailable, ValidationFailed
from app.providers.translation.groq_translation import validate_translation
from app.providers.tts.qwen import QwenRuntime, QwenTTSProvider, QwenVoiceDesignProvider
from tests.fakes import FakeQwenModel, FakeQwenRuntime
from tests.conftest import GROQ_MODELS


# ----------------------------------------------------------------- qwen
def test_qwen_capabilities_and_language_mapping(ctx):
    rt = FakeQwenRuntime(ctx.settings, ctx.log)
    vd = QwenVoiceDesignProvider(rt, "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign")
    caps = vd.capabilities()
    assert caps.available and caps.voice_design and "korean" in caps.languages
    tts = QwenTTSProvider(rt, "Qwen/Qwen3-TTS-12Hz-1.7B-Base")
    c2 = tts.capabilities()
    assert c2.voice_clone and c2.ref_text_required and not c2.emotion_control
    assert L.qwen_language_name("ko", caps.languages) == "korean"
    assert L.qwen_language_name("zh-Hans", caps.languages) == "chinese"
    assert L.qwen_language_name("zh-Hant", caps.languages) is None      # not assumed
    assert L.qwen_language_name("pt-BR", caps.languages) is None        # region variant not assumed
    assert L.qwen_language_name("pt-BR", caps.languages, {"pt-BR": "portuguese"}) == "portuguese"
    assert L.qwen_language_name("ar", caps.languages) is None
    assert L.qwen_language_name("yue", caps.languages) is None           # no nearest-language mapping


def test_qwen_incompatible_or_missing_models(ctx):
    rt = FakeQwenRuntime(ctx.settings, ctx.log)
    with pytest.raises(PermanentError, match="tts_model_type"):
        rt.get("Qwen/Qwen3-TTS-12Hz-1.7B-Base", "voice_design")       # Base checkpoint used for VoiceDesign
    with pytest.raises(PermanentError, match="cannot load"):
        rt.get("Qwen/missing-model", "base")
    caps = QwenTTSProvider(rt, "Qwen/missing-model").capabilities()
    assert not caps.available and "cannot load" in caps.reason


def test_qwen_without_torch_is_resource_unavailable(ctx):
    rt = QwenRuntime(ctx.settings, ctx.log)  # real runtime: torch/qwen-tts are not installed in the CPU image
    try:
        import torch  # noqa: F401
        pytest.skip("torch installed – covered by GPU smoke test")
    except ImportError:
        pass
    with pytest.raises(ResourceUnavailable, match="qwen-tts/torch not available"):
        rt.get("Qwen/Qwen3-TTS-12Hz-1.7B-Base", "base")
    caps = QwenTTSProvider(rt, "Qwen/Qwen3-TTS-12Hz-1.7B-Base").capabilities()
    assert caps.available is False


def test_qwen_cuda_required_when_configured(ctx):
    ctx.settings.qwen_device = "cuda:0"
    rt = FakeQwenRuntime(ctx.settings, ctx.log)  # fake torch reports no CUDA
    with pytest.raises(ResourceUnavailable, match="CUDA"):
        rt.get("Qwen/Qwen3-TTS-12Hz-1.7B-Base", "base")


def test_voice_clone_uses_reference_prompt(ctx):
    rt = FakeQwenRuntime(ctx.settings, ctx.log)
    tts = QwenTTSProvider(rt, "Qwen/Qwen3-TTS-12Hz-1.7B-Base")
    wavs, sr = tts.synthesize_batch(["안녕하세요.", "반갑습니다."], {"id": "vv1", "ref_audio_abs": "/x.wav",
                                                                 "ref_text": "기준 문장입니다."}, "ko")
    assert len(wavs) == 2 and sr == 24000
    assert FakeQwenModel.calls[-1] == ("clone", ["안녕하세요.", "반갑습니다."], ["Korean", "Korean"])
    with pytest.raises(PermanentError, match="not supported"):
        tts.synthesize_batch(["x"], {"id": "vv1", "ref_audio_abs": "/x.wav", "ref_text": "t"}, "ar")


# ------------------------------------------------------------- languages
@pytest.mark.parametrize("inp,out", [("ko", "ko"), ("Korean", "ko"), ("한국어", "ko"), ("zh", "zh-Hans"), ("중국어", "zh-Hans"),
                                     ("zh-TW", "zh-Hant"), ("zh_hant", "zh-Hant"), ("pt-br", "pt-BR"), ("de", "de"),
                                     ("tlh", "tlh"), ("sr-latn-RS", "sr-Latn-RS"), ("Español", "es")])
def test_normalize_tag(inp, out):
    assert L.normalize_tag(inp) == out


def test_language_rules():
    with pytest.raises(L.LanguageError):
        L.normalize_tag("not a language!!")
    assert L.same_language("en", "en-US") and not L.same_language("zh-Hans", "zh-Hant") and not L.same_language("en", "ko")
    assert len(L.search("", limit=100)) > 30  # no 4-language cap
    assert L.search("tlh")[0]["code"] == "tlh"  # any well-formed BCP 47 tag can be requested


# ------------------------------------------------------------------- vtt
def test_vtt_serialization_and_parser():
    cues = [{"id": "loc_1", "start_ms": 0, "end_ms": 1500, "text": "A <b>tag</b> & arrow --> here\nnext line"},
            {"id": "loc_2", "start_ms": 1750, "end_ms": 3600123, "text": "끝."}]
    content = vtt.build(cues)
    assert content.startswith("WEBVTT\n\n") and "-->" not in content.split("\n")[4]
    parsed = vtt.parse(content)
    assert [c["id"] for c in parsed] == ["loc_1", "loc_2"]
    assert parsed[0]["text"] == "A <b>tag</b> & arrow --> here next line"
    assert parsed[1]["start_ms"] == 1750 and parsed[1]["end_ms"] == 3600123
    assert vtt.validate(content, cues, duration_ms=3600200) == []
    assert vtt.validate(content, cues, duration_ms=2000)  # cue beyond file end detected
    with pytest.raises(ValueError):
        vtt.parse("NOT VTT")
    with pytest.raises(ValueError):
        vtt.parse("WEBVTT\n\n1\n00:00:02.000 --> 00:00:01.000\nx\n")


# ------------------------------------------------------ translation checks
def _segs():
    return [{"segment_id": "a", "text": "It cost 30 coins."}, {"segment_id": "b", "text": 'He said "⟦P1⟧".'}]


def test_translation_validation_rules():
    maps = {"a": {}, "b": {"⟦P1⟧": "asdfi3n312rfsda"}}
    good = {"segments": [{"source_ids": ["a"], "text": "30 코인이 들었다."}, {"source_ids": ["b"], "text": '그가 "⟦P1⟧"라고 말했다.'}]}
    out = validate_translation(good, _segs(), maps, "ko", [])
    assert out[1]["text"] == '그가 "asdfi3n312rfsda"라고 말했다.' and out[0]["risk"] == []
    # number changed + wrong script → risks (not silent success)
    bad = {"segments": [{"source_ids": ["a"], "text": "It cost thirty coins."}, {"source_ids": ["b"], "text": '그가 "⟦P1⟧"'}]}
    out = validate_translation(bad, _segs(), maps, "ko", [])
    kinds = {r["type"] for r in out[0]["risk"]}
    assert {"number_mismatch", "language_mismatch"} <= kinds
    with pytest.raises(ValidationFailed, match="placeholder"):
        validate_translation({"segments": [{"source_ids": ["a"], "text": "30"}, {"source_ids": ["b"], "text": "말했다"}]},
                             _segs(), maps, "ko", [])
    with pytest.raises(ValidationFailed, match="cover"):
        validate_translation({"segments": [{"source_ids": ["a"], "text": "30 코인"}]}, _segs(), maps, "ko", [])
    with pytest.raises(ValidationFailed, match="contiguous"):
        validate_translation({"segments": [{"source_ids": ["b", "a"], "text": "x ⟦P1⟧"}]}, _segs(), maps, "ko", [])
    # 1:N split keeps the same source id on consecutive items
    split = {"segments": [{"source_ids": ["a"], "text": "30 코인."}, {"source_ids": ["a"], "text": "비쌌다."},
                          {"source_ids": ["b"], "text": '"⟦P1⟧"라고 했다.'}]}
    out = validate_translation(split, _segs(), maps, "ko", [])
    assert [o["part_count"] for o in out] == [2, 2, 1]


# ---------------------------------------------------------- S1 groq mode
def test_s1_groq_correction_is_proposal_only(ctx, engine, fake_groq):
    from app.processing import s1_preprocess as S1
    from app.storage.db import jdump
    from tests.conftest import confirm_import, run_until_idle, upload
    book = upload(ctx, "Chapter 1\n\nShe saw teh cat.\n", target="ko")
    with ctx.db.tx():
        ctx.db.update("books", {"id": book["id"]}, {"settings_json": jdump({"preprocess_mode": "rules+groq"})})
    run_until_idle(engine)
    confirm_import(ctx, book["id"])
    run_until_idle(engine)
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],))
    items = ctx.db.all("SELECT * FROM preprocess_items WHERE snapshot_id=? AND provider='groq'", (b["s1_draft_id"],))
    assert len(items) == 1 and items[0]["status"] == "pending" and items[0]["proposed"] == "the"
    seg = ctx.db.one("SELECT * FROM segments WHERE snapshot_id=? AND segment_id=?", (b["s1_draft_id"], items[0]["segment_id"]))
    assert "teh" in seg["preprocessed_text"]  # not applied before approval
    req = ctx.db.one("SELECT * FROM api_requests WHERE stage='S1'")
    assert req["purpose"] == "preprocess" and req["model"] == GROQ_MODELS["preprocess"]
    S1.decide_item(ctx, items[0]["id"], "approve")
    S1.commit_s1(ctx, book["id"])
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],))
    seg = ctx.db.one("SELECT * FROM segments WHERE snapshot_id=? AND segment_id=?", (b["s1_snapshot_id"], items[0]["segment_id"]))
    assert seg["preprocessed_text"] == "She saw the cat."
    # source position still recoverable after the edit
    from app.providers.preprocessing.rules import out_to_src
    import json as _json
    om = _json.loads(seg["offset_map"])
    vol = ctx.db.one("SELECT * FROM volumes WHERE book_id=?", (book["id"],))
    decoded = ctx.files.read_text(vol["decoded_path"])
    assert decoded[out_to_src(om, 0)] == "S" and decoded[out_to_src(om, len(seg["preprocessed_text"]) - 1)] == "."


def test_rules_mode_never_calls_groq_preprocess(ctx, engine, fake_groq):
    from tests.conftest import confirm_import, run_until_idle, upload
    book = upload(ctx, "Chapter 1\n\nShe saw teh cat.\n", target="ko")
    run_until_idle(engine)
    confirm_import(ctx, book["id"])
    run_until_idle(engine)
    assert fake_groq.count("preprocess") == 0


def test_qwen_device_auto_falls_back_to_cpu_float32(ctx):
    """ARM64/no-NVIDIA hosts: QWEN_DEVICE=auto runs on CPU in float32 instead of failing; cuda:N still requires a GPU."""
    from tests.fakes import FakeTorch
    rt = FakeQwenRuntime(ctx.settings, ctx.log)
    ctx.settings.qwen_device, ctx.settings.qwen_dtype = "auto", "bfloat16"
    assert rt.resolve_device(FakeTorch) == ("cpu", "float32")
    rt.get("Qwen/Qwen3-TTS-12Hz-1.7B-Base", "base")
    assert rt.device == "cpu"
    assert QwenTTSProvider(rt, "Qwen/Qwen3-TTS-12Hz-1.7B-Base").capabilities().extra["device"] == "cpu"
    ctx.settings.qwen_device = "cuda:0"
    with pytest.raises(ResourceUnavailable, match="tts-cpu"):
        rt.resolve_device(FakeTorch)

    class GpuTorch(FakeTorch):
        class cuda(FakeTorch.cuda):  # noqa: N801
            @staticmethod
            def is_available():
                return True
    ctx.settings.qwen_device = "auto"
    assert rt.resolve_device(GpuTorch) == ("cuda:0", "bfloat16")


def test_tts_role_claims_only_voice_stages():
    from app.scheduler.jobs import role_stages
    assert role_stages("tts") == role_stages("gpu") == {"S6", "S8"}
    assert not (role_stages("text") & {"S6", "S8"})
