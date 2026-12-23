from __future__ import annotations

import io
import os
from pathlib import Path

import pytest

from app.config import load_settings, set_settings
from app.context import build_ctx, set_ctx
from app.scheduler.engine import Engine, Providers
from tests.fakes import FakeClock, FakeGroq, FakeQwenModel, FakeQwenRuntime

# TASK-092: text AI is configured in the DB only – the ctx fixture adds the `groq` connection (this key) and a route
# per stage (these models), like an installation set up on the settings screen.
GROQ_KEY = "gsk_testkey_abcdefghijklmnop"
GROQ_MODELS = {"preprocess": "openai/gpt-oss-20b", "analysis": "openai/gpt-oss-120b",
               "translation": "openai/gpt-oss-120b", "alignment": "openai/gpt-oss-20b"}
ENV = {
    "QWEN_VOICE_DESIGN_MODEL": "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign",
    "QWEN_TTS_MODEL": "Qwen/Qwen3-TTS-12Hz-1.7B-Base",
    "QWEN_DEVICE": "cpu",
    "WORKER_POLL_S": "0.01",
    "MIN_FREE_DISK_MB": "1",
    "PERFORMANCE_ANALYSIS": "off",   # S2P acting analysis is enabled per test (tests/test_performance.py)
    "TTS_MIN_FREE_MB": "0",   # the pre-load free-RAM check is tested explicitly (tests/test_tts_progress.py)
}

SAMPLE_EN = """Chapter 1: The Visit

Alice opened the door. "Hello, Bob," Alice said.
"Hi, Alice!" Bob replied with a grin.
The alien said "asdfi3n312rfsda".
It was 3 o'clock.
* * *
"Who is there?"

Chapter 2: Night

Bob slept. Alice whispered, "Good night."
"""


