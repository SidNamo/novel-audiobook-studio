# 선행 오픈소스 검토 (§13)

- 검토일: 2026-11-24
- 다운로드 위치: workspace 내부 `./references/` (`git clone --depth 1`, Git·이미지 배포 제외 — `.gitignore`)
- 원칙: 외부 스크립트는 실행하지 않았다. 코드 복사는 하지 않았으며 **구조·접근 방식만 참고**했다. 이 프로젝트의 S1 전처리·전권 단계 게이트·원문 오프셋·보호 문자열·단계별 다운로드는 모두 독립 구현이다.

| 저장소 | 커밋 SHA | 라이선스(실제 파일 확인) | 재사용 여부 |
|---|---|---|---|
| Xerophayze/TTS-Story | `303dbcaa976cf3e989ca5782b3f7e60236302073` | Apache-2.0 (`LICENSE`) | 코드 재사용 없음(참고만) |
| Finrandojin/alexandria-audiobook | `be6343d95d94db5f88973aa25575a390f3ce46aa` | MIT (`LICENSE`, © 2026 Finrandojin) | 코드 재사용 없음(참고만) |
| UltimaRatio-Regum/narrate.ink | `5af3392f1356a2e1d56fee5e140aeea1d23864b1` | README·package.json은 MIT를 표기하나 **루트에 LICENSE 파일이 없음** | 코드 재사용 없음(라이선스 파일 부재로 보수적으로 참고만) |
| Tapnetix/VoiceIt | `8c0746704ba043c4c3a59895fd691fe123b7191f` | MIT (`LICENSE`, © 2026 VoiceIt Contributors) | 코드 재사용 없음(참고만) |
| dudarenok-maker/Castwright | `01caaf9b0f07280ad831af9ae1ffb301f243e018` | **Functional Source License 1.1 (ALv2 Future)** | **코드 복사·재사용 금지. 디렉터리 구조만 읽기 전용 참고** |
| QwenLM/Qwen3-TTS (공식 근거) | `022e286b98fbec7e1e916cb940cdf532cd9f488e` | Apache-2.0 | 라이브러리 `qwen-tts==0.1.1`을 의존성으로 사용(코드 복사 없음) |

## 저장소별 확인 내용

### QwenLM/Qwen3-TTS (S6/S8 구현 근거)
- `qwen_tts/inference/qwen3_tts_model.py`
  - `Qwen3TTSModel.from_pretrained(id, **kwargs)` – kwargs는 `AutoModel.from_pretrained`로 전달(`device_map`, `dtype`, `attn_implementation`).
  - `generate_voice_design(text, instruct, language, ...)` – `self.model.tts_model_type == "voice_design"` 요구(686행).
  - `create_voice_clone_prompt(ref_audio, ref_text, x_vector_only_mode=False)` – ICL 모드에서는 `ref_text` 필수.
  - `generate_voice_clone(text, language, voice_clone_prompt=...)` – `tts_model_type == "base"` 요구(548행).
  - `get_supported_languages()` – 모델 config의 `codec_language_id`에서 dialect 제외 + `auto` (`core/models/modeling_qwen3_tts.py` 1831행).
- README: 공식 10개 언어(Chinese, English, Japanese, Korean, German, French, Russian, Portuguese, Spanish, Italian), "Voice Design then Clone" 워크플로.
- 반영: `app/providers/tts/qwen.py`는 위 공식 API만 사용하고, 체크포인트 유형(`tts_model_type`)·지원 언어를 로드 후 확인한다. 지역/문자 변형(`pt-BR`, `zh-Hant`)과 근접 언어 매핑은 가정하지 않는다(`QWEN_EXTRA_LANGUAGE_TAGS`로 운영자가 검증한 경우만).
- 부족한 점: 감정/발화 방식 지시는 VoiceDesign/CustomVoice에서만 가능하며 Base VoiceClone에는 instruct가 없다 → S8은 감정을 중립 처리하고 UI에 한계를 표시.

