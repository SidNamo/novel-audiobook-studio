"""Per-stage text-AI routes (TASK-091): an ordered list of (connection, model) per purpose.

Stored in app_state `text_routes` (settings screen; TASK-091 imported the .env order once). TASK-092: the DB is the
only source – a purpose without a route (or with an empty one) has no connection, and its calls wait as '연결 없음'
until a route is saved.

The router keeps its shape (ordered connections, each with a model list – first = model, next = same-connection
backup models of TASK-080), so a route is read as: connection order = first appearance; a connection's models = its
entries in order. Saving groups the entries of a connection at its first place, so the list on the screen is the
order the calls really try.
"""
from __future__ import annotations

from app.storage.db import utcnow

STATE_KEY = "text_routes"


def _all(db) -> dict:
    if db is None:
        return {}
    try:
        v = db.get_state(STATE_KEY, {}) or {}
    except Exception:  # noqa: BLE001 – busy / closed DB: no route this time
        return {}
    return v if isinstance(v, dict) else {}


def normalize(entries: list[dict]) -> list[dict]:
    """Drop duplicates / empty items and group a connection's entries at its first place."""
    order: list[str] = []
    by: dict[str, list[str]] = {}
    for e in entries or []:
        c, m = str((e or {}).get("conn") or "").strip(), str((e or {}).get("model") or "").strip()
        if not c or not m:
            continue
        if c not in by:
            order.append(c)
            by[c] = []
        if m not in by[c]:
            by[c].append(m)
    return [{"conn": c, "model": m} for c in order for m in by[c]]


def stored(db, purpose: str) -> list[dict] | None:
    r = _all(db).get(purpose)
    if not isinstance(r, dict) or not isinstance(r.get("entries"), list):
        return None
    return normalize(r["entries"])


def stored_meta(db, purpose: str) -> dict | None:
    r = _all(db).get(purpose)
    return r if isinstance(r, dict) else None


def chain(db, purpose: str, alive=None) -> tuple[tuple[str, ...], dict[str, list[str]]] | None:
    """(connection order, models per connection) of a saved route; None = no route (or nothing left in it). Entries
    of connections that are gone (`alive(conn_id)` False) are skipped."""
    ent = stored(db, purpose)
    if ent is None:
        return None
    order: list[str] = []
    models: dict[str, list[str]] = {}
    for e in ent:
        if alive is not None and not alive(e["conn"]):
            continue
        if e["conn"] not in models:
            order.append(e["conn"])
            models[e["conn"]] = []
        models[e["conn"]].append(e["model"])
    if not order:
        return None
    return tuple(order), models


def save(db, purpose: str, entries: list[dict], actor: str = "user") -> list[dict]:
    """Store a purpose's route; an empty list is allowed (the stage then has no connection – '연결 없음')."""
    ent = normalize(entries)
    with db.tx():
        cur = _all(db)
        cur[purpose] = {"entries": ent, "at": utcnow(), "by": actor}
        db.set_state(STATE_KEY, cur)
    return ent


def drop_connection(db, conn_id: str, model: str | None = None) -> list[str]:
    """Remove a connection's (or one model's) entries from every saved route (a route left empty means '연결 없음'
    for that stage). Returns the purposes changed."""
    changed = []
    with db.tx():
        cur = _all(db)
        for p, r in list(cur.items()):
            if not isinstance(r, dict):
                continue
            ent = [e for e in (r.get("entries") or []) if not (e.get("conn") == conn_id and
                                                                (model is None or e.get("model") == model))]
            if len(ent) != len(r.get("entries") or []):
                changed.append(p)
                cur[p] = {**r, "entries": ent, "at": utcnow()}
        if changed:
            db.set_state(STATE_KEY, cur)
    return changed
