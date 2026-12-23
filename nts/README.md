# AI 소설 오디오북 제작 웹 서비스

여러 언어의 소설 TXT(또는 여러 권 TXT를 담은 ZIP)를 올리면 **원문을 전처리하고, 원문 언어로 화자·감정을 한 번 분석·검토해 확정한 뒤**, 사용자가 고른 **목표 언어 하나**로 번역(필요할 때만)하고, 캐릭터별 목소리를 확정해 **서술·제목·대사·생각·시스템 문구·효과음 등 모든 낭독 텍스트**를 MP3 오디오북(+파트별 WebVTT 본문)으로 만드는 단일 사용자 로컬 웹 서비스입니다.

- 선행 오픈소스 검토: [`docs/upstream-review.md`](docs/upstream-review.md)
- 데이터 계약·스냅샷·마이그레이션: [`docs/data-contracts.md`](docs/data-contracts.md)

> **검증 범위 안내** — 자동 테스트(모의 Groq·모의 Qwen3-TTS + 실제 FFmpeg/SQLite)와 CPU Docker Compose 스택은 이 저장소에서 실행·검증했습니다. **실제 Groq API 호출과 실제 GPU에서의 Qwen3-TTS 음성 생성은 이 개발 환경에 키·GPU가 없어 검증하지 못했습니다.** 처음 설치할 때 아래 "실환경 스모크 테스트"를 꼭 실행하세요.

## 1. 구성

| 단계 | 내용 | 엔진 |
|---|---|---|
| S0 | TXT/ZIP 가져오기, ZIP 안전검사, 문자 인코딩·원문 언어 자동 감지, 권 순서 확정 | 로컬 |
| S1 | 전권 전처리(보수적 규칙 + 선택적 Groq 보정 *제안*), 원문 오프셋 맵, 보호 문자열 | 규칙 / Groq |
| S2 | 원문 언어 그대로 전권 화자·유형·감정 분석 (본문 재출력 없이 ID별 메타데이터만) | Groq |
| S3 | 원문 화자 검토·확정 (모든 목표 언어가 공유) | 사용자 |
| S4 | 번역 + 원문 분석 결과 전이(AnnotationTransfer). 같은 언어면 identity(API 0회) | Groq |
| S5 | 번역·전이 검토 (`translation_completed`) | 사용자 |
| S6 | 캐릭터별 VoiceDesign 샘플(기준 1 + 시험 2) | Qwen3-TTS VoiceDesign |
| S7 | **저장/일괄 승인** 버튼 하나로 음성 확정 | 사용자 |
| S8 | 모든 낭독 구간 TTS (승인 음성 VoiceClone) | Qwen3-TTS Base |
| S9 | 완전한 발화 경계 MP3 분할 + 파트별 WebVTT·timings + 검색 인덱스 | FFmpeg |

이 폴더(`nts/`)가 서버입니다. 모든 `docker compose` 명령은 이 폴더에서 실행하고, `.env`와 `data/`도 이 폴더에 둡니다(저장소 최상위 `README.md` 참고). TTS 워커는 옆 폴더 [`../nts-worker`](../nts-worker/README.md)입니다.

서비스 구성(Docker Compose):

- `api` — FastAPI 웹 API + 웹 UI (`.env`의 `WEB_PORT`, 기본 8000. 호스트의 모든 네트워크 인터페이스에 게시 → 같은 네트워크의 다른 PC에서 접속 가능. 컨테이너 내부는 항상 8000)
- `worker` — S0~S5, S9 처리 (CPU). `TTS_BACKEND=remote`이면 S6/S8 작업을 nts-worker에게 나눠 주고 결과를 모읍니다
- TTS(S6, S8) — `.env`의 `TTS_BACKEND`로 고릅니다.
  - **`remote`(권장)** — [`nts-worker`](../nts-worker/README.md)가 합성합니다. GPU PC·이 서버·여러 대 어디서든 실행, 워커 `.env`의 `WORKER_DEVICE=auto|gpu|cpu`(auto = 남은 VRAM/RAM을 보고 더 빠른 장치). 워커가 꺼지면 그 문장은 다른 워커나 다시 켜진 같은 워커가 이어서 처리합니다. 서버에는 TTS 컨테이너가 필요 없습니다(`COMPOSE_PROFILES=` 비움)
  - `local` — 이 서버의 TTS 컨테이너가 합성(예전 방식). `.env`의 `COMPOSE_PROFILES`로 하나를 고릅니다.
  - `gpu-worker` (profile `gpu`) — NVIDIA GPU. amd64와 ARM64 서버 GPU 모두 지원(멀티 아키텍처 이미지)
  - `tts-cpu-worker` (profile `tts-cpu`, **기본값**) — GPU·NVIDIA 런타임이 없는 amd64/ARM64 호스트. 동작하지만 매우 느림
- 모든 데이터는 `./data:/data` 하나의 바인드 마운트에 저장(SQLite, 업로드, 산출물, 모델 캐시, 로그, 백업).

## 2. 요구 사항

