"""Worker process entry point: `python -m app.worker --role text|gpu|tts|all` (§9.1 web/GPU separation).

With TTS_BACKEND=remote the `text` worker also runs a TTS dispatcher (a second engine, role `tts`, in a thread):
the Qwen3-TTS model runs on nts-worker processes, this process only queues their tasks and assembles the results,
so no TTS container is needed on the server and text stages of other books keep going while S6/S8 wait.
With ALIBABA_TTS_ENABLED=true the same process also runs the Alibaba Cloud TTS worker (app/providers/tts/alibaba.py),
which leases rows of that queue next to the nts-workers.
"""
from __future__ import annotations

import argparse
import signal
import threading

from app.config import get_settings
from app.context import build_ctx
from app.scheduler.engine import Engine


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--role", default=None, choices=["text", "gpu", "tts", "all"])
    args = ap.parse_args()
    s = get_settings()
    role = args.role or s.worker_role
    ctx = build_ctx(s, service=f"worker-{role}")
    eng = Engine(ctx, role=role)
    engines = [eng]
    threads = []
    if role == "text" and s.remote_tts:
        disp = Engine(ctx, role="tts")
        engines.append(disp)
        threads.append(threading.Thread(target=disp.run_forever, name="tts-dispatch", daemon=True))
    if role in ("text", "all") and s.alibaba_tts_enabled:
        # Alibaba Cloud TTS (TASK-072): leases the same tts_tasks rows as nts-worker, in this process
        from app.providers.tts.alibaba import CloudWorker
        cloud = CloudWorker(ctx)
        engines.append(cloud)
        threads.append(threading.Thread(target=cloud.run_forever, name="alibaba-cloud", daemon=True))

    def _sig(*_):
        for e in engines:
            e.stop()

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)
    for t in threads:
        t.start()
    eng.run_forever()
    for t in threads:
        t.join(timeout=50)


if __name__ == "__main__":
    main()
