"""What this machine has free right now: RAM available to this process (the smaller of the host's MemAvailable and
the container's cgroup headroom, so a docker `mem_limit` counts), CPU cores, and per NVIDIA GPU the free/total VRAM
and compute capability (torch.cuda.mem_get_info – it also sees memory other programs use). Numbers only."""
from __future__ import annotations

import os
from pathlib import Path


def _read(path: str) -> str | None:
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def _meminfo() -> dict[str, int]:
    out: dict[str, int] = {}
    for line in (_read("/proc/meminfo") or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            out[parts[0].rstrip(":")] = int(parts[1]) // 1024
    return out


def _cgroup_headroom_mb() -> int | None:
    for lim_p, cur_p in (("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"),
                         ("/sys/fs/cgroup/memory/memory.limit_in_bytes", "/sys/fs/cgroup/memory/memory.usage_in_bytes")):
        lim, cur = _read(lim_p), _read(cur_p)
        if lim is None or cur is None:
            continue
        if not lim.isdigit() or not cur.isdigit():
            return None
        lim_i, cur_i = int(lim), int(cur)
        if lim_i >= 1 << 60:
            return None
        return max(0, (lim_i - cur_i) // 2**20)
    return None


def rss_mb() -> int | None:
    st = _read("/proc/self/status")
    if st:
        for line in st.splitlines():
            if line.startswith("VmRSS:"):
                try:
                    return int(line.split()[1]) // 1024
                except (IndexError, ValueError):
                    return None
    try:
        import psutil
        return int(psutil.Process().memory_info().rss // 2**20)
    except Exception:  # noqa: BLE001
        return None


def memory() -> dict:
    """{avail_mb, total_mb, rss_mb}; None where unknown (non-Linux without psutil)."""
    mi = _meminfo()
    host, total = mi.get("MemAvailable"), mi.get("MemTotal")
    if host is None:
        try:
            import psutil
            vm = psutil.virtual_memory()
            host, total = int(vm.available // 2**20), int(vm.total // 2**20)
        except Exception:  # noqa: BLE001
            pass
    vals = [v for v in (host, _cgroup_headroom_mb()) if v is not None]
    return {"avail_mb": min(vals) if vals else None, "total_mb": total, "rss_mb": rss_mb()}


def cpu_count() -> int:
    try:
        return len(os.sched_getaffinity(0)) or (os.cpu_count() or 1)
    except (AttributeError, OSError):
        return os.cpu_count() or 1


def gpus(torch) -> list[dict]:
    """NVIDIA GPUs torch can use: index, name, total/free MB (free = what other processes left), compute capability,
    bf16 support. [] without CUDA."""
    if torch is None:
        return []
    try:
        if not torch.cuda.is_available():
            return []
        n = int(torch.cuda.device_count())
    except Exception:  # noqa: BLE001 – broken driver = no GPU
        return []
    out = []
    for i in range(n):
        try:
            free, total = torch.cuda.mem_get_info(i)
            props = torch.cuda.get_device_properties(i)
            cap = (int(getattr(props, "major", 0)), int(getattr(props, "minor", 0)))
            out.append({"index": i, "name": str(getattr(props, "name", f"cuda:{i}"))[:80],
                        "total_mb": int(total // 2**20), "free_mb": int(free // 2**20),
                        "capability": f"{cap[0]}.{cap[1]}", "bf16": cap >= (8, 0)})
        except Exception:  # noqa: BLE001 – a GPU that cannot be queried is skipped
            continue
    return out


def probe(torch) -> dict:
    return {**memory(), "cpu_count": cpu_count(), "gpus": gpus(torch)}
