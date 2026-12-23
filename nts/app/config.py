"""Installation-wide configuration read from environment / `.env` (§8.2, §11, §12).

Text AI (TASK-092, product decision 2026-12-23) is NOT configured here: provider connections (keys, limits), their
models and the per-stage (connection, model) routes live in the DB only and are managed on the settings screen
('공급자 연결' / '모델 관리' / '단계별 경로', app/providers/connections.py + routes.py). No GROQ_* / CF_* /
CLOUDFLARE_* / NVIDIA_* / *_PROVIDER variable is read any more. What stays here for text AI is provider-neutral
(retry / timeout / backup-model behaviour, LLM_WORKERS, the Cloudflare neuron price table). Secrets are never
exposed through `public_dict()`.
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path

TEXT_PROVIDERS = ("groq", "cloudflare", "nvidia")   # connection ids TASK-091 gave the imported .env providers
# NVIDIA build.nvidia.com free (trial) tier, as reported 2026-12 (secondary sources): ~40 requests/min and ~10,000
# requests/day per account, varying with model and load (429 beyond). The app paces below that by default
# (connections.KIND_DEFAULTS).
NVIDIA_FREE_RPM = 40
NVIDIA_FREE_RPD = 10000
# text-AI purposes (routes). S2 helpers (consolidation, Korean descriptions) follow ANALYSIS; S4 profiles and
# S5 re-translation follow TRANSLATION.
TEXT_PURPOSES = ("preprocess", "analysis", "translation", "alignment")
PURPOSE_STAGE = {"preprocess": "S1:preprocess", "analysis": "S2:analysis", "translation": "S4:translation",
                 "alignment": "S4:alignment"}
# Cloudflare Workers AI price table (neurons per 1M tokens: input, output). Source: Cloudflare Workers AI pricing
# page (developers.cloudflare.com/workers-ai/platform/pricing, read from the cloudflare-docs repository
# 2026-11-25). Estimates only – Cloudflare bills from its own meter. Override/extend with CF_NEURON_PRICES.
CF_NEURON_PRICES_DEFAULT = {"@cf/openai/gpt-oss-120b": (31818.0, 68182.0), "@cf/openai/gpt-oss-20b": (18182.0, 27273.0)}
CF_PRICE_SOURCE = "Cloudflare Workers AI 가격표(developers.cloudflare.com/workers-ai/platform/pricing), 기준일 2026-11-25"
CF_USD_PER_1K_NEURONS = 0.011
CF_FREE_NEURONS_PER_DAY = 10000


def _load_dotenv(path: Path) -> None:
    """Minimal `.env` loader for local (non-Compose) runs. Never overrides real env."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name, "").strip().lower()
    if not v:
        return default
    return v in ("1", "true", "yes", "on")


def _choice(name: str, allowed: tuple, default: str, errors: list) -> str:
    v = os.environ.get(name, "").strip().lower()
    if not v:
        return default
    if v not in allowed:
        errors.append(f"{name}={v}는 허용되지 않는 값입니다({' | '.join(allowed)}) – 기본값 {default}로 동작합니다.")
        return default
    return v


def _neuron_prices(raw: str, errors: list) -> dict:
    """CF_NEURON_PRICES="@cf/x/y=in:out;@cf/a/b=in:out" (neurons per 1M input/output tokens) on top of the defaults."""
    out = dict(CF_NEURON_PRICES_DEFAULT)
    for part in (raw or "").replace(",", ";").split(";"):
        part = part.strip()
        if not part:
            continue
        try:
            model, _, rates = part.partition("=")
            a, _, b = rates.partition(":")
            out[model.strip()] = (float(a), float(b))
        except ValueError:
            errors.append(f"CF_NEURON_PRICES 항목 '{part}'를 읽지 못했습니다(형식: 모델=입력:출력, 1M 토큰당 neurons).")
    return out


