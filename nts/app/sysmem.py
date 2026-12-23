"""Process / host memory readings for the TTS worker (TASK-065): resident set size of this process and the memory
still available to it – the smaller of the host's MemAvailable and the container's cgroup limit minus its usage, so a
`mem_limit` in docker-compose is respected. Linux /proc and /sys only (no extra dependency); None when unknown."""
from __future__ import annotations

import os
from pathlib import Path


def _read(path: str) -> str | None:
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def rss_mb(pid: int | None = None) -> int | None:
    st = _read(f"/proc/{pid or 'self'}/status")
    if not st:
        return None
    for line in st.splitlines():
        if line.startswith("VmRSS:"):
            try:
                return int(line.split()[1]) // 1024
            except (IndexError, ValueError):
                return None
    return None


def _meminfo() -> dict[str, int]:
    out: dict[str, int] = {}
    for line in (_read("/proc/meminfo") or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            out[parts[0].rstrip(":")] = int(parts[1]) // 1024  # kB → MB
    return out


def _cgroup_headroom_mb() -> int | None:
    """Limit − usage of this container's memory cgroup (v2, then v1); None without a limit."""
    for lim_p, cur_p in (("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"),
                         ("/sys/fs/cgroup/memory/memory.limit_in_bytes", "/sys/fs/cgroup/memory/memory.usage_in_bytes")):
        lim, cur = _read(lim_p), _read(cur_p)
        if lim is None or cur is None:
            continue
        if not lim.isdigit() or not cur.isdigit():
            return None  # "max" = no limit
        lim_i, cur_i = int(lim), int(cur)
        if lim_i >= 1 << 60:  # cgroup v1 "unlimited"
            return None
        return max(0, (lim_i - cur_i) // 2**20)
    return None


def available_mb() -> int | None:
    host = _meminfo().get("MemAvailable")
    cg = _cgroup_headroom_mb()
    vals = [v for v in (host, cg) if v is not None]
    return min(vals) if vals else None


def snapshot() -> dict:
    """{rss_mb, avail_mb, total_mb} – numbers only, safe for logs and the worker heartbeat."""
    mi = _meminfo()
    return {"rss_mb": rss_mb(), "avail_mb": available_mb(), "total_mb": mi.get("MemTotal")}


def cpu_count() -> int:
    try:
        return len(os.sched_getaffinity(0)) or (os.cpu_count() or 1)
    except (AttributeError, OSError):
        return os.cpu_count() or 1
