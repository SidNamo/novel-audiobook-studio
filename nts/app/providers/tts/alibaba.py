"""Alibaba Cloud Model Studio (DashScope, Singapore region) as a cloud TTS worker next to nts-worker (TASK-072).

The cloud worker runs inside the server's `worker` container (same process as the TTS dispatcher, own threads) and
leases rows of the SAME `tts_tasks` queue nts-worker processes lease – so the existing rules hold for both engines:
one model call = one row (task_key), the first result wins (worker_api._store_result), a lease that runs out puts
the row back for anybody, a restart hands its rows back at once. nts-worker needs no change.

Two Alibaba models only (product decision):
  voice-enrollment           voice registry: POST {base}/services/audio/tts/customization, model voice-enrollment,
                             input.action create_voice (target_model, prefix, audio = WAV data URI, language_hints)
                             | query_voice (status DEPLOYING → OK, UNDEPLOYED = refused) | list_voice | delete_voice
  qwen-audio-3.1-tts-plus    synthesis over the WebSocket inference API ({ws}/api-ws/v1/inference): run-task
                             (task_group audio, task tts, function SpeechSynthesizer, parameters voice / format pcm /
                             sample_rate / language_hints / instruction) → task-started → continue-task {text} →
                             finish-task → binary PCM frames → task-finished | task-failed
With only an API key the shared international gateway dashscope-intl.aliyuncs.com is used (the official SDK's
no-workspace fallback); ALIBABA_WORKSPACE_ID switches to the workspace gateway.

What each kind of row becomes on the cloud:
  caps    → answered from ALIBABA_LANGUAGES, no request
  clone   → (S8) the approved reference WAV is enrolled once per (clip sha256, model) – `cloud_voices` caches the
            voice id – and every sentence is synthesized with it (seed / max_new_tokens / batching: not supported,
            ignored)
  design  → (S6) Singapore has no Voice Design, so: ALIBABA_S6=auto (default) leaves it to nts-worker while one is
            online and takes it only when no nts-worker could work for REMOTE_NO_WORKER_WAIT_S; then a system voice
            of the character's gender (ALIBABA_S6_VOICE_FEMALE / _MALE) speaks the samples with the existing English
            VoiceDesign instruction as `instruction` (age, personality, manner). worker = never, cloud = always.
            The approved WAV is enrolled for S8 whichever engine made it (the same reference for both engines).

Cost / safety: daily character and voice limits and a monthly estimated cost limit (prices are .env values). On a
limit or an auth / balance / permission error the cloud worker pauses (phase waiting_resource + Korean reason) and
the rows stay in the queue for nts-worker. The API key is only ever sent in the Authorization header; errors and
logs carry codes and the key fingerprint, never the key.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import threading
import time
import uuid

import numpy as np

from app.storage.db import jdump, jload, new_id, utcnow

PROVIDER = "alibaba"
CLOUD_WORKER = "alibaba-cloud"                 # tts_tasks.worker_id of rows the cloud holds
CLOUD_NAME = "Alibaba Cloud (클라우드)"
CLOUD_DEVICE = "alibaba-cloud"
USAGE_STATE = "alibaba_usage"
CUSTOMIZATION_PATH = "/services/audio/tts/customization"
WS_INFERENCE_PATH = "/api-ws/v1/inference"
SAMPLE_RATE = 24000                            # what the rest of the pipeline (and nts-worker) produces
INSTRUCTION_MAX = 1000
READY_POLL_S = 2.0
READY_TIMEOUT_S = 180.0
HEARTBEAT_S = 5.0
CLEANUP_EVERY_S = 3600.0
LANG_CODES = {"chinese": "zh", "english": "en", "japanese": "ja", "korean": "ko", "german": "de", "french": "fr",
              "russian": "ru", "portuguese": "pt", "spanish": "es", "italian": "it"}


def lang_code(language: str | None) -> str | None:
    return LANG_CODES.get((language or "").lower())


def _prefix(seed: str) -> str:
    """voice-enrollment prefix: 1–10 lowercase letters / digits."""
    return "n" + hashlib.sha256(seed.encode()).hexdigest()[:9]


def endpoints(s) -> tuple[str, str]:
    """(HTTP base …/api/v1, WebSocket inference URL). ALIBABA_BASE_URL wins; else the workspace gateway when
    ALIBABA_WORKSPACE_ID is set; else the shared international gateway (API key only)."""
    if s.alibaba_base_url:
        base = s.alibaba_base_url.rstrip("/")
    elif s.alibaba_workspace_id:
        base = f"https://{s.alibaba_workspace_id}.ap-southeast-1.maas.aliyuncs.com/api/v1"
    else:
        base = "https://dashscope-intl.aliyuncs.com/api/v1"
    host = base.split("://", 1)[-1].split("/", 1)[0]
    ws = s.alibaba_ws_url or f"wss://{host}{WS_INFERENCE_PATH}"
    return base, ws


# ------------------------------------------------------------------ errors
class AlibabaError(Exception):
    """kind: auth | balance | permission | quota | model | rate | content | bad_ref | bad_request | server |
    network. `retry_after_s` is how long the cloud worker pauses (auth/balance/… pause the whole worker,
    content/bad_ref/bad_request concern one task)."""

    def __init__(self, kind: str, code: str, message_ko: str, *, status: int | None = None,
                 retry_after_s: float | None = None):
        super().__init__(f"{kind}:{code}")
        self.kind, self.code, self.message_ko, self.status, self.retry_after_s = kind, code, message_ko, status, retry_after_s


WORKER_PAUSE_KINDS = ("auth", "balance", "permission", "quota", "model", "rate")
TASK_KINDS = ("content", "bad_ref", "bad_request")   # this task cannot be done on the cloud → nts-worker

_MSG = {
    "auth": "Alibaba API 키가 거부되었습니다(InvalidApiKey/401). 싱가포르 지역 Model Studio에서 발급한 키인지, "
            ".env의 ALIBABA_API_KEY가 맞는지 확인하세요. 키를 고칠 때까지 클라우드 워커는 쉽니다.",
    "balance": "Alibaba Cloud 계정 잔액 부족/미납(Arrearage)으로 거부되었습니다. 결제 수단·잔액을 확인하세요. 그동안 "
               "작업은 nts-worker가 처리합니다.",
    "permission": "이 계정/키로 모델을 쓸 권한이 없습니다(AccessDenied). Model Studio 싱가포르 지역에서 서비스를 활성화하고 "
                  "모델 사용을 승인했는지 확인하세요.",
    "quota": "Alibaba 할당량(무료 할당·계정 한도)이 소진되었습니다(Throttling.AllocationQuota). 콘솔에서 확인하세요. "
             "그동안 작업은 nts-worker가 처리합니다.",
    "model": "모델 ID를 찾을 수 없습니다(Model.NotExist) – .env의 ALIBABA_TTS_MODEL / ALIBABA_VOICE_CLONE_MODEL을 "
             "Model Studio에 보이는 ID로 맞추세요.",
    "rate": "Alibaba 요청 속도 제한(429 Throttling) – 잠시 쉬었다가 자동으로 이어갑니다. 자주 나오면 "
            "ALIBABA_TTS_CONCURRENCY를 줄이세요.",
    "content": "Alibaba 콘텐츠 검사(DataInspectionFailed)에서 이 문장이 거부되었습니다 – 이 작업은 nts-worker에게 넘깁니다.",
    "bad_ref": "Alibaba가 이 참조 음성으로 목소리 등록을 거부했습니다(길이·형식 조건) – 이 인물의 문장은 nts-worker가 "
               "합성합니다.",
    "bad_request": "Alibaba가 요청을 거부했습니다(InvalidParameter) – 이 작업은 nts-worker에게 넘깁니다.",
    "server": "Alibaba 서버 오류/시간 초과 – 잠시 뒤 다시 시도합니다.",
    "network": "Alibaba 엔드포인트에 연결할 수 없습니다(네트워크) – 잠시 뒤 다시 시도합니다.",
}
_PAUSE_S = {"auth": 900.0, "balance": 1800.0, "permission": 1800.0, "quota": 3600.0, "model": 1800.0, "rate": 20.0,
            "server": 30.0, "network": 30.0}


def classify(status: int, code: str | None, headers=None, *, enrollment: bool = False) -> AlibabaError:
    code = str(code or "")
    low = code.lower()
    ra = None
    try:
        ra = float(headers.get("retry-after")) if headers and headers.get("retry-after") else None
    except (TypeError, ValueError):
        ra = None
    if status == 401 or code == "InvalidApiKey":
        kind = "auth"
    elif code == "Arrearage":
        kind = "balance"
    elif code.startswith("AccessDenied") or status == 403:
        kind = "permission"
    elif code == "Throttling.AllocationQuota" or "freetieronly" in low or ("quota" in low and status != 429
                                                                           and not code.startswith("Throttling.Rate")):
        kind = "quota"
    elif status == 429 or code.startswith("Throttling"):
        kind = "rate"
    elif code == "DataInspectionFailed":
        kind = "content"
    elif code == "Model.NotExist" or (status == 404 and "model" in low):
        kind = "model"
    elif status >= 500 or code in ("InternalError", "ServiceUnavailable", "GatewayTimeout"):
        kind = "server"
    elif status in (400, 404, 413, 422) or code.startswith("InvalidParameter"):
        kind = "bad_ref" if enrollment else "bad_request"
    else:
        kind = "server"
    return AlibabaError(kind, code or f"http_{status}", _MSG[kind], status=status,
                        retry_after_s=ra if ra is not None else _PAUSE_S.get(kind))


# ---------------------------------------------------------------- the client
def resample(x: np.ndarray, sr: int) -> np.ndarray:
    if sr == SAMPLE_RATE or len(x) == 0:
        return np.ascontiguousarray(x, dtype=np.float32)
    n = int(round(len(x) * SAMPLE_RATE / sr))
    t_old = np.arange(len(x), dtype=np.float64) / sr
    t_new = np.arange(n, dtype=np.float64) / SAMPLE_RATE
    return np.interp(t_new, t_old, x).astype(np.float32)


def pcm16_to_float(data: bytes) -> np.ndarray:
    if len(data) % 2:
        data = data[:-1]
    return np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768.0


def _ws_connect(url: str, headers: dict, timeout: float):
    from websockets.sync.client import connect
    return connect(url, additional_headers=headers, open_timeout=timeout, close_timeout=5, max_size=None)


class DashScopeClient:
    """HTTP (httpx) for the voice registry, WebSocket (websockets, already a server dependency) for synthesis.
    `transport` / `ws_connect` let tests put a fake DashScope behind it."""

    def __init__(self, settings, transport=None, ws_connect=None):
        import httpx
        self.s = settings
        self.base, self.ws_url = endpoints(settings)
        self._http = httpx.Client(timeout=settings.alibaba_timeout_s, transport=transport)
        self._ws_connect = ws_connect or _ws_connect
        self.last_usage: dict | None = None        # `usage` of the last registry answer (cost trace, shown)

    def close(self) -> None:
        self._http.close()

    def _headers(self) -> dict:
        if not self.s.alibaba_api_key:
            raise AlibabaError("auth", "no_api_key", "ALIBABA_API_KEY(또는 DASHSCOPE_API_KEY)가 .env에 없습니다 – "
                                                     "클라우드 워커는 쉽니다.")
        h = {"Authorization": f"Bearer {self.s.alibaba_api_key}"}
        if self.s.alibaba_workspace_id:
            h["X-DashScope-WorkSpace"] = self.s.alibaba_workspace_id
        return h

    # ------------------------------------------------------------ registry
    def _post(self, action: str, fields: dict, *, enrollment: bool = False) -> dict:
        import httpx
        body = {"model": self.s.alibaba_voice_clone_model, "input": {**fields, "action": action}}
        try:
            r = self._http.post(self.base + CUSTOMIZATION_PATH, json=body,
                                headers={**self._headers(), "Content-Type": "application/json"})
        except httpx.TimeoutException:
            raise AlibabaError("server", "timeout", _MSG["server"], retry_after_s=_PAUSE_S["server"]) from None
        except httpx.HTTPError:
            raise AlibabaError("network", "connect_error", _MSG["network"], retry_after_s=_PAUSE_S["network"]) from None
        try:
            data = r.json()
        except ValueError:
            data = {}
        data = data if isinstance(data, dict) else {}
        if r.status_code != 200 or (data.get("code") and not data.get("output")):
            raise classify(r.status_code if r.status_code != 200 else 400, data.get("code"), r.headers,
                           enrollment=enrollment)
        if isinstance(data.get("usage"), dict):
            self.last_usage = {k: v for k, v in data["usage"].items() if isinstance(v, (int, float, str))}
        return data.get("output") or {}

    def enroll(self, wav: bytes, preferred_name: str, language: str | None, stop=None) -> str:
        inp = {"target_model": self.s.alibaba_tts_model, "prefix": _prefix(preferred_name),
               "audio": "data:audio/wav;base64," + base64.b64encode(wav).decode()}
        code = lang_code(language)
        if code:
            inp["language_hints"] = [code]
        out = self._post("create_voice", inp, enrollment=True)
        voice = out.get("voice_id") or out.get("voice")
        if not voice:
            raise AlibabaError("server", "no_voice", "Alibaba 목소리 등록 응답에 voice_id가 없습니다.")
        voice = str(voice)
        try:
            self.wait_ready(voice, stop)
        except AlibabaError:
            try:                       # a voice that never becomes usable would count against the account limit
                self.delete(voice)
            except AlibabaError:
                pass
            raise
        return voice

    def wait_ready(self, voice: str, stop=None) -> None:
        t0 = time.monotonic()
        while True:
            st = str(self._post("query_voice", {"voice_id": voice}).get("status") or "OK").upper()
            if st == "OK":
                return
            if st != "DEPLOYING":
                raise AlibabaError("bad_ref", f"voice_{st.lower()}"[:40],
                                   f"Alibaba가 등록한 목소리를 쓸 수 없는 상태로 돌려줬습니다({st}) – 이 인물의 문장은 "
                                   "nts-worker에게 넘깁니다.")
            if time.monotonic() - t0 > READY_TIMEOUT_S:
                raise AlibabaError("server", "voice_not_ready", "Alibaba 목소리 준비(DEPLOYING)가 너무 오래 걸립니다 – "
                                                                "잠시 뒤 다시 시도합니다.", retry_after_s=60.0)
            if stop is not None:
                if stop.wait(READY_POLL_S):
                    raise AlibabaError("server", "stopping", "중지 중", retry_after_s=1.0)
            else:
                time.sleep(READY_POLL_S)

    def delete(self, voice: str) -> None:
        self._post("delete_voice", {"voice_id": voice})

    def list_voices(self, page_size: int = 1) -> dict:
        """Free call used by the settings screen's key check (lists voices, creates nothing)."""
        return self._post("list_voice", {"page_index": 0, "page_size": page_size})

    # ------------------------------------------------------------ synthesis
    def synthesize(self, text: str, voice: str, language: str | None, instruction: str | None = None
                   ) -> tuple[np.ndarray, int]:
        """One sentence over the WebSocket inference API → float32 mono at SAMPLE_RATE."""
        params: dict = {"voice": voice, "format": "pcm", "sample_rate": SAMPLE_RATE, "text_type": "PlainText"}
        code = lang_code(language)
        if code:
            params["language_hints"] = [code]
        if instruction:
            params["instruction"] = instruction[:INSTRUCTION_MAX]
        tid = uuid.uuid4().hex

        def frame(action, payload):
            return json.dumps({"header": {"action": action, "task_id": tid, "streaming": "duplex"},
                               "payload": payload})
        try:
            ws = self._ws_connect(self.ws_url, self._headers(), self.s.alibaba_timeout_s)
        except AlibabaError:
            raise
        except Exception as e:  # noqa: BLE001 – handshake refused (status) / network
            st = getattr(getattr(e, "response", None), "status_code", None)
            if st:
                raise classify(int(st), None) from None
            raise AlibabaError("network", "ws_connect_error", _MSG["network"], retry_after_s=_PAUSE_S["network"]) from None
        audio = bytearray()
        try:
            ws.send(frame("run-task", {"task_group": "audio", "task": "tts", "function": "SpeechSynthesizer",
                                       "model": self.s.alibaba_tts_model, "parameters": params, "input": {}}))
            started = False
            deadline = time.monotonic() + max(30.0, self.s.alibaba_timeout_s)
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AlibabaError("server", "ws_timeout", _MSG["server"], retry_after_s=_PAUSE_S["server"])
                try:
                    msg = ws.recv(timeout=left)
                except TimeoutError:
                    raise AlibabaError("server", "ws_timeout", _MSG["server"], retry_after_s=_PAUSE_S["server"]) from None
                if isinstance(msg, (bytes, bytearray)):
                    audio += msg
                    continue
                ev = json.loads(msg)
                hd = ev.get("header") or {}
                event = hd.get("event")
                if event == "task-failed":
                    raise classify(400, hd.get("error_code"))
                if event == "task-started" and not started:
                    started = True
                    ws.send(frame("continue-task", {"input": {"text": text}}))
                    ws.send(frame("finish-task", {"input": {}}))
                elif event == "task-finished":
                    break
        except AlibabaError:
            raise
        except Exception:  # noqa: BLE001 – connection dropped mid-task
            raise AlibabaError("network", "ws_closed", _MSG["network"], retry_after_s=_PAUSE_S["network"]) from None
        finally:
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass
        if not audio:
            raise AlibabaError("server", "no_audio", "Alibaba가 오디오 없이 작업을 끝냈습니다 – 다시 시도합니다.")
        return pcm16_to_float(bytes(audio)), SAMPLE_RATE


