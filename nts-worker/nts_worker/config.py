"""nts-worker settings – `.env` next to the package (or `--env FILE`); real environment variables win."""
from __future__ import annotations

import os
import socket
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEVICE_MODES = ("auto", "gpu", "cpu")
TRANSPORTS = ("ws", "http")


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        elif " #" in v:
            v = v.split(" #", 1)[0].strip()
        os.environ.setdefault(k, v)


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


@dataclass
class Config:
    server_url: str
    token: str = field(repr=False, default="")
    name: str = ""
    worker_id: str = ""                 # empty = generated once and kept in DATA_DIR/state/worker_id
    device: str = "auto"                # auto | gpu | cpu | cuda:N
    gpu_dtype: str = "bfloat16"         # float16 on GPUs without bf16 (compute capability < 8)
    cpu_threads: int = 0                # 0 = all cores this process may use
    max_batch: int = 0                  # sentences per model call; 0 = automatic (GPU 8, CPU 1)
    gpu_reserve_mb: int = 1024          # VRAM left free for other programs / generation peaks
    ram_reserve_mb: int = 1024          # RAM left free on top of the model estimate
    min_free_mb: int = -1               # free memory a model load needs; -1 = estimate from the model size, 0 = no check
    recheck_s: float = 300.0            # auto: how often an idle worker on the CPU checks whether a GPU became free
    oom_cooldown_s: float = 900.0       # a GPU that ran out of memory is avoided this long (auto falls back to CPU)
    poll_s: float = 2.0                 # http transport: how often an idle worker asks for work
    transport: str = "ws"               # ws = WebSocket channel (server pushes work) | http = polling (proxy blocks WS)
    reconnect_min_s: float = 2.0        # first retry after the connection to the server is lost …
    reconnect_max_s: float = 30.0       # … doubling (with jitter) up to this, retried forever
    ws_ping_s: float = 20.0             # WebSocket ping interval (a dead connection is noticed within ~2 × this)
    request_timeout_s: float = 120.0
    prompt_cache: int = 32
    attn_implementation: str = ""
    data_dir: Path = field(default_factory=lambda: ROOT / "data")
    errors: list = field(default_factory=list)

    @property
    def spool_dir(self) -> Path:
        return self.data_dir / "spool"

    @property
    def state_dir(self) -> Path:
        return self.data_dir / "state"

    @property
    def refs_dir(self) -> Path:
        return self.data_dir / "refs"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    def ensure_dirs(self) -> None:
        for p in (self.data_dir, self.spool_dir, self.state_dir, self.refs_dir, self.logs_dir):
            p.mkdir(parents=True, exist_ok=True)


def normalize_device(v: str, errors: list) -> str:
    v = (v or "auto").strip().lower()
    if v in ("cuda", "nvidia"):
        v = "gpu"
    if v in DEVICE_MODES or (v.startswith("cuda:") and v[5:].isdigit()):
        return v
    errors.append(f"WORKER_DEVICE={v}는 쓸 수 없는 값입니다(auto | gpu | cpu | cuda:N) – auto로 동작합니다.")
    return "auto"


def normalize_transport(v: str, errors: list) -> str:
    v = (v or "ws").strip().lower()
    if v in ("websocket", "websockets"):
        v = "ws"
    if v in ("poll", "polling", "https"):
        v = "http"
    if v in TRANSPORTS:
        return v
    errors.append(f"WORKER_TRANSPORT={v}는 쓸 수 없는 값입니다(ws | http) – ws로 동작합니다.")
    return "ws"


def load(env_file: str | os.PathLike | None = None) -> Config:
    _load_dotenv(Path(env_file) if env_file else ROOT / ".env")
    errors: list[str] = []
    url = os.environ.get("NTS_SERVER_URL", "").strip().rstrip("/")
    if not url:
        errors.append("NTS_SERVER_URL이 비어 있습니다(예: http://192.168.0.10:8000).")
    dd = Path(os.environ.get("DATA_DIR") or (ROOT / "data")).resolve()
    cfg = Config(
        server_url=url,
        token=os.environ.get("WORKER_TOKEN", "").strip(),
        name=(os.environ.get("WORKER_NAME", "").strip() or socket.gethostname())[:60],
        worker_id=os.environ.get("WORKER_ID", "").strip(),
        device=normalize_device(os.environ.get("WORKER_DEVICE", "auto"), errors),
        gpu_dtype=(os.environ.get("GPU_DTYPE", "bfloat16").strip().lower() or "bfloat16"),
        cpu_threads=max(0, _int("CPU_THREADS", 0)),
        max_batch=max(0, min(32, _int("MAX_BATCH", 0))),
        gpu_reserve_mb=max(0, _int("GPU_RESERVE_MB", 1024)),
        ram_reserve_mb=max(0, _int("RAM_RESERVE_MB", 1024)),
        min_free_mb=_int("MIN_FREE_MB", -1),
        recheck_s=max(10.0, _float("RESOURCE_RECHECK_S", 300.0)),
        oom_cooldown_s=max(0.0, _float("OOM_COOLDOWN_S", 900.0)),
        poll_s=max(0.2, _float("POLL_S", 2.0)),
        transport=normalize_transport(os.environ.get("WORKER_TRANSPORT", "ws"), errors),
        reconnect_min_s=max(0.5, _float("RECONNECT_MIN_S", 2.0)),
        reconnect_max_s=max(1.0, _float("RECONNECT_MAX_S", 30.0)),
        ws_ping_s=max(5.0, _float("WS_PING_S", 20.0)),
        request_timeout_s=max(5.0, _float("REQUEST_TIMEOUT_S", 120.0)),
        prompt_cache=max(1, _int("PROMPT_CACHE", 32)),
        attn_implementation=os.environ.get("ATTN_IMPLEMENTATION", "").strip(),
        data_dir=dd,
        errors=errors,
    )
    if cfg.gpu_dtype not in ("bfloat16", "float16", "float32"):
        errors.append(f"GPU_DTYPE={cfg.gpu_dtype}는 쓸 수 없습니다(bfloat16 | float16 | float32) – bfloat16로 동작합니다.")
        cfg.gpu_dtype = "bfloat16"
    if cfg.reconnect_max_s < cfg.reconnect_min_s:
        cfg.reconnect_max_s = cfg.reconnect_min_s
    if not cfg.token:
        errors.append("WORKER_TOKEN이 비어 있습니다 – 서버 .env의 WORKER_TOKEN과 같은 값을 넣으세요.")
    return cfg