@dataclass
class Settings:
    data_dir: Path
    # Cloudflare Workers AI neuron price table (estimates only, all Cloudflare connections)
    cf_neuron_prices: dict = field(default_factory=lambda: dict(CF_NEURON_PRICES_DEFAULT))
    provider_errors: list = field(default_factory=list)   # invalid .env values (shown as warnings)
    # TASK-080: provider overload (503 / 529) – backoff, adaptive pacing per model, optional same-provider model list
    text_overload_retry_s: float = 5.0            # fixed retry interval (no growth, no limit) – product decision
    text_overload_notify_after_s: float = 3600.0
    text_overload_inplace_max_s: float = 0.0      # 0 = retry in place for ever (job stays running, pause works)
    # TASK-084: transient text-AI errors (network / ReadTimeout / 408 / 5xx) – no attempt limit, fixed interval
    text_transient_retry_s: float = 0.0           # 0 = the error's own retry_after (15 s network, 30 s 5xx …)
    text_timeout_split_after: int = 3             # same call timed out n times in a row → split the unit (0 = never)
    text_transient_notify_after_s: float = 3600.0
    text_model_fallback: bool = False             # start value; the settings-screen check box (DB) wins
    text_model_fallback_after: int = 3
    text_model_fallback_cooldown_s: float = 900.0
    # TASK-079: TTS workers switched off from the start (.env), e.g. "alibaba,office-pc" – the worker screen switch
    # wins. TASK-092: text-AI names / llm:… keys are ignored (a connection's switch lives in the DB only).
    workers_disabled: tuple = ()
    quota_notify_min_wait_s: float = 180.0  # a quota wait notifies only when it is expected to last this long
    quota_stall_notify_s: float = 600.0     # … or when the same job has been waiting this long without progress
    qwen_voice_design_model: str = ""
    qwen_tts_model: str = ""
    qwen_device: str = "auto"
    qwen_dtype: str = "bfloat16"
    qwen_attn_implementation: str = ""
    qwen_extra_language_tags: str = ""
    web_port: int = 8000
    max_upload_mb: int = 512
    zip_max_total_mb: int = 2048
    zip_max_ratio: int = 200
    zip_max_files: int = 2000
    # TASK-088 OCR import (PDF / image ZIP): auto = a PDF page's usable text layer, else Tesseract
    ocr_provider: str = "auto"
    ocr_dpi: int = 300
    ocr_max_pages: int = 3000
    ocr_max_image_mb: int = 40
    ocr_max_pixels: int = 60_000_000
    ocr_tessdata_dir: str = ""
    ocr_lang_download: bool = True
    log_max_bytes: int = 10 * 1024 * 1024
    log_backups: int = 10
    min_free_disk_mb: int = 512
    worker_role: str = "all"
    worker_poll_s: float = 1.0
    lease_seconds: int = 120
    analysis_chunk_chars: int = 2500
    translation_chunk_chars: int = 1500
    tts_max_chars: int = 220
    # S8 memory/length safety (TASK-065). 0 = automatic: batch 1 on CPU, the GPU path's 8-segment batches otherwise
    tts_batch_size: int = 0
    tts_cpu_threads: int = 0            # torch.set_num_threads on CPU; 0 = number of cores
    tts_prompt_cache: int = 32          # voice-clone prompts kept in memory (LRU)
    tts_max_tokens_factor: float = 2.5  # generation cap = expected speech length × this (+2 s)
    tts_crash_limit: int = 2            # abnormal worker exits on the same unit before it is skipped / the job stops
    tts_min_free_mb: int = -1           # free RAM needed before a CPU model load; -1 = estimate, 0 = no check
    tts_mem_log_s: float = 30.0         # RSS / free-memory log aggregation period (app.jsonl `tts_memory`)
    voice_gender_check: bool = True     # F0 check of VoiceDesign samples / first S8 utterance against the gender
    voice_gender_max_retries: int = 2   # re-generations (new seed, same prompt) after a suspected gender mismatch
    live_max_connections: int = 16      # concurrent SSE change-feed connections (extra clients fall back to polling)
    live_check_s: float = 1.0           # how often the change feed reads the DB change counter
    live_heartbeat_s: float = 15.0      # SSE comment heartbeat (keeps proxies from closing idle connections)
    # S6/S8 on separate TTS workers (nts-worker, TASK-066). local = Qwen3-TTS inside this app's TTS container
    # (COMPOSE_PROFILES gpu / tts-cpu); remote = every S6/S8 model call becomes a task that nts-worker processes lease
    # over HTTP (any machine, CPU or GPU). A task whose worker stops heart-beating goes back to the queue.
    tts_backend: str = "local"
    # TASK-091: key of the encrypted secrets entered on the screen (text-AI connection keys); empty = data/secret.key
    nts_secret_key: str = field(repr=False, default="")
    worker_token: str = field(repr=False, default="")   # shared secret of nts-worker (Authorization: Bearer)
    remote_task_lease_s: int = 90       # a task is handed to another worker this long after its worker went silent
    remote_task_max_attempts: int = 4   # lost leases / retryable worker failures before the task fails
    remote_worker_timeout_s: float = 60.0  # a worker without heartbeat this long counts as offline
    remote_no_worker_wait_s: float = 60.0  # S6/S8 waits in place this long for a worker, then `waiting_resource`
    remote_prefetch: int = 32           # S8 sentences queued ahead of the one being assembled (parallel workers)
    # worker monitor (TASK-067): the IP of an nts-worker is the TCP peer address; X-Forwarded-For is believed only
    # when this is on (a reverse proxy in front of uvicorn that sets it – otherwise any worker could fake it)
    worker_trust_forwarded_for: bool = False
    # WebSocket channel of nts-worker (TASK-068): how often the API process looks at its own DB for new queued TTS
    # tasks to push to connected, ready workers (local SQLite read – nothing goes over the network until a task exists)
    worker_ws_check_s: float = 0.5
    # Alibaba Cloud Model Studio (DashScope, Singapore) as a second TTS engine next to nts-worker (TASK-072): a 'cloud
    # worker' thread in the worker container leases the same tts_tasks rows. Off by default – then nothing changes.
    # Only ALIBABA_TTS_ENABLED + ALIBABA_API_KEY are needed; everything below has a working default.
    # S2P acting analysis (TASK-077): dialogue zones → speaker/listener, emotion bundle, acting spans. auto = runs
    # after S2 is committed (and on the S3 "다시 분석" button); off = only on the button.
    performance_analysis: str = "auto"
    # TASK-077 stage 4: text-AI calls through independent text-AI workers (compose service worker-llm – one thread per
    # connection since TASK-091, profile "llm"). off (default) = the `worker` container calls the providers itself, as before.
    llm_workers: str = "off"
    llm_no_worker_wait_s: float = 60.0        # no live worker of the provider this long → the job waits (resource)
    llm_task_lease_s: float = 600.0           # a worker that stops renewing loses the call to another one
    alibaba_tts_enabled: bool = False
    alibaba_api_key: str = field(repr=False, default="")
    alibaba_base_url: str = ""                # empty = shared international gateway (or the workspace gateway)
    alibaba_workspace_id: str = ""            # optional: workspace-scoped gateway {id}.ap-southeast-1.maas.aliyuncs.com
    alibaba_ws_url: str = ""                  # empty = wss://<host of the base URL>/api-ws/v1/inference
    alibaba_tts_mode: str = "both"            # both | fallback | only
    alibaba_tts_concurrency: int = 2          # parallel cloud requests (slots)
    alibaba_tts_model: str = "qwen-audio-3.1-tts-plus"       # synthesis model (= target_model of the voices)
    # TASK-077: acting analysis → Alibaba `instruction` (instruction | off). Lines with an instruction wait this long
    # for the cloud before nts-worker (no instruction control) may take them.
    alibaba_expression: str = "instruction"
    alibaba_prefer_wait_s: float = 300.0
    alibaba_voice_clone_model: str = "voice-enrollment"      # voice registry model (free per the account's list)
    alibaba_s6: str = "auto"                  # S6 samples: auto (worker if online) | worker | cloud
    alibaba_s6_voice_female: str = "longanhuan_v3.1"         # system voices for cloud S6 samples (+ instruction)
    alibaba_s6_voice_male: str = "xunanchuan_v3.1"
    alibaba_daily_char_limit: int = 100_000   # synthesized characters per day (UTC); 0 = no limit
    alibaba_daily_voice_limit: int = 60       # voices registered per day; 0 = no limit
    alibaba_monthly_cost_limit_usd: float = 20.0   # estimated cost per month (UTC); 0 = no limit
    alibaba_price_per_10k_chars_usd: float = 0.30
    alibaba_price_voice_clone_usd: float = 0.0
    alibaba_fallback_after_s: float = 600.0   # mode=fallback: take work when the oldest queued task waited this long
    alibaba_timeout_s: float = 60.0
    alibaba_languages: str = "Chinese,English,Japanese,Korean,German,French,Russian,Portuguese,Spanish,Italian"
    alibaba_voice_keep_days: float = 3.0      # unused cloud voices (no active approval) are deleted after this

    # ------------------------------------------------------------------ paths
    @property
    def db_path(self) -> Path:
        return self.data_dir / "app.db"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def books_dir(self) -> Path:
        return self.data_dir / "books"

    @property
    def exports_tmp(self) -> Path:
        return self.data_dir / "exports_tmp"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def models_dir(self) -> Path:
        return self.data_dir / "models"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    def ensure_dirs(self) -> None:
        for p in (self.data_dir, self.logs_dir, self.books_dir, self.exports_tmp,
                  self.backups_dir, self.models_dir, self.tmp_dir):
            p.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------- model map
    # TASK-092: the per-stage (connection, model) routes in the DB are the only source. A stage without a route has
    # no connection: its calls wait as '연결 없음' (text_router) and the screen says to add one.
    def text_provider(self, purpose: str) -> str:
        """First connection id of a purpose (preprocess/analysis/translation/alignment); "" = no connection."""
        ch = self.text_providers(purpose)
        return ch[0] if ch else ""

    def _route(self, purpose: str):
        db = getattr(self, "_db", None)
        if db is None:
            return None
        from app.providers import connections as C
        from app.providers import routes as RT
        return RT.chain(db, purpose, alive=lambda cid: C.get(db, self, cid) is not None)

    def text_providers(self, purpose: str) -> tuple[str, ...]:
        """Ordered connection list of a purpose (route saved on the settings screen; deleted connections skipped).
        Empty when the stage has no route."""
        r = self._route(purpose)
        return r[0] if r is not None else ()

    def text_kind(self, provider: str | None) -> str | None:
        """Kind (groq | cloudflare | nvidia | openai) of a connection id – used where the provider TYPE matters
        (cache keys, Cloudflare neurons) so another account of the same kind changes nothing."""
        from app.providers import connections as C
        return C.kind_of(getattr(self, "_db", None), provider)

    def known_text_connections(self) -> list[str]:
        """Every text-AI connection id (TASK-091)."""
        from app.providers import connections as C
        db = getattr(self, "_db", None)
        return [c.id for c in C.all_connections(db, self)] if db is not None else []

    def connection(self, provider: str):
        from app.providers import connections as C
        return C.get(getattr(self, "_db", None), self, provider)

    def attach_db(self, db) -> None:
        """Text-AI connections / models / routes live in the DB – read per call so a change applies to the next call
        in every process (api, worker, worker-llm)."""
        object.__setattr__(self, "_db", db)

    def text_models(self, purpose: str, provider: str | None = None) -> list[str]:
        """Ordered model list of `purpose` at `provider` (TASK-080/091): that connection's entries in the stage's
        route; first = model, next = same-connection backup models (used only with the 'same-provider backup model'
        option on)."""
        prov = provider or self.text_provider(purpose)
        r = self._route(purpose)
        return list(r[1].get(prov) or []) if r is not None else []

    def text_model(self, purpose: str, provider: str | None = None) -> str:
        """First model of the purpose's model list at `provider` (default: the primary provider); "" = none."""
        ms = self.text_models(purpose, provider)
        return ms[0] if ms else ""

    def stage_models(self) -> dict[str, str]:
        """Model ID used for each AI purpose. Single source of truth (§8.2)."""
        out = {PURPOSE_STAGE[p]: self.text_model(p) for p in TEXT_PURPOSES}
        out.update({"S6:voice_design": self.qwen_voice_design_model, "S8:tts": self.qwen_tts_model})
        return out

    def stage_providers(self) -> dict[str, str]:
        return {PURPOSE_STAGE[p]: self.text_provider(p) for p in TEXT_PURPOSES}

    def used_text_providers(self) -> set[str]:
        return {pv for p in TEXT_PURPOSES for pv in self.text_providers(p)}

    def used_text_kinds(self) -> set[str]:
        return {self.text_kind(pv) for pv in self.used_text_providers()}

    def provider_key_configured(self, provider: str) -> bool:
        c = self.connection(provider) if provider else None
        return bool(c is not None and c.key_configured(self))

    def conn_key_fingerprint(self, provider: str) -> str | None:
        """Fingerprint of the key a connection uses (never the key)."""
        c = self.connection(provider) if provider else None
        v = c.api_key(self) if c is not None else ""
        return hashlib.sha256(v.encode()).hexdigest()[:8] if v else None

    def key_fingerprint(self) -> str | None:
        """Non-reversible short fingerprint of the `groq` connection's key (settings / dashboard)."""
        return self.conn_key_fingerprint("groq")

    def cf_key_fingerprint(self) -> str | None:
        return self.conn_key_fingerprint("cloudflare")

    def nvidia_key_fingerprint(self) -> str | None:
        return self.conn_key_fingerprint("nvidia")

    def secret_values(self) -> list[str]:
        """Every secret value, for log/export scrubbing (text-AI keys: the DB connections)."""
        return [v for v in (self.worker_token, self.alibaba_api_key, self.nts_secret_key) if v] + \
            self._connection_secrets()

    def _connection_secrets(self) -> list[str]:
        db = getattr(self, "_db", None)
        if db is None:
            return []
        try:
            from app.providers import connections as C
            return C.secret_values(db, self)
        except Exception:  # noqa: BLE001
            return []

    def __setattr__(self, name, value):
        if name in _REMOVED_TEXT_ATTRS or name.startswith(_REMOVED_TEXT_PREFIXES):
            raise AttributeError(f"Settings.{name}: text AI is not configured in .env any more (TASK-092) – use the "
                                 "DB connections / routes (app/providers/connections.py, routes.py)")
        object.__setattr__(self, name, value)

    @property
    def remote_tts(self) -> bool:
        """S6/S8 calls go through the tts_tasks queue: nts-worker (TTS_BACKEND=remote) and/or the Alibaba cloud worker
        (ALIBABA_TTS_ENABLED=true implies the queue – the cloud worker leases its rows)."""
        return self.tts_backend == "remote" or self.alibaba_tts_enabled

    @property
    def alibaba_key_fingerprint(self) -> str | None:
        if not self.alibaba_api_key:
            return None
        return hashlib.sha256(self.alibaba_api_key.encode()).hexdigest()[:8]

    def alibaba_language_list(self) -> list[str]:
        return [x.strip().lower() for x in (self.alibaba_languages or "").split(",") if x.strip()]

    def worker_token_fingerprint(self) -> str | None:
        if not self.worker_token:
            return None
        return hashlib.sha256(self.worker_token.encode()).hexdigest()[:8]

    def public_dict(self) -> dict:
        """Settings safe for UI/API/log output (no secrets, no absolute paths)."""
        return {
            "env_file": ".env (project root, injected by docker compose env_file)",
            "text_ai": "화면 '공급자 연결'·'모델 관리'·'단계별 경로'(DB) – .env에서 읽지 않음",
            "workers_disabled_env": [x for x in self.workers_disabled if not _is_text_worker_token(x)],
            "text_stages": [{"stage": PURPOSE_STAGE[p], "purpose": p, "provider": self.text_provider(p),
                             "providers": list(self.text_providers(p)), "model": self.text_model(p),
                             "key_configured": self.provider_key_configured(self.text_provider(p))}
                            for p in TEXT_PURPOSES],
            "text_overload": {"TEXT_AI_OVERLOAD_RETRY_S": self.text_overload_retry_s,
                              "TEXT_OVERLOAD_NOTIFY_AFTER_S": self.text_overload_notify_after_s,
                              "TEXT_OVERLOAD_INPLACE_MAX_S": self.text_overload_inplace_max_s,
                              "TEXT_TRANSIENT_RETRY_S": self.text_transient_retry_s,
                              "TEXT_TIMEOUT_SPLIT_AFTER": self.text_timeout_split_after,
                              "TEXT_TRANSIENT_NOTIFY_AFTER_S": self.text_transient_notify_after_s,
                              "TEXT_MODEL_FALLBACK": self.text_model_fallback,
                              "TEXT_MODEL_FALLBACK_AFTER": self.text_model_fallback_after,
                              "TEXT_MODEL_FALLBACK_COOLDOWN_S": self.text_model_fallback_cooldown_s},
            "cf_neuron_prices": {m: {"input_per_m": p[0], "output_per_m": p[1]} for m, p in self.cf_neuron_prices.items()},
            "cf_price_source": CF_PRICE_SOURCE,
            "models": {
                "QWEN_VOICE_DESIGN_MODEL": self.qwen_voice_design_model,
                "QWEN_TTS_MODEL": self.qwen_tts_model,
            },
            "qwen_device": self.qwen_device,
            "tts_backend": self.tts_backend,
            "remote_workers": {"WORKER_TOKEN_configured": bool(self.worker_token),
                               "WORKER_TOKEN_fingerprint": self.worker_token_fingerprint(),
                               "REMOTE_TASK_LEASE_S": self.remote_task_lease_s,
                               "REMOTE_TASK_MAX_ATTEMPTS": self.remote_task_max_attempts,
                               "REMOTE_WORKER_TIMEOUT_S": self.remote_worker_timeout_s,
                               "REMOTE_PREFETCH": self.remote_prefetch,
                               "ALIBABA_TTS_ENABLED": self.alibaba_tts_enabled,
                               "WORKER_TRUST_X_FORWARDED_FOR": self.worker_trust_forwarded_for,
                               "WORKER_WS_CHECK_S": self.worker_ws_check_s},
            "alibaba": {"ALIBABA_TTS_ENABLED": self.alibaba_tts_enabled,
                        "ALIBABA_API_KEY_configured": bool(self.alibaba_api_key),
                        "ALIBABA_API_KEY_fingerprint": self.alibaba_key_fingerprint,
                        "ALIBABA_BASE_URL": self.alibaba_base_url or "(기본: 국제 공용 게이트웨이)",
                        "ALIBABA_WORKSPACE_ID_configured": bool(self.alibaba_workspace_id),
                        "ALIBABA_TTS_MODE": self.alibaba_tts_mode, "ALIBABA_TTS_CONCURRENCY": self.alibaba_tts_concurrency,
                        "ALIBABA_TTS_MODEL": self.alibaba_tts_model, "ALIBABA_EXPRESSION": self.alibaba_expression,
                        "ALIBABA_VOICE_CLONE_MODEL": self.alibaba_voice_clone_model,
                        "ALIBABA_S6": self.alibaba_s6, "ALIBABA_S6_VOICE_FEMALE": self.alibaba_s6_voice_female,
                        "ALIBABA_S6_VOICE_MALE": self.alibaba_s6_voice_male,
                        "ALIBABA_DAILY_CHAR_LIMIT": self.alibaba_daily_char_limit,
                        "ALIBABA_DAILY_VOICE_LIMIT": self.alibaba_daily_voice_limit,
                        "ALIBABA_MONTHLY_COST_LIMIT_USD": self.alibaba_monthly_cost_limit_usd,
                        "ALIBABA_PRICE_PER_10K_CHARS_USD": self.alibaba_price_per_10k_chars_usd,
                        "ALIBABA_PRICE_VOICE_CLONE_USD": self.alibaba_price_voice_clone_usd,
                        "ALIBABA_FALLBACK_AFTER_S": self.alibaba_fallback_after_s,
                        "ALIBABA_LANGUAGES": self.alibaba_languages,
                        "ALIBABA_VOICE_KEEP_DAYS": self.alibaba_voice_keep_days},
            "tts": {"TTS_BATCH_SIZE": self.tts_batch_size, "TTS_CPU_THREADS": self.tts_cpu_threads,
                    "TTS_MAX_CHARS": self.tts_max_chars, "TTS_MAX_TOKENS_FACTOR": self.tts_max_tokens_factor,
                    "TTS_CRASH_LIMIT": self.tts_crash_limit, "TTS_MIN_FREE_MB": self.tts_min_free_mb,
                    "TTS_PROMPT_CACHE": self.tts_prompt_cache},
            "web_port": self.web_port,
            "web": f"http://<server-ip>:{self.web_port} (all interfaces)",
            "limits": {
                "max_upload_mb": self.max_upload_mb,
                "zip_max_total_mb": self.zip_max_total_mb,
                "zip_max_ratio": self.zip_max_ratio,
                "zip_max_files": self.zip_max_files,
                "ocr_max_pages": self.ocr_max_pages,
                "ocr_max_image_mb": self.ocr_max_image_mb,
                "min_free_disk_mb": self.min_free_disk_mb,
            },
            "log_rotation": {"max_bytes": self.log_max_bytes, "backups": self.log_backups},
        }


