"""Hardware / performance facts for the worker screen (TASK-070). Standard library only; the same file is
nts/app/hwinfo.py (server: local text / TTS workers) and nts-worker/nts_worker/hwinfo.py (remote worker) – a server
test checks the bytes are identical.

static()   once per process (sent with hello): CPU model / physical cores / logical threads / clocks, OS / arch /
           kernel / where it runs (WSL2, Docker Desktop, plain Docker, Linux, Windows), memory this process can see
           and the container's limit, RAM type / speed / modules from DMI (Linux host, needs root) or WMI (Windows
           without Docker), NVIDIA driver. Only what can be detected – nothing is typed in by hand.
Live       every heartbeat: CPU clock now, CPU use of this container (difference of cgroup cpu.stat), load average,
           available memory, container memory in use, NVIDIA utilisation / VRAM (nvidia-smi).

Never raises; what is unknown is left out. Numbers and short names only – no paths, no user names, no secrets.
Every file read goes through `root` and every command through `run`, so tests use fake /proc, /sys and commands.
"""
from __future__ import annotations

import json
import os
import platform as _platform
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

LIVE_MIN_S = 5.0          # samples closer together than this reuse the previous one (CPU % needs a time span)
GPU_SMI_MIN_S = 15.0      # nvidia-smi at most this often

# SMBIOS memory device type (DMI type 17 offset 0x12; WMI Win32_PhysicalMemory.SMBIOSMemoryType uses the same codes)
SMBIOS_MEM_TYPE = {0x0F: "SDRAM", 0x12: "DDR", 0x13: "DDR2", 0x18: "DDR3", 0x1A: "DDR4", 0x1B: "LPDDR",
                   0x1C: "LPDDR2", 0x1D: "LPDDR3", 0x1E: "LPDDR4", 0x1F: "Logical non-volatile", 0x20: "HBM",
                   0x21: "HBM2", 0x22: "DDR5", 0x23: "LPDDR5", 0x24: "HBM3"}

ARM_IMPLEMENTER = {"0x41": "ARM", "0x42": "Broadcom", "0x43": "Cavium", "0x46": "Fujitsu", "0x48": "HiSilicon",
                   "0x4e": "NVIDIA", "0x50": "Applied Micro", "0x51": "Qualcomm", "0x61": "Apple", "0xc0": "Ampere"}
ARM_PART = {("0x41", "0xd03"): "Cortex-A53", ("0x41", "0xd04"): "Cortex-A35", ("0x41", "0xd05"): "Cortex-A55",
            ("0x41", "0xd07"): "Cortex-A57", ("0x41", "0xd08"): "Cortex-A72", ("0x41", "0xd09"): "Cortex-A73",
            ("0x41", "0xd0a"): "Cortex-A75", ("0x41", "0xd0b"): "Cortex-A76", ("0x41", "0xd0c"): "Neoverse-N1",
            ("0x41", "0xd0d"): "Cortex-A77", ("0x41", "0xd40"): "Neoverse-V1", ("0x41", "0xd41"): "Cortex-A78",
            ("0x41", "0xd44"): "Cortex-X1", ("0x41", "0xd46"): "Cortex-A510", ("0x41", "0xd47"): "Cortex-A710",
            ("0x41", "0xd49"): "Neoverse-N2", ("0x41", "0xd4f"): "Neoverse-V2", ("0x41", "0xd84"): "Neoverse-V3",
            ("0x41", "0xd8e"): "Neoverse-N3", ("0xc0", "0xac3"): "AmpereOne", ("0xc0", "0xac4"): "AmpereOne A",
            ("0x50", "0x000"): "X-Gene", ("0x61", "0x022"): "M1", ("0x4e", "0x004"): "Carmel"}

