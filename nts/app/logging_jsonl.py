"""Persistent structured JSONL logs (§9.4).

Three logical files under `/data/logs/`:
  * app.jsonl       – operational events / API metadata
  * progress.jsonl  – job / stage progress history
  * errors.jsonl    – errors with error_id and masked traceback

Several processes (api, worker, gpu-worker) append to the same files. Every write
holds an exclusive `flock` on a sidecar lock file so lines never interleave and
rotation (10 MiB x 10 backups by default) is done by exactly one writer.
If the volume is not writable the event is mirrored to stderr and a warning flag
is kept in memory (exposed to the web UI) – the original job error is never hidden.
"""
from __future__ import annotations

import datetime as _dt
import fcntl
import json
import os
import re
import sys
import threading
import time
import traceback
import uuid
from pathlib import Path
from typing import Any, Iterable, Iterator

LOG_KINDS = ("app", "progress", "errors")
_SECRET_KEYS = re.compile(r"(api[_-]?key|authorization|secret|password|token(?!s)|groq_api_key|cookie)", re.I)
_BEARER = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.I)
_GSK = re.compile(r"gsk_[A-Za-z0-9]{8,}")
# Keys that must never carry novel text / prompts in default logs.
_CONTENT_KEYS = {"text", "prompt", "messages", "content", "source_text", "localized_text", "body"}

_state = {"write_failed": False, "last_failure": None}
_lock = threading.Lock()


def now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).astimezone().isoformat(timespec="milliseconds")


class Scrubber:
    """Removes secrets, absolute data paths and novel text from log payloads."""

    def __init__(self, secrets: Iterable[str] = (), data_dir: Path | None = None):
        self.secrets = [s for s in secrets if s and len(s) >= 6]
        self.data_dir = str(data_dir) if data_dir else None

    def text(self, s: str) -> str:
        for sec in self.secrets:
            s = s.replace(sec, "***")
        s = _BEARER.sub(r"\1***", s)
        s = _GSK.sub("gsk_***", s)
        if self.data_dir:
            s = s.replace(self.data_dir + os.sep, "data/").replace(self.data_dir, "data")
        home = os.path.expanduser("~")
        if home and home != "/":
            s = s.replace(home, "~")
        return s

    def __call__(self, value: Any, key: str | None = None) -> Any:
        if key is not None and _SECRET_KEYS.search(key):
            return "***" if value not in (None, "") else value
        if key is not None and key in _CONTENT_KEYS and isinstance(value, (str, list, dict)):
            return "[content omitted]"
        if isinstance(value, dict):
            return {k: self(v, str(k)) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self(v) for v in value]
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, (int, float, bool)) or value is None:
            return value
        return self.text(str(value))