# -------------------------------------------------------------- usage / limits
def _day(now: dt.datetime | None = None) -> str:
    return (now or dt.datetime.now(dt.timezone.utc)).strftime("%Y-%m-%d")


class Usage:
    """Per-day counters in app_state (UTC days, the last 62 kept): chars, clones (voices registered), requests,
    cost (USD est.)."""

    def __init__(self, ctx):
        self.ctx = ctx
        self._lock = threading.Lock()

    def _all(self) -> dict:
        return self.ctx.db.get_state(USAGE_STATE, {}) or {}

    def add(self, *, chars: int = 0, clones: int = 0, requests: int = 0) -> None:
        s = self.ctx.settings
        cost = chars / 10_000.0 * s.alibaba_price_per_10k_chars_usd + clones * s.alibaba_price_voice_clone_usd
        with self._lock, self.ctx.db.tx():
            st = self._all()
            days = st.setdefault("days", {})
            d = days.setdefault(_day(), {"chars": 0, "clones": 0, "requests": 0, "cost_usd": 0.0})
            d["chars"] = int(d.get("chars") or 0) + int(chars)
            d["clones"] = int(d.get("clones") or 0) + int(clones)
            d["requests"] = int(d.get("requests") or 0) + int(requests)
            d["cost_usd"] = round(float(d.get("cost_usd") or 0) + cost, 6)
            for k in sorted(days)[:-62]:
                days.pop(k, None)
            self.ctx.db.set_state(USAGE_STATE, st)

    def today(self) -> dict:
        d = (self._all().get("days") or {}).get(_day()) or {}
        return {"chars": int(d.get("chars") or 0), "clones": int(d.get("clones") or 0),
                "requests": int(d.get("requests") or 0), "cost_usd": round(float(d.get("cost_usd") or 0), 4)}

    def month(self) -> dict:
        pre = _day()[:7]
        days = [v for k, v in (self._all().get("days") or {}).items() if k.startswith(pre)]
        return {"month": pre, "chars": sum(int(v.get("chars") or 0) for v in days),
                "voices": sum(int(v.get("clones") or 0) for v in days),
                "cost_usd": round(sum(float(v.get("cost_usd") or 0) for v in days), 4)}

    def limit_reason(self, need_chars: int = 0, need_voices: int = 0) -> tuple[str, str] | None:
        """(code, Korean reason) when this call would cross a limit."""
        s = self.ctx.settings
        t, m = self.today(), self.month()
        if s.alibaba_daily_char_limit and t["chars"] + need_chars > s.alibaba_daily_char_limit:
            return ("daily_char_limit", f"오늘(UTC) 합성 글자 수 한도에 닿았습니다: {t['chars']:,} / "
                                        f"{s.alibaba_daily_char_limit:,}자(ALIBABA_DAILY_CHAR_LIMIT). 내일 0시(UTC)에 다시 "
                                        "시작합니다 – 그동안 작업은 nts-worker가 처리합니다.")
        if need_voices and s.alibaba_daily_voice_limit and t["clones"] + need_voices > s.alibaba_daily_voice_limit:
            return ("daily_voice_limit", f"오늘(UTC) 목소리 등록 한도에 닿았습니다: {t['clones']} / "
                                         f"{s.alibaba_daily_voice_limit}개(ALIBABA_DAILY_VOICE_LIMIT) – 이미 등록한 목소리의 "
                                         "문장은 계속 합성하고, 새 목소리가 필요한 문장은 nts-worker가 처리합니다.")
        est = need_chars / 10_000.0 * s.alibaba_price_per_10k_chars_usd + need_voices * s.alibaba_price_voice_clone_usd
        if s.alibaba_monthly_cost_limit_usd and m["cost_usd"] + est > s.alibaba_monthly_cost_limit_usd:
            return ("monthly_cost_limit", f"이번 달(UTC) 추정 비용 한도에 닿았습니다: ${m['cost_usd']:.2f} / "
                                          f"${s.alibaba_monthly_cost_limit_usd:.2f}(ALIBABA_MONTHLY_COST_LIMIT_USD, "
                                          "추정치) – 그동안 작업은 nts-worker가 처리합니다.")
        return None