- Docker Engine 24+ / Docker Compose v2.24+ (`env_file.required` 문법 사용)
- 텍스트 단계: Groq API 키 (<https://console.groq.com>)
- 음성 단계(S6/S8): 다음 중 하나
  - **GPU(권장)**: NVIDIA GPU + 드라이버 + NVIDIA Container Toolkit. 기본 CUDA 12.8 빌드는 최신 드라이버(570+)가 필요하며, amd64에서 드라이버가 오래되었으면 `.env`의 `TORCH_INDEX_URL_GPU`를 `https://download.pytorch.org/whl/cu126`으로 바꿉니다. 1.7B 체크포인트 bf16 기준 VRAM **약 8GB 이상 권장**(추정치, 실측 미검증)
  - **CPU**: 별도 장치 불필요(amd64/ARM64). float32로 실행하므로 모델 메모리가 큽니다(가중치+1GB 추정: 1.7B 약 7.5GB, 0.6B 약 3.3GB) – **CPU에서는 `QWEN_TTS_MODEL=Qwen/Qwen3-TTS-12Hz-0.6B-Base` 권장**(S6 기준 음성과 호환, 목소리 재승인 불필요). 속도는 추정하지 않고 설정·S8 화면에 이 서버에서 잰 RTF로 표시합니다
  - Jetson(L4T) 계열은 CUDA 휠 구성이 달라 이 이미지로는 GPU를 쓰지 못합니다(`tts-cpu` 사용)
  - 모델 다운로드 용량: 체크포인트당 수 GB (`./data/models/hf`에 캐시)
- 디스크: 원고 크기 + 음성(16-bit WAV 중간본, 1시간 낭독 ≈ 170MB @24kHz mono) + MP3. 부족하면 작업이 `waiting_storage`로 멈추고 기존 결과는 지우지 않습니다.

## 3. 빠른 시작

```bash
cp .env.example .env
```

`.env`에서 TTS를 어디서 돌릴지 고릅니다. 텍스트 AI(키·모델·단계별 순서)는 `.env`가 아니라 처음 띄운 뒤 설정 화면 '공급자 연결'에서 등록합니다(아래 4장 – 새 설치는 연결 0개로 시작하고, 그 전까지 텍스트 AI 단계는 '연결 없음'으로 기다립니다).

| 호스트 | `.env` 설정 |
|---|---|
| **nts-worker 사용(권장)** – GPU PC, 이 서버, 여러 대 | `TTS_BACKEND=remote`, `WORKER_TOKEN=<openssl rand -hex 24>`, `COMPOSE_PROFILES=` → 워커 쪽은 [`../nts-worker/README.md`](../nts-worker/README.md) |
| NVIDIA GPU + NVIDIA Container Toolkit 설치됨 (`docker run --rm --gpus all ubuntu nvidia-smi` 성공) | `COMPOSE_PROFILES=gpu` |
| GPU 없음 / NVIDIA 런타임 없음 / ARM64 서버·VM | `COMPOSE_PROFILES=tts-cpu` (기본값) |
| 번역 TXT까지만 필요 | `COMPOSE_PROFILES=` (S6/S8은 `waiting_resource`로 대기) |

`could not select device driver "nvidia"` 오류는 Docker에 NVIDIA 런타임이 없다는 뜻입니다. NVIDIA Container Toolkit을 설치하거나 `tts-cpu`를 쓰세요.

```bash
docker compose up -d --build
```

```bash
docker compose ps
```

브라우저에서 `http://<서버 IP>:<WEB_PORT>`(기본 8000)를 엽니다. 다른 PC에서 안 열리면 서버 방화벽에서 해당 TCP 포트를 허용하세요. 로그는 다음으로 봅니다.

```bash
docker compose logs -f
```

중지:

```bash
docker compose down
```

`.env`의 키나 모델을 바꾼 뒤에는 `restart`가 아니라 **컨테이너 재생성**이 필요합니다.

```bash
docker compose up -d --force-recreate
```

## 4. 모델 설정

### 텍스트 AI 공급자 연결 · 모델 관리 · 단계별 경로 (TASK-091 · TASK-092)
텍스트 AI는 설정 화면(`#/settings`) 맨 위 세 카드에서만 등록합니다(opencode의 provider connect 방식). **연결·모델·경로의 원본은 DB 하나**이고, `.env`의 `GROQ_*`·`CF_*`·`CLOUDFLARE_*`·`NVIDIA_*`·`*_PROVIDER` 줄은 읽지 않습니다(TASK-092, 사용자 결정 2026-12-23).

- **공급자 연결**: [+ 연결 추가]
  - 종류: `nvidia` / `groq` / `cloudflare` / `openai`(OpenAI 호환 – OpenRouter 같이 base URL만 넣으면 되는 곳)
  - 표시 이름, API 키(Cloudflare는 계정 ID도), base URL(비우면 종류 기본값)
  - 한도: 분당 요청, 분당 토큰, 일일 요청(24시간), 요청당 토큰, 분당 한도 대기 상한 – 비우면 종류 기본값
  - 켜서 시작할지
- **같은 종류를 여러 개** 등록할 수 있습니다(예: NVIDIA 계정 A·B). 사용량·한도·과부하·켜기/끄기는 **연결마다 따로** 셉니다. 계정 A가 한도에 걸리면 경로의 다음 항목(계정 B)으로 넘어갑니다.
- 연결마다 할 수 있는 일: [연결 확인](모델 목록 조회, 목록을 못 주는 곳은 짧은 호출 1회), [수정], [삭제], 켜기/끄기 스위치. 켜기/끄기는 워커 화면 스위치와 같은 스위치입니다.
  - [수정]에서 키는 바꿀 때만 새 값을 넣습니다. 저장된 키를 다시 볼 수는 없습니다.
  - [삭제]하면 그 연결과 모델이 지워지고, 그 연결을 쓰던 경로 항목이 빠집니다(사용량 기록은 남음). 같은 ID로 다시 추가하면 사용량 기록이 이어집니다.
- **모델 관리**: 연결을 고르고 [모델 목록 받기]의 목록에서 고르거나 모델 ID를 직접 입력해 등록합니다.
  - 모델별 설정: 최대 출력 토큰, 추론(thinking) auto/off, 추론 강도, 추론 예비 토큰, 시간 초과, JSON 모드, Cloudflare API 방식. 비우면 연결(종류) 기본값을 따릅니다.
  - [시험 호출]로 확인합니다.
- **단계별 경로**: S1 보정·S2 분석·S4 번역·S4 정렬마다 `(연결, 모델)` 순서 목록을 ▲▼✕로 정하고 [경로 저장]합니다.
  - [+ 항목] → 연결을 고르면 그 연결에 **등록된 모델만** 버튼으로 나옵니다(이미 경로에 있는 모델은 흐리게 '(이미 있음)'). 모델이 없는 연결은 '모델 관리에서 등록' 링크가 나옵니다. 추가한 항목은 바로 목록에 '새 항목 – 저장 전'으로 보이고, 저장하지 않은 단계에는 '저장하지 않은 변경' 표시와 [변경 취소]가 있습니다.
  - 저장하면 '공급자 연결'의 '사용:' 줄·설정 경고·워커 화면이 새로고침 없이 같은 값으로 바뀝니다. 화면에는 출처(.env/DB) 표시가 없습니다(원본은 DB 하나).
  - **경로가 빈 단계는 '연결 없음'**으로 기다립니다(`waiting_resource`, 실패·정지 아님). 경로를 저장하면 기다리던 작업이 바로 이어 갑니다. S1 보정·S4 정렬은 비워 두면 그 보조 호출을 하지 않습니다(예전 모델 칸을 비운 것과 같음).
  - 항목이 '사용 불가'(404)·'혼잡'이면 그 줄에서 [사용 불가 표시 지우기]·[혼잡 상태 지우기]를 누를 수 있습니다. 카드 아래 '같은 업체 예비 모델 사용' 체크(TASK-080)가 있습니다.
  - 호출마다 위에서부터 켜져 있고, 한도·혼잡(503)·'사용 불가' 모델·워커 없음에 막히지 않은 첫 항목으로 보냅니다(유료로 넘어가지 않음).
  - 같은 연결의 두 번째 이후 모델은 그 연결의 **예비 모델**입니다(아래 TASK-080 '같은 업체 예비 모델' 규칙). 저장하면 같은 연결의 항목은 처음 나온 자리로 모입니다.
  - 과부하 고정 간격 재시도, 일시 오류 무제한 재시도, 같은 청크 타임아웃 3번이면 분할, 분당 한도 제자리 대기는 예전 그대로입니다.
  - 바꾼 경로는 다음 호출부터 적용되고, 끝난 단계를 '다시 진행 필요'로 바꾸지 않습니다.
- **키 보관**: 키는 `data/` 아래 DB에 **암호화**해 저장합니다(Fernet).
  - 암호화 열쇠: `.env`의 `NTS_SECRET_KEY`. 없으면 `data/secret.key`를 자동 생성합니다(권한 600).
  - 화면·API 응답·로그·알림에는 앞뒤 4글자 마스킹(`nvap…ab12`)만 나옵니다. 키를 읽는 API는 없습니다.
  - **`data/secret.key`(또는 `NTS_SECRET_KEY`)를 잃으면 저장된 키를 풀 수 없습니다.** 그 연결은 '키 다시 입력 필요'로 표시되고, 다음 연결로 넘어갑니다(앱은 멈추지 않음). [수정]에서 키를 다시 넣으면 됩니다.
  - 백업할 때 `data/` 전체(특히 `data/secret.key`)를 함께 보관하세요.
- **새 설치**: 연결 0개로 시작합니다. '공급자 연결'에서 [+ 연결 추가] → '모델 관리'에서 모델 등록 → '단계별 경로'에서 단계마다 (연결, 모델)을 넣고 [경로 저장]. 그 전까지 텍스트 AI 단계는 '연결 없음'으로 기다리고, 설정 화면 위·대시보드에 그렇게 표시됩니다.
- **TASK-091 때 `.env`에서 가져온 설치**(app_state `text_connections_imported`가 있는 DB): 그대로 동작합니다. 연결 ID(`groq`·`cloudflare`·`nvidia`), DB에 암호화된 키, 가져온 한도·모델·경로·스위치가 그대로 쓰이고 사용량 기록·캐시가 이어집니다. 가져오기는 다시 실행되지 않습니다(코드에서 제거).
- 연결이 정하지 않은 값(한도·base URL·JSON 모드 등)은 **종류 기본값**(코드 내장 – 예전 `.env` 기본값과 같음: NVIDIA 분당 35·하루 9000·요청당 32000 토큰·추론 예비 8000, Groq 요청당 7000 토큰·추론 강도 low, Cloudflare 요청당 12000 토큰)입니다. 바꾸려면 [수정]에서 그 칸을 넣습니다.
- **TASK-092에서 없어진 것**: [.env에서 다시 가져오기](`POST /api/text-ai/connections/reimport`), ".env에 텍스트 AI 키가 아직 있습니다" 안내, 삭제한 `.env` 연결 [되살리기], 키 출처 '.env에만 있음', 경로의 [.env 순서로 되돌리기](`DELETE /api/text-ai/routes/{단계}`), 첫 시작 자동 가져오기, 설정 화면 아래의 예전 종류별 카드(Groq·Cloudflare·NVIDIA, `.env` 변수 이름 표시)와 '업체별 모델' 표, `WORKERS_DISABLED`의 텍스트 업체 이름(`groq`·`llm:…` – 이제 무시, TTS 워커 이름은 그대로).
- `ALIBABA_API_KEY`·`WORKER_TOKEN`·TTS 설정은 그대로 `.env`에서 읽습니다. `CF_NEURON_PRICES`(Cloudflare neurons 단가표, 추정용)와 공통 재시도 설정(`TEXT_AI_OVERLOAD_RETRY_S`·`TEXT_TRANSIENT_*`·`TEXT_TIMEOUT_SPLIT_AFTER`·`TEXT_MODEL_FALLBACK*` 등)도 `.env`에 남습니다.

TTS 모델은 `.env`에서 정합니다:

| 변수 | 사용처 |
|---|---|
| `QWEN_VOICE_DESIGN_MODEL` | S6 (예: `Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign`) |
| `QWEN_TTS_MODEL` | S8 (예: `Qwen/Qwen3-TTS-12Hz-1.7B-Base`) |
| `QWEN_EXTRA_LANGUAGE_TAGS` | 지역/문자 변형을 **직접 검증한 경우에만** 매핑 (예: `pt-BR=portuguese`) |

- 키가 없는 연결은 건너뛰고, 그 연결만 있는 단계는 `waiting_credential`(API 키 필요)로 기다립니다. 화면에서 키를 넣으면 기다리던 작업이 바로 이어 갑니다.
- 연결·모델을 바꿔도 이미 끝난 단계는 '다시 진행 필요'로 바뀌지 않습니다(TASK-079) – 새 모델로 다시 만들려면 그 단계의 [다시 진행].
- 모델 ID는 연결의 [연결 확인]·[모델 목록 받기]와 [시험 호출]로 실제 제공되는지 확인하세요.
- Qwen 체크포인트는 GPU 워커가 처음 로드할 때 `tts_model_type`(VoiceDesign/Base)과 `get_supported_languages()`를 확인합니다. VoiceDesign용 변수에 Base 체크포인트를 넣는 등 호환되지 않으면 명확한 오류로 멈춥니다.

### Groq 무료 한도로 쓸 때

- 텍스트 단계(S1 보정 제안·S2 분석·S4 번역/정렬, S5 재번역)만 Groq를 씁니다. **음성(S6/S8)은 Groq를 쓰지 않고 로컬 Qwen3-TTS**로 만듭니다. Groq의 TTS 모델(Orpheus)은 영어·아랍어만 지원하고 하루 100건·3.6K 토큰 한도라 한국어 오디오북 제작에 쓸 수 없습니다.
- Groq 한도는 **모델별**입니다. 예: `openai/gpt-oss-120b` 무료 한도는 분당 30회·하루 1K회·분당 8K 토큰·하루 200K 토큰입니다. 단계별 경로에서 단계마다 다른 모델을 넣으면 모델별 하루 한도가 따로 적용됩니다.
- 요청 1건(입력 + 응답 예약분)이 모델의 분당 토큰(TPM)을 넘으면 Groq가 413으로 거절합니다. Groq 연결의 기본 '요청당 최대 토큰' 7000과 작은 청크 크기(`ANALYSIS_CHUNK_CHARS=2500`, `TRANSLATION_CHUNK_CHARS=1500`)로 이를 피하고, 그래도 413이 나면 청크를 자동으로 반씩 나눠 다시 보냅니다.
- 하루 토큰 한도를 다 쓰면 작업은 실패하지 않고 `waiting_quota`로 멈췄다가 Groq가 알려 준 리셋 시각에 이어서 진행합니다. 긴 소설은 며칠에 나눠 처리될 수 있습니다(정확한 소요량은 원고·모델에 따라 다르며 `토큰·사용량` 화면에서 확인).
- `gpt-oss` 모델은 추론 토큰도 하루 한도에 포함되므로 Groq 연결의 기본 '추론 강도'는 low입니다(연결·모델 설정에서 바꿈).

### 사용 가능한 모델 (요약 – 자세한 내용은 `.env.example` 주석)

| 업체 | 모델 | 이 앱에서 |
|---|---|---|
| Groq | `openai/gpt-oss-120b` (무료 30요청/분·1K/일·8K토큰/분·200K/일, 2026-11-25 계정 화면 기준) | 권장·기본값 |
| Groq | `openai/gpt-oss-20b` (같은 한도) | 권장(가벼움) |
| Groq | `qwen/qwen3.8-27b` | 미검증 – 추론 출력이 JSON을 깨뜨릴 수 있어 짧게 시험 후 사용 |
| Groq | `allam-2-7b` | 비권장(아랍어·영어 중심 소형) |
| Groq | `meta-llama/llama-prompt-guard-2-22m/86m`, `openai/gpt-oss-safeguard-20b` | 사용 불가(판정 전용 분류 모델·한도 부족) |
| Cloudflare | `@cf/openai/gpt-oss-120b`, `@cf/openai/gpt-oss-20b` (컨텍스트 128K) | 권장. JSON 모드 지원 목록에 없어 프롬프트 지시로 JSON 처리 |
| 로컬 Qwen3-TTS (S6) | `Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign` | VoiceDesign 유형만 |
| 로컬 Qwen3-TTS (S8) | `Qwen/Qwen3-TTS-12Hz-1.7B-Base`(기본) / `-0.6B-Base`(가벼움, 품질 미검증) | Base 유형만, CustomVoice 불가 |

Groq 한도는 모델별이고 계정·시기마다 바뀝니다(console.groq.com → Settings → Limits). Qwen3-TTS 공식 지원 언어는 zh en ja ko de fr ru pt es it 10개입니다.

### NVIDIA(build.nvidia.com) 무료 API · 경로 순서 · 워커 켜고 끄기 (TASK-079)
- **NVIDIA**: build.nvidia.com 로그인 → 모델 페이지 → "Get API Key"(`nvapi-…`)를 설정 화면 '공급자 연결'에서 NVIDIA 연결의 키로 넣습니다. OpenAI 호환(`https://integrate.api.nvidia.com/v1`). 무료(체험) 한도는 분당 약 40회·하루 약 10,000회/계정(모델·혼잡에 따라 다름)이라 NVIDIA 연결의 기본값은 분당 35회·하루 9000회(최근 24시간, 연결 단위)입니다. 남은 무료량은 NVIDIA가 알려 주지 않아 사용량 화면에 '앱 기준 추정'으로 나옵니다. 약관상 개발·시험용이고 입력·출력이 기록될 수 있습니다. 추론 모델의 `<think>…</think>`는 지우고, JSON 모드(`response_format`)를 거부하는 모델은 그 항목 없이 1회 다시 보냅니다.
- **경로 순서**: 단계별 경로에 (NVIDIA, 모델) → (Cloudflare, 모델) → (Groq, 모델)처럼 넣으면 호출마다 위에서부터 켜져 있고·워커가 있고(`LLM_WORKERS=on`)·한도에 막히지 않고·모델이 '사용 불가'가 아닌 첫 항목으로 보냅니다. 모두 안 되면 이유를 표시하고 기다립니다(경로에 없는 연결·유료로 넘어가지 않음).
- **모델 바꾸기**: '모델 관리'에서 등록하고(목록은 [모델 목록 받기] 결과) '단계별 경로'에서 고른 뒤 [경로 저장]·[시험 호출](짧은 요청 1회, 한도에 포함)합니다. DB에 저장되고 **다음 호출부터** 적용됩니다(재시작 불필요). 호출 중 404(무료 목록에서 빠짐)가 나면 그 모델을 '사용 불가'로 표시하고 다음 업체로 넘깁니다.
- **끝난 단계는 stale로 바뀌지 않음**: 업체·모델이 바뀌어도 이미 끝난 단계는 그대로이고(정보로만 표시), 진행 중인 단계(S2 등)는 끝난 청크를 유지하고 남은 청크만 새 업체로 보냅니다(청크별로 어느 업체·모델이 만들었는지 S2/S4 화면에 표시). 새 모델로 다시 만들려면 그 단계에서 [다시 진행]을 누르세요. (TASK-063의 '설정 변경됨 – 다시 진행 필요' 표시는 없어졌습니다.)
- **워커 켜고 끄기**: 워커 화면(`#/workers`)의 '워커 사용 켜기/끄기'와 각 카드의 [● 사용 중 / ○ 쉬는 중] 스위치로 텍스트 AI 연결(연결마다), Alibaba 클라우드 TTS, nts-worker(워커 ID별)를 즉시 끄고 켭니다(DB 저장, 재시작 후 유지, 컨테이너 재시작 불필요). 끈 워커는 연결은 유지하고 하던 작업만 끝낸 뒤 새 작업을 받지 않으며, 대기열은 켜진 다른 워커로 갑니다. 모두 꺼지면 작업은 '켜진 워커 없음'으로 기다립니다. TTS 워커의 처음 값은 `.env`의 `WORKERS_DISABLED=alibaba` 같은 한 줄(기본 비어 있음 = 모두 켜짐)이고 화면 스위치가 우선합니다. 텍스트 AI 연결은 화면 스위치만 씁니다(처음엔 켜짐 – `WORKERS_DISABLED`의 텍스트 업체 이름은 TASK-092부터 무시).
- `LLM_WORKERS=on`이면 compose 서비스 `worker-llm`(프로필 `llm`)이 연결마다 스레드를 띄웁니다(아래 '텍스트 AI 독립 워커').

### 업체 과부하(503) 대응 · 같은 업체 예비 모델 · 추론 모델 응답 (TASK-080)
- **과부하(503/529 "Overloaded")**: 무료 엔드포인트 쪽 대기열이 가득 차서(예: `queue max_wait_ms limit reached (current=15001, limit=15000)`, `Service temporarily overloaded`) 거절된 것이라 **우리 쪽 요청 제한 시간(연결·모델의 '시간 초과')을 늘려도 소용없습니다**. 앱은 이를 일반 일시 오류와 구분해(`provider_overloaded`) **횟수 제한 없이 같은 간격으로 계속 다시 보냅니다**(기본 `TEXT_AI_OVERLOAD_RETRY_S=5`초, 응답에 Retry-After가 있으면 그 값 – 간격을 늘리지 않음). 작업 실패 횟수에 세지 않아 실패·정지로 넘어가지 않고, 작업은 '실행 중'인 채 같은 호출 안에서 다시 보냅니다(끝난 청크·저장된 답 그대로, [일시정지]는 대기 중에도 바로 적용). 연결의 분당 요청 한도 페이싱은 지키며 과부하 거절도 분당 계산에 들어가고, 연결의 일일 요청 한도 계산에서는 빼서 '과부하 거절'로 따로 셉니다(NVIDIA가 세는지는 모름). 연속 과부하가 60분을 넘으면 알림 1번 후 계속 시도합니다. 작업 현황·S2 진행 줄에 "NVIDIA 혼잡(kimi-k3.1-pro) – 5초 뒤 다시 시도(연속 37번째, 12분째)", 워커 화면 텍스트 AI 카드에 '혼잡(503)', 사용량 화면에 모델별 과부하 횟수. Groq·Cloudflare의 503/529·"overloaded" 응답도 같습니다.
- **일시 오류(네트워크 오류·응답 시간 초과(ReadTimeout)·408·5xx)** (TASK-084): 예전엔 6번째에 작업이 '오류(failed)'로 멈췄지만, 이제 텍스트 AI 단계(S1·S2·S4·S2P 등)는 **횟수 제한 없이 같은 간격으로 계속 다시 보냅니다**(오류가 주는 간격 – 네트워크·408 15초, 5xx 30초; `TEXT_TRANSIENT_RETRY_S`로 고정 가능, 간격이 늘지 않음). 작업은 '실행 중'인 채 같은 호출을 다시 보내고 [일시정지]는 대기 중에도 바로 적용됩니다. 같은 청크가 응답 시간 초과로 연속 3번(`TEXT_TIMEOUT_SPLIT_AFTER`) 실패하면 그 청크를 반으로 나눠 짧은 답을 요청합니다(한 구간까지). 60분(`TEXT_TRANSIENT_NOTIFY_AFTER_S`) 넘게 이어지면 알림 1번 후 계속. 작업 현황 줄: "일시 오류(NVIDIA 응답 시간 초과) – 다시 시도(연속 7번째, 23분째)". 키 오류(401)·모델 없음(404)·응답 형식 오류·프로그램 오류(3번 뒤 멈춤)·TTS 단계는 예전 규칙 그대로입니다. 이미 일시 오류로 멈춘 작업은 [▶ 진행]을 누르면 마지막 체크포인트부터 이어 갑니다.
- **같은 업체 예비 모델(기본 꺼짐)**: 단계별 경로에 같은 연결의 모델을 둘 이상(예: NVIDIA `moonshotai/kimi-k3.1-pro` 다음에 NVIDIA `z-ai/glm-5.3-flash`) 넣고 경로 카드 아래 '같은 업체 예비 모델 사용'을 켜면, 첫 모델이 연속 3번 과부하일 때 15분 동안 다음 모델로 보내고 그 뒤 첫 모델을 다시 시도합니다. 청크별 제작 모델(made_by)에 남습니다. 모델이 섞이면 청크마다 판단 경향이 다를 수 있습니다.
- **추론 모델 응답**: 200 응답이 JSON 형식에서 벗어나면 앞뒤 설명문·코드 블록·`<think>`/`<reasoning>` 태그를 걷어 내고 JSON을 찾고, `content`가 비고 `reasoning_content`에만 JSON이 있으면 거기서 찾고, 분석 답의 최상위가 목록이면 annotations로 봅니다(ID는 항상 청크와 대조). 그래도 안 되면 기존 재요청 1회 때 '형식을 지켜 달라'는 짧은 문장을 붙이고, 같은 요청이 두 번 다 형식 오류면 청크를 반으로 나눠 다시 요청합니다(무한 반복 없음). 추론에 출력 예산을 다 써서 `content` 없이 `finish_reason: length`로 오면 잘린 답으로 보고 나눠서 요청합니다(TASK-061 규칙). NVIDIA는 답 외에 추론용 '추론 예비 토큰'(기본 8000)을 더 요청하고(연결의 '요청당 최대 토큰' 기본 32000 – 넘으면 입력을 더 작게 나눔), 모델 설정 '추론(thinking)'이 off면 `chat_template_kwargs`로 추론 끄기를 요청합니다(모델별 지원 미확인, 거부하면 그 항목 없이 1회 다시). 이 값들은 '공급자 연결'·'모델 관리'에서 바꿉니다.
- 설정 키(모두 선택): `TEXT_AI_OVERLOAD_RETRY_S=5`, `TEXT_OVERLOAD_NOTIFY_AFTER_S=3600`, `TEXT_OVERLOAD_INPLACE_MAX_S=0`(0 = 제자리에서 제한 없이 재시도, 양수면 그 시간 뒤 작업 대기로 넘김), `TEXT_MODEL_FALLBACK=false`(시작값, 설정 화면 체크가 우선), `TEXT_MODEL_FALLBACK_AFTER=3`, `TEXT_MODEL_FALLBACK_COOLDOWN_S=900`.

### Cloudflare Workers AI로 쓸 때

- **API 토큰**: Cloudflare 대시보드 → My Profile → API Tokens → Create Token → Custom token, 권한 **Account · Workers AI · Read**(필요하면 Edit), 대상 계정 1개. **계정 ID**는 대시보드 계정 홈 오른쪽 "Account ID". 둘 다 설정 화면 '공급자 연결'의 Cloudflare 연결에 넣습니다(재시작 불필요).
- **엔드포인트**: OpenAI 호환 `https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1/…`. 연결·모델 설정 'API 방식'이 auto(기본)면 gpt-oss 모델은 Responses API(`/responses`, `reasoning.effort`로 추론량 지정 – Cloudflare 문서상 gpt-oss는 추론을 끌 수 없음), 그 밖의 모델은 Chat Completions(`/chat/completions`, `response_format: json_object`)를 씁니다. 모델이 선택 항목(JSON 모드·reasoning)을 거부하면 그 항목 없이 1회 다시 보내고 프롬프트의 JSON 지시와 관대한 JSON 추출로 처리합니다.
- **한도·비용**: 무료 할당은 하루 **10,000 neurons**(00:00 UTC 기준)이고, Workers Paid는 초과분을 $0.011/1,000 neurons로 과금합니다. gpt-oss-120b는 입력 1M 토큰당 31,818·출력 1M 토큰당 68,182 neurons(gpt-oss-20b 18,182·27,273) – 2026-11-25 Cloudflare 가격표 기준. 예: 입력 4,500 + 출력 2,500 토큰짜리 S2 요청 1건은 120b 약 310 neurons, 20b 약 150 neurons(추정)이라 **무료 할당만으로는 하루 S2 요청 약 30건(120b)/65건(20b)** 정도입니다. 분당 제한은 텍스트 생성 기본 300요청이라 Groq 무료(분당 8K 토큰)처럼 1분씩 기다리지는 않습니다.
- 무료 할당을 다 쓰면 Cloudflare가 429(코드 3036)를 돌려주고 작업은 `waiting_quota`("Cloudflare 일일 무료 할당 소진")로 멈췄다가 다음 00:00 UTC 뒤 자동으로 이어집니다. 유료 계정에서 과금을 막으려면 Cloudflare 연결의 '일일 neuron 예산'을 걸어 두면, 예산을 넘기기 전에 같은 방식으로 멈춥니다.
- `토큰·사용량` 화면과 단계별 ZIP의 `usage.csv/json`은 공급자별로 나뉘고, Cloudflare 요청에는 neurons **추정치**(`neurons_est`, 단가표 `CF_NEURON_PRICES` 기준)가 함께 나옵니다. 응답에 usage가 없으면 토큰·neurons 모두 `unknown`으로 기록합니다(0으로 꾸미지 않음). 실제 과금은 Cloudflare 대시보드가 기준입니다.
- 실제 Cloudflare 계정으로는 이 개발 환경에서 검증하지 못했습니다(아래 스모크 테스트 3단계 참고).

### 클라우드 TTS: Alibaba Cloud Model Studio (nts-worker와 함께)

nts-worker(회사·집 PC CPU)는 느리므로(RTF 7~8) S6/S8을 Alibaba Cloud(싱가포르)가 같이 처리하게 할 수 있습니다. 서버 `worker` 컨테이너 안에서 'Alibaba Cloud (클라우드)' 워커가 돌며 nts-worker와 **같은 TTS 대기열**을 나눠 가져갑니다(같은 문장을 두 번 합성하지 않고, 한쪽이 죽으면 lease가 끝난 뒤 다른 쪽이 이어 받음). 흐름은 그대로입니다: S6에서 캐릭터 설명(나이·성별·성격·어투)으로 목소리 샘플 → 승인 → 승인한 샘플 WAV가 S8의 기준 음성. 쓰는 Alibaba 모델은 **`voice-enrollment`(목소리 등록) + `qwen-audio-3.1-tts-plus`(합성)** 두 가지뿐입니다.

- **S8 (클라우드가 받은 경우)**: 승인한 기준 음성을 `voice-enrollment`로 **한 번** 등록(참조 음성 sha256별로 DB `cloud_voices`에 캐시, 준비 상태 DEPLOYING→OK를 기다림)하고 그 목소리로 `qwen-audio-3.1-tts-plus` WebSocket 합성. 워커는 기존대로 같은 기준 음성으로 VoiceClone하므로 엔진이 섞여도 같은 기준에서 나온 목소리입니다(다른 모델이라 음색이 완전히 같지는 않음). 클라우드가 거부한 참조 음성(길이·형식 – 문서 권장 10~20초)의 문장은 워커에게 남깁니다.
- **S6**: 싱가포르 지역에는 목소리 설계(설명→목소리)가 없어서 기본 `ALIBABA_S6=auto`: 연결된 nts-worker가 있으면 **워커**(로컬 VoiceDesign), 워커가 `REMOTE_NO_WORKER_WAIT_S`(60초) 동안 없으면 **클라우드**가 캐릭터 성별에 맞는 시스템 목소리(기본 여 `longanhuan_v3.1`, 남 `xunanchuan_v3.1`)에 기존 설계 지시문(나이·성격·어투)을 `instruction`으로 넣어 샘플을 만듭니다. 어느 엔진·어느 시스템 목소리로 만들었는지 캐릭터/목소리 화면 후보 줄에 표시합니다. `worker`·`cloud`로 고정할 수 있습니다.
- **설정 방법**
  1. Alibaba Cloud 국제 사이트(alibabacloud.com)에서 가입 – 국가/지역 **대한민국**, 결제 수단 등록.
  2. 콘솔 → **Model Studio** → 지역을 **Singapore(싱가포르, 국제)**로 바꾸고 서비스 활성화(약관 동의). 베이징 지역 키는 동작하지 않습니다.
  3. Model Studio → **API Key** → 키 만들기(sk-…) → `nts/.env`에 **세 줄만**:
     ```
     ALIBABA_TTS_ENABLED=true
     ALIBABA_TTS_MODE=both         # both | fallback | only
     ALIBABA_API_KEY=sk-...        # DASHSCOPE_API_KEY 이름도 됨
     ```
     나머지 `ALIBABA_*`(엔드포인트·모델·동시 요청 수·한도·단가)는 적지 않아도 기본값으로 동작합니다(`.env.example` 6-1절 참고). 키 없이 켜 두면 오류로 멈추지 않고 클라우드만 쉬며 대시보드·설정 화면에 'Alibaba API 키가 비어 있음'이 나옵니다. nts-worker를 계속 같이 쓰려면 `TTS_BACKEND=remote`·`WORKER_TOKEN`은 그대로.
  4. `docker compose up -d --force-recreate`(api·worker, DB v15 자동 적용·자동 백업) → **설정** 화면 '클라우드 TTS – Alibaba' 카드의 [Alibaba 연결·키 확인](과금 없는 목록 조회 1회) → **워커** 화면에 'Alibaba Cloud (클라우드)' 카드.
- **엔드포인트**: API 키만으로 되는 국제 공용 게이트웨이 `https://dashscope-intl.aliyuncs.com/api/v1`(목소리 등록, HTTP)와 `wss://dashscope-intl.aliyuncs.com/api-ws/v1/inference`(합성, WebSocket). 공식 SDK가 워크스페이스 없이 쓰는 경로입니다. 워크스페이스 전용 게이트웨이를 쓰려면 `ALIBABA_WORKSPACE_ID`만 넣으면 됩니다.
- **모드**: `both`(기본) 워커와 함께 · `fallback` 연결된 nts-worker가 없거나 가장 오래 기다린 작업이 `ALIBABA_FALLBACK_AFTER_S`(600초)를 넘었을 때만 · `only` S8은 클라우드만(클라우드가 키·한도 문제로 쉬는 동안만 워커가 받음, S6는 `ALIBABA_S6`를 따름).
- **비용·한도**(UTC 기준, `.env` 단가로 계산한 추정치 – 실제 청구는 Alibaba 콘솔): `qwen-audio-3.1-tts-plus` 1만 자 **$0.3**, `voice-enrollment` 등록 **$0**(사용자 계정 목록 기준). 예: 약 2만 자·인물 21명 책의 S8을 모두 클라우드로 하면 본편 2만 자 **약 $0.60** + 등록 21개 $0, S6를 클라우드가 만들면(워커 없음) 샘플 문장 약 21×3문장(≈4,000자) **약 $0.12** 추가 → 합계 **약 $0.7**(다시 진행·재합성은 추가). 안전장치: `ALIBABA_DAILY_CHAR_LIMIT`(하루 100,000자)·`ALIBABA_DAILY_VOICE_LIMIT`(하루 등록 60개)·`ALIBABA_MONTHLY_COST_LIMIT_USD`(월 $20) – 닿으면 클라우드 워커는 쉬고(워커 화면·S6/S8 줄에 이유) 작업은 대기열에 남아 nts-worker가 처리합니다. 등록 응답에 `usage`가 오면 로그·워커 화면에 그대로 표시합니다(과금 흔적 확인용).
- **오류**: 429(속도 제한) → 잠깐 쉬고 자동 재개(작업 시도 횟수는 늘지 않음), InvalidApiKey/401 → 키 확인 안내 후 15분 쉼, Arrearage(잔액 부족)·AccessDenied(권한)·할당량 소진 → 30~60분 쉼, 콘텐츠 검사 거부 → 그 작업은 워커에게(워커가 받을 수 없으면 `alibaba_content`로 실패 표시), 네트워크·서버 오류 → 30초 뒤 재시도.
- **정리**: 활성 승인에 쓰이지 않는 클라우드 목소리는 `ALIBABA_VOICE_KEEP_DAYS`(3일) 동안 안 쓰면 계정에서 삭제합니다(문서상 계정당 1,000개).
- 실제 Alibaba 계정으로는 이 개발 환경에서 검증하지 못했습니다(가짜 DashScope 서버로만 검증). 처음 쓸 때는 짧은 책 1권으로 S8 몇 문장(특히 한국어 발음)을 들어 보고 콘솔 사용량과 화면 추정치를 비교하세요.
- **연기 지시(TASK-077)**: S3의 '대화 구역·화자·감정·연기 구간' 분석 결과를 클라우드 합성에 `instruction`으로 보냅니다(`ALIBABA_EXPRESSION=instruction`, 기본 · `off`로 끔). 지시는 본문이 아니라 요청 파라미터라 낭독되지 않습니다. 감정이 '보통'이고 지시가 없는 대사는 아무것도 보내지 않아 기존 음성을 그대로 씁니다. 지시가 있는 문장은 클라우드가 `ALIBABA_PREFER_WAIT_S`(300초) 동안 먼저 가져가고, 그 뒤엔 nts-worker가 지시 없이 처리할 수 있습니다(로컬 Qwen3-TTS 목소리 복제는 연기 지시를 지원하지 않음). S3 [연기 미리 듣기]는 같은 대사를 지시 있음/없음 두 번 클라우드로 합성해 비교합니다(글자 수 사용). 실제로 지시가 얼마나 반영되는지·한국어 지시가 통하는지는 확인되지 않았으니 먼저 미리 듣기로 확인하세요.

### 텍스트 AI 독립 워커 (선택, TASK-077 · TASK-091)
기본(`LLM_WORKERS=off`)은 지금처럼 `worker` 컨테이너가 텍스트 AI를 직접 호출합니다. 독립 워커로 돌리려면:
```
# nts/.env
LLM_WORKERS=on
COMPOSE_PROFILES=llm          # 다른 프로필과 함께면 llm,gpu
```
`docker compose up -d --remove-orphans` → **`worker-llm` 서비스 하나**가 뜨고 **연결마다 스레드 하나**를 돌립니다(TASK-091). 연결 목록은 10초마다 다시 읽어서, 화면에서 연결을 추가하면 compose를 고치지 않아도 스레드가 생기고, 삭제하면 멈춥니다. 연결당 동시 호출은 1개(예전과 같음), 프로세스는 1개입니다. 예전 `worker-groq`·`worker-cloudflare`·`worker-nvidia`는 `--remove-orphans`가 지웁니다(`python -m app.llm_worker --provider <연결 ID>`로 한 연결만 돌리는 것도 가능). 각 스레드는 서버 DB의 호출 대기열(`llm_tasks`)을 가져가 기존과 같은 규칙(분당 대기·일일 한도·같은 요청 재사용·사용량 기록)으로 호출하고 결과를 돌려줍니다. 워커가 죽으면 그 호출은 `LLM_TASK_LEASE_S`(600초) 뒤 다른 워커(또는 재시작한 워커)에게 가고, 늦게 온 결과는 버려집니다. 해당 업체 워커가 하나도 없으면 작업은 '워커 미실행' 이유로 대기합니다. 워커는 서버 안 컨테이너라 포트를 열 필요가 없습니다(다른 PC에서 실행하는 것은 이번 범위 밖). `docker compose logs -f worker-llm`으로 로그를 봅니다. 워커 화면의 '텍스트 AI 연결' 카드에 연결마다 켜기/끄기·상태·사용량·담당 스레드가 나옵니다. S3/S5 화면에서 누르는 작은 요청(한글 설명·성별 추정·재번역)은 지금처럼 api 컨테이너가 직접 호출합니다.

### 모델 미리 받기 (선택)

```bash
docker compose run --rm tts-cpu-worker python -c "from huggingface_hub import snapshot_download as d; [d(m) for m in ('Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign','Qwen/Qwen3-TTS-12Hz-1.7B-Base','Qwen/Qwen3-TTS-Tokenizer-12Hz')]"
```

## 5. GPU 설정

Linux:

1. NVIDIA 드라이버 설치 → `nvidia-smi` 확인
2. NVIDIA Container Toolkit 설치 후 Docker 재시작
3. 컨테이너에서 GPU 확인:

```bash
docker run --rm --gpus all nvidia/cuda:12.4.1-base-ubuntu22.04 nvidia-smi
```

Windows (Docker Desktop + WSL2):

1. Windows용 최신 NVIDIA 드라이버(WSL 지원 포함) 설치
2. Docker Desktop → Settings → Resources → WSL integration 활성화, WSL2 백엔드 사용
3. 위 `nvidia-smi` 컨테이너 명령으로 확인 후 `COMPOSE_PROFILES=gpu`로 실행

GPU가 있는데 ARM64 서버(예: Grace/GB 계열)인 경우에도 `gpu` 프로필을 그대로 씁니다. TTS 이미지는 `python:3.12-slim` 멀티 아키텍처 이미지 위에 아키텍처별 PyTorch 휠을 설치하므로 amd64 이미지를 에뮬레이션하지 않습니다. `QWEN_DEVICE=auto`(기본값)는 GPU가 보이면 GPU, 아니면 CPU(float32)를 사용합니다.

GPU 워커는 모델을 한 번에 하나만 올리고(동시성 1), GPU OOM이 나면 모델을 내리고 `waiting_resource`로 대기 후 재시도합니다. 웹 API는 별도 컨테이너라 GPU 오류와 무관하게 상태·로그를 볼 수 있습니다.

### CPU TTS 워커의 메모리 (tts-cpu)
- VoiceDesign(S6)과 Base(S8) 모델은 동시에 메모리에 올리지 않습니다(전환 시 해제). CPU에서는 한 번에 한 문장씩 합성하고(`TTS_BATCH_SIZE=0` 자동 = 1), 생성 길이를 글자 수로 예상한 길이의 2.5배로 제한합니다(넘으면 '길이 이상' 검토).
- 로딩 전에 가용 메모리가 모델 예상치보다 적으면 로딩하지 않고 `waiting_resource`(이유 표시, 10분마다 재확인)로 기다립니다.
- 워커가 `service_stopped` 없이 사라지면(커널 OOM killer의 SIGKILL 등) 다음 시작 때 `errors.jsonl`에 `worker_crashed`("TTS 워커가 비정상 종료됨(메모리 부족 의심)", 마지막 단위·직전 RSS)를 남깁니다. 같은 지점에서 연속 2번(`TTS_CRASH_LIMIT`)이면 합성 구간은 건너뛰어 S8 검토에 '음성 생성 실패'로 남기고, 모델 로딩·음성 복제 준비 중이면(또는 서로 다른 구간에서 연속이면) 작업을 멈추고 알림 1건을 보냅니다 – 무한 재시작하지 않습니다. 설정(모델·배치 등)을 바꿔 컨테이너를 다시 만들면 자동으로 다시 시도하고, [▶ 진행]으로도 다시 시도할 수 있습니다.
- OOM 확인:
  ```bash
  docker compose ps
  docker inspect -f '{{.State.OOMKilled}} {{.RestartCount}}' $(docker compose ps -q tts-cpu-worker)
  docker stats --no-stream
  free -h
  sudo dmesg -T | grep -i -E 'killed process|out of memory'   # 호스트 OOM killer 기록
  ```
- `OOMKilled=false`인데 `RestartCount`가 늘고 있으면 컨테이너 한도가 없어 **호스트 커널 OOM killer**가 워커를 죽인 것입니다 – `dmesg`의 `Out of memory: Killed process … (python)`으로 확인하세요(Docker는 이 경우 OOMKilled를 표시하지 않음).
- 권장: `.env`의 `TTS_MEM_LIMIT`로 컨테이너 메모리 상한을 두세요(예: 0.6B Base `8g`, 1.7B Base `12g` – 호스트의 여유 메모리 안에서). 그러면 호스트 전체가 아니라 이 컨테이너만 종료되고(`OOMKilled=true`), 워커의 로딩 전 가용 메모리 확인도 그 상한을 기준으로 합니다(비우면 제한 없음).
- 모델을 바꿀 때(VoiceDesign↔Base) 워커는 이전 모델을 해제·gc·`malloc_trim`한 뒤 다음 모델을 올리고 해제 전후 RSS를 `app.jsonl`의 `model_unloaded`에 남깁니다. S6은 Base 모델의 언어 목록을 저장된 값으로 확인해 Base를 따로 올리지 않습니다.
- 진행 표시: 작업 막대·개요·S8 화면·작업 현황에 ① 모델 로딩(경과) ② 음성 복제 준비 인물 k/N ③ 본편 합성 완료/전체·%·완성된 음성 길이·지금 문장과 화자·이 구간 경과·실측 RTF·ETA(최근 실측 3개 이상부터)와 '마지막 신호 N초 전'이 실시간으로 표시되고, 신호가 2분 30초 넘게 없으면 '응답 없음'으로 바뀝니다. 프로세스 RSS·가용 메모리는 `app.jsonl`의 `tts_memory`(30초 집계)에 남습니다.

## 6. 사용 흐름

1. **책 목록/업로드** — TXT 1개 = 작품 1개, ZIP 1개 = 여러 권 작품 1개, **PDF 1개 또는 쪽 그림 ZIP 1개 = 작품 1개(OCR, 아래 "PDF·이미지(OCR) 가져오기")**. 여러 파일을 한 번에 올릴 수 있습니다. 업로드 때는 **목표 언어만** 지정합니다(이름 또는 BCP 47 코드 검색·직접 입력, 중국어 기본 간체 `zh-Hans`).
2. **S0 가져오기 확인** — 자연 정렬된 권 순서·인코딩·감지된 원문 언어(신뢰도, 혼합 언어 구간)를 확인/정정 후 확정. 애매한 점이 없으면 자동 확정되고 바로 S1이 시작됩니다(아래 "자동 진행 규칙").
3. **S1 전처리 검토** — 위험 교정 제안, 보호 문자열(주문·외계어·암호) 제안을 승인/거절/직접수정. 안전 항목은 일괄 승인 가능. 전권 확정 후에만 S2가 시작됩니다.
4. **S3 원문 화자 검토** — 미확정 화자 0건이 되어야 모든 결과 언어 작업이 시작됩니다. `본문 확인`으로 원본/전처리본 위치를 엽니다.
5. **S5 번역·전이 검토** — 원본/전처리본/번역본과 원문 주석/전이 주석을 나란히 보며 수정·분할·재번역·호칭 일괄 치환.
6. **캐릭터/목소리** — 내레이터가 첫 행, 이후 낭독 분량 순. 후보 미리듣기·프롬프트 편집·재생성 후 **저장/일괄 승인** 한 번.
7. **오디오** — `책 → 언어판 → 권 → 화 → 파트` 연속 재생/이어듣기, 문장 클릭 이동, MP3/VTT 다운로드.
8. **본문 검색** — 원문(S1)·확정 번역문(S5) 검색 → 파트 파일·MM:SS → `재생 위치로 이동`(문장 시작 기준).
9. **단계별 검토** 각 화면 하단의 **이 단계 전체 ZIP 다운로드** — 결과·검토 자료·`usage.csv/json`·`logs/{app,progress,errors}.jsonl`·`manifest.json` 포함. S1/S4/S5는 권별 TXT + 전권 통합 TXT.
10. **언어판 전환/추가** — 다른 목표 언어를 요청하면 확정된 S1~S3를 그대로 쓰고 S4~S9만 실행합니다. 이전 언어판은 비활성으로 보존되어 계속 재생·다운로드할 수 있습니다(명시적 삭제 전에는 지우지 않음).

### PDF·이미지(OCR) 가져오기 (TASK-088)

`.pdf` 또는 쪽 그림(jpg·png·webp·tif)을 묶은 `.zip`을 올리면 S0 화면에서 다음 순서로 진행합니다. 글자 인식은 서버 안의 **Tesseract**(무료·로컬, 외부 호출 없음)로 합니다.

1. **읽을 순서 정하기** — 업로드 때는 쪽 목록만 만듭니다. 폴더별 포함/제외, `폴더마다 권 하나로`, 정렬(이름 자연 정렬 `1, 2, 10` · 이름 역순 · 파일 수정 시각 · 직접 – ↑↓ 또는 넓은 화면에서 끌어 놓기), 썸네일, 쪽마다 [빼기]. [순서 확정·읽기 시작].
2. **원문 언어 확인** — 언어를 미리 정하지 않습니다. 본문으로 보이는 쪽 1~3장(표지·빈 쪽·목차는 건너뜀)을 먼저 읽어 문자 체계(Tesseract OSD)와 언어(S0 언어 감지)를 판별하고 `감지된 언어: 한국어 (표본 2쪽 · OCR 묶음 kor+eng)`를 보여 줍니다. 맞으면 [이 언어로 읽기 시작], 아니면 목록에서 바꾸거나 [다시 판별]. 확정한 언어가 책의 원문 언어가 됩니다. 묶음에는 늘 영어(`eng`)를 보조로 넣습니다(본문 속 영어 낱말).
3. **전체 인식** — 쪽 단위로 읽고 끝난 쪽은 다시 읽지 않습니다(일시정지·재시작 후에도). 진행은 작업 현황과 로그(`OCR n/N쪽`)에 보입니다. 글자 층이 있는 PDF 쪽은 OCR 없이 그 글자를 씁니다.
4. **검토** — S0 화면 '확인 필요' 칸에 '읽지 못한 쪽'·'인식 신뢰도 낮은 쪽'(평균 60 미만)이 모입니다. [쪽 검토]는 쪽 그림(신뢰도 낮은 줄은 빨간 상자)과 인식 글자를 나란히 보여 주고, 글자를 고치거나(다시 인식해도 덮지 않음) 다른 언어로·그 쪽만 언어를 다시 판별해 다시 인식할 수 있습니다. 신뢰도 낮은 쪽이 남아 있으면 S0를 자동 확정하지 않습니다.
5. **레이아웃 정리** — 줄 위치로 쪽 머리말·쪽 번호·인식 잡음을 빼고(쪽 검토에서 [되살리기]), 쪽 폭 때문에 끊긴 줄을 이어 붙이고, 들여쓰기·빈 줄·짧은 끝줄·따옴표로 시작하는 줄에서 문단을 나눕니다(쪽을 넘는 문단도 이어 붙임). 음절마다 띄운 한국어는 붙이고, 영문 줄 끝 하이픈은 이어 붙입니다. 결과는 권별 TXT(문단 사이 빈 줄)로 S1에 넘어갑니다.

설정(모두 선택, `.env`): `OCR_PROVIDER`(`auto` 기본 = 글자 층 → Tesseract, `text_layer` = 글자 층만, `tesseract` = 모두 OCR), `OCR_DPI`(PDF 쪽을 그림으로 만들 해상도, 기본 300), `OCR_MAX_PAGES`(3000), `OCR_MAX_IMAGE_MB`(장당 40), `OCR_MAX_PIXELS`(장당 6천만 화소 – 압축 폭탄 방지), `OCR_TESSDATA_DIR`(언어 데이터 폴더, 기본 `data/ocr/tessdata`), `OCR_LANG_DOWNLOAD`(기본 `true`).

- 이미지에는 Tesseract와 `osd`(문자 체계 판별)·`eng`·`kor`만 들어 있습니다. 일본어·중국어·러시아어 등 다른 언어는 **처음 쓸 때** GitHub `tesseract-ocr/tessdata_fast`에서 언어당 1~3 MB를 내려받아 `data/ocr/tessdata`에 보관합니다(서버가 인터넷에 닿아야 함, `OCR_LANG_DOWNLOAD=false`면 내려받지 않고 안내).
- 반영: 공용 이미지에 Tesseract가 들어가므로 `git pull` 후 `docker compose build && docker compose up -d`(api·worker 모두). 제한된 빌드 환경에서만 `--build-arg INSTALL_OCR=0`.
- 한계: 세로쓰기·2단 조판·각주가 많은 쪽, 기울어지거나 흐린 스캔은 인식·문단 나누기가 틀릴 수 있습니다(쪽 검토에서 고침). S0를 확정한 뒤(S1 시작 후)에는 읽을 순서·OCR 글자를 바꿀 수 없고, 그 뒤 고칠 것은 S1 전처리 화면에서 고칩니다. NVIDIA 문서 모델은 아직 쓰지 않습니다.

### 진행 상황 보기

- **대시보드 → 내가 할 일**: 지금 내가 확인·승인해야 하는 책과 단계만 모아 보여 줍니다. 항목을 누르면 해당 검토 화면으로 갑니다. 책 표의 `S0 ··· S9` 점은 단계별 상태(초록 완료, 파랑 진행 중, 주황 내 확인 필요, 빨강 오류, 노랑 대기)이고 `지금` 열은 현재 할 일입니다.
- **책 상세 상단 배너**: 모든 탭 위에 "지금 할 일 / 진행 중 / 완료"를 한 줄로 표시하고 바로가기 버튼을 둡니다.
- **개요 탭의 단계 표시줄**: S0→S9 순서대로 `✓ 완료`, `● 진행 중(%)`, `! 내 확인 필요(건수)`, `✕ 오류`, `⏸ 대기` 상태를 보여 주고, 표에서 단계별 "내가 할 일" 설명과 `검토 열기` 링크를 제공합니다.
- **실시간 갱신**: 진행 상황이 보이는 화면(대시보드·작업 현황·책 개요/단계 표시줄/작업 제어·S1~S9 검토 목록·캐릭터/목소리·토큰·사용량·로그·🔔)은 새로고침 없이 바뀐 줄만 바로 반영됩니다(새 줄은 잠깐 노란색). 목록 끝을 보고 있으면 따라 내려가고, 아니면 화면 아래 `새 항목 N개` 버튼이 나타납니다. 입력·편집 중인 칸, 열린 드롭다운, 재생 중인 음성은 덮어쓰지 않으며 저장 버튼을 누를 때까지 그대로 둡니다. 메뉴 오른쪽 점: 초록 = 실시간 연결(SSE), 주황 = 연결 불가로 3초 확인(폴링), 회색 = 탭이 숨겨져 멈춤(돌아오면 즉시 따라잡음).

### 자동 진행 규칙

사용자가 볼 것이 없으면 다음 단계로 저절로 넘어갑니다.

| 단계 | 자동으로 넘어가는 경우 | 멈추고 확인을 요청하는 경우 |
|---|---|---|
| S0 가져오기 | 단일 TXT, 또는 ZIP의 모든 파일명에 서로 다른 권 번호가 있고 인코딩 신뢰도 ≥ 0.9·디코딩 경고 없음·원문 언어 확실 | 권 순서·인코딩·언어 중 하나라도 애매할 때 |
| S1 전처리 | 확인 항목 0건 | 위험 교정·보호 문자열 제안이 있을 때 |
| S3 화자 | 미확정 화자 0건 | 화자 불명 대사가 있을 때 |
| S5 번역 검토 | 위험 항목 0건 | 보호 문자열·주석 이관 등 위험 항목이 있을 때 |
| S7 목소리 | — | **항상** 일괄 승인 1회 필요(명세상 사용자 승인 필수) |
| S8/S9 | 자동 검사 통과 | 품질 의심 세그먼트·MP3 검증 문제가 있을 때 |

### 알림

- 화면 오른쪽 위 🔔: 확인이 필요해졌을 때, 오류, Groq 한도 대기, 키·자원 문제, 오디오북 완성 시 알림이 쌓입니다. 상황이 해소되면(예: 검토 완료, 한도 회복 후 재개) 해당 알림은 자동으로 읽음 처리됩니다.
- 새 알림은 화면 아래 토스트 + 소리 + 탭 제목의 숫자로 알려 줍니다. 🔔 패널에서 소리 켜기/끄기와 "모두 읽음"을 선택할 수 있습니다.
- **브라우저(OS) 알림**은 보안 컨텍스트에서만 동작합니다: `http://localhost:포트`로 접속하거나 HTTPS 리버스 프록시 뒤에 둘 때. 다른 PC에서 `http://<서버IP>:포트`로 접속하면 브라우저가 OS 알림을 막으므로 토스트·소리·제목 숫자로만 알립니다.
- 웹 페이지가 열려 있어야 알림이 표시됩니다(실시간 연결로 즉시, 연결이 안 되면 3초마다 확인). 페이지를 닫아도 작업은 워커에서 계속 진행되고, 다시 열면 쌓인 알림을 볼 수 있습니다.

## 7. 상태와 대기 사유

실행 상태: `queued`, `running`, `paused`, `cancelled`, `failed`, `completed`, `waiting_quota`(Groq 한도, 리셋 시각 후 자동 재개), `waiting_credential`(키 없음/무효), `waiting_resource`(GPU·모델·FFmpeg), `waiting_tts_language`(Qwen 미지원 언어 — 번역 TXT는 정상 제공), `waiting_storage`, `waiting_review`(+ 단계별 사유: `waiting_import_review` … `waiting_mp3_review`).

재시작하면 중단 전 활성 작업은 마지막 체크포인트에서 자동 재개되고, 일시정지·취소·검토 대기는 그대로 유지됩니다.
`TTS_BACKEND=remote`에서 S6/S8의 모델 호출 하나하나는 서버 DB의 작업(`tts_tasks`)이 되고, 같은 호출은 같은 작업이라 서버가 다시 시작돼도 워커가 이미 끝낸 문장을 다시 합성하지 않습니다. 워커가 신호를 `REMOTE_TASK_LEASE_S`(기본 90초) 넘게 안 보내면 그 문장은 다른 워커에게 넘어가고, 같은 문장에서 `REMOTE_TASK_MAX_ATTEMPTS`(기본 4)번 워커를 잃으면 S8 검토('음성 생성 실패')로 넘깁니다.

## 8. 데이터·로그

```text
data/
├── app.db                       # SQLite (WAL) – 상태의 기준
├── logs/app.jsonl progress.jsonl errors.jsonl   # 10MiB × 백업 10개 회전
├── backups/                     # 온라인 백업
├── models/hf/                   # 모델 캐시
├── exports_tmp/                 # ZIP 임시 파일(다운로드 후 삭제)
└── books/{book_id}/
    ├── original_upload.(txt|zip), volumes/{volume_id}/original.txt|decoded.txt
    ├── preprocessed/{snap}/  source_analysis/{snap}/  source_reviewed/{snap}/
    └── editions/{edition_id}/translation/ localized_reviewed/ voices/ audio/ timed_text/ manifests/
```

- 웹 **로그** 화면: 오류/진행/운영 탭, 날짜·책·단계·job_id·error_id 필터, JSONL 다운로드.
- 로그에는 API 키·Authorization·소설 본문·절대 경로를 남기지 않습니다. 볼륨에 쓸 수 없으면 stdout/stderr로 대신 출력하고 화면 상단에 경고를 띄웁니다.

## 9. 백업·복원·업그레이드

온라인 백업(서비스 실행 중 안전, WAL 포함 일관성 보장):

```bash
docker compose exec api python -m app.admin backup
```

무결성·권한·누락 산출물 점검:

```bash
docker compose exec api python -m app.admin check
```

복원(서비스 중지 후, 복원 전 자동으로 현재 DB를 백업):

```bash
docker compose stop api worker gpu-worker
```

```bash
docker compose run --rm api python -m app.admin restore /data/backups/app_YYYYmmdd_HHMMSS.db
```

업그레이드: `git pull` → `docker compose up -d --build`. 시작 시 스키마 마이그레이션이 적용되며, 기존 DB를 올릴 때는 먼저 `data/backups/pre_migrate_v*.db` 백업을 자동으로 만듭니다. `.env`는 소설/DB 백업과 분리해 안전하게 보관하세요.

**암호화 열쇠 백업(TASK-091)**: 화면에서 넣은(또는 TASK-091 때 `.env`에서 옮겨진) 텍스트 AI 키는 DB에 암호화되어 있고, 열쇠는 `data/secret.key`(또는 `.env NTS_SECRET_KEY`)입니다. DB 백업만 있고 이 열쇠가 없으면 키를 풀 수 없습니다('키 다시 입력 필요'). `data/` 전체를 백업하거나, 최소한 `data/secret.key`를 DB 백업과 같이 보관하세요. 다른 서버로 옮길 때도 함께 복사합니다.

## 10. 보안

- 텍스트 AI 키는 DB에 암호화되어 저장되고(`data/secret.key` 열쇠), 화면·API·로그에는 마스킹만 보입니다. 키를 읽는 API는 없습니다(TASK-091).
- 로그인·계정이 없는 단일 사용자 서비스입니다. 웹 포트(`WEB_PORT`)는 **모든 네트워크 인터페이스에 열려 있어 같은 네트워크의 누구나 접속할 수 있습니다.** 신뢰하는 내부망에서만 쓰고, 공유기 포트포워딩 등으로 **인터넷에 직접 공개하지 마세요.** 외부에서 접속하려면 VPN 또는 HTTPS+인증이 설정된 역프록시를 따로 두세요.
- 상태를 바꾸는 요청은 `X-NTS-Client: 1` 헤더와 동일 Origin을 요구해 다른 사이트에서의 요청 위조를 막습니다.
- 파일은 서버가 만든 ID 경로만 사용하고 `./data` 밖으로의 경로 탈출을 차단합니다. 다운로드는 선택한 작품·언어판·단계 범위의 저장물만 직렬화합니다.

## 11. 개발·테스트

```bash
pip install -r requirements-dev.txt
```

```bash
python -m pytest
```

- 테스트는 네트워크 없이 동작합니다(모의 Groq HTTP 서버, 모의 Qwen 모델 — 테스트 전용). FFmpeg는 실제로 사용합니다.
- 합성 샘플 원고 생성: `python -m app.tools.sample_data --out samples` (저작권 있는 원문 미포함)
- 로컬 실행(개발용): `DATA_DIR=./data uvicorn app.api.main:app --port 8000` + `python -m app.worker --role text`

### 실환경 스모크 테스트 (설치 후 1회 권장, 비용 발생)

1. 설정 화면 '공급자 연결' → 각 연결의 [연결 확인] 성공, '단계별 경로'의 항목이 '사용 가능'인지 확인
2. `samples/sample_en.txt`를 목표 언어 `ko`로 업로드 → S0~S5 진행, `토큰·사용량` 화면에서 실제 usage 기록 확인
3. (Cloudflare를 쓰는 경우) 설정 화면 '공급자 연결' → Cloudflare 연결의 [연결 확인](경로에 넣은 모델이 목록에 있는지) → 해당 단계 진행 후 `data/logs/app.jsonl`의 `cloudflare_request`에서 `status`·`usage`·`finish_reason` 확인, `cloudflare_request_rebuilt`가 있으면 어떤 선택 항목을 빼고 다시 보냈는지 기록. usage가 `unknown`이면 응답에 토큰 수가 없다는 뜻(neurons도 unknown)
4. GPU 워커 기동 후 캐릭터/목소리 화면에서 샘플이 생성되는지, 일괄 승인 후 MP3/VTT가 생성되는지 확인
5. 결과를 기록

## 12. 고정 버전

- Python 의존성: `requirements*.txt`에 버전 고정 (FastAPI 0.115.6, uvicorn 0.34.0 + websockets 15.0.1(nts-worker WebSocket 채널, 워커도 같은 버전), httpx 0.28.1, numpy 2.2.1, qwen-tts 0.1.1 …)
- OCR(TASK-088): `pypdfium2==5.15.2`(PDF 글자 층·쪽 그림), `pillow==12.2.0`, Tesseract는 Debian bookworm 패키지(`tesseract-ocr`·`-osd`·`-eng`·`-kor`)
- 베이스 이미지: `python:3.12-slim-bookworm`(멀티 아키텍처, FFmpeg는 Debian bookworm 패키지). TTS 이미지(`Dockerfile.tts`)는 같은 베이스에 `torch==2.7.1`/`torchaudio==2.7.1`을 CPU(`whl/cpu`) 또는 CUDA(`whl/cu128`) 인덱스에서 설치
- 외부 API/모델 변화는 Provider 경계(`app/providers/*`) 안에서 대응합니다.

## 13. 문제 해결

| 증상 | 조치 |
|---|---|
| `waiting_credential` | 설정 화면 '공급자 연결'에서 그 단계 연결의 키 확인('키 없음'·'키 다시 입력 필요'면 [수정]에서 새 키 입력 – 재시작 불필요, TASK-091) |
| `waiting_quota` | Groq 한도(응답 헤더/Retry-After 기준 시각) 또는 Cloudflare 일일 무료 할당·연결의 일일 neuron 예산 소진(다음 00:00 UTC)에 자동 재개(대시보드에 회복 예상 시각) |
| `waiting_resource` (S6/S8) | `TTS_BACKEND=remote`: 대시보드 '워커 / GPU'에 원격 TTS 워커가 보이는지, 서버·워커의 `WORKER_TOKEN`이 같은지, 워커 로그(`nts-worker/data/logs/worker.jsonl`)의 `waiting_resource`(메모리 부족) 확인 – 워커가 붙으면 자동으로 이어감. `local`: TTS 워커 실행 여부(`COMPOSE_PROFILES=gpu` 또는 `tts-cpu`), GPU면 `nvidia-smi`, 모델 ID 확인 |
| `could not select device driver "nvidia"` | NVIDIA Container Toolkit 미설치 → 설치하거나 `COMPOSE_PROFILES=tts-cpu` |
| `image's platform (linux/amd64) does not match ... (linux/arm64)` | 이전 버전 이미지. `git pull` 후 `docker compose build --no-cache` |
| `waiting_tts_language` | 설치된 Qwen 체크포인트가 목표 언어를 지원하지 않음. 번역 TXT는 S5 다운로드로 제공 |
| S0에서 'OCR 엔진(Tesseract)이 이 서버에 없습니다' | 예전 이미지. `git pull` 후 `docker compose build && docker compose up -d` (TASK-088) |
| '언어 데이터를 받지 못했습니다: jpn' 등 | 서버가 github.com에 닿는지 확인하거나, 언어 파일(`jpn.traineddata`)을 `data/ocr/tessdata`에 직접 넣고 다시 시도. `OCR_LANG_DOWNLOAD=false`면 내려받지 않음 |
| `failed` | 작업 현황의 error_id → 로그 화면에서 traceback 확인 후 `재개` |
| nts-worker가 붙었다 끊겼다 함(워커 화면 '끊김 – 연결 끊김', 로그 `remote_worker_disconnected`) | 워커는 기본으로 WebSocket(`/api/worker/v1/ws`)으로 붙고 끊기면 자동으로 다시 붙습니다(들고 있던 문장은 `REMOTE_TASK_LEASE_S` 동안 유지). 앞단 역프록시가 있으면 이 경로에 `proxy_http_version 1.1; proxy_set_header Upgrade $http_upgrade; proxy_set_header Connection "upgrade"; proxy_read_timeout 1h;`. 회사 프록시가 WebSocket을 막으면 워커 `.env`에 `WORKER_TRANSPORT=http`(예전 폴링 방식) |
| 화면이 저절로 갱신되지 않음(메뉴 옆 점이 주황) | 역프록시(nginx 등)가 `/api/events`(SSE)를 버퍼링하거나 끊는 경우. 해당 경로에 `proxy_buffering off; proxy_cache off; proxy_read_timeout 1h; proxy_http_version 1.1;` 설정(서버는 `X-Accel-Buffering: no`를 보냄). 설정 전에도 3초 폴링으로 동작합니다. 동시 연결 수는 `LIVE_MAX_CONNECTIONS`(기본 16, 초과분은 폴링) |

## 14. 라이선스 고지

- Qwen3-TTS / `qwen-tts` — Apache-2.0 (QwenLM). 음성 복제에는 권리·동의가 있는 참조 음성만 사용하세요(이 서비스는 VoiceDesign으로 만든 합성 참조 음성을 사용합니다).
- 참고 저장소는 코드를 복사하지 않았습니다(세부 사항은 `docs/upstream-review.md`).
