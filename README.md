# Novel Audiobook Studio

[한국어](README.md) | [English](README.en.md)

소설 텍스트를 올리면 화자와 감정을 분석하고, 필요하면 번역한 뒤, 캐릭터마다 다른 목소리로 읽어 주는 오디오북 제작 웹 서비스입니다.

## 프로젝트 목적

긴 소설을 TTS로 만들 때는 누가 말하는지 구분하고, 여러 권에 걸쳐 같은 인물의 목소리를 유지하고, 며칠씩 걸리는 작업을 중간에 끊겨도 이어 가야 합니다. 이 과정을 사람이 검토할 수 있는 단계로 나누어 하나의 파이프라인으로 만들었습니다.

## 주요 기능

- TXT·ZIP·PDF·이미지 가져오기, 문자 인코딩과 언어 자동 감지
- LLM 기반 화자·감정 분석과 검토 화면
- 원문 분석 결과를 유지하는 번역
- 캐릭터별 음성 샘플 생성과 승인, 승인한 음성으로 본문 합성
- MP3 분할, WebVTT 자막, 본문 검색
- 여러 AI 공급자 연결과 단계별 모델 선택, 사용량 한도 관리

## 구조

```text
브라우저 ─▶ nts (FastAPI + 웹 UI) ─▶ SQLite 작업 큐 ─▶ 텍스트 처리 워커 ─▶ 외부 LLM API
                    │
                    └─ WebSocket ─▶ nts-worker (Qwen3-TTS, GPU/CPU, 여러 대 연결 가능)
```

| 폴더 | 역할 |
|---|---|
| [`nts/`](nts/README.md) | 웹 서버, 작업 스케줄러, 텍스트 처리, 오디오 패키징 |
| [`nts-worker/`](nts-worker/README.md) | 다른 PC에서도 실행할 수 있는 원격 TTS 워커 |

## 기술적으로 다룬 문제

- **긴 작업의 복구:** 문장 단위로 작업을 저장해, 워커가 꺼지면 다른 워커나 다시 켜진 워커가 이어서 처리합니다.
- **장치 선택:** 남은 VRAM과 RAM을 보고 GPU와 CPU 중 실행할 장치를 고릅니다.
- **API 한도 대응:** 공급자별 요청·토큰 한도에 맞춰 호출 간격을 조절합니다.
- **키 보호:** 화면에서 등록한 API 키는 암호화해 저장하고 다시 보여 주지 않습니다.

## 기술 스택

Python, FastAPI, SQLite, WebSocket, Docker Compose, FFmpeg, Qwen3-TTS, JavaScript

## 실행

```bash
cd nts
cp .env.example .env
docker compose up -d --build
```

음성 워커 설정은 [워커 문서](nts-worker/README.md)를 참고하세요.

## 진행도

- [x] 가져오기부터 MP3 패키징까지 전체 단계 구현
- [x] 원격 TTS 워커와 작업 이어받기
- [x] 여러 텍스트 AI 공급자 연결
- [x] 모의 API와 실제 FFmpeg·SQLite를 사용하는 자동 테스트

## TODO

- [ ] 짧은 CP949 텍스트의 인코딩 감지 정확도 개선
- [ ] 실제 GPU 환경의 음질·속도 측정 결과 정리
- [ ] 화자 분석 정확도 평가 데이터 확대

개발 과정에서 AI 코딩 도구를 활용했습니다.
