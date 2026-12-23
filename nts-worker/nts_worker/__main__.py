"""`python -m nts_worker [--env FILE] [--check]`"""
from __future__ import annotations

import argparse
import json
import signal
import sys

from nts_worker import config
from nts_worker.worker import Worker, check


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m nts_worker", description="Qwen3-TTS worker for the nts server")
    ap.add_argument("--env", help=".env file (default: the one next to the nts_worker package)")
    ap.add_argument("--check", action="store_true",
                    help="print this machine's free CPU/GPU resources and where each model would run now, then exit")
    a = ap.parse_args(argv)
    cfg = config.load(a.env)
    if a.check:
        cfg.ensure_dirs()
        print(json.dumps(check(cfg), ensure_ascii=False, indent=2, default=str))
        return 0
    if not cfg.server_url or not cfg.token:
        for e in cfg.errors:
            print(e, file=sys.stderr)
        return 2
    w = Worker(cfg)
    hits = []

    def _sig(*_):
        hits.append(1)
        if len(hits) > 1:      # second Ctrl+C: leave now (the server re-queues our tasks when the lease runs out)
            raise SystemExit(130)
        w.stop()

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)
    w.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
