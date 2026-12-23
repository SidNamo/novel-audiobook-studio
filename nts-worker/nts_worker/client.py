"""HTTP client of the nts server's worker API (/api/worker/v1, nts/app/api/worker_api.py).

WORKER_TRANSPORT=http uses it for everything (claim polled every POLL_S); with ws (ws_client.WsClient) it still
carries result uploads, reference clips and `--check`."""
from __future__ import annotations

import json

import httpx

from nts_worker import __version__

PROTOCOL = 2          # must equal the server's (nts/app/api/worker_api.py); 2 = held/resume + WebSocket


class ServerUnavailable(Exception):
    """Network error or 5xx – retry later (results stay in the spool)."""


class ServerRefused(Exception):
    """4xx – the request itself is wrong (token, protocol, unknown task)."""

    def __init__(self, status: int, message: str):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


class ServerClient:
    pushes = False      # the worker asks for work (claim every POLL_S)
    def __init__(self, cfg, http: httpx.Client | None = None):
        self.base = cfg.server_url.rstrip("/") + "/api/worker/v1/"
        self.headers = {"Authorization": f"Bearer {cfg.token}", "X-NTS-Client": "1",
                        "User-Agent": f"nts-worker/{__version__}"}
        self.http = http or httpx.Client(timeout=cfg.request_timeout_s)

    def _call(self, method: str, path: str, *, json_body=None, content: bytes | None = None,
              headers: dict | None = None, params: dict | None = None) -> httpx.Response:
        try:
            r = self.http.request(method, self.base + path, json=json_body, content=content, params=params,
                                  headers={**self.headers, **(headers or {})})
        except httpx.HTTPError as e:
            raise ServerUnavailable(f"{type(e).__name__}: {e}") from None
        if r.status_code >= 500 or r.status_code == 429:
            raise ServerUnavailable(f"HTTP {r.status_code}: {r.text[:200]}")
        if r.status_code >= 400:
            try:
                msg = r.json().get("detail") or r.json().get("error") or r.text
            except ValueError:
                msg = r.text
            raise ServerRefused(r.status_code, str(msg)[:300])
        return r

    def post(self, path: str, body: dict) -> dict:
        return self._call("POST", path, json_body=body).json()

    def hello(self, worker_id: str, status: dict, *, held: list[str] | None = None, resume: bool = False,
              last_disconnect: dict | None = None) -> dict:
        """held = tasks this process still works on (kept leased); resume = this process connected before."""
        body = {"worker_id": worker_id, "protocol": PROTOCOL, "status": status, "held": list(held or []),
                "resume": resume}
        if last_disconnect:
            body["last_disconnect"] = last_disconnect
        return self.post("hello", body)

    def heartbeat(self, worker_id: str, tasks: list[str], status: dict) -> dict:
        return self.post("heartbeat", {"worker_id": worker_id, "tasks": tasks, "status": status})

    def claim(self, worker_id: str, *, kinds: list[str], models: list[str], loaded_model: str | None,
              max_batch: int) -> dict:
        """{"tasks": [...], "models": {voice_design, tts}, "tts_backend": ...} – the server's current models ride along."""
        return self.post("claim", {"worker_id": worker_id, "kinds": kinds, "models": models,
                                   "loaded_model": loaded_model, "max_batch": max_batch})

    def ref(self, ref_url: str) -> bytes:
        return self._call("GET", ref_url).content

    def result(self, task_id: str, worker_id: str, meta: dict, data: bytes) -> dict:
        return self._call("PUT", f"tasks/{task_id}/result", content=data, params={"worker_id": worker_id},
                          headers={"X-NTS-Result": json.dumps(meta, separators=(",", ":")),
                                   "Content-Type": "application/octet-stream"}).json()

    def fail(self, task_id: str, worker_id: str, code: str, error: str, retryable: bool) -> dict:
        return self.post(f"tasks/{task_id}/fail", {"worker_id": worker_id, "code": code, "error": error[:1000],
                                                  "retryable": retryable})

    def release(self, worker_id: str, tasks: list[str]) -> dict:
        return self.post("release", {"worker_id": worker_id, "tasks": tasks})

    def bye(self, worker_id: str) -> dict:
        return self.post("bye", {"worker_id": worker_id})
