"""Worker monitor (TASK-067): GET /api/workers – who is connected, what each worker is doing, what is waiting.

Read-only. Built from `worker_status` (local text / TTS-dispatcher workers and remote nts-worker rows), `tts_tasks`
(the remote TTS queue) and `jobs` (what a local worker holds). Every field is copied from a whitelist: numbers,
short ids, model ids, host names, IP addresses, book titles – never novel text (task payloads, activity sentence
heads), error messages, tokens or other secrets.

State of a worker (thresholds are the existing settings, so the screen agrees with the dispatcher):
  remote nts-worker  heartbeat every max(1, min(REMOTE_TASK_LEASE_S, REMOTE_WORKER_TIMEOUT_S) / 3) seconds
                     online ≤ 2 heartbeats · late ≤ REMOTE_WORKER_TIMEOUT_S (dispatcher still counts it) · gone after
                     that, or at once after a graceful stop (bye) or when its WebSocket closes (TASK-068 – the
                     tasks it holds keep their lease and are listed as held by a disconnected worker)
  local worker       heartbeat every 10 s: online < 60 s · late ≤ 300 s · gone after (as on the dashboard)
Gone rows are listed for 24 h (worker_api.GONE_KEEP_S), greyed out by the UI.
"""
from __future__ import annotations

import datetime as dt
import time

from app.api import hw_fields as HF
from app.api.worker_api import GONE_KEEP_S
from app.providers.tts.remote import REMOTE_ROLE
from app.storage.db import jload, utcnow

LOCAL_LATE_S = 60
LOCAL_GONE_S = 300
RECENT_N = 10
SPEED_N = 20          # sentence-speed average over this worker's last N finished tasks (TASK-070)
SPEED_SCAN = 2000     # finished rows looked at for it (newest first)
_STR = 200


