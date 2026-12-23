"""Where a model runs: WORKER_DEVICE=auto | gpu | cpu | cuda:N, decided right before each model load from what is
free *now* (TASK-066).

* `cpu` / `gpu` / `cuda:N` – that device only. When it has too little free memory the worker does not load the model
  (the kernel / CUDA would kill or fail the load) and takes no work for that model until memory frees up.
* `auto` – the faster device that fits:
    1. GPUs whose free VRAM minus GPU_RESERVE_MB holds the model (bf16/fp16 weights + working memory); among them the
       one with the most free VRAM (another program using a GPU leaves less free and makes it slower);
    2. a GPU is normally much faster than the CPU, but when this machine measured the CPU faster for the model (an
       old GPU: real-time factor of the CPU < 0.8 × the GPU's) the CPU is used;
    3. no GPU fits (none, too little free VRAM, recent out-of-memory) → the CPU if free RAM holds the float32 model;
    4. nothing fits → wait (the worker reports why and re-checks; other workers get the tasks meanwhile).
"""
from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass
class Choice:
    device: str | None          # "cuda:0" | "cpu" | None (nothing fits right now)
    dtype: str | None
    reason: str                 # Korean, shown in the dashboard / logs
    need_mb: int = 0
    free_mb: int | None = None
    fatal: bool = False         # the configured device does not exist (no retry will help)

    def as_dict(self) -> dict:
        return asdict(self)


def model_memory_mb(model_id: str, dtype: str = "float32") -> int:
    """Same estimate as the server (nts/app/config.py): parameters from the id ("…-1.7B-…") × bytes per parameter
    + 1 GiB for the speech tokenizer, activations and the process. 0 = unknown size (no check)."""
    m = re.search(r"(\d+(?:\.\d+)?)B\b", model_id or "")
    if not m:
        return 0
    per = {"float32": 4, "float16": 2, "bfloat16": 2}.get(dtype, 4)
    return int(float(m.group(1)) * 1e9 * per / 2**20) + 1024


def need_mb(model_id: str, dtype: str, min_free_mb: int) -> int:
    if min_free_mb == 0:
        return 0
    return min_free_mb if min_free_mb > 0 else model_memory_mb(model_id, dtype)


def gpu_dtype(g: dict, wanted: str) -> str:
    return "float16" if wanted == "bfloat16" and not g.get("bf16", True) else wanted


def device_key(device: str, probe: dict) -> str:
    """Stable name of a device for the speed record ("cuda:0:NVIDIA GeForce RTX 3060", "cpu")."""
    if device.startswith("cuda"):
        idx = int(device.split(":")[1]) if ":" in device else 0
        g = next((x for x in probe.get("gpus") or [] if x["index"] == idx), None)
        return f"{device}:{g['name']}" if g else device
    return "cpu"


