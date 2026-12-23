"""Process-wide service context (settings + db + files + logger)."""
from __future__ import annotations

from dataclasses import dataclass

from app.config import Settings, get_settings
from app.logging_jsonl import JsonlLogger
from app.storage.db import Database
from app.storage.files import FileStore


@dataclass
class Ctx:
    settings: Settings
    db: Database
    files: FileStore
    log: JsonlLogger


_ctx: Ctx | None = None


def build_ctx(settings: Settings | None = None, service: str = "api", echo: bool = True) -> Ctx:
    s = settings or get_settings()
    s.ensure_dirs()
    db = Database(s.db_path)
    db.migrate(s.backups_dir)
    s.attach_db(db)   # text-AI connections / models / routes live in this DB (TASK-091/092 – not in .env)
    log = JsonlLogger(s.logs_dir, service, max_bytes=s.log_max_bytes, backups=s.log_backups,
                      secrets=s.secret_values(), data_dir=s.data_dir, echo=echo)
    return Ctx(settings=s, db=db, files=FileStore(s.data_dir), log=log)


def get_ctx() -> Ctx:
    global _ctx
    if _ctx is None:
        _ctx = build_ctx()
    return _ctx


def set_ctx(c: Ctx | None) -> None:
    global _ctx
    _ctx = c