# ----------------------------------------------------------------- helpers
def cloud_status_row(ctx) -> dict | None:
    from app.providers.tts.remote import worker_status_id
    r = ctx.db.one("SELECT * FROM worker_status WHERE worker_id=?", (worker_status_id(CLOUD_WORKER),))
    return {**r, "info": jload(r["info"], {}) or {}} if r else None


def cloud_paused(ctx) -> bool:
    r = cloud_status_row(ctx)
    return r is None or bool(r["info"].get("stopped_at")) or r["info"].get("phase") == "waiting_resource"


def prefer_cutoff(ctx) -> str | None:
    """ISO time before which a prefer='cloud' row (acting instruction) may go to nts-worker; None = no hold (the
    cloud is off, paused or gone – then nobody waits for it)."""
    s = ctx.settings
    if not s.alibaba_tts_enabled or s.alibaba_expression != "instruction" or cloud_paused(ctx):
        return None
    r = cloud_status_row(ctx)
    if not r or _age_s(r.get("heartbeat_at")) > max(30.0, 6 * HEARTBEAT_S):
        return None
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=s.alibaba_prefer_wait_s)).isoformat(
        timespec="milliseconds")


def blocked_kinds(ctx) -> set[str]:
    """ALIBABA_TTS_MODE=only: kinds nts-workers do not get while the cloud worker can work (a paused cloud – limit,
    key, balance – lets a connected nts-worker take the queue instead of everything standing still). S6 design
    stays with nts-worker unless ALIBABA_S6=cloud (VoiceDesign probes too – they belong to the worker's model)."""
    s = ctx.settings
    if not (s.alibaba_tts_enabled and s.alibaba_tts_mode == "only") or cloud_paused(ctx):
        return set()
    return {"clone", "design", "caps"} if s.alibaba_s6 == "cloud" else {"clone"}


