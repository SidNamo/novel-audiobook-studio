"""Language-neutral domain codes and stage definitions (§1.1, §4.2, §10.2)."""
from __future__ import annotations

STAGES = ["S0", "S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8", "S9"]
BOOK_STAGES = ["S0", "S1", "S2", "S3"]          # scope_type=book (shared source work)
EDITION_STAGES = ["S4", "S5", "S6", "S7", "S8", "S9"]  # scope_type=edition

STAGE_NAMES = {
    "S0": "작품 가져오기", "S1": "전처리", "S2": "원문 화자 분석", "S3": "원문 화자 검토",
    "S4": "번역·주석 전이", "S5": "번역·화자 전이 검토", "S6": "캐릭터 목소리 설계", "S7": "음성 승인",
    "S8": "본편 TTS", "S9": "MP3 패키징",
}

WAITING_REVIEW = {
    "S0": "waiting_import_review", "S1": "waiting_preprocess_review", "S2": "waiting_analysis_review",
    "S3": "waiting_speaker_review", "S4": "waiting_translation_review", "S5": "waiting_localization_review",
    "S6": "waiting_voice_generation", "S7": "waiting_voice_approval", "S8": "waiting_audio_review",
    "S9": "waiting_mp3_review",
}

# Execution states (independent of pipeline stage, §1.1)
RUN_STATES = ["queued", "running", "paused", "cancelled", "failed", "completed", "waiting_quota",
              "waiting_credential", "waiting_resource", "waiting_tts_language", "waiting_storage",
              "waiting_review"]
AUTO_RETRY_WAITS = {"waiting_quota", "waiting_resource", "waiting_storage", "waiting_credential"}

KINDS = ["narration", "dialogue", "unquoted_dialogue", "inner_monologue", "thought", "flashback_dialogue",
         "title", "system", "sound_effect", "document", "metadata", "other"]
SPEECH_KINDS = {"dialogue", "unquoted_dialogue", "inner_monologue", "thought", "flashback_dialogue"}
EMOTIONS = ["neutral", "happy", "sad", "angry", "fearful", "surprised", "disgusted", "tender", "excited",
            "calm", "tense", "sarcastic", "playful", "serious", "worried", "embarrassed"]
DELIVERIES = ["normal", "whisper", "shout", "murmur", "sing", "cry", "laugh", "tremble", "fast", "slow",
              "cold", "mocking"]

NARRATOR_ID = "narrator"
SYSTEM_ID = "system"
UNKNOWN_ID = "unknown"
BUILTIN_SPEAKERS = {NARRATOR_ID: "내레이터", SYSTEM_ID: "시스템"}

STYLES = ("faithful", "localized")

# S2/S3 review reasons are stored as a language-neutral code, optionally followed by ": <detail>"
# (e.g. "evidence_other_quote: 근거 서술 s36는 다른 대사 s35의 화자를 가리킴 (모델 추정 char_001)").
# The web UI shows a Korean label for the code (labels.js); older free-text reasons are shown unchanged.
REVIEW_CODES = [
    "no_evidence", "no_adjacent_attribution", "evidence_other_quote", "evidence_subject_mismatch",
    "evidence_not_supporting", "name_only_in_quote", "ambiguous_speaker", "provisional_guess", "weak_attribution",
    "rule_overrode_model", "undefined_speaker", "invalid_kind", "low_confidence", "model_flagged", "narrator_speech",
    "quote_as_narration", "alias_conflict", "consolidation_conflict", "no_speaker",
    # S3 automatic assignment (item_type speaker_auto): provisional guess / single or provisional candidate /
    # scene-level unnamed speaker / narrator for a non-speech line
    "auto_provisional", "auto_candidate", "auto_scene_speaker", "auto_narrator",
    # S2P acting analysis (TASK-077): zone speaker filled / suggested / contradicting a product decision, zone doubts
    "auto_zone", "zone_speaker_suggestion", "zone_speaker_differs", "locked_speaker_disagree", "many_unknown",
    "speaker_outside_participants", "speaker_is_listener", "locked_speaker_contradicted", "source_changed",
]
# codes the S2 model itself may use in review_reason
MODEL_REVIEW_CODES = ["no_adjacent_attribution", "ambiguous_speaker", "name_only_in_quote", "provisional_guess",
                      "low_confidence", "model_flagged"]


