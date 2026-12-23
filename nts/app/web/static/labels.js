/* Korean display labels for the web UI – the ONLY place codes are translated for display.
   DB / API / JSONL / Groq prompts keep the English codes; selects show these labels but submit the code.
   An unregistered code is shown as the code itself. The JSON between the markers is also read by the tests
   (tests/test_labels_ko.py) to check that every backend code has a label – keep it strict JSON. */
"use strict";
const LABELS = /*LABELS-JSON-BEGIN*/{
  "kind": {
    "narration": "서술", "dialogue": "대사", "unquoted_dialogue": "따옴표 없는 대사", "inner_monologue": "속마음 독백",
    "thought": "생각", "flashback_dialogue": "회상 대사", "title": "제목", "system": "시스템 메시지",
    "sound_effect": "효과음", "document": "문서·편지", "metadata": "글 정보", "other": "기타"
  },
  "possible_kind": {
    "dialogue": "대사(따옴표)", "thought": "생각", "title": "제목", "metadata": "글 정보", "system": "시스템 메시지",
    "sound_effect": "효과음", "bracket": "대괄호(문맥 판단)"
  },
  "emotion": {
    "neutral": "보통", "happy": "기쁨", "sad": "슬픔", "angry": "분노", "fearful": "두려움", "surprised": "놀람",
    "disgusted": "혐오", "tender": "다정함", "excited": "흥분", "calm": "차분함", "tense": "긴장",
    "sarcastic": "비꼼", "playful": "장난스러움", "serious": "진지함", "worried": "걱정", "embarrassed": "당황"
  },
  "delivery": {
    "normal": "보통", "whisper": "속삭임", "shout": "외침", "murmur": "중얼거림", "sing": "노래", "cry": "울먹임",
    "laugh": "웃음", "tremble": "떨림", "fast": "빠르게", "slow": "느리게", "cold": "차갑게", "mocking": "조롱조"
  },
  "speaker": {"narrator": "내레이터", "system": "시스템", "unknown": "미상"},
  "entity_type": {"individual": "개인", "group": "집단"},
  "gender": {"female": "여성", "male": "남성", "mixed": "집단·혼성", "unknown": "알 수 없음"},
  "gender_source": {"user": "사용자 지정", "rule": "규칙 추정", "model": "AI 추정(S2)", "ai": "AI 추정(재검증)",
    "guess": "약한 단서"},
  "gender_cue_source": {"name": "이름", "alias": "별칭", "alias_address": "다른 인물이 부르는 호칭",
    "description_ko": "한글 설명", "description": "영문 프로필", "trait": "묘사 근거", "pronoun": "본문 대명사",
    "attribution": "발화 서술의 주어", "own_line_address": "자기 대사 속 호칭(말하는 사람 단서)", "entity_type": "집단"},
  "gender_state": {"needs_review": "확인 필요", "estimated": "추정 성별", "blocked": "성별 확인 필요",
    "conflict": "규칙·AI 불일치", "mismatch": "성별 불일치 의심", "user": "직접 지정"},
  "gender_verdict": {"match": "일치", "mismatch": "성별 불일치 의심", "uncertain": "불확실", "skipped": "검사 안 함"},
  "age": {
    "child": "어린이", "teen": "청소년", "young_adult": "청년", "adult": "성인", "middle_aged": "중년",
    "elderly": "노년", "unknown": "미상"
  },
  "evidence_type": {
    "adjacent_narration": "인접 서술", "turn_taking": "대화 순서", "addressed_reply": "호명에 대한 대답",
    "self_identification": "자기 소개", "scene_context": "장면 문맥"
  },
  "non_spoken": {
    "decorative_separator": "장식 구분선", "post_metadata": "글 정보(기본 읽지 않음)",
    "no_pronounceable_content": "읽을 글자 없음"
  },
  "run_state": {
    "queued": "대기열", "running": "실행 중", "paused": "일시정지", "cancelled": "취소", "failed": "실패",
    "completed": "완료", "waiting_quota": "AI 사용 한도 대기", "waiting_credential": "API 키 필요",
    "waiting_resource": "자원 대기(GPU 등)", "waiting_tts_language": "TTS 미지원 언어 대기",
    "waiting_storage": "디스크 공간 부족", "waiting_review": "사용자 검토 대기"
  },
  "waiting_reason": {
    "waiting_import_review": "가져오기 확인", "waiting_preprocess_review": "전처리 검토",
    "waiting_analysis_review": "원문 분석 검토", "waiting_speaker_review": "화자 검토",
    "waiting_translation_review": "번역 실패 처리", "waiting_localization_review": "번역·전이 검토",
    "waiting_voice_generation": "음성 생성", "waiting_voice_approval": "음성 일괄 승인",
    "waiting_gender_confirmation": "성별 확인 필요",
    "waiting_audio_review": "TTS 검토", "waiting_mp3_review": "MP3 검수", "waiting_upstream": "선행 단계 확정 필요"
  },
  "step_status": {
    "done": "완료", "running": "진행 중", "action": "내 확인 필요", "waiting": "대기", "blocked": "중단(제약)",
    "paused": "일시정지", "cancelled": "취소됨", "failed": "오류", "todo": "아직", "stale": "다시 진행 예정"
  },
  "snapshot_status": {"draft": "초안", "committed": "확정", "superseded": "대체됨", "stale": "다시 진행 예정",
                      "no data yet": "아직 결과 없음"},
  "s1_item_type": {
    "correction": "교정 제안", "encoding": "인코딩", "protect": "보호 문자열", "ambiguity": "대사 범위 불명확",
    "chapter": "화 제목", "edit": "직접 수정", "coverage": "커버리지", "line_join": "줄바꿈 이음", "metadata": "글 정보"
  },
  "risk": {"risky": "위험", "low": "낮음", "info": "정보", "safe": "안전"},
  "s3_item_type": {
    "speaker_unknown": "화자 미상", "needs_review": "검토 필요", "low_confidence": "낮은 신뢰도",
    "kind_conflict": "유형 충돌", "character_merge": "인물 통합 제안", "speaker_auto": "자동 배정"
  },
  "trait_category": {
    "voice": "목소리·말투", "age_gender": "나이·성별 단서", "personality": "성격·태도", "appearance": "외형·복장",
    "status": "신분·소속"
  },
  "trait_origin": {"model": "모델", "rule": "규칙", "user": "사용자"},
  "review_kind": {
    "failed_chunk": "검증 실패 청크", "speaker_unknown": "미상 화자", "needs_review": "화자 확인 필요",
    "low_confidence": "낮은 신뢰도", "kind_conflict": "유형 충돌", "character_merge": "인물 통합 제안",
    "gender": "성별 확인 필요", "provisional": "임시 인물 확인", "tts_failed": "음성 생성 실패",
    "tts_flagged": "자동 검사 표시", "ocr_failed": "읽지 못한 쪽", "ocr_low_conf": "인식 신뢰도 낮은 쪽"
  },
  "s5_item_type": {
    "language_mismatch": "언어 불일치", "number_mismatch": "숫자 불일치", "possible_omission": "누락 의심",
    "glossary_mismatch": "용어집 불일치", "alignment_assist_failed": "정렬 보조 실패",
    "multi_speaker_merge": "여러 화자 합쳐짐", "kind_merge": "유형 합쳐짐", "needs_review": "검토 필요",
    "translation_failed": "번역 실패", "retranslated": "재번역됨"
  },
  "item_status": {
    "pending": "대기", "approved": "승인", "rejected": "거절", "edited": "수정", "resolved": "해결",
    "dismissed": "기각", "accepted": "승인됨", "suggested": "제안", "protected": "보호됨", "released": "해제됨",
    "info": "정보", "retranslated": "재번역됨", "regenerating": "재생성 중", "replaced": "교체됨",
    "all": "전체", "auto": "자동 배정"
  },
  "review_reason": {
    "no_evidence": "화자 근거 없음", "no_adjacent_attribution": "주변 서술에 화자 단서 없음",
    "evidence_other_quote": "근거 서술이 다른 대사를 가리킴", "evidence_subject_mismatch": "근거 서술의 주어가 다른 인물",
    "evidence_not_supporting": "근거가 화자를 뒷받침하지 않음", "name_only_in_quote": "이름이 대사 안의 호칭·언급뿐",
    "ambiguous_speaker": "화자 후보가 여럿", "provisional_guess": "임시 인물로 추정 – 확인 필요",
    "weak_attribution": "약한 단서로 추정", "rule_overrode_model": "인접 서술 규칙으로 화자 지정(모델과 다름)",
    "undefined_speaker": "정의되지 않은 화자 ID", "invalid_kind": "잘못된 유형", "low_confidence": "낮은 신뢰도",
    "model_flagged": "모델이 검토 필요로 표시", "narrator_speech": "대사·생각이 내레이터로 지정됨",
    "quote_as_narration": "따옴표 문장이 서술로 분류됨", "alias_conflict": "인물끼리 같은 이름/별칭",
    "consolidation_conflict": "전권 재검증에서 화자 충돌", "no_speaker": "화자 미확인",
    "auto_provisional": "자동 배정 – 모델이 추정한 임시 인물", "auto_candidate": "자동 배정 – 문맥이 가리키는 후보",
    "auto_scene_speaker": "자동 배정 – 장면 임시 화자", "auto_narrator": "자동 배정 – 내레이터(대사 아님)",
    "auto_zone": "자동 배정 – 대화 구역 분석", "zone_speaker_suggestion": "대화 구역 분석이 화자를 제안",
    "zone_speaker_differs": "대화 구역 분석이 다른 화자를 제안", "locked_speaker_disagree": "사용자가 정한 화자와 구역 분석이 다름",
    "many_unknown": "구역 안에 화자 미상이 많음", "speaker_outside_participants": "구역 참여자가 아닌 화자",
    "speaker_is_listener": "화자와 청자가 같음", "locked_speaker_contradicted": "사용자 결정과 모순",
    "source_changed": "원문이 바뀌어 건너뜀"
  },
  "perf_emotion": {
    "neutral": "보통", "happy": "기쁨", "sad": "슬픔", "angry": "분노", "fearful": "두려움", "surprised": "놀람",
    "disgusted": "혐오", "tender": "다정함", "excited": "흥분", "calm": "차분함", "tense": "긴장",
    "sarcastic": "비꼼", "playful": "장난스러움", "serious": "진지함", "worried": "걱정", "embarrassed": "당황",
    "resigned": "체념", "contempt": "경멸·비웃음", "hesitant": "망설임", "determined": "단호함", "hurt": "상처·배신감",
    "disbelief": "불신", "menacing": "위협", "relieved": "안도", "ashamed": "부끄러움", "longing": "그리움"
  },
  "intent": {"inform": "알림", "ask": "질문", "persuade": "설득", "threaten": "위협", "mock": "조롱", "comfort": "위로",
    "deny": "부정", "accuse": "비난", "plead": "애원", "command": "명령", "conceal": "숨김", "confess": "고백",
    "joke": "농담", "refuse": "거절", "greet": "인사"},
  "attitude": {"warm": "따뜻함", "cold": "냉담", "respectful": "존중", "dismissive": "무시", "hostile": "적대",
    "intimate": "친밀", "formal": "격식", "playful": "장난"},
  "transition": {"steady": "유지", "rise": "고조", "fall": "가라앉음", "shift": "전환"},
  "gap": {"normal": "보통 간격", "quick": "즉답", "hesitate": "머뭇거림", "shock": "충격 침묵", "cut": "말 끊김"},
  "speaker_evidence": {"adj": "인접 서술", "turn": "말 순서", "reply": "질문에 대한 대답", "self": "자기 소개",
    "ctx": "장면 문맥", "honor": "말투·호칭"},
  "perf_run_status": {"queued": "대기", "running": "분석 중", "waiting_quota": "무료 한도 대기",
    "waiting_credential": "API 키 필요", "waiting_resource": "잠시 후 재시도", "paused": "일시정지",
    "cancelled": "취소됨", "done": "완료", "superseded": "중단(S2 변경)"},
  "wait_scope": {
    "local_tpm": "분당 토큰 한도 조절 중", "local_rpm": "분당 요청 한도 조절 중",
    "groq_tpm": "Groq 분당 토큰 한도 대기", "groq_rpm": "Groq 분당 요청 한도 대기", "groq_429": "Groq 요청 한도 대기",
    "groq_tpd": "Groq 일일 토큰 한도 소진", "groq_rpd": "Groq 일일 요청 한도 소진",
    "cf_rpm": "Cloudflare 분당 제한 대기", "cf_capacity": "Cloudflare 처리 용량 부족 – 잠시 대기",
    "cf_daily": "Cloudflare 일일 무료 할당(neurons) 소진", "cf_budget": "하루 neurons 예산(CF_DAILY_NEURON_BUDGET) 소진",
    "nvidia_rpm": "NVIDIA 분당 요청 제한 대기", "nvidia_daily": "NVIDIA 하루 요청 한도 소진(앱 기준 24시간)"
  },
  "text_provider": {"groq": "Groq", "cloudflare": "Cloudflare Workers AI", "nvidia": "NVIDIA", "openai": "OpenAI 호환", "rules": "규칙", "identity": "원문 그대로",
    "cache": "이전 결과 재사용",
    "user": "사용자", "qwen": "Qwen3-TTS"},
  "cred_state": {"waiting_credential": "자격증명 없음 (API 키 필요)", "credential_invalid": "자격증명 거부됨",
    "network_error": "네트워크 오류", "bad_response": "응답 형식 오류"},
  "reassign_action": {"merge": "병합", "rename": "이름 확정", "conflict": "화자 충돌", "repoint": "화자 재지정", "provisional": "임시 표시 정정"},
  "reassign_status": {"applied": "적용", "proposed": "검토 항목으로 등록", "flagged": "검토 표시"},
  "reassign_origin": {"chunk": "청크 분석", "consolidation": "전권 재검증", "provisional": "임시 엔티티", "rule": "이름 규칙", "finalize": "확정 시 자동"},
  "audio_issue": {
    "zero_length": "길이 0", "silent": "무음", "clipping": "클리핑(소리 깨짐)", "long_silence": "긴 무음",
    "too_short_for_text": "글자 수에 비해 너무 짧음", "too_long_for_text": "글자 수에 비해 너무 김",
    "gender_mismatch_suspected": "성별 불일치 의심(기본 주파수)", "voice_key_stale": "설정 변경 전 샘플 – 재생성 필요"
  },
  "audio_status": {"ok": "정상", "flagged": "자동 검사 표시", "accepted": "문제 없음 처리", "missing": "없음",
                   "failed": "실패"},
  "part_status": {"ok": "정상", "failed": "검증 실패"},
  "voice_status": {"candidate": "후보", "approved": "승인됨"},
  "sample_kind": {"reference": "기준(ref)", "test": "시험"},
  "edition_status": {"active": "활성", "inactive": "비활성(보존)", "deleted": "삭제됨"},
  "style": {"faithful": "충실", "localized": "현지화"},
  "inferred_source": {"text": "본문 단서", "model": "모델 추정", "label": "임시 이름에서 추정", "user": "사용자 지정",
    "rule": "규칙 추정", "ai": "AI 추정", "guess": "약한 단서(추정 성별)"},
  "origin": {"auto": "자동", "user": "사용자", "model": "모델", "builtin": "기본", "manual": "수동", "rules": "규칙",
             "groq": "Groq"},
  "purpose": {
    "preprocess": "전처리 보정", "analysis": "원문 분석", "consolidation": "전권 재검증", "translation": "번역",
    "profile_translation": "인물 프로필 현지화", "retranslate": "재번역", "alignment": "정렬 보조",
    "description_ko": "인물 한글 설명", "gender": "성별·연령 추정", "performance": "대화 구역·연기 분석", "model_test": "모델 시험 호출"
  },
  "file_kind": {"result": "결과", "review": "검토 자료", "usage": "사용량", "log": "로그"},
  "worker_role": {"all": "전체", "cpu": "CPU", "tts": "TTS", "gpu": "GPU", "text": "텍스트", "remote": "원격 TTS (nts-worker)"},
  "worker_kind": {"cloud": "클라우드 TTS (Alibaba Cloud)", "remote": "원격 TTS 워커 (nts-worker)", "tts_dispatch": "TTS 디스패처 (원격 워커에게 나눠 줌)",
    "tts": "TTS (이 서버)", "gpu": "GPU TTS (이 서버)", "cpu": "CPU (이 서버)", "all": "전체 (이 서버)",
    "text": "텍스트 AI (이 서버)", "llm": "텍스트 AI 워커 (업체별 독립 실행)", "other": "기타"},
  "worker_state": {"online": "연결됨", "late": "응답 늦음", "gone": "끊김"},
  "worker_gone": {"bye": "정상 종료", "timeout": "신호 없음", "disconnected": "연결 끊김"},
  "worker_transport": {"ws": "WebSocket (서버가 작업을 바로 보냄)", "http": "HTTP 폴링 (워커가 주기적으로 확인)", "cloud": "서버 안에서 직접 (클라우드 API 호출)"},
  "alibaba_s6": {"auto": "auto – 워커가 있으면 워커, 없으면 클라우드", "worker": "worker – 항상 nts-worker", "cloud": "cloud – 항상 클라우드"},
  "alibaba_mode": {"both": "both – nts-worker와 함께 나눠 처리", "fallback": "fallback – 워커가 없거나 대기열이 오래 밀릴 때만", "only": "only – 클라우드만 (워커 불필요)"},
  "hw_env": {"docker_desktop_wsl2": "Docker Desktop 컨테이너 (Windows · WSL2)", "docker_desktop": "Docker Desktop 컨테이너 (가상 머신)",
    "docker": "Docker 컨테이너 (Linux)", "wsl2": "WSL2 (Windows 안의 Linux)", "linux": "Linux", "windows": "Windows (Docker 없이)",
    "macos": "macOS", "other": "기타"},
  "hw_ram_source": {"dmi": "자동 – DMI", "dmidecode": "자동 – dmidecode", "wmi": "자동 – Windows WMI"},
  "ws_close": {"bye": "정상 종료", "worker_closed": "워커가 연결을 닫음", "going_away": "상대가 종료 중",
    "connection_lost": "연결이 갑자기 끊김(네트워크·프록시·강제 종료)", "server_error": "서버 오류",
    "server_restart": "서버 재시작", "protocol_error": "프로토콜 오류", "protocol_mismatch": "버전 불일치",
    "no_heartbeat": "신호 없음(응답 시간 초과)", "no_hello": "인사(hello) 없음", "replaced": "같은 워커의 새 연결로 교체"},
  "worker_phase": {"starting": "시작 중", "idle": "다음 작업 기다리는 중", "model_loading": "모델 로딩 중",
    "model_loaded": "모델 로딩 완료", "voice_prompt": "음성 복제 준비 중", "voice_design": "목소리 샘플 생성 중",
    "synth": "합성 중", "finalize": "마무리 중", "waiting_resource": "메모리 대기", "server_unreachable": "서버 연결 재시도",
    "server_refused": "서버가 거부함 (토큰·버전 확인)", "stopping": "종료 중", "stopped": "종료됨",
    "requesting": "요청 보냄 · 응답 대기 중", "user_disabled": "사용자가 끔 – 새 작업 받지 않음"},
  "route_skip": {"user_disabled": "사용자가 끔", "quota": "무료 한도 대기", "overloaded": "업체 혼잡(503) 대기", "model_unavailable": "모델 사용 불가",
    "no_worker": "워커 없음", "credential": "API 키 없음/거부", "no_model": "모델 미설정", "no_connection": "연결 없음"},
  "conn_state": {"ready": "사용 가능", "user_disabled": "꺼짐", "no_key": "키 없음", "key_unreadable": "키 다시 입력 필요",
    "no_worker": "워커 없음", "quota": "한도 대기", "overloaded": "혼잡(503) 대기", "unused": "어느 단계에도 안 씀"},
  "switch_source": {"ui": "화면에서 설정", "env": ".env WORKERS_DISABLED(TTS 워커)", "default": "기본(켜짐)"},
  "usage_period": {"today": "오늘(UTC)", "24h": "최근 24시간", "7d": "최근 7일", "month": "이번 달(UTC)", "all": "전체"},
  "usage_group": {"worker": "워커별", "provider": "업체별", "model": "모델별", "purpose": "작업 종류별", "stage": "단계별"},
  "usage_source": {"provider_headers": "제공자 응답 헤더(실제 값)", "app_estimate": "앱 추정(가격표 계산)",
    "app_count": "앱이 센 값(추정)"},
  "tts_task_kind": {"design": "목소리 샘플 만들기", "clone": "목소리 복제 합성", "caps": "모델 기능 확인"},
  "tts_task_state": {"queued": "대기", "running": "작업 중", "done": "완료", "failed": "실패"},
  "log_kind": {"errors": "오류", "progress": "진행", "app": "운영"},
  "log_level": {"INFO": "정보", "WARNING": "주의", "ERROR": "오류"},
  "relation": {"1:1": "1:1", "N:1": "여러 원문→1 번역", "1:N": "1 원문→여러 번역", "N:1→split": "여러 원문→분할", "identity": "원문 그대로"}
}/*LABELS-JSON-END*/;