def blocks_nts_workers(ctx) -> bool:
    return bool(blocked_kinds(ctx))


def able_nts_workers(ctx) -> list[dict]:
    from app.providers.tts.remote import STUCK_PHASES, online_workers, user_disabled
    return [w for w in online_workers(ctx) if not w["info"].get("cloud")
            and w["info"].get("phase") not in STUCK_PHASES and not user_disabled(ctx, w)]


def remaining(s, t: dict, m: dict) -> dict:
    return {"chars": (max(0, s.alibaba_daily_char_limit - t["chars"]) if s.alibaba_daily_char_limit else None),
            "voices": (max(0, s.alibaba_daily_voice_limit - t["clones"]) if s.alibaba_daily_voice_limit else None),
            "cost_usd": (round(max(0.0, s.alibaba_monthly_cost_limit_usd - m["cost_usd"]), 4)
                         if s.alibaba_monthly_cost_limit_usd else None)}


def status(ctx) -> dict:
    """Settings screen / dashboard numbers (no secrets)."""
    s = ctx.settings
    u = Usage(ctx)
    t, m = u.today(), u.month()
    row = cloud_status_row(ctx)
    info = (row or {}).get("info") or {}
    voices = {r["state"]: r["n"] for r in ctx.db.all("SELECT state, COUNT(*) AS n FROM cloud_voices WHERE provider=? "
                                                     "GROUP BY state", (PROVIDER,))}
    base, ws = endpoints(s)
    return {"enabled": s.alibaba_tts_enabled, "mode": s.alibaba_tts_mode, "concurrency": s.alibaba_tts_concurrency,
            "s6": s.alibaba_s6, "s6_voices": {"female": s.alibaba_s6_voice_female, "male": s.alibaba_s6_voice_male},
            "key_configured": bool(s.alibaba_api_key), "key_fingerprint": s.alibaba_key_fingerprint,
            "key_missing_notice": ("Alibaba API 키가 비어 있음 – .env의 ALIBABA_API_KEY에 키를 넣고 "
                                   "`docker compose up -d --force-recreate` 하면 바로 동작합니다(그동안 nts-worker가 처리)."
                                   if s.alibaba_tts_enabled and not s.alibaba_api_key else None),
            "base_url": base, "ws_url": ws, "workspace": bool(s.alibaba_workspace_id),
            "tts_model": s.alibaba_tts_model, "clone_model": s.alibaba_voice_clone_model, "today": t, "month": m,
            "limits": {"daily_chars": s.alibaba_daily_char_limit, "daily_voices": s.alibaba_daily_voice_limit,
                       "monthly_cost_usd": s.alibaba_monthly_cost_limit_usd},
            "remaining": remaining(s, t, m),
            "prices": {"per_10k_chars_usd": s.alibaba_price_per_10k_chars_usd,
                       "voice_clone_usd": s.alibaba_price_voice_clone_usd},
            "voices": {"active": voices.get("active", 0), "deleted": voices.get("deleted", 0),
                       "unsupported": voices.get("unsupported", 0)},
            "phase": info.get("phase"), "waiting_reason": info.get("waiting_reason"),
            "last_error": info.get("last_error"), "enroll_usage": info.get("enroll_usage"),
            "heartbeat_at": (row or {}).get("heartbeat_at"), "check": ctx.db.get_state("alibaba_check")}