@pytest.fixture
def env(monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    yield


@pytest.fixture
def ctx(tmp_path, env):
    s = load_settings(tmp_path / "data", dotenv=False)
    set_settings(s)
    c = build_ctx(s, service="test", echo=False)
    add_conn(c, "groq", "groq", key=GROQ_KEY, models=GROQ_MODELS.values())
    for p, m in GROQ_MODELS.items():
        set_route(c, p, ("groq", m))
    set_ctx(c)
    FakeQwenModel.calls.clear()
    FakeQwenModel.fail_next.clear()
    FakeQwenModel.design_f0.clear()
    FakeQwenModel.clone_f0.clear()
    FakeQwenModel.instructs.clear()
    FakeQwenModel.alive_at_load.clear()
    FakeQwenModel.clone_kwargs.clear()
    FakeQwenModel.in_inference.clear()
    FakeQwenModel.load_hook = None
    FakeQwenModel.generate_hook = None
    yield c
    c.db.close()
    set_ctx(None)


@pytest.fixture
def fake_groq():
    return FakeGroq()


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def engine(ctx, fake_groq, clock):
    p = Providers(ctx, groq_transport=fake_groq.transport(), qwen_runtime=FakeQwenRuntime(ctx.settings, ctx.log))
    p.groq.now, p.groq.sleep = clock.now, clock.sleep   # in-place quota waits take no real time
    return Engine(ctx, role="all", worker_id="test-worker", providers=p)


def run_until_idle(engine, max_steps: int = 2000) -> int:
    n = 0
    while n < max_steps and engine.run_once():
        n += 1
    return n


def upload(ctx, text: str | bytes, name: str = "novel.txt", target: str = "ko", style: str = "faithful",
           auto_confirm: bool = True, auto_speakers: bool = False):
    """Upload + S0 job. `auto_speakers=False` (strict S3 gate) by default: the older tests use the one line the fake
    model cannot attribute as an S3 review stop. The product default (automatic assignment) is covered by
    tests/test_traits_extras.py."""
    from app.processing.s0_import import create_book, save_upload_stream
    from app.scheduler import jobs as J
    from app.storage.db import jdump, jload
    data = text.encode("utf-8") if isinstance(text, str) else text
    path, sha, size = save_upload_stream(ctx, io.BytesIO(data), 100 * 1024 * 1024)
    book = create_book(ctx, path, name, sha, size, target, style)
    if not auto_confirm or not auto_speakers:
        st = jload(book["settings_json"], {}) or {}
        if not auto_confirm:
            st["auto_confirm_import"] = False
        if not auto_speakers:  # strict S3 gate: unattributable lines wait for a product decision
            st["auto_assign_speakers"] = False
        with ctx.db.tx():
            ctx.db.update("books", {"id": book["id"]}, {"settings_json": jdump(st)})
    J.ensure_job(ctx, book["id"], None, "S0")
    return book


def confirm_import(ctx, book_id, **kw):
    """Confirm S0 unless the worker already auto-confirmed it (unambiguous import)."""
    from app.api.services import confirm_import as ci
    b = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    if b["import_confirmed"] and not kw:
        return b
    return ci(ctx, book_id, **kw)


def add_conn(ctx, kind: str, conn_id: str | None = None, *, key: str = "test-key-0123456789", account_id: str = "",
             models=(), limits: dict | None = None, enabled: bool = True, name: str = "", base_url: str | None = None):
    """TASK-092: a text-AI connection in the DB (what the settings screen's [+ 연결 추가] stores) + its models."""
    from app.providers import connections as C
    if kind == "cloudflare" and not account_id:
        account_id = "test-account-0123"
    conn = C.create(ctx.db, ctx.settings, getattr(ctx, "log", None), kind=kind, conn_id=conn_id, name=name,
                    api_key=key, account_id=account_id, base_url=base_url, limits=limits or {}, enabled=enabled)
    for m in models:
        if m:
            C.add_model(ctx.db, ctx.settings, None, conn.id, m)
    return C.get(ctx.db, ctx.settings, conn.id)


def set_route(ctx, purpose: str, *entries):
    """TASK-092: a stage's (connection, model) route in the DB ('단계별 경로'); no entry = '연결 없음'. The models are
    registered on their connections, as the screen does."""
    from app.providers import connections as C
    from app.providers import routes as RT
    for conn, model in entries:
        c = C.get(ctx.db, ctx.settings, conn)
        if c is not None and model and not any(x["model"] == model for x in c.models):
            C.add_model(ctx.db, ctx.settings, None, conn, model)
    return RT.save(ctx.db, purpose, [{"conn": c, "model": m} for c, m in entries])


def set_limits(ctx, conn_id: str, **limits):
    """TASK-092: a connection's limits (RPM / TPM / max request tokens …) in the DB – not settings / .env."""
    from app.providers import connections as C
    ctx = _as_ctx(ctx)
    return C.update(ctx.db, ctx.settings, None, conn_id, limits=limits)


def drop_key(ctx, conn_id: str = "groq"):
    """A connection without a key (e.g. one whose key was never entered): its stored key is removed."""
    from app.providers import connections as C
    ctx = _as_ctx(ctx)
    with ctx.db.tx():
        ctx.db.update("text_connections", {"id": conn_id}, {"secret_enc": None, "key_hint": None, "account_hint": None})
    C._bump(ctx.db)


def set_key(ctx, conn_id: str, key: str, account_id: str | None = None):
    from app.providers import connections as C
    ctx = _as_ctx(ctx)
    return C.update(ctx.db, ctx.settings, None, conn_id, api_key=key, account_id=account_id)


def _as_ctx(x):
    """A test ctx, or the settings object of one (helpers written for `s = ctx.settings`)."""
    if hasattr(x, "db"):
        return x
    from types import SimpleNamespace
    return SimpleNamespace(db=x._db, settings=x, log=None)


def ensure_conn(x, kind: str, conn_id: str | None = None, *, key: str | None = None, **kw):
    """The connection `conn_id` (default: the kind name) – created when missing, else its key set when given."""
    from app.providers import connections as C
    ctx = _as_ctx(x)
    cid = conn_id or kind
    c = C.get(ctx.db, ctx.settings, cid)
    if c is None:
        return add_conn(ctx, kind, cid, key=key or "test-key-0123456789", **kw)
    if key:
        set_key(ctx, cid, key, kw.get("account_id") or None)
    for m in kw.get("models") or ():
        C.add_model(ctx.db, ctx.settings, None, cid, m)
    return C.get(ctx.db, ctx.settings, cid)


def _default_models(ctx, conn_id: str, purpose: str) -> list[str]:
    from app.providers import connections as C
    if conn_id == "groq":
        return [GROQ_MODELS[purpose]]
    if C.kind_of(ctx.db, conn_id) in ("nvidia", "openai"):
        from tests.fakes_nvidia import NV_MODEL
        return [NV_MODEL]
    c = C.get(ctx.db, ctx.settings, conn_id)
    return [c.models[0]["model"]] if c is not None and c.models else []


def use_route(x, purpose: str, conns, models: dict | None = None):
    """A stage's route over these connections in order, each with its models (default: the test default model of the
    connection; `models={"nvidia": [a, b]}` = model + same-connection backup)."""
    ctx = _as_ctx(x)
    ent = []
    for cid in conns:
        ms = (models or {}).get(cid) or _default_models(ctx, cid, purpose)
        if isinstance(ms, str):
            ms = [m for m in ms.split(",") if m]
        ent += [(cid, m) for m in ms]
    return set_route(ctx, purpose, *ent)