_PS_SCRIPT = (
    "$ErrorActionPreference='SilentlyContinue';"
    "@{cpu=@(Get-CimInstance Win32_Processor | Select-Object Name,NumberOfCores,NumberOfLogicalProcessors,"
    "MaxClockSpeed,CurrentClockSpeed);"
    "mem=@(Get-CimInstance Win32_PhysicalMemory | Select-Object SMBIOSMemoryType,Speed,ConfiguredClockSpeed,Capacity);"
    "os=(Get-CimInstance Win32_OperatingSystem | Select-Object Caption,Version)} | ConvertTo-Json -Depth 4 -Compress")


def _s(v, n: int = 80) -> str | None:
    if v is None:
        return None
    v = " ".join(str(v).split())
    return v[:n] or None


def _int(v) -> int | None:
    try:
        return int(float(str(v).strip()))
    except (TypeError, ValueError):
        return None


class _Fs:
    def __init__(self, root: str | os.PathLike = "/"):
        self.root = Path(root)

    def p(self, path: str) -> Path:
        return self.root / path.lstrip("/")

    def read(self, path: str) -> str | None:
        try:
            return self.p(path).read_text(errors="replace").strip()
        except (OSError, ValueError):
            return None

    def read_bytes(self, path: str) -> bytes | None:
        try:
            return self.p(path).read_bytes()
        except OSError:          # PermissionError without root: quietly skipped
            return None

    def exists(self, path: str) -> bool:
        try:
            return self.p(path).exists()
        except OSError:
            return False

    def glob(self, pattern: str) -> list[Path]:
        try:
            return sorted(self.root.glob(pattern.lstrip("/")))
        except OSError:
            return []


def _default_run(cmd: list[str], timeout: float = 10.0) -> str | None:
    """Output of a command, or None (missing, failing, slow). Never a shell."""
    if not shutil.which(cmd[0]):
        return None
    try:
        kw = {}
        if sys.platform == "win32":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return p.stdout if p.returncode == 0 else None


# ------------------------------------------------------------------------------------------------ CPU
def _cpuinfo_blocks(text: str | None) -> list[dict[str, str]]:
    blocks, cur = [], {}
    for line in (text or "").splitlines():
        if not line.strip():
            if cur:
                blocks.append(cur)
            cur = {}
            continue
        if ":" in line:
            k, v = line.split(":", 1)
            cur[k.strip().lower()] = v.strip()
    if cur:
        blocks.append(cur)
    return blocks


def arm_name(implementer: str | None, part: str | None) -> str | None:
    if not implementer:
        return None
    imp, prt = implementer.lower(), (part or "").lower()
    vendor = ARM_IMPLEMENTER.get(imp)
    core = ARM_PART.get((imp, prt))
    if core:
        return f"{vendor} {core}" if vendor else core
    return f"{vendor or 'ARM implementer ' + imp} part {prt or '?'}"


def _base_mhz(model: str | None) -> int | None:
    m = re.search(r"@\s*([\d.]+)\s*GHz", model or "", re.I)
    return int(round(float(m.group(1)) * 1000)) if m else None