def check_connection(ctx, transport=None) -> dict:
    """Settings button: one free `list_voice` call (creates / synthesizes nothing). Never returns the key."""
    s = ctx.settings
    res: dict = {"ok": False, "base_url": endpoints(s)[0], "key_fingerprint": s.alibaba_key_fingerprint,
                 "checked_at": utcnow()}
    if not s.alibaba_api_key:
        res.update(state="missing", error="ALIBABA_API_KEY(또는 DASHSCOPE_API_KEY)가 .env에 없습니다.")
    else:
        cl = DashScopeClient(s, transport=transport)
        try:
            cl.list_voices(1)
            res.update(ok=True, state="ok")
        except AlibabaError as e:
            res.update(state=e.kind, code=e.code, error=e.message_ko)
        finally:
            cl.close()
    ctx.db.set_state("alibaba_check", res)
    return res


def system_voice(s, instruct: str) -> tuple[str, str]:
    """(voice, gender) of the S6 system voice: the VoiceDesign instruction starts with the gender (auto_prompt)."""
    head = (instruct or "").lstrip().lower()
    if head.startswith("a male") or " male " in head[:40] and "female" not in head[:40]:
        return s.alibaba_s6_voice_male, "male"
    return s.alibaba_s6_voice_female, "female"


# ------------------------------------------------------------------ worker
class CloudWorker:
    """Leases tts_tasks rows like an nts-worker and runs them on Alibaba Cloud. `run_forever` starts
    ALIBABA_TTS_CONCURRENCY slot threads plus a heartbeat thread; `step()` does one task synchronously (tests)."""

    def __init__(self, ctx, transport=None, ws_connect=None, stop_event: threading.Event | None = None):
        self.ctx = ctx
        self.s = ctx.settings
        self.client = DashScopeClient(self.s, transport=transport, ws_connect=ws_connect)
        self.usage = Usage(ctx)
        self._stop = stop_event or threading.Event()
        self._lock = threading.Lock()
        self._ref_locks: dict[str, threading.Lock] = {}
        self._held: dict[str, str] = {}               # task id → kind (leases renewed by the heartbeat)
        self._skip: dict[str, str] = {}               # task id → reason the cloud cannot do it (left to nts-worker)
        self._pause_until = 0.0
        self._pause: tuple[str, str] | None = None    # (code, Korean reason)
        self._last_error: dict | None = None
        self._phase = "idle"
        self._shown = ("", utcnow())                  # phase shown on the worker screen and since when
        self._started = utcnow()
        self._done = 0
        self._last_cleanup = 0.0
        self._no_worker_since: float | None = None

    # ---------------------------------------------------------- lifecycle
    def stop(self) -> None:
        self._stop.set()

    def start(self) -> list[threading.Thread]:
        self._hello()
        ts = [threading.Thread(target=self._heartbeat_loop, name="alibaba-heartbeat", daemon=True)]
        ts += [threading.Thread(target=self._slot_loop, name=f"alibaba-slot-{i}", daemon=True)
               for i in range(self.s.alibaba_tts_concurrency)]
        for t in ts:
            t.start()
        return ts

    def run_forever(self) -> None:
        ts = self.start()
        self._stop.wait()
        for t in ts:
            t.join(timeout=30)
        self._bye()

    def _hello(self) -> None:
        """Rows a previous run of the cloud worker held (container restart) go back to the queue at once."""
        from app.api.worker_api import _requeue_worker
        n = _requeue_worker(self.ctx, CLOUD_WORKER, count_attempt=True)
        self._write_status(hello=True)
        self.ctx.log.app("alibaba_worker_start", message=f"Alibaba cloud TTS worker started (mode "
                         f"{self.s.alibaba_tts_mode}, S6 {self.s.alibaba_s6}, {self.s.alibaba_tts_concurrency} slot(s), "
                         f"model {self.s.alibaba_tts_model}, key {self.s.alibaba_key_fingerprint or 'missing'})"
                         + (f"; {n} task(s) of its previous run queued again" if n else ""), counts={"requeued": n})

    def _bye(self) -> None:
        from app.api.worker_api import _requeue_worker
        n = _requeue_worker(self.ctx, CLOUD_WORKER, count_attempt=False)
        self._write_status(stopped=True)
        self.client.close()
        self.ctx.log.app("alibaba_worker_stop", message="Alibaba cloud TTS worker stopped"
                         + (f"; {n} task(s) queued again" if n else ""), counts={"requeued": n})

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(HEARTBEAT_S):
            try:
                self.heartbeat()
            except Exception as e:  # noqa: BLE001 – a DB hiccup must not end the heartbeat
                self.ctx.log.error("alibaba_heartbeat_failed", e, retryable=True)

    def heartbeat(self) -> None:
        with self._lock:
            ids = list(self._held)
        if ids:
            qs = ",".join("?" * len(ids))
            with self.ctx.db.tx():
                self.ctx.db.execute(f"UPDATE tts_tasks SET lease_until=? WHERE id IN ({qs}) AND worker_id=? AND "
                                    "state='running'", (time.time() + self.s.remote_task_lease_s, *ids, CLOUD_WORKER))
        self._write_status()
        if time.time() - self._last_cleanup > CLEANUP_EVERY_S:
            self._last_cleanup = time.time()
            try:
                self.cleanup()
            except Exception as e:  # noqa: BLE001
                self.ctx.log.error("alibaba_cleanup_failed", e, retryable=True)

    def _slot_loop(self) -> None:
        while not self._stop.is_set():
            try:
                worked = self.step()
            except Exception as e:  # noqa: BLE001 – keep the slot alive; the task (if any) was released
                self.ctx.log.error("alibaba_slot_error", e, retryable=True)
                worked = False
            if not worked:
                self._stop.wait(0.5)

    # ---------------------------------------------------------- status row
    def _set_phase(self, phase: str) -> None:
        self._phase = phase

    def _write_status(self, *, hello: bool = False, stopped: bool = False) -> None:
        from app.providers.tts.remote import REMOTE_ROLE, worker_status_id
        t, m = self.usage.today(), self.usage.month()
        paused = self.paused_reason()
        with self._lock:
            busy = len(self._held)
        phase = "stopped" if stopped else ("waiting_resource" if paused else self._phase if busy else "idle")
        if phase != self._shown[0]:
            self._shown = (phase, utcnow())
        info = {"name": CLOUD_NAME, "cloud": True, "remote": True, "device": CLOUD_DEVICE, "transport": "cloud",
                "phase": phase, "phase_since": self._shown[1],
                "busy": bool(busy), "tasks": busy, "waiting_reason": paused[1] if paused else None,
                "model": self.s.alibaba_tts_model, "max_batch": 1, "done_total": self._done,
                "started_at": self._started, "version": "dashscope",
                "cloud_info": {"mode": self.s.alibaba_tts_mode, "s6": self.s.alibaba_s6,
                               "concurrency": self.s.alibaba_tts_concurrency,
                               "tts_model": self.s.alibaba_tts_model, "clone_model": self.s.alibaba_voice_clone_model,
                               "today": t, "month": m, "remaining": remaining(self.s, t, m),
                               "limits": {"daily_chars": self.s.alibaba_daily_char_limit,
                                          "daily_voices": self.s.alibaba_daily_voice_limit,
                                          "monthly_cost_usd": self.s.alibaba_monthly_cost_limit_usd},
                               "pause_code": paused[0] if paused else None,
                               "key_configured": bool(self.s.alibaba_api_key)},
                "last_error": self._last_error, "enroll_usage": self.client.last_usage,
                "stopping": bool(stopped), "stopped_at": utcnow() if stopped else None}
        sid = worker_status_id(CLOUD_WORKER)
        with self.ctx.db.tx():
            prev = self.ctx.db.one("SELECT info FROM worker_status WHERE worker_id=?", (sid,))
            old = jload(prev["info"], {}) if prev else {}
            merged = {**old, **info}
            if hello or not merged.get("hello_at"):
                merged["hello_at"] = utcnow()
            self.ctx.db.execute("INSERT INTO worker_status(worker_id,role,heartbeat_at,info) VALUES(?,?,?,?) "
                                "ON CONFLICT(worker_id) DO UPDATE SET role=excluded.role, "
                                "heartbeat_at=excluded.heartbeat_at, info=excluded.info",
                                (sid, REMOTE_ROLE, utcnow(), jdump(merged)))

    # ---------------------------------------------------------- pausing
    def paused_reason(self) -> tuple[str, str] | None:
        from app import worker_toggles as WT
        if not WT.enabled(self.ctx, WT.ALIBABA):   # TASK-079: switched off on the worker screen
            return ("user_disabled", "사용자가 끔 – 워커 화면에서 [사용 중]으로 켜면 바로 다시 작업을 받습니다. 그동안 켜진 "
                                     "nts-worker가 처리합니다(지금 합성 중인 문장은 끝냄).")
        if not self.s.alibaba_api_key:
            return ("no_api_key", "Alibaba API 키가 비어 있음 – .env의 ALIBABA_API_KEY(또는 DASHSCOPE_API_KEY)에 키를 넣고 "
                                  "컨테이너를 다시 만들면 바로 동작합니다. 그동안 클라우드 워커는 쉬고 nts-worker가 처리합니다.")
        if self._pause and time.time() < self._pause_until:
            return self._pause
        return self.usage.limit_reason()

    def _pause_for(self, code: str, reason: str, seconds: float) -> None:
        first = self._pause is None or self._pause[0] != code or time.time() >= self._pause_until
        self._pause, self._pause_until = (code, reason), time.time() + max(1.0, seconds)
        if first:
            self.ctx.log.app("alibaba_paused", level="WARNING", message=f"cloud worker paused {int(seconds)} s: {code}",
                             error_code=code, counts={"pause_s": int(seconds)})
        try:
            self._write_status()
        except Exception:  # noqa: BLE001 – display only
            pass

    def _error(self, e: AlibabaError, task: dict | None) -> None:
        self._last_error = {"kind": e.kind, "code": e.code[:60], "status": e.status, "at": utcnow(),
                            "message": e.message_ko[:300], "task_kind": (task or {}).get("kind")}
        self.ctx.log.error("alibaba_request_failed", message=f"{e.kind} {e.code} (HTTP {e.status})",
                           error_code=e.code[:60], retryable=e.kind not in TASK_KINDS,
                           unit_id=(task or {}).get("id"), job_id=(task or {}).get("job_id"),
                           stage_id=(task or {}).get("stage"), provider=PROVIDER)

    # ---------------------------------------------------------- claiming
    def _others(self) -> bool:
        """Can an nts-worker take what the cloud leaves? (in mode only: not the kinds blocked for it)"""
        return self.s.alibaba_tts_mode != "only" and bool(able_nts_workers(self.ctx))

    def should_take_work(self) -> bool:
        mode = self.s.alibaba_tts_mode
        if mode in ("both", "only"):
            return True
        if not able_nts_workers(self.ctx):          # fallback: nobody else can work
            return True
        oldest = self.ctx.db.scalar("SELECT MIN(created_at) FROM tts_tasks WHERE state='queued' AND urgent=1")
        return bool(oldest) and _age_s(oldest) >= self.s.alibaba_fallback_after_s

    def _s6_on_cloud(self, t: dict) -> bool:
        """ALIBABA_S6: worker = never, cloud = always, auto = only when no nts-worker could work for
        REMOTE_NO_WORKER_WAIT_S (a worker that reconnects in the meantime gets the S6 sample as before)."""
        mode = self.s.alibaba_s6
        if mode == "cloud":
            return True
        if mode == "worker":
            return False
        if able_nts_workers(self.ctx):
            self._no_worker_since = None
            return False
        now = time.monotonic()
        self._no_worker_since = self._no_worker_since or now
        wait = self.s.remote_no_worker_wait_s
        # the row waited that long, and no worker for a few seconds at least (not a reconnect blip)
        return _age_s(t["created_at"]) >= wait and now - self._no_worker_since >= min(5.0, wait)

    def _can_handle(self, t: dict, payload: dict, others: bool) -> str | None:
        """None = the cloud takes it; else why it stays for nts-worker."""
        if t["id"] in self._skip:
            return self._skip[t["id"]]
        design_type = t["kind"] == "design" or (t["kind"] == "caps" and t["model_type"] == "voice_design")
        if design_type and not self._s6_on_cloud(t):
            return "s6_worker"
        if t["kind"] == "caps":
            return None
        lang = (t["language"] or "").lower()
        if lang and lang not in self.s.alibaba_language_list() and others:
            return "language"
        if t["kind"] == "clone":
            sha = (payload.get("voice") or {}).get("ref_sha256")
            if sha and others and self.ctx.db.one(
                    "SELECT 1 FROM cloud_voices WHERE provider=? AND kind='clone' AND ref_sha256=? AND target_model=? "
                    "AND state='unsupported'", (PROVIDER, sha, self.s.alibaba_tts_model)):
                return "bad_ref"
        return None

    def _need(self, t: dict, payload: dict) -> tuple[int, int]:
        chars = sum(len(x) for x in payload.get("texts") or [])
        if t["kind"] == "clone":
            sha = (payload.get("voice") or {}).get("ref_sha256")
            return chars, 0 if self._cached_voice(sha) else 1
        return chars, 0

    def claim(self) -> dict | None:
        from app.api.worker_api import _claimable_sql
        from app.providers.tts.remote import ACTIVE_JOB_STATES, expire_leases
        if self.paused_reason() or not self.should_take_work():
            return None
        expire_leases(self.ctx)
        models = [m for m in (self.s.qwen_voice_design_model, self.s.qwen_tts_model) if m]
        if not models:
            return None
        kinds = ("caps", "clone", "design")
        rows = self.ctx.db.all(_claimable_sql(len(kinds), len(models)) + " ORDER BY t.urgent DESC, "
                               "IFNULL(b.priority,0) ASC, t.created_at ASC LIMIT 40",
                               (*kinds, *models, *ACTIVE_JOB_STATES))
        others = self._others()
        for t in rows:
            payload = jload(t["payload"], {}) or {}
            if self._can_handle(t, payload, others):
                continue
            need_c, need_v = self._need(t, payload)
            lim = self.usage.limit_reason(need_c, need_v)
            if lim:
                if need_v and not self.usage.limit_reason(need_c, 0):
                    continue            # out of new voices only: sentences of voices already registered go on
                self._pause_for(lim[0], lim[1], 60.0)
                return None
            with self.ctx.db.tx():
                n = self.ctx.db.execute("UPDATE tts_tasks SET state='running', worker_id=?, lease_until=?, claimed_at=?, "
                                        "attempts=attempts+1, updated_at=? WHERE id=? AND state='queued'",
                                        (CLOUD_WORKER, time.time() + self.s.remote_task_lease_s, utcnow(), utcnow(),
                                         t["id"])).rowcount
            if n == 1:
                with self._lock:
                    self._held[t["id"]] = t["kind"]
                return {**t, "payload": payload}
        return None

    def step(self) -> bool:
        t = self.claim()
        if t is None:
            return False
        try:
            self.process(t)
        finally:
            with self._lock:
                self._held.pop(t["id"], None)
        return True

    # ---------------------------------------------------------- processing
    def process(self, t: dict) -> None:
        from app.api.worker_api import do_fail, do_release
        start = time.monotonic()
        self._set_phase("voice_design" if t["kind"] == "design" else "synth")
        try:
            if t["kind"] == "caps":
                self._finish(t, [], start, extra={"model_type": t["model_type"],
                                                  "languages": self.s.alibaba_language_list()})
                return
            if t["kind"] == "design":
                wavs, extra = self._design(t)
            else:
                wavs, extra = self._clone(t), {}
            self._finish(t, wavs, start, extra=extra)
        except AlibabaError as e:
            self._error(e, t)
            if e.kind in TASK_KINDS:
                if not self._others():          # nobody else can do it: fail with a clear reason (S6/S8 report it)
                    do_fail(self.ctx, t["id"], {"worker_id": CLOUD_WORKER, "code": f"alibaba_{e.kind}",
                                                "error": f"{e.message_ko} ({e.code})", "retryable": False})
                    return
                self._skip[t["id"]] = e.kind
                do_release(self.ctx, {"worker_id": CLOUD_WORKER, "tasks": [t["id"]]})
                return
            do_release(self.ctx, {"worker_id": CLOUD_WORKER, "tasks": [t["id"]]})
            self._pause_for(e.code, e.message_ko, float(e.retry_after_s or 30.0))
        except Exception as e:  # noqa: BLE001 – unexpected: give the task back, let the slot go on
            self.ctx.log.error("alibaba_task_error", e, retryable=True, unit_id=t["id"])
            do_release(self.ctx, {"worker_id": CLOUD_WORKER, "tasks": [t["id"]]})

    def _finish(self, t: dict, wavs: list[np.ndarray], start: float, extra: dict | None = None) -> None:
        from fastapi import HTTPException

        from app.api.worker_api import _store_result
        data = b"".join(np.ascontiguousarray(w, dtype="<f4").tobytes() for w in wavs)
        meta = {"sha256": hashlib.sha256(data).hexdigest(), "lengths": [int(len(w)) for w in wavs],
                "sample_rate": SAMPLE_RATE, "wall_ms": int((time.monotonic() - start) * 1000),
                "device": CLOUD_DEVICE, "worker_name": CLOUD_NAME, "batch": 1, **(extra or {})}
        try:
            r = _store_result(self.ctx, t["id"], CLOUD_WORKER, meta, data)
        except HTTPException:
            return                      # swept meanwhile: nobody waits for it
        if r.get("accepted"):
            self._done += 1

    def _design(self, t: dict) -> tuple[list[np.ndarray], dict]:
        """S6 without a VoiceDesign: a system voice of the character's gender + the VoiceDesign instruction."""
        p = t["payload"]
        voice, gender = system_voice(self.s, p.get("instruct") or "")
        wavs = []
        for text in p["texts"]:
            w, _ = self.client.synthesize(text, voice, t["language"], p.get("instruct"))
            self.usage.add(chars=len(text), requests=1)
            wavs.append(w)
        return wavs, {"engine": "alibaba", "system_voice": voice, "system_voice_gender": gender,
                      "tts_model": self.s.alibaba_tts_model}

    def _cached_voice(self, sha: str | None) -> str | None:
        if not sha:
            return None
        r = self.ctx.db.one("SELECT voice FROM cloud_voices WHERE provider=? AND kind='clone' AND ref_sha256=? AND "
                            "target_model=? AND state='active' ORDER BY created_at DESC LIMIT 1",
                            (PROVIDER, sha, self.s.alibaba_tts_model))
        return r["voice"] if r else None

    def _clone_voice(self, ref: dict, ref_path: str | None, lang: str | None) -> str:
        sha = ref.get("ref_sha256")
        with self._lock:
            lk = self._ref_locks.setdefault(sha or "", threading.Lock())
        with lk:                                   # two slots with sentences of one voice enroll it once
            got = self._cached_voice(sha)
            if got:
                return got
            if not ref_path or not self.ctx.files.exists(ref_path):
                raise AlibabaError("bad_ref", "ref_missing", "참조 음성 파일이 없습니다 – 이 작업은 nts-worker에게 넘깁니다.")
            wav = self.ctx.files.read_bytes(ref_path)
            if sha and hashlib.sha256(wav).hexdigest() != sha:
                raise AlibabaError("bad_ref", "ref_changed", "참조 음성 파일이 승인 때와 다릅니다 – nts-worker에게 넘깁니다.")
            lim = self.usage.limit_reason(0, 1)
            if lim:
                raise AlibabaError("quota", lim[0], lim[1], retry_after_s=300.0)
            try:
                voice = self.client.enroll(wav, sha or "x", lang, self._stop)
            except AlibabaError as e:
                if e.kind == "bad_ref":
                    with self.ctx.db.tx():
                        self.ctx.db.insert("cloud_voices", {"id": new_id("cv"), "provider": PROVIDER, "kind": "clone",
                                                            "voice": None, "target_model": self.s.alibaba_tts_model,
                                                            "ref_sha256": sha, "state": "unsupported",
                                                            "error_code": e.code[:60], "created_at": utcnow()})
                raise
            self.usage.add(clones=1, requests=1)
            with self.ctx.db.tx():
                self.ctx.db.insert("cloud_voices", {"id": new_id("cv"), "provider": PROVIDER, "kind": "clone",
                                                    "voice": voice, "target_model": self.s.alibaba_tts_model,
                                                    "ref_sha256": sha, "state": "active", "created_at": utcnow(),
                                                    "last_used_at": utcnow()})
            usage = self.client.last_usage
            self.ctx.log.app("alibaba_voice_enrolled", message=f"cloud voice registered for reference {(sha or '')[:12]}"
                             + (f" – the answer carried usage {usage} (check the console for charges)" if usage else ""),
                             provider=PROVIDER, model=self.s.alibaba_voice_clone_model, usage=usage or None)
            return voice

    def _clone(self, t: dict) -> list[np.ndarray]:
        p = t["payload"]
        ref = p.get("voice") or {}
        voice = self._clone_voice(ref, ref.get("ref_path"), t["language"])
        wavs = []
        ins = p.get("instructions") if self.s.alibaba_expression == "instruction" else None
        for k, text in enumerate(p["texts"]):         # seed / max_new_tokens: not supported by the cloud – ignored
            # acting instruction (TASK-077): a request parameter, never part of the text
            w, _ = self.client.synthesize(text, voice, t["language"], (ins[k] if ins and k < len(ins) else None))
            self.usage.add(chars=len(text), requests=1)
            wavs.append(w)
        with self.ctx.db.tx():
            self.ctx.db.execute("UPDATE cloud_voices SET last_used_at=? WHERE provider=? AND voice=?",
                                (utcnow(), PROVIDER, voice))
        return wavs

    # ---------------------------------------------------------- cleanup
    def _delete_voice(self, row_id: str, voice: str | None) -> bool:
        ok = True
        if voice:
            try:
                self.client.delete(voice)
            except AlibabaError as e:
                ok = e.status == 404     # already gone counts as deleted
                if not ok:
                    self.ctx.log.error("alibaba_voice_delete_failed", message=f"{e.kind} {e.code}",
                                       error_code=e.code[:60], retryable=True, provider=PROVIDER)
        if ok:
            with self.ctx.db.tx():
                self.ctx.db.update("cloud_voices", {"id": row_id}, {"state": "deleted", "deleted_at": utcnow()})
        return ok

    def cleanup(self, now: dt.datetime | None = None) -> int:
        """Delete account voices no active approval uses any more and nobody used for ALIBABA_VOICE_KEEP_DAYS
        (the account has a voice-count limit, 1,000 per the docs). A voice of an approved reference clip is kept."""
        now = now or dt.datetime.now(dt.timezone.utc)
        cut = (now - dt.timedelta(days=self.s.alibaba_voice_keep_days)).isoformat(timespec="milliseconds")
        rows = self.ctx.db.all("SELECT id, voice FROM cloud_voices WHERE provider=? AND state='active' AND "
                               "IFNULL(last_used_at, created_at) < ? AND IFNULL(ref_sha256,'') NOT IN "
                               "(SELECT ref_sha256 FROM voice_versions WHERE active=1 AND ref_sha256 IS NOT NULL)",
                               (PROVIDER, cut))
        n = sum(1 for r in rows if self._delete_voice(r["id"], r["voice"]))
        if n:
            self.ctx.log.app("alibaba_voices_cleaned", message=f"{n} unused cloud voice(s) deleted", counts={"n": n})
        return n


def _age_s(iso: str | None) -> float:
    try:
        d = dt.datetime.fromisoformat(iso or "")
    except ValueError:
        return 0.0
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return (dt.datetime.now(dt.timezone.utc) - d).total_seconds()
