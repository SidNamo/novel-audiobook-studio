# nts-worker — Qwen3-TTS 워커

nts 오디오북 서버(`../nts`)의 음성 작업(S6 목소리 샘플 VoiceDesign, S8 본편 VoiceClone)을 대신 처리하는 프로그램입니다.
GPU가 있는 PC, 서버 자신, 여러 대의 컴퓨터 어디서든 실행할 수 있고, 서버와는 서버 웹 포트 하나로만 연결됩니다(공유 폴더 불필요).
기본은 **WebSocket** 연결 하나를 열어 두고 서버가 할 일을 바로 보내 주는 방식이며, 끊기면 알아서 다시 연결합니다(아래 3-1장).

- 서버 설정: `nts/.env`에 `TTS_BACKEND=remote`와 `WORKER_TOKEN=<비밀값>` → `docker compose up -d --force-recreate`
- 워커 설정: 이 폴더의 `.env`에 `NTS_SERVER_URL`, 같은 `WORKER_TOKEN`, `WORKER_DEVICE=auto|gpu|cpu`
- 모델 ID(`QWEN_VOICE_DESIGN_MODEL`, `QWEN_TTS_MODEL`)는 서버 `.env`에서만 정합니다. 워커는 접속할 때 받아 씁니다.

## 1. 실행 (Docker)

```bash
cp .env.example .env
```

`.env`에서 `NTS_SERVER_URL`(서버 주소, 같은 PC면 기본값 `http://host.docker.internal:8000`)과 `WORKER_TOKEN`(서버와 같은 값)을 넣고:

```bash
./start.sh
```

`start.sh`는 `WORKER_DEVICE`를 읽어 알맞은 컨테이너를 띄웁니다.

| `WORKER_DEVICE` | 띄우는 이미지 | 컨테이너 안에서 |
|---|---|---|
| `auto`(기본) | 이 PC에 NVIDIA GPU가 보이면 GPU 이미지, 없으면 CPU 이미지. GPU 컨테이너가 안 뜨면(NVIDIA Container Toolkit 없음) CPU 이미지 | 모델을 올릴 때마다 남은 VRAM/RAM을 보고 더 빠른 장치 선택(아래 2장) |
| `gpu` / `cuda:1` | GPU 이미지 | GPU만 사용. VRAM이 모자라면 CPU로 가지 않고 기다림 |
| `cpu` | CPU 이미지(작음) | CPU만 사용(float32) |

로그와 중지:

```bash
./start.sh logs
```

```bash
./start.sh stop
```

직접 고르려면 `docker compose --profile gpu up -d --build` 또는 `docker compose --profile cpu up -d --build`.
GPU 이미지는 NVIDIA 드라이버 + NVIDIA Container Toolkit이 필요합니다(`docker run --rm --gpus all ubuntu nvidia-smi`가 먼저 되어야 함).
드라이버가 570보다 오래된 amd64 PC는 `.env`의 `TORCH_INDEX_URL_GPU=https://download.pytorch.org/whl/cu126`.

## 1-1. 실행 (Docker 없이 – 예: Windows 게임용 PC)

Python 3.12, 이 폴더에서:

```bash
pip install --index-url https://download.pytorch.org/whl/cu128 torch==2.7.1 torchaudio==2.7.1
```

(GPU가 없으면 `https://download.pytorch.org/whl/cpu`)

```bash
pip install -r requirements.txt
```

```bash
python -m nts_worker
```

`.env`는 이 폴더의 것을 읽습니다(`--env 경로`로 바꿀 수 있음). `NTS_SERVER_URL`에는 서버 PC의 IP를 넣으세요(예: `http://192.168.0.10:8000`).
모델은 처음 한 번 Hugging Face에서 받아 `HF_HOME`(Docker는 `./data/models/hf`)에 둡니다.

## 2. CPU / GPU 선택 (`WORKER_DEVICE`)

`auto`는 **모델을 올리기 직전마다** 지금 비어 있는 자원을 확인합니다.

1. 각 NVIDIA GPU의 **여유 VRAM**(다른 프로그램이 쓰는 양을 뺀 실제 여유, `torch.cuda.mem_get_info`)에서 `GPU_RESERVE_MB`를 뺀 값이 모델 예상치(1.7B bf16 약 4.2GB, 0.6B 약 2.1GB)보다 크면 후보. 후보 중 **여유 VRAM이 가장 큰 GPU**를 씁니다. bf16을 못 쓰는 GPU(compute capability < 8)는 float16.
2. 이 PC에서 잰 속도(RTF, `data/state/perf.json`)로 **CPU가 그 GPU보다 확실히 빠르면**(오래된 GPU) CPU를 씁니다.
3. 맞는 GPU가 없으면(없음 / VRAM 부족 / 최근 GPU 메모리 부족) **가용 RAM**(컨테이너 메모리 상한 포함)이 float32 모델(1.7B 약 7.3GB, 0.6B 약 3.2GB) + `RAM_RESERVE_MB`보다 크면 CPU.
4. 아무 데도 안 맞으면 모델을 올리지 않고 기다립니다(대시보드에 이유 표시). 그동안 다른 워커가 작업을 가져갑니다.