def cpu_linux(fs: _Fs) -> dict:
    blocks = [b for b in _cpuinfo_blocks(fs.read("/proc/cpuinfo")) if "processor" in b]
    out: dict = {}
    model = next((b.get("model name") for b in blocks if b.get("model name")), None)
    if not model:  # ARM: "CPU implementer" / "CPU part"; some boards name the SoC in "Hardware"
        b0 = blocks[0] if blocks else {}
        model = arm_name(b0.get("cpu implementer"), b0.get("cpu part")) or next(
            (b.get("hardware") for b in blocks if b.get("hardware")), None)
        if not model:
            dt_model = fs.read("/sys/firmware/devicetree/base/model")
            model = dt_model.strip("\x00") if dt_model else None
    out["model"] = _s(model)
    vendor = next((b.get("vendor_id") for b in blocks if b.get("vendor_id")), None)
    if vendor:
        out["vendor"] = _s(vendor, 40)
    threads = len(blocks) or None
    out["threads"] = threads
    pairs = {(b.get("physical id"), b.get("core id")) for b in blocks if "core id" in b}
    sockets = {b.get("physical id") for b in blocks if "physical id" in b}
    if pairs:
        out["cores"] = len(pairs)
    elif blocks and blocks[0].get("cpu cores"):
        out["cores"] = (_int(blocks[0]["cpu cores"]) or 0) * max(1, len(sockets)) or None
    elif threads:
        out["cores"] = threads      # ARM / VMs without topology: one thread per core
    if sockets:
        out["sockets"] = len(sockets)
    out["base_mhz"] = _base_mhz(model)
    mx = _int(fs.read("/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq"))
    if mx:
        out["max_mhz"] = mx // 1000
    flags = next((b.get("flags") or b.get("features") for b in blocks if b.get("flags") or b.get("features")), "")
    fl = set(flags.split())
    simd = [f for f in ("avx512f", "avx2", "avx", "sse4_2", "asimd", "sve", "sve2") if f in fl]
    if simd:
        out["simd"] = " ".join(simd)[:60]
    return {k: v for k, v in out.items() if v is not None}


