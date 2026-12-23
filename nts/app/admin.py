"""Operations CLI (§11): `python -m app.admin <command>`.

  backup [--dest FILE]      consistent online SQLite backup (WAL-safe)
  restore FILE              restore a backup into data/app.db (stop api/worker first!)
  migrate                   apply schema migrations (auto-backup before upgrades)
  check                     integrity check + DB/file reconciliation report
  healthcheck ROLE          container healthcheck (api|text|gpu|llm)
  eval-analysis [--provider groq|cloudflare] [--limit N] [--fresh]
                            speaker / emotion / acting-span evaluation on scenarios with answers, before (S2) vs
                            after (S2P) – real provider calls (free tier), report in data/eval/ (TASK-077)
  eval-tts --book ID [--limit N]
                            synthesize N acted lines with / without the instruction on the Alibaba cloud → WAVs
                            in data/eval/tts/<book>/ to listen to (needs the worker container with the cloud on)
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time

from app.config import get_settings
from app.storage.db import Database, online_backup, restore_backup


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.admin")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backup")
    b.add_argument("--dest")
    r = sub.add_parser("restore")
    r.add_argument("file")
    sub.add_parser("migrate")
    sub.add_parser("check")
    hc = sub.add_parser("healthcheck")
    hc.add_argument("role")
    ea = sub.add_parser("eval-analysis")
    ea.add_argument("--provider", choices=["groq", "cloudflare"], default=None)
    ea.add_argument("--limit", type=int, default=None)
    ea.add_argument("--fresh", action="store_true")
    et = sub.add_parser("eval-tts")
    et.add_argument("--book", required=True)
    et.add_argument("--limit", type=int, default=5)
    a = ap.parse_args(argv)
    if a.cmd in ("eval-analysis", "eval-tts"):
        return _eval(a)
    s = get_settings()
    db = Database(s.db_path)
    if a.cmd == "backup":
        db.migrate(s.backups_dir)
        dest = a.dest or str(s.backups_dir / f"app_{time.strftime('%Y%m%d_%H%M%S')}.db")
        online_backup(db, dest)
        print(json.dumps({"backup": dest}))
        return 0
    if a.cmd == "restore":
        if s.db_path.exists():
            online_backup(db, s.backups_dir / f"pre_restore_{int(time.time())}.db")
        db.close()
        for suffix in ("-wal", "-shm"):
            p = s.db_path.with_name(s.db_path.name + suffix)
            if p.exists():
                p.unlink()
        restore_backup(a.file, s.db_path)
        print(json.dumps({"restored": a.file}))
        return 0
    if a.cmd == "migrate":
        print(json.dumps({"applied": db.migrate(s.backups_dir), "version": db.current_version()}))
        return 0
    if a.cmd == "check":
        db.migrate(s.backups_dir)
        ok = db.scalar("PRAGMA integrity_check")
        from app.storage.files import FileStore
        fs = FileStore(s.data_dir)
        missing = [r["rel_path"] for r in db.all("SELECT rel_path FROM artifacts") if not fs.exists(r["rel_path"])]
        perms = _permission_report(s)
        print(json.dumps({"integrity": ok, "missing_artifacts": len(missing), "examples": missing[:10], "permissions": perms}))
        return 0 if ok == "ok" and not missing and perms["writable"] else 1
    if a.cmd == "healthcheck":
        if a.role == "api":
            import urllib.request
            urllib.request.urlopen("http://127.0.0.1:8000/api/health", timeout=5)
            return 0
        row = db.one("SELECT MAX(heartbeat_at) AS t FROM worker_status WHERE role=?", (a.role,))
        if not row or not row["t"]:
            return 1
        age = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(row["t"])).total_seconds()
        return 0 if age < 120 else 1
    return 2


def _eval(a, client=None) -> int:
    """TASK-077 evaluation commands (real calls; see app/tools/eval_analysis.py)."""
    from app.context import build_ctx
    from app.tools import eval_analysis as EV
    s = get_settings()
    ctx = build_ctx(s, service="eval")
    ctx.db.migrate(s.backups_dir)
    if a.cmd == "eval-tts":
        res = EV.tts_samples(ctx, a.book, a.limit)
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return 0
    from app.providers.analysis.groq_analysis import GroqAnalysisProvider
    from app.providers.text_ai import make_client
    prov = a.provider or s.text_provider("analysis")
    c = client or make_client(prov, s, ctx.db, ctx.log)
    res = EV.run(ctx, GroqAnalysisProvider(c, s.text_model("analysis", prov)), a.limit, a.fresh)
    out = ctx.files.abs(f"eval/analysis_{prov}_{time.strftime('%Y%m%d_%H%M%S')}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"report": str(out), "provider": prov, **res["summary"]}, ensure_ascii=False, indent=1))
    return 0 if not res["summary"]["scenarios_failed"] else 1


def _permission_report(s) -> dict:
    """Writability + ownership of the persistent volume (./data). Never touches files outside it."""
    import os
    import tempfile
    rep = {"uid": os.getuid(), "writable": True, "unwritable": [], "foreign_owned": 0, "symlinks_outside": []}
    for d in (s.data_dir, s.logs_dir, s.books_dir, s.backups_dir, s.exports_tmp, s.models_dir, s.tmp_dir):
        try:
            with tempfile.NamedTemporaryFile(dir=d, prefix=".perm_", delete=True):
                pass
        except OSError:
            rep["writable"] = False
            rep["unwritable"].append(str(d.relative_to(s.data_dir.parent)))
    root = s.data_dir.resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        for n in dirnames + filenames:
            p = os.path.join(dirpath, n)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if st.st_uid != rep["uid"]:
                rep["foreign_owned"] += 1
            if os.path.islink(p) and root not in __import__("pathlib").Path(p).resolve().parents:
                rep["symlinks_outside"].append(os.path.relpath(p, root))
    return rep


if __name__ == "__main__":
    sys.exit(main())