추가 동작:
- GPU에서 메모리 부족(OOM)이 나면 그 문장은 대기열로 돌아가고, `auto`는 그 GPU를 `OOM_COOLDOWN_S`(기본 15분) 동안 피합니다(CPU에 맞으면 CPU로).
- `auto`로 CPU에서 돌다가 GPU가 비면(`RESOURCE_RECHECK_S`마다 확인) 다음 작업부터 GPU로 옮깁니다.
- VoiceDesign(S6)과 Base(S8) 모델은 동시에 올리지 않습니다(바꿀 때 이전 모델을 먼저 해제).
- GPU는 같은 목소리의 문장을 최대 8개씩 한 번에 합성하고(`MAX_BATCH`), CPU는 한 문장씩 합성합니다.

지금 이 PC에서 어디로 갈지 확인:

```bash
python -m nts_worker --check
```

(Docker: `docker compose --profile gpu run --rm worker-gpu python -m nts_worker --check`) – GPU별 여유 VRAM, 가용 RAM, 모델별 선택 결과와 이유를 출력합니다.

## 3. 컨테이너가 꺼져도 이어서 하기

| 상황 | 결과 |
|---|---|
| 워커 컨테이너가 강제 종료됨(OOM, 전원, `docker kill`) | 그 워커가 들고 있던 문장은 신호가 `REMOTE_TASK_LEASE_S`(서버, 기본 90초) 끊기면 대기열로 돌아가 **다른 워커**가 이어 합니다 |
| 같은 워커가 다시 켜짐 | `./data/state/worker_id`로 같은 워커임을 알리고, 서버가 그 워커의 미완료 문장을 **즉시** 대기열로 돌립니다(90초 안 기다림). 모델은 `./data/models`에 받아 둔 것을 다시 씀 |
| 합성은 끝났는데 올리기 전에 꺼짐 / 서버가 잠시 꺼져 있음 | 결과는 올리기 전에 `./data/spool/`에 먼저 저장되고, 다음 시작(또는 서버 복구) 때 올립니다. 다시 합성하지 않습니다 |
| GPU 모델을 올리다가 꺼짐 | 다음 시작 때 기록(`./data/state/current.json`)을 보고 `auto`는 그 GPU를 잠시 피합니다 |
| 같은 문장에서 계속 꺼짐 | 서버가 `REMOTE_TASK_MAX_ATTEMPTS`(기본 4)번 뒤 그 문장을 S8 검토('음성 생성 실패')로 넘기고 다음 문장으로 갑니다. 서로 다른 문장에서 연속이면 작업을 잠시 멈춥니다(설정 확인 필요) |
| nts 서버(worker 컨테이너)가 다시 시작됨 | S8은 마지막으로 확정한 문장부터 이어갑니다. 이미 워커가 끝낸 문장은 같은 작업으로 찾아 그대로 씁니다 |
| `docker compose down` / Ctrl+C | 지금 문장을 끝내고(최대 120초) 받아 둔 나머지를 서버에 돌려준 뒤 종료합니다 |

`./data`를 지우면 워커 id·받아 둔 모델·못 보낸 결과가 사라집니다(서버 쪽 작업은 lease가 끝나면 다른 워커가 이어 받으므로 잃지 않음).
한 PC에서 워커를 여러 개 띄워도(`docker compose --profile gpu up -d --scale worker-gpu=2`) 각자 다른 id를 잡습니다. 이때 `WORKER_ID`는 비워 두세요.

## 3-1. 서버와의 연결 (`WORKER_TRANSPORT`)

| 값 | 동작 |
|---|---|
| `ws`(기본) | `NTS_SERVER_URL`의 `/api/worker/v1/ws`로 WebSocket 연결 하나를 계속 유지합니다. 워커가 "준비됨(실행 가능한 모델·한 번에 합성할 문장 수)"을 한 번 알리면, 서버는 대기 작업이 생기는 즉시 밀어 줍니다(워커가 서버에 주기적으로 묻지 않음). 작업 취소·다른 워커로 넘어감·서버 모델 변경도 서버가 바로 알려 줍니다. 결과 업로드와 참조 음성 다운로드는 HTTP 그대로입니다 |
| `http` | 예전 방식 – 쉴 때 `POLL_S`(2초)마다 서버에 할 일을 묻습니다. **회사 프록시·방화벽이 WebSocket을 막을 때만** 쓰세요 |