class JsonlLogger:
    def __init__(self, logs_dir: Path, service: str, *, max_bytes: int = 10 * 1024 * 1024,
                 backups: int = 10, secrets: Iterable[str] = (), data_dir: Path | None = None,
                 echo: bool = True):
        self.logs_dir = Path(logs_dir)
        self.service = service
        self.max_bytes = max_bytes
        self.backups = backups
        self.scrub = Scrubber(secrets, data_dir)
        self.echo = echo
        self._throttle: dict[str, tuple[float, float]] = {}
        try:
            self.logs_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:  # pragma: no cover - volume issues
            self._fail(f"cannot create log dir: {e}")

    def add_secret(self, value: str | None) -> None:
        """A secret that appeared after start (TASK-091: a key entered on the screen) is scrubbed from now on."""
        if value and len(value) >= 6 and value not in self.scrub.secrets:
            self.scrub.secrets.append(value)

    # ----------------------------------------------------------------- core
    def _fail(self, msg: str) -> None:
        _state["write_failed"] = True
        _state["last_failure"] = {"at": now_iso(), "message": msg}
        print(json.dumps({"timestamp": now_iso(), "level": "ERROR", "event_type": "log_write_failed",
                          "service": self.service, "message": msg}, ensure_ascii=False), file=sys.stderr, flush=True)

    def _rotate_if_needed(self, path: Path) -> None:
        try:
            if path.exists() and path.stat().st_size >= self.max_bytes:
                for i in range(self.backups - 1, 0, -1):
                    src = path.with_name(f"{path.name}.{i}")
                    if src.exists():
                        os.replace(src, path.with_name(f"{path.name}.{i + 1}"))
                os.replace(path, path.with_name(f"{path.name}.1"))
        except OSError as e:
            self._fail(f"rotation failed: {e}")

    def write(self, kind: str, record: dict) -> dict:
        assert kind in LOG_KINDS
        rec = {
            "timestamp": now_iso(),
            "level": record.pop("level", "INFO"),
            "event_type": record.pop("event_type", "event"),
            "service": self.service,
            "event_id": uuid.uuid4().hex,
        }
        for k, v in record.items():
            if v is not None:
                rec[k] = v
        rec = self.scrub(rec)
        line = json.dumps(rec, ensure_ascii=False, default=str) + "\n"
        path = self.logs_dir / f"{kind}.jsonl"
        lock_path = self.logs_dir / f".{kind}.lock"
        with _lock:
            try:
                with open(lock_path, "a+") as lf:
                    fcntl.flock(lf, fcntl.LOCK_EX)
                    try:
                        self._rotate_if_needed(path)
                        with open(path, "a", encoding="utf-8") as f:
                            f.write(line)
                            f.flush()
                    finally:
                        fcntl.flock(lf, fcntl.LOCK_UN)
            except OSError as e:
                self._fail(f"{kind}.jsonl write failed: {e}")
        if self.echo and (kind == "errors" or rec["level"] in ("WARNING", "ERROR")
                          or rec["event_type"] in ("service_started", "service_stopped", "recovery_started",
                                                   "recovery_completed", "job_completed", "job_failed",
                                                   "stage_completed")):
            stream = sys.stderr if kind == "errors" or rec["level"] == "ERROR" else sys.stdout
            print(line.rstrip("\n"), file=stream, flush=True)
        return rec

    # ------------------------------------------------------------ helpers
    def app(self, event_type: str, message: str | None = None, level: str = "INFO", **fields) -> dict:
        return self.write("app", {"event_type": event_type, "message": message, "level": level, **fields})

    def progress(self, event_type: str, message: str | None = None, **fields) -> dict:
        return self.write("progress", {"event_type": event_type, "message": message, **fields})

    def progress_throttled(self, key: str, percent: float | None, *, interval_s: float = 30.0,
                           min_delta_pp: float = 1.0, force: bool = False, **fields) -> dict | None:
        """Emit aggregated progress at most every 30 s or every 1 %p change (§9.4)."""
        t = time.monotonic()
        last = self._throttle.get(key)
        if not force and last is not None:
            lt, lp = last
            changed = percent is not None and lp is not None and abs(percent - lp) >= min_delta_pp
            if not changed and (t - lt) < interval_s:
                return None
        self._throttle[key] = (t, percent if percent is not None else -1.0)
        return self.progress("stage_progress", percent=percent, **fields)

    def error(self, event_type: str, exc: BaseException | None = None, message: str | None = None, *,
              error_code: str | None = None, retryable: bool | None = None, next_action: str | None = None,
              error_id: str | None = None, **fields) -> str:
        eid = error_id or ("err_" + uuid.uuid4().hex[:16])
        tb = None
        if exc is not None:
            tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-8000:]
        self.write("errors", {
            "event_type": event_type, "level": "ERROR", "error_id": eid,
            "error_code": error_code or (type(exc).__name__ if exc else None),
            "message": message or (str(exc)[:2000] if exc else None),
            "retryable": retryable, "next_action": next_action, "traceback": tb, **fields,
        })
        return eid


def log_health() -> dict:
    return dict(_state)


def log_files(logs_dir: Path, kind: str) -> list[Path]:
    """All files of one logical log, oldest first (rotated backups included)."""
    base = Path(logs_dir) / f"{kind}.jsonl"
    rotated = sorted(base.parent.glob(f"{kind}.jsonl.*"),
                     key=lambda p: int(p.suffix[1:]) if p.suffix[1:].isdigit() else 0, reverse=True)
    out = [p for p in rotated if p.suffix[1:].isdigit()]
    if base.exists():
        out.append(base)
    return out


def iter_log(logs_dir: Path, kind: str, filt: dict | None = None) -> Iterator[dict]:
    filt = {k: v for k, v in (filt or {}).items() if v not in (None, "")}
    q = filt.pop("q", None)
    date_from = filt.pop("date_from", None)
    date_to = filt.pop("date_to", None)
    for p in log_files(logs_dir, kind):
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if any(str(rec.get(k)) != str(v) for k, v in filt.items()):
                        continue
                    ts = rec.get("timestamp", "")
                    if date_from and ts[:10] < date_from:
                        continue
                    if date_to and ts[:10] > date_to:
                        continue
                    if q and q.lower() not in line.lower():
                        continue
                    yield rec
        except OSError:
            continue
