# Novel Audiobook Studio

[한국어](README.md) | [English](README.en.md)

A web service that turns novels into audiobooks. It identifies the speaker and emotion of each line, translates the text when needed, and reads it with a different voice for each character.

## Purpose

Turning a long novel into speech means knowing who is speaking, keeping each character's voice consistent across volumes, and resuming jobs that can run for days. This project splits that work into stages a person can review and connects them in one pipeline.

## Features

- Imports TXT, ZIP, PDF and image files, and detects text encoding and language automatically
- LLM-based speaker and emotion analysis with a review screen
- Translation that preserves the analysis of the original text
- Voice samples per character, with approved voices used to synthesize the book
- MP3 splitting, WebVTT subtitles and full-text search
- Multiple AI providers, model selection per stage and usage limits

## Architecture

```text
Browser ─▶ nts (FastAPI + web UI) ─▶ SQLite job queue ─▶ Text workers ─▶ External LLM APIs
                 │
                 └─ WebSocket ─▶ nts-worker (Qwen3-TTS, GPU/CPU, multiple machines)
```

| Folder | Role |
|---|---|
| [`nts/`](nts/README.md) | Web server, job scheduler, text processing and audio packaging |
| [`nts-worker/`](nts-worker/README.md) | Remote TTS worker that can run on another PC |

## Technical challenges

- **Recovering long jobs:** Work is saved sentence by sentence, so another worker or a restarted one can continue where the last one stopped.
- **Choosing a device:** The worker checks free VRAM and RAM to decide between GPU and CPU.
- **API limits:** Calls are paced to fit each provider's request and token limits.
- **Protecting keys:** API keys registered in the UI are stored encrypted and never shown again.

## Tech stack

Python, FastAPI, SQLite, WebSocket, Docker Compose, FFmpeg, Qwen3-TTS, JavaScript

## Getting started

```bash
cd nts
cp .env.example .env
docker compose up -d --build
```

See the [worker documentation](nts-worker/README.md) to set up a voice worker.

## Status

- [x] Every stage from import to MP3 packaging
- [x] Remote TTS workers and job recovery
- [x] Multiple text AI providers
- [x] Automated tests using mock APIs with real FFmpeg and SQLite

## TODO

- [ ] Improve encoding detection for short CP949 text
- [ ] Publish audio quality and speed measurements from real GPU hardware
- [ ] Expand the evaluation data for speaker analysis

AI coding tools were used during development.
