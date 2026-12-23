"""Text-AI client factory (TASK-091): one client per provider CONNECTION.

`make_client(<connection id>)` picks the adapter by the connection's kind (groq | cloudflare | nvidia | openai) and
gives it the connection's settings view (`connections.ConnSettings`: key, base URL, limits, per-model options). The
client's PROVIDER is the connection id (usage ledger, limits, overload / block marks, switches), its KIND the type
(answer format, error mapping, stored-answer key). Connections imported from .env by TASK-091 have id = provider
name, so their records continue. `client_for` returns the per-purpose router (TASK-079)."""
from __future__ import annotations

_CLASSES = {"groq": ("app.providers.groq_client", "GroqClient"),
            "cloudflare": ("app.providers.cloudflare_client", "CloudflareClient"),
            "nvidia": ("app.providers.nvidia_client", "NvidiaClient"),
            "openai": ("app.providers.openai_compat_client", "OpenAICompatClient")}


def _cls(kind: str):
    import importlib
    mod, name = _CLASSES[kind]
    return getattr(importlib.import_module(mod), name)


def make_client(provider: str, settings, db, log, transport=None):
    """Client of a connection id. A connection that is not (or no longer) in the DB still gets a client of the kind
    its id names (`groq`, `nvidia-2` …) – without a key it answers 'API key not configured', never a crash."""
    from app.providers import connections as C
    conn = C.get(db, settings, provider, include_deleted=True) if db is not None else None
    kind = conn.kind if conn is not None else C.kind_of(None, provider)
    if kind not in _CLASSES:
        raise ValueError(f"unknown text provider connection {provider!r}")
    if kind not in _CLASSES:
        raise ValueError(f"unknown text provider kind {kind!r}")
    if isinstance(transport, dict):
        transport = transport.get(provider) or transport.get(kind)
    cs = C.ConnSettings(settings, db, provider, kind=kind)
    client = _cls(kind)(cs, db, log, transport=transport)
    client.PROVIDER, client.KIND = provider, kind
    return client


def client_for(settings, db, log, purpose: str, transport=None, ctx=None):
    """Router over the purpose's connection list with in-process clients (S3/S5 screen requests, tools)."""
    from app.providers.text_router import RoutedChatClient
    cache: dict = {}

    def factory(p):
        if p not in cache:
            cache[p] = make_client(p, settings, db, log, transport=transport)
        return cache[p]
    return RoutedChatClient(ctx, purpose, factory, settings=settings, db=db, log=log)