def cpu_mhz_now(fs: _Fs) -> int | None:
    vals = [_int(fs.read(str(p.relative_to(fs.root)))) for p in fs.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq")]
    vals = [v for v in vals if v]
    if vals:
        return int(sum(vals) / len(vals) / 1000)
    mhz = [float(b["cpu mhz"]) for b in _cpuinfo_blocks(fs.read("/proc/cpuinfo")) if _int(b.get("cpu mhz"))]
    return int(sum(mhz) / len(mhz)) if mhz else None


# ---------------------------------------------------------------------------------------- environment
def environment(fs: _Fs, system: str) -> dict:
    """{system, kernel, arch, distro, kind, container, vm_memory}; kind: docker_desktop_wsl2 | docker_desktop |
    docker | wsl2 | linux | windows | macos | other. vm_memory: the memory this process sees is a VM's (Docker
    Desktop / WSL2), not the whole PC's."""
    out: dict = {"system": system, "arch": _s(_platform.machine(), 20)}
    if system == "Linux":
        rel = fs.read("/proc/sys/kernel/osrelease") or _platform.release()
        low = (rel or "").lower() + " " + (fs.read("/proc/version") or "").lower()
        out["kernel"] = _s(rel, 80)
        cg = (fs.read("/proc/1/cgroup") or "").lower()
        container = (fs.exists("/.dockerenv") or fs.exists("/run/.containerenv")
                     or any(m in cg for m in ("docker", "containerd", "kubepods", "libpod", "lxc")))
        wsl = "microsoft" in low
        linuxkit = "linuxkit" in low
        kind = ("docker_desktop_wsl2" if container and wsl else "docker_desktop" if container and linuxkit
                else "docker" if container else "wsl2" if wsl else "linux")
        out.update(kind=kind, container=container, vm_memory=kind in ("docker_desktop_wsl2", "docker_desktop", "wsl2"))
        for line in (fs.read("/etc/os-release") or "").splitlines():
            if line.startswith("PRETTY_NAME="):
                out["distro"] = _s(line.split("=", 1)[1].strip().strip('"'), 60)
    elif system == "Windows":
        out.update(kind="windows", container=False, vm_memory=False, kernel=_s(_platform.version(), 40))
    elif system == "Darwin":
        out.update(kind="macos", container=False, vm_memory=False, kernel=_s(_platform.release(), 40))
    else:
        out.update(kind="other", container=False, vm_memory=False)
    return {k: v for k, v in out.items() if v is not None}


# --------------------------------------------------------------------------------------------- memory
def _meminfo(fs: _Fs) -> dict[str, int]:
    out: dict[str, int] = {}
    for line in (fs.read("/proc/meminfo") or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            out[parts[0].rstrip(":")] = int(parts[1]) // 1024
    return out


def cgroup_memory(fs: _Fs) -> dict:
    """{limit_mb, used_mb} of this container's memory cgroup (v2, then v1); {} without a limit."""
    for lim_p, cur_p in (("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"),
                         ("/sys/fs/cgroup/memory/memory.limit_in_bytes", "/sys/fs/cgroup/memory/memory.usage_in_bytes")):
        lim, cur = fs.read(lim_p), fs.read(cur_p)
        if lim is None:
            continue
        out = {}
        if cur and cur.isdigit():
            out["used_mb"] = int(cur) // 2**20
        if lim.isdigit() and int(lim) < 1 << 60:
            out["limit_mb"] = int(lim) // 2**20
        return out
    return {}


def _win_memory() -> dict:
    """Windows without psutil: GlobalMemoryStatusEx."""
    try:
        import ctypes

        class MS(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        m = MS()
        m.dwLength = ctypes.sizeof(MS)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):  # type: ignore[attr-defined]
            return {"total_mb": int(m.ullTotalPhys // 2**20), "avail_mb": int(m.ullAvailPhys // 2**20)}
    except Exception:  # noqa: BLE001
        pass
    return {}


def memory(fs: _Fs, system: str) -> dict:
    """{total_mb (what this process sees), host_avail_mb, limit_mb, used_mb (container), avail_mb (the smaller of
    the host's available memory and the container's headroom – what a model load can still get)}."""
    out: dict = {}
    if system == "Linux":
        mi = _meminfo(fs)
        out["total_mb"], out["host_avail_mb"] = mi.get("MemTotal"), mi.get("MemAvailable")
        out.update(cgroup_memory(fs))
    else:
        try:
            import psutil
            vm = psutil.virtual_memory()
            out["total_mb"], out["host_avail_mb"] = int(vm.total // 2**20), int(vm.available // 2**20)
        except Exception:  # noqa: BLE001
            w = _win_memory() if system == "Windows" else {}
            out["total_mb"], out["host_avail_mb"] = w.get("total_mb"), w.get("avail_mb")
    vals = [v for v in (out.get("host_avail_mb"),
                        (out["limit_mb"] - out.get("used_mb", 0)) if out.get("limit_mb") else None) if v is not None]
    if vals:
        out["avail_mb"] = max(0, min(vals))
    return {k: v for k, v in out.items() if v is not None}


def dmi_type17(raw: bytes) -> dict | None:
    """One SMBIOS memory device (DMI type 17) → {size_mb, type, speed_mts, configured_mts}; None for an empty slot."""
    if len(raw) < 0x15 or raw[0] != 17:
        return None
    ln = raw[1]
    w = lambda o: int.from_bytes(raw[o:o + 2], "little") if ln >= o + 2 and len(raw) >= o + 2 else None  # noqa: E731
    d = lambda o: int.from_bytes(raw[o:o + 4], "little") if ln >= o + 4 and len(raw) >= o + 4 else None  # noqa: E731
    size = w(0x0C)
    if not size:
        return None                              # no module installed
    out: dict = {}
    if size == 0x7FFF:
        ext = d(0x1C)
        out["size_mb"] = (ext & 0x7FFFFFFF) if ext else None
    elif size != 0xFFFF:
        out["size_mb"] = (size & 0x7FFF) // 1024 if size & 0x8000 else size
    t = raw[0x12] if ln > 0x12 else None
    out["type"] = SMBIOS_MEM_TYPE.get(t) if t is not None else None
    sp, cs = w(0x15), w(0x20)
    if sp == 0xFFFF:
        sp = d(0x54)
    if cs == 0xFFFF:
        cs = d(0x58)
    out["speed_mts"] = sp or None
    out["configured_mts"] = cs or None
    return out


def _dmidecode(text: str | None) -> list[dict]:
    mods = []
    for sect in (text or "").split("\n\n"):
        if "Memory Device" not in sect:
            continue
        kv = {}
        for line in sect.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                kv[k.strip()] = v.strip()
        size = kv.get("Size", "")
        m = re.match(r"(\d+)\s*(GB|MB|KB)", size)
        if not m:
            continue                              # "No Module Installed"
        n = int(m.group(1))
        size_mb = n * 1024 if m.group(2) == "GB" else n if m.group(2) == "MB" else n // 1024
        sp = re.match(r"(\d+)", kv.get("Speed", ""))
        cs = re.match(r"(\d+)", kv.get("Configured Memory Speed", kv.get("Configured Clock Speed", "")))
        t = kv.get("Type")
        mods.append({"size_mb": size_mb, "type": t if t and t not in ("Unknown", "Other") else None,
                     "speed_mts": int(sp.group(1)) if sp else None, "configured_mts": int(cs.group(1)) if cs else None})
    return mods


def summarize_modules(mods: list[dict], source: str) -> dict | None:
    mods = [m for m in mods if m]
    if not mods:
        return None
    types = sorted({m["type"] for m in mods if m.get("type")})
    speeds = [m["speed_mts"] for m in mods if m.get("speed_mts")]
    conf = [m["configured_mts"] for m in mods if m.get("configured_mts")]
    sizes = [m["size_mb"] for m in mods if m.get("size_mb")]
    out = {"source": source, "modules": len(mods), "type": "/".join(types)[:30] or None,
           "speed_mts": max(speeds) if speeds else None, "configured_mts": min(conf) if conf else None,
           "total_mb": sum(sizes) if sizes else None}
    return {k: v for k, v in out.items() if v is not None}


def ram_linux(fs: _Fs, run) -> dict | None:
    mods = []
    for p in fs.glob("/sys/firmware/dmi/entries/17-*/raw"):
        raw = fs.read_bytes(str(p.relative_to(fs.root)))
        if raw:
            mods.append(dmi_type17(raw))
    got = summarize_modules(mods, "dmi")
    if got:
        return got
    return summarize_modules(_dmidecode(run(["dmidecode", "-t", "17"], timeout=5.0)), "dmidecode")


def windows_wmi(run) -> dict:
    out = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", _PS_SCRIPT], timeout=20.0)
    try:
        return json.loads(out) if out else {}
    except ValueError:
        return {}


def _as_list(v) -> list:
    return v if isinstance(v, list) else [v] if isinstance(v, dict) else []


def ram_windows(wmi: dict) -> dict | None:
    mods = []
    for m in _as_list(wmi.get("mem")):
        cap = _int(m.get("Capacity"))
        mods.append({"size_mb": cap // 2**20 if cap else None,
                     "type": SMBIOS_MEM_TYPE.get(_int(m.get("SMBIOSMemoryType")) or -1),
                     "speed_mts": _int(m.get("Speed")) or None,
                     "configured_mts": _int(m.get("ConfiguredClockSpeed")) or None})
    return summarize_modules(mods, "wmi")


def cpu_windows(wmi: dict) -> dict:
    cpus = _as_list(wmi.get("cpu"))
    if not cpus:
        return {"model": _s(_platform.processor()), "threads": os.cpu_count()}
    c0 = cpus[0]
    out = {"model": _s(c0.get("Name")), "cores": sum(_int(c.get("NumberOfCores")) or 0 for c in cpus) or None,
           "threads": sum(_int(c.get("NumberOfLogicalProcessors")) or 0 for c in cpus) or None,
           "max_mhz": _int(c0.get("MaxClockSpeed")), "sockets": len(cpus)}
    out["base_mhz"] = _base_mhz(out["model"]) or out["max_mhz"]
    return {k: v for k, v in out.items() if v is not None}


# ------------------------------------------------------------------------------------------------ GPU
def nvidia_smi(run) -> list[dict]:
    out = run(["nvidia-smi", "--query-gpu=index,name,driver_version,utilization.gpu,memory.used,memory.total,"
               "temperature.gpu", "--format=csv,noheader,nounits"], timeout=5.0)
    gpus = []
    for line in (out or "").splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) < 7 or _int(p[0]) is None:
            continue
        gpus.append({k: v for k, v in {"index": _int(p[0]), "name": _s(p[1]), "driver": _s(p[2], 30),
                                       "util_pct": _int(p[3]), "used_mb": _int(p[4]), "total_mb": _int(p[5]),
                                       "temp_c": _int(p[6])}.items() if v is not None})
    return gpus


def gpu_static(gpus: list[dict] | None, cuda_version: str | None, smi: list[dict]) -> dict:
    """NVIDIA GPUs (from torch – name, VRAM, compute capability, bf16) + CUDA build of torch + driver (nvidia-smi)."""
    items = []
    for g in gpus or []:
        items.append({k: g.get(k) for k in ("index", "name", "total_mb", "capability", "bf16") if g.get(k) is not None})
    if not items:   # torch not loaded yet / CPU build: what nvidia-smi sees
        items = [{k: g[k] for k in ("index", "name", "total_mb") if k in g} for g in smi]
    out: dict = {"nvidia": items[:8]}
    if cuda_version:
        out["cuda"] = _s(cuda_version, 20)
    drv = next((g.get("driver") for g in smi if g.get("driver")), None)
    if drv:
        out["driver"] = drv
    return out


# --------------------------------------------------------------------------------------------- static
def static(*, root: str | os.PathLike = "/", system: str | None = None, run=None,
           gpus: list[dict] | None = None, cuda_version: str | None = None) -> dict:
    """The fixed facts (see module doc). `gpus` = the torch probe of the caller (index/name/total_mb/capability/bf16),
    `cuda_version` = torch.version.cuda when torch is already imported."""
    fs, run = _Fs(root), run or _default_run
    system = system or _platform.system()
    try:
        envi = environment(fs, system)
        wmi = windows_wmi(run) if system == "Windows" else {}
        cpu = cpu_linux(fs) if system == "Linux" else cpu_windows(wmi) if system == "Windows" else {
            "model": _s(_platform.processor()), "threads": os.cpu_count()}
        mem = memory(fs, system)
        ram = ram_linux(fs, run) if system == "Linux" else ram_windows(wmi) if system == "Windows" else None
        # RAM facts only count when they say something about the modules: a VM's DMI says "Other" / speed 0 and
        # its sizes are the VM's, not the PC's – then nothing is reported (the screen hides the line)
        if ram and not (ram.get("type") or ram.get("speed_mts")):
            ram = None
        smi = nvidia_smi(run) if (gpus or shutil.which("nvidia-smi") or run is not _default_run) else []
        out = {"cpu": {k: v for k, v in cpu.items() if v is not None}, "os": envi,
               "mem": {k: mem[k] for k in ("total_mb", "limit_mb") if k in mem},
               "gpu": gpu_static(gpus, cuda_version, smi)}
        if ram:
            out["ram"] = ram
        return out
    except Exception as e:  # noqa: BLE001 – display data must never stop a worker
        return {"error": _s(type(e).__name__, 40)}


# ----------------------------------------------------------------------------------------------- live
class Live:
    """Changing values; call sample() every heartbeat. CPU use = difference of this cgroup's CPU time between two
    samples ÷ (elapsed time × CPUs it may use)."""

    def __init__(self, *, root: str | os.PathLike = "/", system: str | None = None, run=None, clock=time.monotonic,
                 cpus: float | None = None, nvidia: bool | None = None):
        self.fs, self.run = _Fs(root), run or _default_run
        self.system = system or _platform.system()
        self.clock = clock
        self._cpus = cpus
        self._prev: tuple[float, float] | None = None
        self._last: dict | None = None
        self._last_t = -1e18
        self._smi: list[dict] = []
        self._smi_t = -1e18
        self.nvidia = bool(shutil.which("nvidia-smi")) if nvidia is None else nvidia

    def cpus(self) -> float:
        """CPUs this container may use: cgroup cpu.max quota, else the affinity mask."""
        if self._cpus:
            return self._cpus
        q = (self.fs.read("/sys/fs/cgroup/cpu.max") or "").split()
        if len(q) == 2 and q[0].isdigit() and q[1].isdigit() and int(q[1]):
            return int(q[0]) / int(q[1])
        q1, p1 = _int(self.fs.read("/sys/fs/cgroup/cpu/cpu.cfs_quota_us")), _int(self.fs.read("/sys/fs/cgroup/cpu/cpu.cfs_period_us"))
        if q1 and q1 > 0 and p1:
            return q1 / p1
        try:
            return float(len(os.sched_getaffinity(0)) or (os.cpu_count() or 1))
        except (AttributeError, OSError):
            return float(os.cpu_count() or 1)

    def cpu_seconds(self) -> tuple[float, str] | None:
        """(CPU seconds used so far, scope) – scope 'container' (cgroup) or 'system' (/proc/stat, no cgroup)."""
        st = self.fs.read("/sys/fs/cgroup/cpu.stat")
        for line in (st or "").splitlines():
            if line.startswith("usage_usec "):
                return int(line.split()[1]) / 1e6, "container"
        for p in ("/sys/fs/cgroup/cpuacct/cpuacct.usage", "/sys/fs/cgroup/cpu,cpuacct/cpuacct.usage"):
            v = _int(self.fs.read(p))
            if v is not None:
                return v / 1e9, "container"
        first = (self.fs.read("/proc/stat") or "").splitlines()[:1]
        if first and first[0].startswith("cpu "):
            vals = [int(x) for x in first[0].split()[1:] if x.isdigit()]
            if len(vals) >= 4:
                hz = 100.0
                try:
                    hz = float(os.sysconf("SC_CLK_TCK"))
                except (AttributeError, ValueError, OSError):
                    pass
                busy = sum(vals) - vals[3] - (vals[4] if len(vals) > 4 else 0)
                return busy / hz, "system"
        return None

    def sample(self) -> dict:
        now = self.clock()
        if self._last is not None and now - self._last_t < LIVE_MIN_S:
            return self._last
        try:
            out = self._sample(now)
        except Exception:  # noqa: BLE001
            out = {}
        self._last, self._last_t = out, now
        return out

    def _sample(self, now: float) -> dict:
        out: dict = {}
        if self.system == "Linux":
            used = self.cpu_seconds()
            if used is not None:
                n = self.cpus()
                if self._prev is not None and now > self._prev[0]:
                    busy = max(0.0, used[0] - self._prev[1]) / (now - self._prev[0])
                    out.update(cpu_pct=round(min(100.0, 100.0 * busy / max(n, 0.01)), 1), cpu_busy=round(busy, 2))
                out.update(cpu_scope=used[1], cpu_avail=round(n, 2))
                self._prev = (now, used[0])
            la = (self.fs.read("/proc/loadavg") or "").split()
            if len(la) >= 3:
                try:
                    out["load"] = [round(float(x), 2) for x in la[:3]]
                except ValueError:
                    pass
            mhz = cpu_mhz_now(self.fs)
            if mhz:
                out["cpu_mhz"] = mhz
        else:
            try:
                import psutil
                out["cpu_pct"] = round(float(psutil.cpu_percent(interval=None)), 1)
                out["cpu_scope"] = "system"
            except Exception:  # noqa: BLE001
                pass
        mem = memory(self.fs, self.system)
        out.update({k: mem[k] for k in ("avail_mb", "host_avail_mb", "used_mb", "limit_mb", "total_mb") if k in mem})
        if self.nvidia and now - self._smi_t >= GPU_SMI_MIN_S:
            self._smi, self._smi_t = nvidia_smi(self.run), now
        if self._smi:
            out["gpu"] = [{k: g[k] for k in ("index", "util_pct", "used_mb", "total_mb", "temp_c") if k in g}
                          for g in self._smi][:8]
        return out