연결이 끊기면(서버 재시작, 네트워크 끊김, 프록시가 연결을 닫음) **무한히 다시 연결**합니다: `RECONNECT_MIN_S`(2초)부터 실패할 때마다 두 배, 최대 `RECONNECT_MAX_S`(30초) 간격, ±25% 무작위. 로그(`ws_disconnected` → `server_unreachable` → `ws_reconnected`)는 상태가 바뀔 때만 남습니다.

- 끊긴 동안에도 지금 합성하던 문장은 계속 합성합니다. 끝난 결과는 `./data/spool/`에 두었다가 다시 연결되면 올립니다.
- 다시 연결할 때 워커는 "아직 들고 있는 작업" 목록을 함께 보냅니다. 서버는 그 작업을 대기열로 되돌리지 않고 lease(서버 `REMOTE_TASK_LEASE_S`, 기본 90초)를 연장해 이 워커가 이어서 끝내게 합니다. 목록에 없는 작업(아직 시작 안 한 것)만 대기열로 돌아갑니다. 프로세스가 새로 시작한 경우는 들고 있는 작업이 없으므로 예전처럼 전부 즉시 대기열로 돌아갑니다.
- lease 안에 다시 붙지 못하면 그 작업은 다른 워커가 가져갑니다.
- 서버 웹 화면 '워커'에는 끊기는 즉시 '끊김 – 연결 끊김'(이유: 서버 재시작, 연결이 갑자기 끊김 등)이 보이고, 연결 방식·이번 연결 시작과 경과·재연결 횟수·마지막 끊김 시각과 이유가 표시됩니다.
- 연결 확인: WebSocket ping을 `WS_PING_S`(20초)마다 주고받습니다(서버 uvicorn도 20초). 서버는 워커가 `REMOTE_WORKER_TIMEOUT_S`(60초) 동안 아무 신호도 보내지 않으면 연결을 닫습니다.
- 프록시: `HTTPS_PROXY`/`HTTP_PROXY`/`NO_PROXY` 환경 변수를 ws·http 모두 따릅니다. 서버 앞에 역프록시(nginx 등)를 두면 `/api/worker/v1/ws`에 WebSocket Upgrade를 통과시키고(`proxy_http_version 1.1; proxy_set_header Upgrade $http_upgrade; proxy_set_header Connection "upgrade";`) 유휴 시간 제한을 60초보다 길게 하세요.
- 서버와 워커의 버전이 다르면(프로토콜 번호 2) 서버가 426으로 거절하고 로그에 `server_refused` 426이 남습니다 – 둘 다 같은 커밋으로 맞추세요.

## 3-2. 워커 화면의 하드웨어·성능 (TASK-070)

서버 메뉴 '워커'의 카드마다 '하드웨어·성능' 칸이 있습니다. 고정 정보는 연결(hello)할 때, 바뀌는 값은 heartbeat 마다 보냅니다.

- **CPU**: 모델명(ARM 은 `CPU implementer/part` → 예: ARM Neoverse-N1), 물리 코어·논리 스레드, 기본/최대/현재 클럭, 워커가 쓰는 스레드(`CPU_THREADS`), 컨테이너 CPU 사용률(cgroup `cpu.stat` 차이), 부하 평균.
- **메모리**: 가용 메모리 · 전체 메모리 · 컨테이너 메모리 상한(`WORKER_MEM_LIMIT`) · 워커 사용 메모리(RSS). Docker Desktop(Windows/Mac)·WSL2 에서 '전체 메모리'는 PC 전체가 아니라 가상 머신 크기입니다(화면에 표시).
- **메모리 종류·속도**(DDR4/DDR5, MT/s, 모듈 수, PC 실제 용량): Linux 호스트에서 DMI(`/sys/firmware/dmi`, 또는 `dmidecode`, 관리자 권한)를 읽을 수 있거나 Windows 에서 Docker 없이 실행하면(WMI) 자동으로 표시합니다. Docker Desktop 컨테이너처럼 알 수 없으면 이 줄은 나오지 않습니다(직접 입력하는 설정은 없음 – 알 수 있는 정보만 표시).
- **GPU**: NVIDIA 만(이름, VRAM 전체/여유, compute capability, bf16, torch 의 CUDA 버전, `nvidia-smi` 가 있으면 드라이버·사용률·온도). 없으면 'NVIDIA GPU 없음'.
- **속도**: RTF(= 음성 1초를 만드는 데 걸린 초, 낮을수록 빠름; `data/state/perf.json` 실측), 문장당 처리 시간(최근 20작업 평균), 시간당 처리(지난 1시간 실제 + 쉬지 않고 돌릴 때 추정). 문장 속도는 서버가 받은 결과(`tts_tasks`)로 계산하므로 워커를 다시 켜도 이어집니다.