def thresholds(s) -> dict:
    beat = max(1.0, min(float(s.remote_task_lease_s), float(s.remote_worker_timeout_s)) / 3)
    return {"remote_heartbeat_s": round(beat, 1), "remote_late_s": round(2 * beat, 1),
            "remote_gone_s": float(s.remote_worker_timeout_s), "local_late_s": LOCAL_LATE_S,
            "local_gone_s": LOCAL_GONE_S, "keep_gone_h": GONE_KEEP_S // 3600}


def classify(role: str, age_s: float, info: dict, th: dict) -> str:
    """online / late / gone."""
    if role == "llm":   # text-AI worker (TASK-077): heartbeat every 5 s
        if info.get("stopped_at") or age_s > 60:
            return "gone"
        return "late" if age_s > 15 else "online"
    if role == REMOTE_ROLE:
        if info.get("stopped_at") or info.get("ws_connected") is False or age_s > th["remote_gone_s"]:
            return "gone"
        return "late" if age_s > th["remote_late_s"] else "online"
    if age_s > th["local_gone_s"]:
        return "gone"
    return "late" if age_s >= th["local_late_s"] else "online"


def _parse(ts) -> dt.datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        d = dt.datetime.fromisoformat(ts)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def _age(now: dt.datetime, ts) -> int | None:
    d = _parse(ts)
    return None if d is None else max(0, int((now - d).total_seconds()))


def _s(v, n: int = _STR):
    return v[:n] if isinstance(v, str) else None


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _llm(c, w: dict, info: dict, now: dt.datetime) -> dict:
    """Text-AI worker card (TASK-077): provider, models, supported purposes, the call in progress (no progress %
    exists for one HTTP call – the state is shown instead), 24 h numbers from the usage ledger, recent errors."""
    cur = info.get("current") if isinstance(info.get("current"), dict) else None
    day = (now - dt.timedelta(hours=24)).isoformat(timespec="milliseconds")
    st = c.db.one("SELECT COUNT(*) n, SUM(status='ok') ok, SUM(status NOT IN ('ok','started')) failed, "
                  "SUM(CASE WHEN usage_source='actual' THEN total_tokens ELSE 0 END) tok, "
                  "SUM(usage_source='unknown') unk, AVG(latency_ms) lat FROM api_requests WHERE worker_id=? AND "
                  "started_at>=?", (w["worker_id"], day)) or {}
    errs = [{"at": r["started_at"], "status": r["status"], "code": _s(r["error_code"], 60), "purpose": r["purpose"]}
            for r in c.db.all("SELECT started_at, status, error_code, purpose FROM api_requests WHERE worker_id=? AND "
                              "status NOT IN ('ok','started') ORDER BY started_at DESC LIMIT 3", (w["worker_id"],))]
    return {"provider": _s(info.get("provider"), 40), "conn_name": _s(info.get("conn_name"), 80),
            "conn_kind": _s(info.get("conn_kind"), 20), "models": [_s(m, 80) for m in (info.get("models") or [])][:6],
            "purposes": [_s(p, 30) for p in (info.get("purposes") or [])][:10],
            "key_configured": bool(info.get("key_configured")),
            "current": ({**{k: _s(cur.get(k), 80) for k in ("task_id", "stage", "purpose", "book_id", "unit_id", "model")},
                         "since_s": _age(now, cur.get("since"))} if cur else None),
            "counts": {k: _num(v) for k, v in (info.get("counts") or {}).items()},
            "day": {"requests": int(st.get("n") or 0), "ok": int(st.get("ok") or 0), "failed": int(st.get("failed") or 0),
                    "tokens": int(st.get("tok") or 0), "unknown_usage": int(st.get("unk") or 0),
                    "avg_latency_ms": int(st["lat"]) if st.get("lat") is not None else None},
            "recent_errors": errs,
            # TASK-080: congestion (503 overload) of this provider's models – streak, next try, allowed rate
            "overload": _overload(c, info.get("provider"))}


def _overload(c, provider) -> list[dict]:
    from app.providers import overload as OV
    try:
        return [{k: r[k] for k in ("model", "streak", "total", "next_in_s", "since_s", "retry_s", "cool_left_s",
                                  "text")}
                for r in OV.view(c.db, c.settings, provider=_s(provider, 40))][:6]
    except Exception:  # noqa: BLE001 – display only
        return []


def _kind(role: str, info: dict) -> str:
    if role == "llm":
        return "llm"
    if role == REMOTE_ROLE:
        return "cloud" if info.get("cloud") else "remote"
    if role in ("tts", "gpu", "all") and info.get("dispatch") == "remote":
        return "tts_dispatch"
    return role if role in ("text", "tts", "gpu", "cpu", "all") else "other"


def _short_model(m) -> str | None:
    return m.rsplit("/", 1)[-1][:120] if isinstance(m, str) and m else None


def _remote_tasks(c, now: dt.datetime) -> dict[str, list[dict]]:
    """Running tts_tasks grouped per worker and (book, edition, stage, kind)."""
    rows = c.db.all("SELECT t.worker_id, t.kind, t.stage, t.book_id, t.edition_id, t.language, t.claimed_at, "
                    "t.lease_until, t.attempts, t.urgent, b.title, e.target_language FROM tts_tasks t "
                    "LEFT JOIN books b ON b.id=t.book_id LEFT JOIN editions e ON e.id=t.edition_id "
                    "WHERE t.state='running' ORDER BY t.claimed_at")
    out: dict[str, dict[tuple, dict]] = {}
    t_now = time.time()
    for r in rows:
        key = (r["book_id"], r["edition_id"], r["stage"], r["kind"])
        g = out.setdefault(r["worker_id"] or "", {}).get(key)
        if g is None:
            g = out[r["worker_id"] or ""][key] = {
                "book_id": r["book_id"], "book_title": _s(r["title"]), "edition_id": r["edition_id"],
                "target_language": _s(r["target_language"], 40), "language": _s(r["language"], 40),
                "stage": r["stage"], "kind": r["kind"], "tasks": 0, "urgent": 0, "claimed_at": r["claimed_at"],
                "claimed_s": _age(now, r["claimed_at"]), "lease_left_s": None, "attempts_max": 0}
        g["tasks"] += 1
        g["urgent"] += 1 if r["urgent"] else 0
        g["attempts_max"] = max(g["attempts_max"], int(r["attempts"] or 0))
        if r["lease_until"] is not None:
            left = int(float(r["lease_until"]) - t_now)
            g["lease_left_s"] = left if g["lease_left_s"] is None else min(g["lease_left_s"], left)
    return {w: list(gs.values()) for w, gs in out.items()}


def _local_jobs(c, now: dt.datetime) -> dict[str, list[dict]]:
    rows = c.db.all("SELECT j.id, j.lease_owner, j.book_id, j.edition_id, j.stage, j.state, j.completed_units, "
                    "j.total_units, j.unit_type, j.eta_at, j.stage_started_at, b.title, e.target_language "
                    "FROM jobs j LEFT JOIN books b ON b.id=j.book_id LEFT JOIN editions e ON e.id=j.edition_id "
                    "WHERE j.lease_owner IS NOT NULL")
    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(r["lease_owner"], []).append({
            "job_id": r["id"], "book_id": r["book_id"], "book_title": _s(r["title"]), "edition_id": r["edition_id"],
            "target_language": _s(r["target_language"], 40), "stage": r["stage"], "state": r["state"],
            "completed_units": r["completed_units"], "total_units": r["total_units"], "unit_type": r["unit_type"],
            "eta_at": r["eta_at"], "stage_started_at": r["stage_started_at"],
            "stage_s": _age(now, r["stage_started_at"])})
    return out


def _speed(c, now: dt.datetime) -> dict[str, dict]:
    """Per remote worker id, from the finished tts_tasks rows the server keeps (result_meta: wall_ms = this task's
    share of the model call, lengths / sample_rate = its clips; consumed rows stay ≥ 1 h, see remote.sweep):
    the average of its last SPEED_N tasks (ms per sentence, RTF = wall ÷ audio) and what it actually finished in
    the last hour (sentences, seconds of audio). Kept on the server so a worker restart does not reset it."""
    hour_ago = (now - dt.timedelta(hours=1)).isoformat(timespec="milliseconds")
    out: dict[str, dict] = {}
    rows = c.db.all("SELECT worker_id, result_meta, done_at FROM tts_tasks WHERE state='done' AND kind IN "
                    "('clone','design') AND result_meta IS NOT NULL AND worker_id IS NOT NULL "
                    "ORDER BY done_at DESC LIMIT ?", (SPEED_SCAN,))
    for r in rows:
        m = jload(r["result_meta"], {}) or {}
        lengths = [n for n in (m.get("lengths") or []) if isinstance(n, int) and n > 0]
        wall = _num(m.get("wall_ms"))
        if not lengths or not wall or wall <= 0:
            continue
        audio_ms = sum(lengths) * 1000 / max(1, int(_num(m.get("sample_rate")) or 24000))
        g = out.setdefault(r["worker_id"], {"n": 0, "sent": 0, "wall": 0.0, "audio": 0.0,
                                            "h_sent": 0, "h_audio": 0.0, "h_wall": 0.0, "h_tasks": 0})
        if g["n"] < SPEED_N:
            g["n"] += 1
            g["sent"] += len(lengths)
            g["wall"] += wall
            g["audio"] += audio_ms
        if (r["done_at"] or "") >= hour_ago:
            g["h_tasks"] += 1
            g["h_sent"] += len(lengths)
            g["h_audio"] += audio_ms
            g["h_wall"] += wall
    res = {}
    for wid, g in out.items():
        ms_per = g["wall"] / g["sent"] if g["sent"] else None
        rtf = g["wall"] / g["audio"] if g["audio"] else None
        res[wid] = {"recent_tasks": g["n"], "recent_sentences": g["sent"],
                    "ms_per_sentence": round(ms_per) if ms_per else None, "rtf_recent": round(rtf, 2) if rtf else None,
                    "audio_s_per_sentence": round(g["audio"] / g["sent"] / 1000, 1) if g["sent"] else None,
                    # if it worked without pause at the recent speed
                    "sentences_per_h": round(3_600_000 / ms_per) if ms_per else None,
                    "audio_min_per_h": round(60 / rtf, 1) if rtf else None,
                    "last_hour_sentences": g["h_sent"], "last_hour_audio_s": round(g["h_audio"] / 1000),
                    "last_hour_busy_s": round(g["h_wall"] / 1000)}
    return res


def _cloud(info: dict) -> dict | None:
    """Alibaba cloud worker card (TASK-072): usage / limits / mode / last error code – numbers and short codes only."""
    if not info.get("cloud"):
        return None
    ci = info.get("cloud_info") if isinstance(info.get("cloud_info"), dict) else {}

    def nums(d, keys):
        d = d if isinstance(d, dict) else {}
        return {k: _num(d.get(k)) for k in keys}
    le = info.get("last_error") if isinstance(info.get("last_error"), dict) else None
    eu = info.get("enroll_usage") if isinstance(info.get("enroll_usage"), dict) else None
    return {"mode": _s(ci.get("mode"), 20), "s6": _s(ci.get("s6"), 10), "concurrency": _num(ci.get("concurrency")),
            "tts_model": _s(ci.get("tts_model"), 80), "clone_model": _s(ci.get("clone_model"), 80),
            "enroll_usage": ({str(k)[:30]: (v if isinstance(v, (int, float)) else _s(v, 40)) for k, v in
                              list(eu.items())[:6]} if eu else None),
            "today": nums(ci.get("today"), ("chars", "clones", "requests", "cost_usd")),
            "month": {**nums(ci.get("month"), ("chars", "voices", "cost_usd")),
                      "month": _s((ci.get("month") or {}).get("month") if isinstance(ci.get("month"), dict) else None, 7)},
            "remaining": nums(ci.get("remaining"), ("chars", "voices", "cost_usd")),
            "limits": nums(ci.get("limits"), ("daily_chars", "daily_voices", "monthly_cost_usd")),
            "pause_code": _s(ci.get("pause_code"), 60), "key_configured": bool(ci.get("key_configured")),
            "last_error": ({"kind": _s(le.get("kind"), 20), "code": _s(le.get("code"), 60), "status": _num(le.get("status")),
                            "at": _s(le.get("at"), 40), "message": _s(le.get("message"), 300),
                            "task_kind": _s(le.get("task_kind"), 10)} if le else None)}


def _worker(w: dict, now: dt.datetime, th: dict, tasks: dict, jobs: dict, speed: dict | None = None, c=None) -> dict:
    info = jload(w["info"], {}) or {}
    role = w["role"] or ""
    remote = role == REMOTE_ROLE
    wid = w["worker_id"] or ""
    short = wid.split(":", 1)[1] if remote and ":" in wid else wid
    age = _age(now, w["heartbeat_at"])
    age_f = float(age) if age is not None else 1e9
    state = classify(role, age_f, info, th)
    act = info.get("activity") if isinstance(info.get("activity"), dict) else {}
    phase = info.get("phase") if remote else act.get("phase")
    phase_since = info.get("phase_since") if remote else act.get("since")
    connected_at = info.get("hello_at") if remote else info.get("started_at")
    out = {
        "id": wid, "worker_id": short, "name": _s(info.get("name")) or short, "role": role,
        "kind": _kind(role, info), "state": state,
        "gone_reason": (("bye" if info.get("stopped_at") else "disconnected" if info.get("ws_connected") is False
                         else "timeout") if state == "gone" else None),
        "transport": _s(info.get("transport"), 8) if remote else None,
        "ws_connected": info.get("ws_connected") if remote and isinstance(info.get("ws_connected"), bool) else None,
        "reconnects": _num(info.get("reconnects")) if remote else None,
        "disconnected_at": info.get("disconnected_at") if remote else None,
        "disconnected_s": _age(now, info.get("disconnected_at")) if remote else None,
        "disconnect_reason": _s(info.get("disconnect_reason"), 40) if remote else None,
        "worker_disconnect_at": info.get("worker_disconnect_at") if remote else None,
        "worker_disconnect_reason": _s(info.get("worker_disconnect_reason")) if remote else None,
        "heartbeat_at": w["heartbeat_at"], "heartbeat_s": age,
        "connected_at": connected_at, "connected_s": _age(now, connected_at),
        "started_at": info.get("started_at"), "stopped_at": info.get("stopped_at"),
        "version": _s(info.get("version"), 40), "host": _s(info.get("host"), 120), "pid": _num(info.get("pid")),
        "ip": _s(info.get("ip"), 64), "ip_first": _s(info.get("ip_first"), 64), "ip_first_at": info.get("ip_first_at"),
        "ip_prev": _s(info.get("ip_prev"), 64), "ip_changed_at": info.get("ip_changed_at"),
        "device": _s(info.get("device") if remote else info.get("qwen_device"), 40),
        "device_mode": _s(info.get("device_mode"), 20), "device_reason": _s(info.get("device_reason")),
        "dtype": _s(info.get("dtype"), 20), "gpu": _s(info.get("gpu")),
        "gpu_total_mb": _num(info.get("gpu_total_mb")), "gpu_free_mb": _num(info.get("gpu_free_mb")),
        "gpu_used_mb": _num(info.get("gpu_mem_allocated_mb")),
        "model": _short_model(info.get("model")), "max_batch": _num(info.get("max_batch")),
        "rss_mb": _num(info.get("rss_mb")), "avail_mb": _num(info.get("avail_mb")),
        "total_mb": _num(info.get("total_mb")), "cpu_threads": _num(info.get("cpu_threads")),
        "restarts": _num(info.get("restarts")), "done_total": _num(info.get("done_total")),
        "rtf": _num(info.get("rtf")), "busy": bool(info.get("busy")) if remote else bool(act),
        "stopping": bool(info.get("stopping")), "phase": _s(phase, 40), "phase_since": phase_since,
        "phase_s": _age(now, phase_since), "waiting_reason": _s(info.get("waiting_reason")),
        "dispatch": info.get("dispatch") == "remote",
        "tasks": tasks.get(short, []) if remote and state != "gone" else [],
        "jobs": [] if remote else jobs.get(wid, []),
        "hw": HF.clean_static(info.get("hw")), "hw_live": HF.clean_live(info.get("hw_live")),
        "speed": (speed or {}).get(short) if remote else None,
        "cloud": _cloud(info) if remote else None,
    }
    key = _switch_key(role, info, short)
    if key and c is not None:   # TASK-079: logical on/off switch of this worker
        from app import worker_toggles as WT
        out["switch"] = WT.describe(c, key)
        out["user_disabled"] = not out["switch"]["enabled"]
    if role == "llm" and c is not None:
        out["llm"] = _llm(c, w, info, now)
        out["phase"] = _s(info.get("phase"), 40)
        out["busy"] = bool(info.get("current"))
    if remote and state == "gone":  # rows it still holds (lease not yet run out) are shown on the queue table
        out["tasks_held"] = sum(g["tasks"] for g in tasks.get(short, []))
    return out


def _switch_key(role: str, info: dict, short: str) -> str | None:
    from app import worker_toggles as WT
    if role == "llm" and info.get("provider"):
        return WT.llm_key(str(info["provider"]))
    if role == REMOTE_ROLE:
        return WT.ALIBABA if info.get("cloud") else WT.tts_key(short)
    return None


def switches(c) -> list[dict]:
    """Every worker that can be switched on/off (TASK-079): the text-AI providers (whether or not a worker-<provider>
    runs – with LLM_WORKERS=off the switch steers the in-process calls), the Alibaba cloud worker when enabled, and
    the nts-workers seen in the last 24 h (plus any id switched on the screen or in WORKERS_DISABLED)."""
    from app import worker_toggles as WT
    s = c.settings
    ui = WT.ui_state(c)
    out = []
    from app.providers import connections as CN
    for conn in CN.all_connections(c.db, s):        # TASK-091: one switch per text-AI connection
        p = conn.id
        used = [pp for pp in ("preprocess", "analysis", "translation", "alignment") if p in s.text_providers(pp)]
        out.append({**WT.describe(c, WT.llm_key(p), ui), "kind": "llm", "provider": p, "name": conn.label(),
                    "conn_kind": conn.kind, "used_for": used, "key_configured": conn.key_configured(s)})
    if s.alibaba_tts_enabled:
        out.append({**WT.describe(c, WT.ALIBABA, ui), "kind": "cloud", "name": "Alibaba Cloud TTS", "used_for": ["S6", "S8"]})
    cut = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=GONE_KEEP_S)).isoformat(timespec="milliseconds")
    seen = set()
    for r in c.db.all("SELECT worker_id, info, heartbeat_at FROM worker_status WHERE role=? AND heartbeat_at>=? "
                      "ORDER BY heartbeat_at DESC", (REMOTE_ROLE, cut)):
        info = jload(r["info"], {}) or {}
        if info.get("cloud"):
            continue
        wid = (r["worker_id"] or "").split(":", 1)[-1]
        seen.add(wid)
        out.append({**WT.describe(c, WT.tts_key(wid), ui), "kind": "remote", "worker_id": wid,
                    "name": _s(info.get("name")) or wid, "heartbeat_at": r["heartbeat_at"]})
    for k in sorted(set(ui) | WT.env_disabled(s)):
        if k.startswith("tts:") and k != WT.ALIBABA and k[4:] not in seen:
            out.append({**WT.describe(c, k, ui), "kind": "remote", "worker_id": k[4:], "name": k[4:], "absent": True})
    return out