/* Fixed backend reason phrases (English) → Korean. `exact` first, then regex `patterns` ($1… = captures).
   Text that matches nothing (e.g. a model's own Korean reason) is shown unchanged. */
const REASON_RULES = /*REASONS-JSON-BEGIN*/{
  "exact": {
    "speaker not identified": "화자 미확인",
    "speaker undetermined": "화자 미확인",
    "speaker could not be determined": "화자를 판단하지 못함",
    "model flagged for review": "모델이 검토 필요로 표시",
    "invalid kind from model": "모델이 잘못된 유형을 반환",
    "model referenced an undefined speaker": "모델이 정의되지 않은 화자를 지정",
    "model used an undefined temporary speaker id": "모델이 정의되지 않은 임시 화자 ID를 사용",
    "speech/thought attributed to narrator": "대사·생각이 내레이터로 지정됨",
    "quoted text classified as narration": "따옴표 문장이 서술로 분류됨",
    "no attribution": "화자 근거 없음",
    "whole-book consolidation": "전권 재검증",
    "consolidation": "전권 재검증",
    "possible duplicate": "중복 인물 의심",
    "speaker conflict": "화자 충돌",
    "missing space after sentence punctuation": "문장부호 뒤 띄어쓰기 누락",
    "opening quote without closing quote – dialogue extent left for S2/S3": "여는 따옴표만 있고 닫는 따옴표가 없음 – 대사 범위는 S2/S3에서 판단",
    "low-confidence chapter heading (kept as spoken title)": "확신이 낮은 화 제목 (읽는 제목으로 유지)",
    "possible non-language string (spell / alien speech / code) – protect from correction & translation?": "언어가 아닐 수 있는 문자열(주문·외계어·코드) – 교정·번역에서 보호할까요?",
    "re-translated on request – confirm": "요청으로 재번역됨 – 확인 필요",
    "machine translation failed – translate manually": "기계 번역 실패 – 직접 번역 필요",
    "no target-language sentence": "목표 언어 문장 없음",
    "no candidate selected": "선택한 후보 없음",
    "reference audio missing/changed": "기준 음성이 없거나 바뀜",
    "invalid": "유효하지 않음",
    "metadata/hidden file": "메타데이터/숨김 파일",
    "not a .txt file": ".txt 파일이 아님",
    "empty file": "빈 파일",
    "no candidate encoding decoded strictly": "엄격하게 디코딩되는 인코딩 후보 없음",
    "negative time": "음수 시각",
    "first cue starts unexpectedly late": "첫 자막이 너무 늦게 시작됨",
    "local GROQ_TPM_LIMIT reached": "분당 토큰 한도 조절 중",
    "local GROQ_RPM_LIMIT reached": "분당 요청 한도 조절 중",
    "Groq asked to retry later (429 Retry-After)": "Groq 요청 한도 대기 (잠시 후 다시 시도)",
    "Groq request quota exhausted (RPD)": "Groq 일일 요청 한도 소진",
    "Groq token quota insufficient for request (TPM)": "Groq 분당 토큰 한도 대기",
    "GROQ_API_KEY is not configured": "GROQ_API_KEY가 설정되지 않음",
    "local CF_TPM_LIMIT reached": "분당 토큰 한도 조절 중 (Cloudflare)",
    "local CF_RPM_LIMIT reached": "분당 요청 한도 조절 중 (Cloudflare)",
    "local NVIDIA_RPM_LIMIT reached": "분당 요청 한도 조절 중 (NVIDIA)",
    "local NVIDIA_TPM_LIMIT reached": "분당 토큰 한도 조절 중 (NVIDIA)",
    "NVIDIA_API_KEY is not configured": "NVIDIA 자격증명 없음 (NVIDIA_API_KEY)",
    "Cloudflare asked to retry later (429 Retry-After)": "Cloudflare 요청 제한 대기 (잠시 후 다시 시도)",
    "CLOUDFLARE_ACCOUNT_ID / CLOUDFLARE_API_TOKEN is not configured": "Cloudflare 자격증명 없음 (CLOUDFLARE_ACCOUNT_ID·CLOUDFLARE_API_TOKEN)",
    "CLOUDFLARE_API_TOKEN is not configured": "Cloudflare 자격증명 없음 (CLOUDFLARE_API_TOKEN)",
    "CLOUDFLARE_ACCOUNT_ID is not configured": "Cloudflare 자격증명 없음 (CLOUDFLARE_ACCOUNT_ID)",
    "paused by user (current unit finishes first)": "사용자가 일시정지 (처리 중인 단위가 끝난 뒤 멈춤)",
    "cancelled by user (files kept)": "사용자가 취소 (파일 보존)",
    "resumed by user": "사용자가 재개"
  },
  "patterns": [
    ["^model confidence ([0-9.]+)$", "모델 신뢰도 $1"],
    ["^Groq 429 rate limited: .*(?:requests per day|\\(RPD\\)).*$", "Groq 일일 요청 한도 소진"],
    ["^Groq 429 rate limited: .*(?:per day|\\(TPD\\)).*$", "Groq 일일 토큰 한도 소진"],
    ["^Groq 429 rate limited: .*(?:tokens per minute|\\(TPM\\)).*$", "Groq 분당 토큰 한도 대기"],
    ["^Groq 429 rate limited: .*(?:per minute|\\(RPM\\)).*$", "Groq 분당 요청 한도 대기"],
    ["^Groq 429 rate limited: (.*)$", "Groq 요청 한도 대기 ($1)"],
    ["^Cloudflare daily free allocation used up \\(3036\\).*$", "Cloudflare 일일 무료 할당(neurons) 소진 – 00:00 UTC 이후 자동 재개"],
    ["^Cloudflare capacity temporarily exceeded \\(3040\\).*$", "Cloudflare 처리 용량 부족 – 잠시 후 자동 재시도"],
    ["^Cloudflare 429 rate limited: (.*)$", "Cloudflare 분당 제한 대기 ($1)"],
    ["^local CF_DAILY_NEURON_BUDGET reached \\((.*)\\)$", "하루 neurons 예산(CF_DAILY_NEURON_BUDGET) 소진 ($1)"],
    ["^Cloudflare (\\d+): API token / account rejected \\((.*)\\)$", "Cloudflare API 토큰/계정 거부 ($1: $2) – 토큰 권한(Workers AI)과 계정 ID 확인"],
    ["^VoiceDesign model unavailable$", "목소리 설계 모델 사용 불가"],
    ["^remote VoiceDesign returned a different number of clips$", "원격 워커가 만든 목소리 샘플 개수가 요청과 다름"],
    ["^Cloudflare model unavailable '(.+)': (.*)$", "Cloudflare 모델 사용 불가 '$1' ($2)"],
    ["^NVIDIA model unavailable '(.+)': (.*)$", "NVIDIA 모델 사용 불가 '$1' – 무료 목록에서 빠졌을 수 있음, 설정 화면에서 모델 변경 ($2)"],
    ["^NVIDIA 429 rate limited: (.*)$", "NVIDIA 요청 제한 대기 ($1)"],
    ["^NVIDIA (\\d+): API key rejected \\((.*)\\)$", "NVIDIA API 키 거부 ($1: $2)"],
    ["^local NVIDIA_DAILY_REQUEST_LIMIT reached.*$", "NVIDIA 하루 요청 한도(앱 기준 24시간) 도달 – 자동 재개"],
    ["^Cloudflare rejected request \\((\\d+)\\): (.*)$", "Cloudflare가 요청을 거부 ($1: $2)"],
    ["^Cloudflare 403 \\(permission / plan / model access\\): (.*)$", "Cloudflare 403 – 권한·요금제·모델 접근 문제 ($1)"],
    ["^no (Groq|Cloudflare|NVIDIA) model configured for (\\S+) \\(\\.env\\)$", "$1 모델이 .env에 설정되지 않음 ($2)"],
    ["^no (.+) model configured for (\\S+) \\(route of connection (\\S+)\\)$", "$1 모델이 단계별 경로에 없음 ($2 · 연결 $3)"],
    ["^(Groq|Cloudflare|NVIDIA|OpenAI 호환): API (?:key|token / account id) is not configured \\(connection (\\S+)\\).*$", "$1 API 키 없음 (연결 $2) – 설정 화면 '공급자 연결'에서 키를 넣으세요"],
    ["^텍스트 AI 연결 없음 – (.*)$", "텍스트 AI 연결 없음 – $1"],
    ["^characters (\\S+) and (\\S+) share name/alias '(.*)'$", "인물 $1·$2가 같은 이름/별칭 '$3' 사용"],
    ["^mojibake suspected \\(UTF-8 decoded as (.+)\\)$", "글자 깨짐 의심 (UTF-8을 $1(으)로 읽음)"],
    ["^OCR-like character confusion \\((.+) appears (\\d+)× elsewhere\\)$", "OCR형 글자 혼동 ($1 – 다른 곳에 $2회 등장)"],
    ["^duration outlier \\(([0-9.]+) chars/s vs median ([0-9.]+)\\)$", "길이 이상 (초당 $1자, 중앙값 $2자)"],
    ["^target script ratio (.+)$", "목표 언어 문자 비율 $1"],
    ["^source (.+) vs target (.+)$", "원문 $1 / 번역 $2"],
    ["^target (\\d+) chars vs source (\\d+) chars$", "번역 $1자 / 원문 $2자"],
    ["^(\\d+) undecodable byte sequences replaced \\(original bytes preserved\\)$", "디코딩 불가 바이트 $1곳 대체 (원본 바이트 보존)"],
    ["^encoded duration (\\d+) ms differs from PCM (\\d+) ms$", "인코딩된 길이 $1ms가 PCM $2ms와 다름"],
    ["^part count (\\d+) != planned (\\d+)$", "파트 수 $1개 ≠ 계획 $2개"],
    ["^audio coverage/order mismatch: (\\d+) cues vs (\\d+) spoken segments, first diff (.*)$", "오디오 범위/순서 불일치: 자막 $1개 / 낭독 구간 $2개, 첫 차이 $3"],
    ["^cue count (\\d+) != expected (\\d+)$", "자막 수 $1개 ≠ 예상 $2개"],
    ["^cue id mismatch (\\S+) != (\\S+)$", "자막 ID 불일치 $1 ≠ $2"],
    ["^cue text mismatch at (\\S+)$", "자막 본문 불일치 ($1)"],
    ["^cue (\\S+) out of order$", "자막 $1 순서 어긋남"],
    ["^cue (\\S+) ends after file end \\((.+)\\)$", "자막 $1이 파일 끝 뒤에 끝남 ($2)"]
  ]
}/*REASONS-JSON-END*/;