`python -m nts_worker --check` 출력의 `hardware` 에도 같은 고정 정보가 나옵니다.

## 4. 보안

- `WORKER_TOKEN`을 아는 사람은 작업을 받고 결과를 올릴 수 있습니다. 길고 무작위로(`openssl rand -hex 24`) 만들고 공유하지 마세요.
- WebSocket도 `Authorization: Bearer` 헤더로 인증합니다(토큰을 주소에 넣지 않음). 토큰이 틀리면 연결 단계에서 401로 거절됩니다.
- 서버는 인증 없이 웹 포트를 내부망에 엽니다. 인터넷 너머의 GPU를 쓰려면 VPN(예: Tailscale, WireGuard)으로 연결하세요 – 포트포워딩 금지.
- 워커 로그(`./data/logs/worker.jsonl`)에는 토큰·소설 본문이 들어가지 않습니다. 참조 음성(`./data/refs`)과 미전송 결과(`./data/spool`)는 소설 음성이므로 이 폴더는 비공개로 두세요.

## 5. 문제 해결

| 증상(로그 `event`) | 조치 |
|---|---|
| `server_refused` 401 | 워커와 서버의 `WORKER_TOKEN`이 다름 |
| `server_refused` 503 | 서버 `.env`에 `WORKER_TOKEN`이 없음 → 넣고 `docker compose up -d --force-recreate` |
| `server_refused` 426 | 서버와 워커 버전이 다름 → 둘 다 같은 커밋으로 `git pull` 후 다시 빌드 |
| `server_refused` 403 (ws) | 서버가 WebSocket 채널이 없는 예전 버전이거나 중간 프록시가 막음 → 서버 업데이트, 안 되면 `WORKER_TRANSPORT=http` |
| `server_unreachable` | `NTS_SERVER_URL` 확인(서버 PC 방화벽에서 WEB_PORT 허용, 같은 PC면 `host.docker.internal`). 서버는 되는데 ws만 계속 실패하면 프록시가 WebSocket을 막는 것 → `WORKER_TRANSPORT=http` |
| `ws_disconnected` / `ws_reconnected` 반복 | 중간 프록시·공유기가 유휴 연결을 끊는 경우. 작업은 이어지지만 잦으면 `WS_PING_S`를 줄이거나(예: 10) `WORKER_TRANSPORT=http` |
| `server_not_remote` | 서버가 `TTS_BACKEND=local` – 서버 `.env`에 `TTS_BACKEND=remote` |
| `waiting_resource` | 메모리 부족: 다른 프로그램을 닫거나, 서버 `.env`의 `QWEN_TTS_MODEL=Qwen/Qwen3-TTS-12Hz-0.6B-Base`, 또는 `WORKER_DEVICE=auto` |
| `could not select device driver "nvidia"` | NVIDIA Container Toolkit 미설치 → 설치하거나 `WORKER_DEVICE=cpu`(`./start.sh`의 auto는 자동으로 CPU 이미지로 바꿈) |

## 6. 개발·테스트

```bash
pip install -r requirements-dev.txt
```

```bash
python -m pytest
```

장치 선택·설정·spool·WebSocket 재연결(가짜 소켓) 단위 테스트입니다. 서버와 워커를 함께 돌리는 통합 테스트는 `../nts/tests/test_remote_tts.py`(HTTP: 작업 분배, 워커 사망 후 인계, 재시작, spool 재전송)와 `../nts/tests/test_worker_ws.py`(실제 uvicorn + WebSocket: 인증, 작업 밀어 주기, 네트워크 끊김 후 재연결, 서버 재시작, lease 만료 인계)에 있습니다.
`nts_worker/qwen_calls.py`는 서버의 `nts/app/providers/tts/qwen_calls.py`와 **바이트 단위로 같아야** 합니다(서버 테스트가 확인). 한쪽을 고치면 다른 쪽에 복사하세요.

> 검증 범위: 가짜 Qwen 모델·가짜 torch로 검증했습니다. 실제 Qwen3-TTS, 실제 GPU, 실제 Docker 이미지 빌드, 서로 다른 PC 사이의 네트워크, 회사 프록시를 거치는 WebSocket은 이 개발 환경에서 검증하지 못했습니다(WebSocket 끊김·재연결은 같은 PC의 실제 uvicorn과 TCP 중계기로 검증).