def text_connections(c, workers: list[dict]) -> list[dict]:
    """TASK-091: one card per text-AI connection – switch, state now, usage of the last 24 h / minute, limits, the
    worker-llm thread serving it (LLM_WORKERS=on). Masked key only (never a key)."""
    from app import worker_toggles as WT
    from app.api.text_ai_api import _usage
    from app.providers import connections as CN
    from app.providers import overload as OV
    from app.providers import text_router as TRT
    s = c.settings
    ui = WT.ui_state(c)
    unav, blk = TRT.unavailable(c.db), TRT.blocks(c.db)
    over = OV.all_states(c.db)
    now = time.time()
    out = []
    for conn in CN.all_connections(c.db, s):
        sw = WT.describe(c, WT.llm_key(conn.id), ui)
        used = [p for p in ("preprocess", "analysis", "translation", "alignment") if conn.id in s.text_providers(p)]
        thread = [w for w in workers if w["kind"] == "llm" and (w.get("llm") or {}).get("provider") == conn.id]
        held = [{"model": k.split("|", 1)[1], "until": v.get("until"), "scope": v.get("scope")}
                for k, v in blk.items() if k.startswith(conn.id + "|") and isinstance(v, dict)
                and (v.get("until") or 0) > now]
        congested = [k.split("|", 1)[1] for k, v in over.items() if k.startswith(conn.id + "|") and isinstance(v, dict)
                     and (v.get("next_at") or 0) > now]
        if not sw["enabled"]:
            state = "user_disabled"
        elif conn.secret_unreadable(s):
            state = "key_unreadable"
        elif not conn.key_configured(s):
            state = "no_key"
        elif s.llm_workers == "on" and not any(w["state"] != "gone" for w in thread):
            state = "no_worker"
        elif held:
            state = "quota"
        elif congested:
            state = "overloaded"
        elif not used:
            state = "unused"
        else:
            state = "ready"
        try:
            usage = _usage(c, conn)
        except Exception:  # noqa: BLE001 – display only
            usage = {}
        out.append({"id": conn.id, "name": conn.label(), "kind": conn.kind, "kind_label": CN.KIND_LABEL.get(conn.kind),
                    "switch": sw, "state": state, "used_for": used, "key_hint": CN.SS.mask(conn.api_key(s)),
                    "models": [m["model"] for m in conn.models][:10], "held": held, "congested": congested,
                    "unavailable": [k.split("|", 1)[1] for k in unav if k.startswith(conn.id + "|")],
                    "usage": usage, "thread": [{"worker_id": w["worker_id"], "state": w["state"],
                                                "current": (w.get("llm") or {}).get("current")} for w in thread]})
    return out