const _REASON_RX = REASON_RULES.patterns.map(([rx, out]) => [new RegExp(rx), out]);

/** Korean label for a code in a category; unregistered codes are shown as-is. */
function L(cat, code) {
  if (code === null || code === undefined || code === "") return code;
  const t = LABELS[cat];
  return (t && Object.prototype.hasOwnProperty.call(t, code)) ? t[code] : String(code);
}
/** <select> options [code, label] for a code list – value stays the code. */
function Lopts(cat, codes) { return codes.map(c => [c, L(cat, c)]); }
/** Speaker display: built-in ids → Korean; character ids keep the id (with name when known). */
function Lspeaker(id, chars) {
  if (!id) return "-";
  if (LABELS.speaker[id]) return LABELS.speaker[id];
  const c = (chars || []).find(x => x.id === id);
  return c ? `${c.name} (${id})` : id;
}
function _reasonOne(s) {
  const t = s.trim();
  if (!t) return s;
  // "code" or "code: detail" (S2/S3 review reason codes) → Korean label (+ detail)
  const m = /^([a-z][a-z_]+)(?::\s*([\s\S]*))?$/.exec(t);
  if (m && Object.prototype.hasOwnProperty.call(LABELS.review_reason, m[1])) {
    return m[2] ? `${LABELS.review_reason[m[1]]} – ${m[2]}` : LABELS.review_reason[m[1]];
  }
  if (Object.prototype.hasOwnProperty.call(REASON_RULES.exact, t)) return REASON_RULES.exact[t];
  for (const [rx, out] of _REASON_RX) { if (rx.test(t)) return t.replace(rx, out); }
  for (const cat of ["audio_issue", "s5_item_type", "s3_item_type"]) { if (LABELS[cat][t]) return LABELS[cat][t]; }
  return t;
}
/** Review reasons: backend joins several with "; ". Translates known English phrases; keeps other text. */
function Lreason(text) {
  if (text === null || text === undefined || text === "") return text || "";
  return String(text).split("; ").map(_reasonOne).join("; ");
}
/** Character description for display: Korean field first, otherwise the English profile with a small tag. */
function Ldesc(c) {
  if (!c) return "";
  if (c.description_ko) return c.description_ko;
  return c.description ? [c.description, " ", h("span", {class: "badge en", title: "한국어 설명이 없는 이전 분석 결과입니다 (영문 원본 표시)"}, "영문")] : "";
}