def review_reason(code: str, detail: str | None = None) -> str:
    detail = (detail or "").strip()
    return f"{code}: {detail}"[:300] if detail else code


def normalize_review_reason(v) -> str | None:
    """Model output → "code[: detail]". A known code (optionally with detail) is kept; free text becomes
    "model_flagged: <text>" so the UI still shows a Korean label plus the model's own words."""
    if v is None:
        return None
    t = str(v).strip()
    if not t:
        return None
    code, _, rest = t.partition(":")
    code = code.strip().lower().replace(" ", "_").replace("-", "_")
    if code in REVIEW_CODES:
        return review_reason(code, rest.strip())
    return review_reason("model_flagged", t)

# ------------------------------------------------ acting analysis (S2P, TASK-077) – codes only; Korean labels in labels.js
# Emotions of an utterance / acting span: the 16 S2 emotions plus finer ones the requirement needs (a laugh is not joy).
PERF_EMOTIONS = EMOTIONS + ["resigned", "contempt", "hesitant", "determined", "hurt", "disbelief", "menacing",
                            "relieved", "ashamed", "longing"]
# nearest S2 emotion of each added code (the legacy `emotion` column / screens that know only the 16)
PERF_TO_LEGACY = {"resigned": "sad", "contempt": "sarcastic", "hesitant": "worried", "determined": "serious",
                  "hurt": "sad", "disbelief": "surprised", "menacing": "tense", "relieved": "calm",
                  "ashamed": "embarrassed", "longing": "tender"}
INTENTS = ["inform", "ask", "persuade", "threaten", "mock", "comfort", "deny", "accuse", "plead", "command",
           "conceal", "confess", "joke", "refuse", "greet"]
ATTITUDES = ["warm", "cold", "respectful", "dismissive", "hostile", "intimate", "formal", "playful"]
TRANSITIONS = ["steady", "rise", "fall", "shift"]
GAPS = ["normal", "quick", "hesitate", "shock", "cut"]          # pause before the utterance
SPEAKER_EVIDENCE = ["adj", "turn", "reply", "self", "ctx", "honor"]

SCHEMA_VERSION = 1
PROMPT_VERSION = {"preprocess": 1, "analysis": 3, "consolidation": 1, "translation": 1, "alignment": 1, "profile": 1, "performance": 1}

# Default pauses between spoken units in S9 (ms)
PAUSES_MS = {"sentence": 250, "paragraph": 600, "chapter": 1500, "separator": 1200, "title": 900}


def normalize_kind(v) -> str | None:
    v = (str(v or "")).strip().lower().replace(" ", "_").replace("-", "_")
    aliases = {"monologue": "inner_monologue", "internal_monologue": "inner_monologue", "speech": "dialogue",
               "quote": "dialogue", "sfx": "sound_effect", "onomatopoeia": "sound_effect",
               "system_message": "system", "heading": "title", "chapter_title": "title",
               "flashback": "flashback_dialogue", "letter": "document", "description": "narration",
               "post_metadata": "metadata", "post_info": "metadata", "header": "metadata"}
    v = aliases.get(v, v)
    return v if v in KINDS else None


def normalize_emotion(v) -> str | None:
    v = (str(v or "")).strip().lower()
    aliases = {"joy": "happy", "joyful": "happy", "anger": "angry", "fear": "fearful", "afraid": "fearful",
               "scared": "fearful", "sadness": "sad", "surprise": "surprised", "disgust": "disgusted",
               "love": "tender", "loving": "tender", "anxious": "worried", "nervous": "tense",
               "neutrality": "neutral", "none": "neutral", "": "neutral"}
    v = aliases.get(v, v)
    return v if v in EMOTIONS else None


def normalize_delivery(v) -> str | None:
    v = (str(v or "")).strip().lower()
    aliases = {"": "normal", "neutral": "normal", "yell": "shout", "shouting": "shout", "whispering": "whisper",
               "crying": "cry", "sob": "cry", "laughing": "laugh", "trembling": "tremble"}
    v = aliases.get(v, v)
    return v if v in DELIVERIES else None
