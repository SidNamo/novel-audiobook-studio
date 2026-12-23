"""Text-AI worker (TASK-077 stage 4; TASK-091 connections).

    python -m app.llm_worker --all              one thread per text-AI connection (compose service worker-llm)
    python -m app.llm_worker --provider <id>    one connection only (the per-provider services before TASK-091)

Runs when LLM_WORKERS=on: leases the calls of its connection(s) from `llm_tasks`, makes them with the ordinary
client (pacing, daily limits, answer store, usage ledger with worker_id / execution_id) and hands the parsed answer
back. With --all the connection list is read again every 10 s – a connection added on the settings screen gets a
thread without changing compose; a crash only returns the leased calls to the queue.
"""
from __future__ import annotations

import argparse
import signal

from app.config import get_settings
from app.context import build_ctx
from app.providers.llm_queue import LLMWorker, LLMWorkerPool


def main() -> None:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--provider", help="connection id (groq / cloudflare / nvidia / one added on the screen)")
    g.add_argument("--all", action="store_true", help="every connection, one thread each (default)")
    ap.add_argument("--name", default=None)
    args = ap.parse_args()
    s = get_settings()
    ctx = build_ctx(s, service=f"llm-{args.provider}" if args.provider else "llm")
    if args.provider:
        if s.connection(args.provider) is None:
            raise SystemExit(f"unknown text-AI connection {args.provider!r}")
        w = LLMWorker(ctx, args.provider, name=args.name)
    else:
        w = LLMWorkerPool(ctx, name=args.name)

    def _sig(*_):
        w.stop()

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)
    w.run_forever()


if __name__ == "__main__":
    main()