_settings: Settings | None = None
# TASK-092: Settings attributes that existed for text AI before (keys / models / order / limits from .env). Setting one
# is an error so nothing can quietly configure text AI outside the DB.
_REMOVED_TEXT_ATTRS = frozenset({f"{p}_provider" for p in TEXT_PURPOSES} | {f"{p}_providers" for p in TEXT_PURPOSES})
_REMOVED_TEXT_PREFIXES = ("groq_", "cloudflare_", "nvidia_", "cf_api", "cf_json", "cf_model", "cf_timeout", "cf_rpm",
                          "cf_tpm", "cf_max", "cf_reasoning", "cf_pace", "cf_daily", "cf_base", "cf_key")


def _is_text_worker_token(tok: str) -> bool:
    """A WORKERS_DISABLED item that names a text-AI worker (bare groq / cloudflare / nvidia or llm:…) – ignored."""
    t = (tok or "").strip().lower()
    return t in TEXT_PROVIDERS or t.startswith("llm:")


def model_memory_mb(model_id: str, dtype: str = "float32") -> int:
    """Rough resident memory a Qwen3-TTS checkpoint needs for inference: parameter count from the model id
    ("…-1.7B-…") × bytes per parameter + 1 GiB for the speech tokenizer, activations and the Python process.
    0 when the id has no size (unknown → no check)."""
    import re as _re
    m = _re.search(r"(\d+(?:\.\d+)?)B\b", model_id or "")
    if not m:
        return 0
    per = {"float32": 4, "float16": 2, "bfloat16": 2}.get(dtype, 4)
    return int(float(m.group(1)) * 1e9 * per / 2**20) + 1024


