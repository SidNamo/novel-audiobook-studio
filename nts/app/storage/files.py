"""File storage helpers: server-generated paths, traversal guard, atomic writes (§2.5, §9.3, §10.4)."""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import IO, Iterable, Iterator


class PathEscapeError(ValueError):
    pass


class StorageFullError(OSError):
    pass


class FileStore:
    def __init__(self, data_dir: Path):
        self.root = Path(data_dir).resolve()

    # ------------------------------------------------------------- paths
    def abs(self, rel: str | os.PathLike) -> Path:
        """Resolve a data-relative path, refusing anything outside the data dir."""
        rel = str(rel)
        if not rel or os.path.isabs(rel) or "\x00" in rel:
            raise PathEscapeError("invalid relative path")
        p = (self.root / rel).resolve()
        if p != self.root and self.root not in p.parents:
            raise PathEscapeError("path escapes data dir")
        return p

    def rel(self, p: Path) -> str:
        p = Path(p).resolve()
        if p != self.root and self.root not in p.parents:
            raise PathEscapeError("path outside data dir")
        return p.relative_to(self.root).as_posix()

    def book_dir(self, book_id: str) -> str:
        _check_id(book_id)
        return f"books/{book_id}"

    def edition_dir(self, book_id: str, edition_id: str) -> str:
        _check_id(edition_id)
        return f"{self.book_dir(book_id)}/editions/{edition_id}"

    # ------------------------------------------------------------ writes
    def ensure_free(self, needed_bytes: int, min_free_mb: int) -> None:
        free = shutil.disk_usage(self.root).free
        if free - needed_bytes < min_free_mb * 1024 * 1024:
            raise StorageFullError(
                f"insufficient disk space: free={free // (1024 * 1024)}MiB, "
                f"needed≈{needed_bytes // (1024 * 1024)}MiB + reserve {min_free_mb}MiB")

    def free_bytes(self) -> int:
        return shutil.disk_usage(self.root).free

    def atomic_write_bytes(self, rel: str, data: bytes) -> tuple[str, int]:
        p = self.abs(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".tmp_", suffix=p.suffix)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)
        except BaseException:
            _silent_unlink(tmp)
            raise
        return hashlib.sha256(data).hexdigest(), len(data)

    def atomic_write_text(self, rel: str, text: str) -> tuple[str, int]:
        return self.atomic_write_bytes(rel, text.encode("utf-8"))

    def atomic_write_json(self, rel: str, obj) -> tuple[str, int]:
        return self.atomic_write_text(rel, json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True, default=str))

    def atomic_writer(self, rel: str) -> "AtomicWriter":
        return AtomicWriter(self.abs(rel))

    def read_bytes(self, rel: str) -> bytes:
        return self.abs(rel).read_bytes()

    def read_text(self, rel: str) -> str:
        return self.abs(rel).read_text(encoding="utf-8")

    def exists(self, rel: str | None) -> bool:
        if not rel:
            return False
        try:
            return self.abs(rel).exists()
        except PathEscapeError:
            return False

    def sha256(self, rel: str) -> str:
        return sha256_file(self.abs(rel))

    def cleanup_tmp(self) -> int:
        """Remove orphan `.tmp_*` files left by crashes (never touches committed files)."""
        n = 0
        for p in self.root.rglob(".tmp_*"):
            if p.is_file():
                _silent_unlink(str(p))
                n += 1
        return n


class AtomicWriter:
    """Streaming writer: temp file → flush/fsync → atomic rename on success."""

    def __init__(self, final: Path):
        self.final = final
        final.parent.mkdir(parents=True, exist_ok=True)
        fd, self.tmp = tempfile.mkstemp(dir=final.parent, prefix=".tmp_", suffix=final.suffix)
        self.f: IO[bytes] = os.fdopen(fd, "wb")
        self.h = hashlib.sha256()
        self.size = 0

    def write(self, data: bytes | str) -> None:
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.f.write(data)
        self.h.update(data)
        self.size += len(data)

    def __enter__(self) -> "AtomicWriter":
        return self

    def __exit__(self, et, ev, tb) -> None:
        if et is None:
            self.f.flush()
            os.fsync(self.f.fileno())
            self.f.close()
            os.replace(self.tmp, self.final)
        else:
            self.f.close()
            _silent_unlink(self.tmp)

    @property
    def sha256(self) -> str:
        return self.h.hexdigest()


def _silent_unlink(p: str) -> None:
    try:
        os.unlink(p)
    except OSError:
        pass


def _check_id(v: str) -> None:
    if not v or not all(c.isalnum() or c in "_-" for c in v):
        raise PathEscapeError("invalid id")


def sha256_file(p: Path, chunk: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def sha256_text(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def stable_hash(obj) -> str:
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def iter_file(p: Path, chunk: int = 256 * 1024) -> Iterator[bytes]:
    with open(p, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            yield b
