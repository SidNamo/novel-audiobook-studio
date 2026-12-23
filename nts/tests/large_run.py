"""Helper for test_large_file_streaming_memory: runs S0+S1 on a ~20 MB TXT in a fresh process and prints max RSS."""
import io
import json
import os
import resource
import sys
import time

os.environ.setdefault("MIN_FREE_DISK_MB", "1")
from app.api.services import confirm_import  # noqa: E402
from app.config import load_settings  # noqa: E402
from app.context import build_ctx  # noqa: E402
from app.processing.s0_import import create_book, save_upload_stream  # noqa: E402
from app.scheduler import jobs as J  # noqa: E402
from app.scheduler.engine import Engine  # noqa: E402

ctx = build_ctx(load_settings(sys.argv[1], dotenv=False), service="test", echo=False)
para = ('The quick brown fox jumps over the lazy dog near the riverbank. "Hello there," said Tom. ' * 3 + "\n\n")
data = (para * (20 * 1024 * 1024 // len(para) + 1)).encode("utf-8")
size = len(data)
p, sha, n = save_upload_stream(ctx, io.BytesIO(data), 200 << 20)
del data
book = create_book(ctx, p, "big.txt", sha, n, "en")
J.ensure_job(ctx, book["id"], None, "S0")
eng = Engine(ctx, role="text")
t0 = time.time()
while eng.run_once():
    pass
if not ctx.db.scalar("SELECT import_confirmed FROM books WHERE id=?", (book["id"],)):
    confirm_import(ctx, book["id"])  # S0 is auto-confirmed for an unambiguous single TXT
for _ in range(4):  # volume, finalize/commit
    if not eng.run_once():
        break
b = ctx.db.one("SELECT * FROM books WHERE id=?", (book["id"],))
segs = ctx.db.scalar("SELECT COUNT(*) FROM segments WHERE snapshot_id=?", (b["s1_snapshot_id"] or "",))


def _peak_mb() -> int:
    """This process's own peak RSS. Linux keeps ru_maxrss across fork+exec, so under a big pytest parent it reports
    the parent's size; VmHWM belongs to this process's memory map (reset at exec)."""
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024


print(json.dumps({"bytes": size, "segments": segs, "s1": b["s1_snapshot_id"], "seconds": round(time.time() - t0, 1),
                  "maxrss_mb": _peak_mb()}))
