"""Whitelist of the hardware / performance fields a worker may report (TASK-070, see app/hwinfo.py): `hw` (fixed,
sent with hello) and `hw_live` (changing, every heartbeat). Only the listed keys survive, strings are cut to the
given length, numbers must be numbers, lists hold at most 8 items – so a worker cannot put long text, paths or
secrets into the worker screen. Used when the server stores a worker's status and again when GET /api/workers
answers (rows written by older versions are filtered the same way)."""
from __future__ import annotations

N, B = "n", "b"      # number, boolean; an int = string with that maximum length

HW_STATIC = {
    "cpu": {"model": 80, "vendor": 40, "cores": N, "threads": N, "sockets": N, "base_mhz": N, "max_mhz": N,
            "simd": 60, "use_threads": N, "use_threads_set": N},
    "os": {"system": 20, "arch": 20, "kernel": 80, "distro": 60, "kind": 24, "container": B, "vm_memory": B},
    "mem": {"total_mb": N, "limit_mb": N},
    "ram": {"source": 12, "type": 30, "speed_mts": N, "configured_mts": N, "modules": N, "total_mb": N},
    "gpu": {"nvidia": [{"index": N, "name": 80, "total_mb": N, "capability": 10, "bf16": B}], "cuda": 20,
            "driver": 30},
    "error": 40,
}

HW_LIVE = {
    "cpu_pct": N, "cpu_busy": N, "cpu_scope": 12, "cpu_avail": N, "load": [N], "cpu_mhz": N,
    "avail_mb": N, "host_avail_mb": N, "used_mb": N, "limit_mb": N, "total_mb": N,
    "gpu": [{"index": N, "util_pct": N, "used_mb": N, "total_mb": N, "temp_c": N}],
}

MAX_LIST = 8


def clean(schema, v):
    if schema == N:
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) < 1e12 else None
    if schema == B:
        return v if isinstance(v, bool) else None
    if isinstance(schema, int):
        return " ".join(v.split())[:schema] or None if isinstance(v, str) else None
    if isinstance(schema, list):
        if not isinstance(v, list):
            return None
        out = [x for x in (clean(schema[0], x) for x in v[:MAX_LIST]) if x is not None]
        return out or None
    if isinstance(schema, dict):
        if not isinstance(v, dict):
            return None
        out = {}
        for k, sub in schema.items():
            if k in v:
                x = clean(sub, v[k])
                if x is not None and x != {}:
                    out[k] = x
        return out or None
    return None


def clean_static(v) -> dict | None:
    return clean(HW_STATIC, v)


def clean_live(v) -> dict | None:
    return clean(HW_LIVE, v)
