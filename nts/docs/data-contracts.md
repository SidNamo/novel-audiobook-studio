# 데이터 계약 · 스냅샷 · 마이그레이션 (§10)

## 1. 정본 원칙
- **SQLite(`data/app.db`)가 상태의 정본**이다. JSONL/TXT/manifest 파일은 해시로 연결된 산출물·내보내기 표현이며, 사람이 파일을 고쳐도 DB가 바뀐 것으로 간주하지 않는다.
- 파일 쓰기: 임시 파일 → flush/fsync → 원자적 rename → DB 트랜잭션 기록(`app/storage/files.py`, `AtomicWriter`).
- 원본 업로드 바이트는 불변(`original_upload.*`, `volumes/*/original.txt`). 디코딩본은 `decoded.txt`(UTF-8)로 별도 저장.

## 2. 위치 표준
- 원문 위치: `volume_id` + 디코딩된 원본 유니코드 문자열의 **코드포인트 `[start, end)`**. UTF-8 바이트 오프셋은 쓰지 않는다.
- S1 `segments.offset_map`: `[[out_start, out_end, src_start, src_end], ...]` — 정규화·교정으로 길이가 바뀌어도 역참조 가능(`apply_edit`, `out_to_src`).

## 3. 식별자
| ID | 형식 | 범위 |
|---|---|---|
| book | `book_xxxxxxxxxxxx` | 작품 |
| volume | `vol_…` | 권 |
| source segment | `prep_v{권:02}_{n:06}` | 작품 공통(S1~S3), 같은 분할이면 버전 간 안정 |
| chapter | `ch_v{권:02}_{n:04}` (`_0000`/`_9xxx` 가상 화) | S1 스냅샷 |
| character | `narrator`, `system`, `char_{n:03}` | 작품 공통, 모든 언어판이 같은 ID 사용 |
| edition | `ed_…` | (book, target_language) 당 1개 |
| localized segment | `loc_{source id 뒷부분}_{part}` (분할 시 `…s{k}`) | **edition_id와 함께** 식별 |
| snapshot | `{stage}_{scope}_v{n}_{rand}` | 단계 스냅샷 |

## 4. 스냅샷과 종속성
`stage_snapshots(stage, scope_type, version, status, input_snapshot_ids, input_hash, config_hash, provider, model, output_manifest_sha256, stats_json)`

- `scope_type=book`: S0~S3 / `scope_type=edition`: S4~S9 → 새 언어판 생성 시 원문 분석 작업이 재예약되지 않는다.
- status: `draft → committed`(불변) → `superseded`(새 버전 확정 시). 확정은 전권 커버리지·검토 게이트를 통과해야 한다.
- 현재 확정본 포인터: `books.s0..s3_snapshot_id`, `editions.s4..s9_snapshot_id`.
- 입력 일치 검사로 재사용/무효화:
  - S2 `{S1}` · S3 `{S1, S2}` (S2/S3 해시는 목표 언어·문체를 포함하지 않음)
  - S4 `{S1, S3, target, style, identity, model, alignment_model, prompt, glossary hash, released_protected}`
  - S5 `{S4}` (이전 S5의 수동 수정·승인은 동일 S4 텍스트일 때 승계)
  - S6 음성 키 = `{lang, model, 프로필(이름·설명·성별·연령·힌트)}` — 프로필이 바뀔 때만 새 샘플/승인 요구
  - S7 `{S5, voices}` · S8 `{S5, S7, model}` · S9 `{S8, part settings}`
- 단위 캐시 `job_units(scope_type, scope_id, stage, unit_id, input_hash, config_hash)` + 결과 파일 SHA-256 검증.
  - S2 청크 키: 구간 ID·텍스트 해시·힌트 + 직전 청크 꼬리(보수적 재분석 범위 확장)
  - S4 청크 키: 위 + 보호 범위 + **청크에 등장하는 용어집 항목만** → 용어집 수정 시 해당 청크만 재번역
  - S8 세그먼트 키: `텍스트 + voice_version + 언어 + 모델`
  - S9 파트: 내용 해시(오디오 SHA·쉼·설정)가 같으면 이전 버전 MP3를 하드링크 재사용
- 청크/파트 계획은 DB(`chunk_plans`)와 파트별 계획 JSON에 영속화되어 대용량 원고에서도 메모리가 일정하다.

## 5. 주요 테이블 (§10.3 대응)
| 명세 논리 테이블 | 구현 |
|---|---|
| books, volumes, chapters | 동일 |
| editions, edition_stage_settings | `editions` (+ `settings_json`: 분할·비트레이트·보호 해제 등 모델 이외 옵션) |
| segments, source_mappings, localized_segments, glossary_terms | `segments`(+offset_map), `protected_spans`, `preprocess_items`, `localized_segments`(+alignment JSON), `glossary_terms` |
| characters, character_aliases, source_segment_annotations, source_review_items | `characters`, `character_aliases`, `source_annotations`(S2/S3 스냅샷별), `source_overrides`(사용자 확정값 분리), `source_review_items` |
| localized_character_profiles, localized_segment_annotations, localization_review_items | `localized_profiles`, `localized_segments`(전이 주석 포함), `localization_review_items` |
| voice_candidates, voice_versions, voice_samples | 동일 + `voice_requests`(재생성 요청) |
| stage_snapshots, artifact_manifests, dependencies | `stage_snapshots`(input_snapshot_ids = 종속성), `artifacts` |
| jobs, job_units, job_leases, rate_limit_buckets | `jobs`(lease 컬럼 포함), `job_units`, `rate_limits`, `chunk_plans` |
| api_requests, usage_ledger, audio_assets, logs | `api_requests`(사용량 레저, unknown 구분), `audio_segments`, `tts_review_items`, JSONL 로그 파일 |
| audio_timings, text_search_index | `audio_parts`, `audio_timings`, `search_docs` + FTS5 `search_fts`(trigram) |
| (감사) | `review_events` — 모든 검토·승인·수정 이력 |

## 6. 대상 언어 구간 레코드 (예)
```json
{"edition_id": "ed_…", "localized_segment_id": "loc_v01_000123_0", "source_segment_ids": ["prep_v01_000123"],
 "alignment": {"relation": "1:1", "part_index": 0, "part_count": 1,
               "source_spans": [{"segment_id": "prep_v01_000123", "volume_id": "vol_…", "start": 10240, "end": 10275}]},
 "sequence": 12300, "language": "ko", "localized_text": "…", "speaker_id": "char_001", "kind": "dialogue",
 "emotion": "angry", "delivery": "normal", "spoken": true, "preserved_spans": ["asdfi3n312rfsda"],
 "risk_flags": [], "review_status": "auto", "manual_override": false}
```
`sequence`는 100 간격으로 부여해 S5에서 1:N 분할 시 전체 재번호 없이 삽입한다.

## 7. 마이그레이션
- `app/storage/db.py`의 `MIGRATIONS` 목록(버전, 이름, SQL)을 순서대로 적용하고 `schema_migrations`에 기록한다.
- 기존 DB를 올릴 때는 적용 전에 **SQLite 온라인 백업**을 `data/backups/pre_migrate_v{현재}_*.db`로 만든다. 각 마이그레이션은 하나의 트랜잭션이며 실패 시 롤백된다.
- 현재 버전: v1(초기 스키마), v2(`chunk_plans`).
- 수동 실행: `python -m app.admin migrate` · 백업/복원: `backup`, `restore FILE` · 점검: `check`