### Xerophayze/TTS-Story
- 확인 경로: `src/llm_processor.py` (`LLMProcessor.generate_text`, 공급자별 `_generate_gemini/_openai/_anthropic`), `src/audio_merger.py` (`AudioMerger`, `apply_chunk_silence`, `get_audio_duration`, `_find_ffmpeg`), `src/document_extractor.py::_clean_extracted_text`, `src/job_timing.py`, `tests/*.test.cjs`(프런트 동작 테스트).
- 참고한 점: 청크 사이 무음 삽입과 FFmpeg로 병합하는 흐름, LLM 요청 큐 구조.
- 부족한 점(이 명세 대비): 원문 오프셋 매핑·보호 문자열·전권 단계 게이트·단계별 다운로드 없음. 다중 공급자 지향(본 프로젝트는 Groq/Qwen만).

### Finrandojin/alexandria-audiobook
- 확인 경로: `app/generate_script.py` (`split_into_chunks`, `process_chunk` – LLM이 JSON 대본을 생성, `repair_json_array`/`salvage_json_entries`), `app/review_script.py` (`check_text_loss`, `merge_consecutive_narrators`), `app/generate_personas.py` (`_resolve_aliases_batch`, `_resolve_to_canonical`, `pick_ref_text`), `app/tts.py` (`_get_clone_prompt`, `generate_voice_design`, `combine_audio_with_pauses`, `compute_timeline`).
- 참고한 점: VoiceDesign → 참조 음성 → VoiceClone 프롬프트 캐시 흐름, 별칭 해석, 텍스트 손실 검사 아이디어, 타임라인 계산.
- 차이: Alexandria는 LLM이 본문을 재작성한 대본을 출력하지만 본 프로젝트 S2는 **본문을 재출력하지 않고 segment ID별 메타데이터만** 반환하게 했다(§4.1). 텍스트 손실 검사는 S1 커버리지/S4 정렬 검증으로 독립 구현.

### UltimaRatio-Regum/narrate.ink
- 확인 경로: `backend/text_parser.py` (`TextParser.parse`, `_find_speaker_improved`, `_resolve_pronoun_speaker`, `_split_text_smart`), `backend/project_segmenter.py` (`split_into_sections`, `_merge_short_chunks`), `backend/validation_runner.py` (발음 유사도 `_levenshtein`, `_jaro_winkler` 기반 ASR 검증), `backend/job_manager.py`, `engines/qwen25-tts/`.
- 참고한 점: 화자 검토 UI 흐름, ASR 역전사 검증을 **선택적 표본 검사**로 두는 설계.
- 라이선스: README는 MIT를 표기하지만 LICENSE 파일이 없어 코드 재사용은 하지 않았다.

### Tapnetix/VoiceIt
- 확인 경로: `backend/backends/pytorch_backend.py` (`create_voice_clone_prompt` 결과를 ref 오디오+텍스트 해시로 캐시, `generate_voice_clone` 호출), `backend/backends/qwen_custom_voice_backend.py`.
- 참고한 점: 승인된 참조 음성의 clone prompt를 캐시해 재사용(본 프로젝트는 `voice_version` 단위 메모리 캐시).

### dudarenok-maker/Castwright (FSL – 읽기 전용)
- 확인 범위: 디렉터리 구조만(`server/src/analyzer/*` 캐퍼빌리티·동시성, `server/src/audio`, `server/src/export`, `crash-logging.ts`, `bind-host.ts`, `csrf-origin.ts`).
- 반영(아이디어 수준): 로컬 웹의 바인드 호스트 제한과 Origin 기반 CSRF 방어 필요성 → 본 프로젝트는 Compose 포트를 `127.0.0.1`로 게시하고, 상태 변경 요청에 `X-NTS-Client` 헤더 + 동일 Origin 검사를 독립 구현.
- **코드 복사·번역 이식 없음.**

## 이 명세 대비 공통 부족 사항 (모두 독립 구현함)
- ZIP 전권(분권) 문맥, 코드포인트 기준 원문 오프셋 맵, 보호 문자열 계약, S0~S9 전권 확정 게이트
- 원문 1회 분석 후 다국어 전이(AnnotationTransfer), 언어판 보존 정책
- 단계별 전체 ZIP(사용량·운영/진행/오류 로그 포함), WebVTT·문장 시간 인덱스·본문 검색→MP3 위치
- SQLite lease/heartbeat 기반 복구와 JSONL 운영 로그