def _queue(c, now: dt.datetime) -> dict:
    counts = {r["state"]: r["n"] for r in c.db.all("SELECT state, COUNT(*) AS n FROM tts_tasks GROUP BY state")}
    urgent = int(c.db.scalar("SELECT COUNT(*) FROM tts_tasks WHERE state='queued' AND urgent=1") or 0)
    oldest = c.db.scalar("SELECT MIN(created_at) FROM tts_tasks WHERE state='queued'")
    by_kind = {r["kind"]: r["n"] for r in c.db.all("SELECT kind, COUNT(*) AS n FROM tts_tasks WHERE state='queued' "
                                                   "GROUP BY kind")}
    by_book = [{"book_id": r["book_id"], "book_title": _s(r["title"]), "edition_id": r["edition_id"],
                "target_language": _s(r["target_language"], 40), "stage": r["stage"], "kind": r["kind"],
                "queued": r["n"], "urgent": r["urgent"] or 0, "oldest_s": _age(now, r["oldest"])}
               for r in c.db.all("SELECT t.book_id, t.edition_id, t.stage, t.kind, COUNT(*) AS n, SUM(t.urgent) AS "
                                 "urgent, MIN(t.created_at) AS oldest, b.title, e.target_language FROM tts_tasks t "
                                 "LEFT JOIN books b ON b.id=t.book_id LEFT JOIN editions e ON e.id=t.edition_id "
                                 "WHERE t.state='queued' GROUP BY t.book_id, t.edition_id, t.stage, t.kind "
                                 "ORDER BY urgent DESC, oldest ASC LIMIT 50")]
    recent = [{"id": r["id"], "state": r["state"], "kind": r["kind"], "stage": r["stage"], "book_id": r["book_id"],
               "book_title": _s(r["title"]), "target_language": _s(r["target_language"], 40),
               "worker_id": r["worker_id"], "attempts": r["attempts"], "error_code": _s(r["error_code"], 40),
               "at": r["at"], "at_s": _age(now, r["at"])}
              for r in c.db.all("SELECT t.id, t.state, t.kind, t.stage, t.book_id, t.worker_id, t.attempts, "
                                "t.error_code, IFNULL(t.done_at, t.updated_at) AS at, b.title, e.target_language "
                                "FROM tts_tasks t LEFT JOIN books b ON b.id=t.book_id "
                                "LEFT JOIN editions e ON e.id=t.edition_id WHERE t.state IN ('done','failed') "
                                "ORDER BY at DESC LIMIT ?", (RECENT_N,))]
    day_ago = (now - dt.timedelta(hours=24)).isoformat(timespec="milliseconds")
    done_24h = int(c.db.scalar("SELECT COUNT(*) FROM tts_tasks WHERE state='done' AND done_at >= ?", (day_ago,)) or 0)
    jobs = {r["state"]: r["n"] for r in c.db.all(
        "SELECT j.state, COUNT(*) AS n FROM jobs j JOIN books b ON b.id=j.book_id WHERE b.deleted=0 AND j.state NOT IN "
        "('completed','cancelled') GROUP BY j.state")}
    llm = {}
    for r in c.db.all("SELECT provider, state, COUNT(*) n, MIN(created_at) oldest FROM llm_tasks "
                      "WHERE state IN ('queued','running','failed') GROUP BY provider, state"):
        x = llm.setdefault(r["provider"], {"queued": 0, "running": 0, "failed": 0, "oldest_queued_s": None})
        x[r["state"]] = r["n"]
        if r["state"] == "queued":
            x["oldest_queued_s"] = _age(now, r["oldest"])
    return {"llm": llm, "tts": {"queued": counts.get("queued", 0), "running": counts.get("running", 0),
                    "failed": counts.get("failed", 0), "done": counts.get("done", 0), "done_24h": done_24h,
                    "urgent": urgent, "oldest_queued_s": _age(now, oldest), "by_kind": by_kind, "by_book": by_book,
                    "recent": recent},
            "jobs": jobs}