def choose(mode: str, probe: dict, model_id: str, cfg, *, perf: "Perf | None" = None,
           cooldown: dict[str, float] | None = None, resident: dict | None = None) -> Choice:
    """`resident` = {"device": d, "model": id, "dtype": t} of the model loaded now: its memory comes back when it is
    unloaded for this one, so it counts as free on that device."""
    mode = (mode or "auto").lower()
    now = time.time()
    cooldown = cooldown or {}
    gpus = [dict(g) for g in probe.get("gpus") or []]
    ram = probe.get("avail_mb")
    if resident and resident.get("model") and resident.get("model") != model_id:
        back = model_memory_mb(resident["model"], resident.get("dtype") or "float32")
        if str(resident.get("device", "")).startswith("cuda"):
            for g in gpus:
                if f"cuda:{g['index']}" == resident["device"]:
                    g["free_mb"] += back
        elif ram is not None:
            ram += back

    def gpu_fit(g: dict) -> tuple[bool, int, str]:
        dt = gpu_dtype(g, cfg.gpu_dtype)
        need = need_mb(model_id, dt, cfg.min_free_mb)
        return g["free_mb"] - cfg.gpu_reserve_mb >= need, need, dt

    def cpu_fit() -> tuple[bool, int]:
        need = need_mb(model_id, "float32", cfg.min_free_mb)
        return (ram is None or need == 0 or ram - cfg.ram_reserve_mb >= need), need

    def cpu_choice(prefix: str) -> Choice:
        ok, need = cpu_fit()
        if ok:
            return Choice("cpu", "float32", f"{prefix}CPU(float32) – 가용 RAM {ram}MB ≥ 필요 {need}MB", need, ram)
        return Choice(None, None, f"{prefix}CPU 가용 RAM {ram}MB < 필요 {need}MB(+여유 {cfg.ram_reserve_mb}MB) – "
                                  "메모리가 빌 때까지 기다립니다(더 작은 모델: QWEN_TTS_MODEL=…0.6B-Base)", need, ram)

    if mode == "cpu":
        return cpu_choice("WORKER_DEVICE=cpu → ")
    if mode == "gpu" or mode.startswith("cuda:"):
        if not gpus:
            return Choice(None, None, "WORKER_DEVICE=" + mode + "인데 GPU가 보이지 않습니다(NVIDIA 드라이버 / NVIDIA Container "
                                      "Toolkit / CUDA용 torch 확인, 또는 WORKER_DEVICE=auto·cpu)", fatal=True)
        cands = gpus if mode == "gpu" else [g for g in gpus if f"cuda:{g['index']}" == mode]
        if not cands:
            return Choice(None, None, f"WORKER_DEVICE={mode}: 그런 GPU가 없습니다(보이는 GPU: "
                                      + ", ".join(f"cuda:{g['index']}" for g in gpus) + ")", fatal=True)
        g = max(cands, key=lambda x: x["free_mb"])
        ok, need, dt = gpu_fit(g)
        dev = f"cuda:{g['index']}"
        if ok:
            return Choice(dev, dt, f"WORKER_DEVICE={mode} → {dev} {g['name']} 여유 VRAM {g['free_mb']}MB ≥ 필요 {need}MB",
                          need, g["free_mb"])
        return Choice(None, None, f"{dev} {g['name']} 여유 VRAM {g['free_mb']}MB < 필요 {need}MB(+예비 "
                                  f"{cfg.gpu_reserve_mb}MB) – VRAM이 빌 때까지 기다립니다", need, g["free_mb"])
    # auto
    fits, why = [], []
    for g in gpus:
        dev = f"cuda:{g['index']}"
        if cooldown.get(dev, 0) > now:
            why.append(f"{dev} 최근 GPU 메모리 부족({int(cooldown[dev] - now)}초 동안 쉼)")
            continue
        ok, need, dt = gpu_fit(g)
        if ok:
            fits.append((g, need, dt))
        else:
            why.append(f"{dev} 여유 VRAM {g['free_mb']}MB < 필요 {need}MB")
    if fits:
        g, need, dt = max(fits, key=lambda x: (x[0]["free_mb"], x[0].get("capability", "")))
        dev = f"cuda:{g['index']}"
        if perf is not None and cpu_fit()[0]:
            rg, rc = perf.rtf(device_key(dev, probe), model_id), perf.rtf("cpu", model_id)
            if rg and rc and rc < 0.8 * rg:
                return cpu_choice(f"auto: 이 PC에서 잰 속도가 CPU(RTF {rc}) > {dev}(RTF {rg})라 ")
        return Choice(dev, dt, f"auto: {dev} {g['name']} 여유 VRAM {g['free_mb']}MB ≥ 필요 {need}MB", need, g["free_mb"])
    prefix = "auto: " + ("; ".join(why) if why else "GPU 없음") + " → "
    return cpu_choice(prefix)


class Perf:
    """Measured real-time factor (wall time ÷ audio length) per device and model, kept across restarts
    (DATA_DIR/state/perf.json) – the evidence `auto` uses when the GPU might not be the faster device."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        try:
            self.data: dict = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.data = {}

    def rtf(self, dev_key: str, model_id: str) -> float | None:
        e = self.data.get(f"{dev_key}|{model_id}")
        return round(e["rtf"], 3) if e and e.get("n", 0) >= 3 else None

    def add(self, dev_key: str, model_id: str, wall_ms: int, audio_ms: int) -> None:
        if audio_ms <= 0 or wall_ms <= 0:
            return
        k = f"{dev_key}|{model_id}"
        r = wall_ms / audio_ms
        with self._lock:
            e = self.data.get(k) or {"rtf": r, "n": 0}
            e["rtf"] = r if e["n"] == 0 else 0.8 * e["rtf"] + 0.2 * r
            e["n"] = min(1000, e["n"] + 1)
            self.data[k] = e
            try:
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True))
                tmp.replace(self.path)
            except OSError:
                pass