def settings_warnings(s: "Settings") -> list[str]:
    """Configuration problems (Korean, shown on the settings screen and logged at start-up)."""
    out = list(s.provider_errors)
    if getattr(s, "_db", None) is not None:
        empty = [PURPOSE_STAGE[p] for p in ("analysis", "translation") if not s.text_providers(p)]
        if empty:
            out.append(f"텍스트 AI 연결 없음 – {', '.join(empty)} 단계별 경로가 비어 있습니다. 설정 화면 '공급자 연결'에서 "
                       "연결을 추가하고 '단계별 경로'에 넣으면 기다리던 작업이 자동으로 이어 갑니다.")
        for cid in sorted(s.used_text_providers()):
            c = s.connection(cid)
            if c is None:
                continue
            tpm, mrt = c.value("tpm_limit", s) or 0, c.value("max_request_tokens", s) or 0
            if tpm and mrt >= tpm:
                out.append(f"연결 '{c.label()}': 요청당 최대 토큰({mrt}) ≥ 분당 토큰(TPM {tpm}) – 요청 하나가 분당 한도를 넘을 수 "
                           f"있어 요청 예산을 자동으로 {int(tpm * 0.9)}으로 줄여 씁니다. 연결 [수정]에서 요청당 최대 토큰을 "
                           "TPM보다 작게 맞추세요.")
            if c.kind == "nvidia" and (c.value("rpm_limit", s) or 0) > NVIDIA_FREE_RPM:
                out.append(f"연결 '{c.label()}': 분당 요청 {c.value('rpm_limit', s)}이 NVIDIA 무료 등급 분당 약 "
                           f"{NVIDIA_FREE_RPM}회보다 큽니다 – 429가 자주 날 수 있습니다.")
            if not c.key_configured(s):
                out.append(f"연결 '{c.label()}'에 API 키가 없습니다" + (" (저장된 키를 풀 수 없음 – data/secret.key 또는 "
                           "NTS_SECRET_KEY가 바뀜)" if c.secret_unreadable(s) else "") + " – 경로에 다른 연결이 있으면 "
                           "그쪽으로 보내고, 그 연결만 있는 단계는 waiting_credential로 기다립니다. 설정 화면 '공급자 연결'에서 "
                           "키를 넣으세요.")
    if (s.qwen_device or "").strip().lower() == "cpu" and "1.7B-Base" in (s.qwen_tts_model or ""):
        out.append(f"QWEN_DEVICE=cpu에서 QWEN_TTS_MODEL={s.qwen_tts_model}(float32)을 씁니다 – 모델만 약 "
                   f"{model_memory_mb(s.qwen_tts_model, 'float32') // 1024 + 1}GB 이상의 여유 메모리가 필요하고 매우 "
                   "느립니다. CPU에서는 Qwen/Qwen3-TTS-12Hz-0.6B-Base 권장(S6 기준 음성과 호환, 목소리 재승인 불필요).")
    if s.alibaba_tts_enabled and not s.alibaba_api_key:
        out.append("Alibaba API 키가 비어 있음 – ALIBABA_TTS_ENABLED=true인데 ALIBABA_API_KEY(또는 DASHSCOPE_API_KEY)가 없어 "
                   "클라우드 워커는 쉬고 S6/S8은 nts-worker가 처리합니다. 키를 넣고 `docker compose up -d --force-recreate` "
                   "하면 바로 동작합니다.")
    if s.alibaba_tts_enabled and s.alibaba_tts_mode != "only" and s.tts_backend != "remote":
        out.append("ALIBABA_TTS_ENABLED=true(모드 both/fallback)인데 TTS_BACKEND=remote가 아닙니다 – S6/S8은 클라우드 워커와 "
                   "원격 nts-worker가 나눠 처리하는 대기열로 갑니다(이 서버의 로컬 TTS 컨테이너는 쓰지 않음). nts-worker도 "
                   "쓰려면 TTS_BACKEND=remote와 WORKER_TOKEN을 넣으세요.")
    if s.alibaba_tts_enabled and "dashscope.aliyuncs.com" in (s.alibaba_base_url or "") and "intl" not in s.alibaba_base_url:
        out.append("ALIBABA_BASE_URL이 중국 본토(베이징) 엔드포인트입니다 – 싱가포르 지역에서 발급한 키는 국제 엔드포인트"
                   "(비워 두면 기본값 https://dashscope-intl.aliyuncs.com/api/v1)에서만 동작합니다.")
    if s.tts_backend == "remote" and not s.worker_token:
        out.append("TTS_BACKEND=remote인데 WORKER_TOKEN이 비어 있습니다 – nts-worker가 접속할 수 없어 S6/S8이 "
                   "waiting_resource로 기다립니다. 서버 .env와 nts-worker/.env에 같은 WORKER_TOKEN을 넣으세요.")
    if s.tts_backend == "remote" and s.worker_token and len(s.worker_token) < 16:
        out.append("WORKER_TOKEN이 16자보다 짧습니다 – 같은 네트워크의 누구나 추측할 수 있습니다(예: openssl rand -hex 24).")
    return out