def overview(c) -> dict:
    s = c.settings
    now = dt.datetime.now(dt.timezone.utc)
    th = thresholds(s)
    tasks = _remote_tasks(c, now)
    jobs = _local_jobs(c, now)
    speed = _speed(c, now)
    keep_cut = (now - dt.timedelta(seconds=GONE_KEEP_S)).isoformat(timespec="milliseconds")
    workers = [_worker(w, now, th, tasks, jobs, speed, c)
               for w in c.db.all("SELECT * FROM worker_status WHERE heartbeat_at >= ? ORDER BY heartbeat_at DESC",
                                 (keep_cut,))]
    order = {"online": 0, "late": 1, "gone": 2}
    kind_order = {"cloud": 0, "remote": 0, "tts_dispatch": 1, "tts": 1, "gpu": 1, "text": 2}
    workers.sort(key=lambda w: (order[w["state"]], kind_order.get(w["kind"], 3), w["name"] or ""))
    # rows of remote workers that are no longer listed as online (lease not yet run out) – shown as "주인 없음"
    listed = {w["worker_id"] for w in workers if w["kind"] in ("remote", "cloud") and w["state"] != "gone"}
    orphan = [{**g, "worker_id": wid} for wid, gs in tasks.items() if wid not in listed for g in gs]
    summary = {st: sum(1 for w in workers if w["state"] == st) for st in order}
    return {"server_time": utcnow(), "tts_backend": s.tts_backend, "llm_workers": s.llm_workers, "alibaba_enabled": bool(s.alibaba_tts_enabled),
            "alibaba_mode": s.alibaba_tts_mode if s.alibaba_tts_enabled else None, "thresholds": th,
            "trust_forwarded_for": bool(s.worker_trust_forwarded_for), "summary": summary, "workers": workers,
            "switches": switches(c), "text_connections": text_connections(c, workers),
            "orphan_tasks": orphan, "queue": _queue(c, now)}
