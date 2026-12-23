"""Local, crash-safe state of the worker (DATA_DIR – a Docker volume, so it survives container restarts).

* spool/<task_id>.f32 + .json – a finished result is written here (temp → fsync → rename, data before meta) before
  it is uploaded and removed after the server confirmed it. A worker killed between synthesis and upload sends it
  at the next start instead of synthesizing again; a server that is down meanwhile gets it when it is back.
* state/worker_id – the worker's identity across restarts: the server hands its unfinished tasks back at once.
  Several workers sharing one DATA_DIR (docker compose --scale) each lock their own slot (worker_id, worker_id.1,
  …) so they never share an id; a restarted container takes its free slot – and identity – back.
* state/current.json – what the worker is doing (phase, model, device, tasks). Left behind only by a crash; the next
  start reads it, e.g. a crash during a GPU model load makes `auto` avoid that GPU for a while.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path

_SAFE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".tmp_{path.name}_{uuid.uuid4().hex[:6]}")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class Spool:
    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        for p in self.dir.glob(".tmp_*"):
            try:
                p.unlink()
            except OSError:
                pass

    def put(self, task_id: str, meta: dict, data: bytes) -> None:
        if not _SAFE.match(task_id):
            raise ValueError("bad task id")
        _atomic_write(self.dir / f"{task_id}.f32", data)
        _atomic_write(self.dir / f"{task_id}.json", json.dumps(meta).encode())

    def ids(self) -> list[str]:
        out = []
        for p in sorted(self.dir.glob("*.json"), key=lambda x: x.stat().st_mtime):
            tid = p.stem
            if (self.dir / f"{tid}.f32").exists():
                out.append(tid)
        return out

    def load(self, task_id: str) -> tuple[dict, bytes]:
        meta = json.loads((self.dir / f"{task_id}.json").read_text())
        return meta, (self.dir / f"{task_id}.f32").read_bytes()

    def drop(self, task_id: str) -> None:
        for suffix in (".json", ".f32"):
            try:
                (self.dir / f"{task_id}{suffix}").unlink()
            except FileNotFoundError:
                pass


def identity(state_dir: Path, configured: str = "") -> tuple[str, int, object]:
    """(worker id, slot, lock handle). WORKER_ID from .env wins (one worker per DATA_DIR then); otherwise the first
    slot no running worker holds (flock, released by the kernel when a process dies). Without flock (Windows) slot 0."""
    if configured:
        return configured, 0, None
    sd = Path(state_dir)
    sd.mkdir(parents=True, exist_ok=True)
    try:
        import fcntl
    except ImportError:
        return worker_id(sd), 0, None
    for slot in range(64):
        name = "worker_id" if slot == 0 else f"worker_id.{slot}"
        fh = open(sd / f"{name}.lock", "a+")  # noqa: SIM115 – kept open for the process lifetime
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            continue
        return worker_id(sd, name=name), slot, fh
    raise RuntimeError("more than 64 workers share this DATA_DIR")


def worker_id(state_dir: Path, configured: str = "", name: str = "worker_id") -> str:
    """WORKER_ID from .env, else the id this data directory (slot) got on its first start."""
    if configured:
        return configured
    p = Path(state_dir) / name
    try:
        v = p.read_text().strip()
        if _SAFE.match(v):
            return v
    except OSError:
        pass
    v = f"w-{uuid.uuid4().hex[:12]}"
    _atomic_write(p, v.encode())
    return v


class Journal:
    def __init__(self, state_dir: Path, slot: int = 0):
        self.path = Path(state_dir) / ("current.json" if slot == 0 else f"current.{slot}.json")

    def previous(self) -> dict | None:
        """What the previous run was doing when it died (None after a clean stop)."""
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return None

    def write(self, state: dict) -> None:
        try:
            _atomic_write(self.path, json.dumps(state).encode())
        except OSError:
            pass

    def clear(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