def load_settings(data_dir: str | os.PathLike | None = None, *, dotenv: bool = True) -> Settings:
    root = Path(__file__).resolve().parent.parent
    if dotenv:
        _load_dotenv(root / ".env")
    dd = Path(data_dir or os.environ.get("DATA_DIR") or (root / "data")).resolve()
    errors: list[str] = []
    s = Settings(
        data_dir=dd,
        cf_neuron_prices=_neuron_prices(os.environ.get("CF_NEURON_PRICES", ""), errors),
        nts_secret_key=os.environ.get("NTS_SECRET_KEY", "").strip(),
        workers_disabled=tuple(x.strip() for x in os.environ.get("WORKERS_DISABLED", "").replace(";", ",").split(",")
                               if x.strip() and not _is_text_worker_token(x.strip())),
        provider_errors=errors,
        text_overload_retry_s=max(1.0, _float("TEXT_AI_OVERLOAD_RETRY_S", 5.0)),
        text_overload_notify_after_s=max(60.0, _float("TEXT_OVERLOAD_NOTIFY_AFTER_S", 3600.0)),
        text_overload_inplace_max_s=max(0.0, _float("TEXT_OVERLOAD_INPLACE_MAX_S", 0.0)),
        text_transient_retry_s=max(0.0, _float("TEXT_TRANSIENT_RETRY_S", 0.0)),
        text_timeout_split_after=max(0, _int("TEXT_TIMEOUT_SPLIT_AFTER", 3)),
        text_transient_notify_after_s=max(60.0, _float("TEXT_TRANSIENT_NOTIFY_AFTER_S", 3600.0)),
        text_model_fallback=_bool("TEXT_MODEL_FALLBACK", False),
        text_model_fallback_after=max(1, _int("TEXT_MODEL_FALLBACK_AFTER", 3)),
        text_model_fallback_cooldown_s=max(60.0, _float("TEXT_MODEL_FALLBACK_COOLDOWN_S", 900.0)),
        quota_notify_min_wait_s=max(0.0, _float("QUOTA_NOTIFY_MIN_WAIT_S", 180.0)),
        quota_stall_notify_s=max(60.0, _float("QUOTA_STALL_NOTIFY_S", 600.0)),
        qwen_voice_design_model=os.environ.get("QWEN_VOICE_DESIGN_MODEL", "").strip(),
        qwen_tts_model=os.environ.get("QWEN_TTS_MODEL", "").strip(),
        qwen_device=os.environ.get("QWEN_DEVICE", "auto").strip() or "auto",
        qwen_dtype=os.environ.get("QWEN_DTYPE", "bfloat16").strip(),
        qwen_attn_implementation=os.environ.get("QWEN_ATTN_IMPLEMENTATION", "").strip(),
        qwen_extra_language_tags=os.environ.get("QWEN_EXTRA_LANGUAGE_TAGS", "").strip(),
        web_port=_int("WEB_PORT", 8000),
        max_upload_mb=_int("MAX_UPLOAD_MB", 512),
        zip_max_total_mb=_int("ZIP_MAX_TOTAL_MB", 2048),
        zip_max_ratio=_int("ZIP_MAX_RATIO", 200),
        zip_max_files=_int("ZIP_MAX_FILES", 2000),
        ocr_provider=(os.environ.get("OCR_PROVIDER", "auto").strip().lower() or "auto"),
        ocr_dpi=_int("OCR_DPI", 300),
        ocr_max_pages=_int("OCR_MAX_PAGES", 3000),
        ocr_max_image_mb=_int("OCR_MAX_IMAGE_MB", 40),
        ocr_max_pixels=_int("OCR_MAX_PIXELS", 60_000_000),
        ocr_tessdata_dir=os.environ.get("OCR_TESSDATA_DIR", "").strip(),
        ocr_lang_download=_bool("OCR_LANG_DOWNLOAD", True),
        log_max_bytes=_int("LOG_MAX_BYTES", 10 * 1024 * 1024),
        log_backups=_int("LOG_BACKUPS", 10),
        min_free_disk_mb=_int("MIN_FREE_DISK_MB", 512),
        worker_role=os.environ.get("WORKER_ROLE", "all").strip() or "all",
        worker_poll_s=_float("WORKER_POLL_S", 1.0),
        lease_seconds=_int("LEASE_SECONDS", 120),
        analysis_chunk_chars=_int("ANALYSIS_CHUNK_CHARS", 2500),
        translation_chunk_chars=_int("TRANSLATION_CHUNK_CHARS", 1500),
        tts_max_chars=_int("TTS_MAX_CHARS", 220),
        tts_batch_size=max(0, _int("TTS_BATCH_SIZE", 0)),
        tts_cpu_threads=max(0, _int("TTS_CPU_THREADS", 0)),
        tts_prompt_cache=max(1, _int("TTS_PROMPT_CACHE", 32)),
        tts_max_tokens_factor=min(10.0, max(1.2, _float("TTS_MAX_TOKENS_FACTOR", 2.5))),
        tts_crash_limit=max(1, _int("TTS_CRASH_LIMIT", 2)),
        tts_min_free_mb=_int("TTS_MIN_FREE_MB", -1),
        tts_mem_log_s=max(1.0, _float("TTS_MEM_LOG_S", 30.0)),
        voice_gender_check=_bool("VOICE_GENDER_CHECK", True),
        voice_gender_max_retries=min(5, max(0, _int("VOICE_GENDER_MAX_RETRIES", 2))),
        live_max_connections=max(1, _int("LIVE_MAX_CONNECTIONS", 16)),
        live_check_s=min(10.0, max(0.2, _float("LIVE_CHECK_S", 1.0))),
        live_heartbeat_s=min(60.0, max(2.0, _float("LIVE_HEARTBEAT_S", 15.0))),
        tts_backend=_choice("TTS_BACKEND", ("local", "remote"), "local", errors),
        worker_token=os.environ.get("WORKER_TOKEN", "").strip(),
        remote_task_lease_s=max(5, _int("REMOTE_TASK_LEASE_S", 90)),
        remote_task_max_attempts=max(1, _int("REMOTE_TASK_MAX_ATTEMPTS", 4)),
        remote_worker_timeout_s=max(5.0, _float("REMOTE_WORKER_TIMEOUT_S", 60.0)),
        remote_no_worker_wait_s=max(0.0, _float("REMOTE_NO_WORKER_WAIT_S", 60.0)),
        remote_prefetch=max(0, _int("REMOTE_PREFETCH", 32)),
        worker_trust_forwarded_for=_bool("WORKER_TRUST_X_FORWARDED_FOR", False),
        worker_ws_check_s=min(5.0, max(0.1, _float("WORKER_WS_CHECK_S", 0.5))),
        performance_analysis=_choice("PERFORMANCE_ANALYSIS", ("auto", "off"), "auto", errors),
        llm_workers=_choice("LLM_WORKERS", ("off", "on"), "off", errors),
        llm_no_worker_wait_s=_float("LLM_NO_WORKER_WAIT_S", 60.0),
        llm_task_lease_s=_float("LLM_TASK_LEASE_S", 600.0),
        alibaba_tts_enabled=_bool("ALIBABA_TTS_ENABLED", False),
        alibaba_api_key=(os.environ.get("ALIBABA_API_KEY", "").strip() or os.environ.get("DASHSCOPE_API_KEY", "").strip()),
        alibaba_base_url=os.environ.get("ALIBABA_BASE_URL", "").strip().rstrip("/"),
        alibaba_workspace_id=os.environ.get("ALIBABA_WORKSPACE_ID", "").strip(),
        alibaba_ws_url=os.environ.get("ALIBABA_WS_URL", "").strip(),
        alibaba_tts_mode=_choice("ALIBABA_TTS_MODE", ("both", "fallback", "only"), "both", errors),
        alibaba_expression=_choice("ALIBABA_EXPRESSION", ("instruction", "off"), "instruction", errors),
        alibaba_prefer_wait_s=_float("ALIBABA_PREFER_WAIT_S", 300.0),
        alibaba_tts_concurrency=min(8, max(1, _int("ALIBABA_TTS_CONCURRENCY", 2))),
        alibaba_tts_model=os.environ.get("ALIBABA_TTS_MODEL", "").strip() or "qwen-audio-3.1-tts-plus",
        alibaba_voice_clone_model=os.environ.get("ALIBABA_VOICE_CLONE_MODEL", "").strip() or "voice-enrollment",
        alibaba_s6=_choice("ALIBABA_S6", ("auto", "worker", "cloud"), "auto", errors),
        alibaba_s6_voice_female=os.environ.get("ALIBABA_S6_VOICE_FEMALE", "").strip() or "longanhuan_v3.1",
        alibaba_s6_voice_male=os.environ.get("ALIBABA_S6_VOICE_MALE", "").strip() or "xunanchuan_v3.1",
        alibaba_daily_char_limit=max(0, _int("ALIBABA_DAILY_CHAR_LIMIT", 100_000)),
        alibaba_daily_voice_limit=max(0, _int("ALIBABA_DAILY_VOICE_LIMIT", 60)),
        alibaba_monthly_cost_limit_usd=max(0.0, _float("ALIBABA_MONTHLY_COST_LIMIT_USD", 20.0)),
        alibaba_price_per_10k_chars_usd=max(0.0, _float("ALIBABA_PRICE_PER_10K_CHARS_USD", 0.30)),
        alibaba_price_voice_clone_usd=max(0.0, _float("ALIBABA_PRICE_VOICE_CLONE_USD", 0.0)),
        alibaba_fallback_after_s=max(0.0, _float("ALIBABA_FALLBACK_AFTER_S", 600.0)),
        alibaba_timeout_s=min(600.0, max(5.0, _float("ALIBABA_TIMEOUT_S", 60.0))),
        alibaba_languages=os.environ.get("ALIBABA_LANGUAGES", "").strip()
        or "Chinese,English,Japanese,Korean,German,French,Russian,Portuguese,Spanish,Italian",
        alibaba_voice_keep_days=max(0.0, _float("ALIBABA_VOICE_KEEP_DAYS", 3.0)),
    )
    s.ensure_dirs()
    return s


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = load_settings()
    return _settings


def set_settings(s: Settings) -> None:
    global _settings
    _settings = s
