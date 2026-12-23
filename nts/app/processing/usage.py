"""Usage across books for the dashboard (TASK-077 stage 5): text-AI calls (api_requests) and TTS calls (tts_tasks)
by period and by worker / provider / model / purpose (job type), plus the free-limit status per provider.

Rules: one api_requests row = one real HTTP call (failed and re-sent ones included – they used quota too), so sums
never count a call twice; tokens are summed only where the provider reported them (usage_source actual), estimates
are shown apart, and calls without any number are counted as 'unknown' – never as 0. Costs are estimates from the
.env price tables; an app limit is a brake, not a guarantee that nothing is billed (the provider's console decides).
"""
from __future__ import annotations

import datetime as dt

from app.storage.db import jload

PERIODS = ("today", "24h", "7d", "month", "all")
GROUPS = ("worker", "provider", "model", "purpose", "stage")


def since(period: str, now: dt.datetime | None = None) -> str | None:
    now = now or dt.datetime.now(dt.timezone.utc)
    if period == "today":
        t = now.replace(hour=0, minute=0, second=0, microsecond=0)
    elif period == "24h":
        t = now - dt.timedelta(hours=24)
    elif period == "7d":
        t = now - dt.timedelta(days=7)
    elif period == "month":
        t = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    else:
        return None
    return t.isoformat(timespec="milliseconds")


def _gkey(r: dict, group: str) -> str:
    if group == "worker":
        return r.get("worker_id") or "worker (서버 안)"
    if group == "provider":
        return r.get("provider") or "groq"
    if group == "model":
        return f"{r.get('provider') or 'groq'} · {r.get('model') or '-'}"
    if group == "purpose":
        return r.get("purpose") or "-"
    return r.get("stage") or "-"


def text_usage(ctx, period: str = "today", group: str = "provider", book_id: str | None = None) -> list[dict]:
    from app.config import CF_USD_PER_1K_NEURONS
    sql, args = "SELECT * FROM api_requests WHERE 1=1", []
    t = since(period)
    if t:
        sql += " AND started_at>=?"
        args.append(t)
    if book_id:
        sql += " AND book_id=?"
        args.append(book_id)
    out: dict[str, dict] = {}
    seen_units: dict[str, set] = {}
    for r in ctx.db.iter(sql + " ORDER BY started_at", tuple(args)):
        k = _gkey(r, group)
        g = out.setdefault(k, {"key": k, "requests": 0, "ok": 0, "failed": 0, "overloaded": 0, "format_errors": 0,
                               "resends": 0, "prompt_tokens": 0,
                               "completion_tokens": 0, "total_tokens": 0, "cached_tokens": 0, "usage_actual": 0,
                               "usage_estimated": 0, "usage_unknown": 0, "estimated_tokens": 0, "latency_ms_sum": 0,
                               "neurons_est": 0.0, "providers": set()})
        g["requests"] += 1
        g["providers"].add(r.get("provider") or "groq")
        if r["status"] == "ok":
            g["ok"] += 1
        elif r["status"] != "started":
            g["failed"] += 1
        if r.get("error_code") == "provider_overloaded":       # TASK-080: 503 / 529 overload answers
            g["overloaded"] += 1
        elif r.get("error_code") == "format_invalid":           # 200 answers that broke the JSON format
            g["format_errors"] += 1
        unit = (r.get("stage"), r.get("purpose"), r.get("unit_id"), r.get("snapshot_id"))
        if r.get("unit_id"):
            if unit in seen_units.setdefault(k, set()):
                g["resends"] += 1          # the same unit asked again (split halves, re-send, retry)
            seen_units[k].add(unit)
        src = r.get("usage_source") or ("actual" if r["usage_known"] else
                                        "estimated" if r.get("estimated_tokens") is not None else "unknown")
        if src == "actual":
            g["usage_actual"] += 1
            for f in ("prompt_tokens", "completion_tokens", "total_tokens", "cached_tokens"):
                g[f] += int(r.get(f) or 0)
        elif src == "estimated":
            g["usage_estimated"] += 1
            g["estimated_tokens"] += int(r.get("estimated_tokens") or 0)
        else:
            g["usage_unknown"] += 1
        g["latency_ms_sum"] += int(r.get("latency_ms") or 0)
        if isinstance(r.get("neurons_est"), (int, float)):
            g["neurons_est"] = round(g["neurons_est"] + float(r["neurons_est"]), 3)
    rows = []
    for g in out.values():
        g["avg_latency_ms"] = int(g.pop("latency_ms_sum") / g["requests"]) if g["requests"] else None
        g["providers"] = sorted(g["providers"])
        g["usd_est"] = round(g["neurons_est"] / 1000 * CF_USD_PER_1K_NEURONS, 4) if g["neurons_est"] else 0.0
        rows.append(g)
    return sorted(rows, key=lambda x: -x["requests"])


def overloads(ctx, period: str = "today") -> list[dict]:
    """Overload answers (503 / 529) per provider · model in the period, with the current congestion state."""
    from app.providers import overload as OV
    sql, args = ("SELECT provider, model, COUNT(*) n, MAX(started_at) last FROM api_requests "
                 "WHERE error_code='provider_overloaded'"), []
    t = since(period)
    if t:
        sql += " AND started_at>=?"
        args.append(t)
    now_st = {(r["provider"], r["model"]): r for r in OV.view(ctx.db, ctx.settings)}
    out = [{"provider": r["provider"], "model": r["model"], "count": int(r["n"]), "last_at": r["last"],
            "now": now_st.get((r["provider"], r["model"]))}
           for r in ctx.db.all(sql + " GROUP BY provider, model ORDER BY n DESC", tuple(args))]
    return out


def format_stats(db, provider: str, model: str, n: int = 10) -> dict:
    """Format errors among the last n answered (200) requests of a model – settings screen '최근 형식 오류 k/n'."""
    rows = db.all("SELECT error_code FROM api_requests WHERE provider=? AND model=? AND status='ok' "
                  "ORDER BY started_at DESC LIMIT ?", (provider, model, n))
    return {"errors": sum(1 for r in rows if r["error_code"] == "format_invalid"), "of": len(rows)}


def tts_usage(ctx, period: str = "today", group: str = "worker") -> list[dict]:
    """TTS calls finished in the period: characters, audio seconds, model time, throughput (audio s per wall s)."""
    sql, args = "SELECT * FROM tts_tasks WHERE state='done' AND kind IN ('clone','design')", []
    t = since(period)
    if t:
        sql += " AND done_at>=?"
        args.append(t)
    out: dict[str, dict] = {}
    for r in ctx.db.iter(sql, tuple(args)):
        meta = jload(r["result_meta"], {}) or {}
        p = jload(r["payload"], {}) or {}
        engine = "alibaba" if meta.get("device") == "alibaba-cloud" else "nts-worker"
        k = {"worker": meta.get("worker_name") or r.get("worker_id") or "-", "provider": engine,
             "model": f"{engine} · {r['model'] if engine == 'nts-worker' else ctx.settings.alibaba_tts_model}",
             "purpose": {"clone": "S8 본편 합성", "design": "S6 목소리 샘플"}.get(r["kind"], r["kind"]),
             "stage": r.get("stage") or "-"}.get(group, engine)
        g = out.setdefault(k, {"key": k, "tasks": 0, "texts": 0, "chars": 0, "audio_s": 0.0, "wall_s": 0.0,
                               "attempts_over_1": 0, "with_instruction": 0})
        texts = p.get("texts") or []
        sr = int(meta.get("sample_rate") or 24000)
        g["tasks"] += 1
        g["texts"] += len(texts)
        g["chars"] += sum(len(x or "") for x in texts)
        g["audio_s"] = round(g["audio_s"] + sum(int(n) for n in meta.get("lengths") or []) / sr, 2)
        g["wall_s"] = round(g["wall_s"] + (meta.get("wall_ms") or 0) / 1000, 2)
        g["attempts_over_1"] += 1 if (r["attempts"] or 0) > 1 else 0
        g["with_instruction"] += 1 if p.get("instructions") else 0
    for g in out.values():
        g["throughput"] = round(g["audio_s"] / g["wall_s"], 2) if g["wall_s"] else None
    return sorted(out.values(), key=lambda x: -x["tasks"])


def limits(ctx) -> list[dict]:
    """Free-limit status per provider: what the provider itself reports (rate-limit headers) versus what only the app
    estimates. 'unknown' when nothing tells us."""
    s = ctx.settings
    out = []
    for r in ctx.db.all("SELECT * FROM rate_limits ORDER BY provider, model"):
        out.append({"provider": r["provider"], "model": r["model"], "source": "provider_headers",
                    "remaining_requests": r["remaining_requests"], "limit_requests": r["limit_requests"],
                    "remaining_tokens": r["remaining_tokens"], "limit_tokens": r["limit_tokens"],
                    "blocked_until": r["retry_after_until"], "updated_at": r["updated_at"],
                    "note": "제공자 응답 헤더 기준(분당 한도). 일일 잔여량은 제공자가 알려 주지 않으면 확인 불가"})
    t = since("today")
    neur = ctx.db.scalar("SELECT SUM(neurons_est) FROM api_requests WHERE provider='cloudflare' AND started_at>=?", (t,))
    unknown = ctx.db.scalar("SELECT COUNT(*) FROM api_requests WHERE provider='cloudflare' AND started_at>=? AND "
                            "neurons_est IS NULL AND status='ok'", (t,))
    if neur or unknown or "cloudflare" in s.used_text_kinds():
        out.append({"provider": "cloudflare", "model": "*", "source": "app_estimate",
                    "used_neurons_est_today": round(float(neur or 0), 1), "calls_without_estimate": int(unknown or 0),
                    "free_neurons_per_day": 10000, "app_budget": _conn_value(ctx, "cloudflare", "daily_neuron_budget") or None,
                    "note": "Cloudflare는 남은 무료량을 API로 알려 주지 않음 – 가격표로 계산한 추정치. 앱 예산은 과금 "
                            "방지를 보장하지 않습니다(계정 설정·콘솔에서 확인)"})
    n_today = ctx.db.scalar("SELECT COUNT(*) FROM api_requests WHERE provider='nvidia' AND started_at>=?", (t,))
    if n_today or "nvidia" in s.used_text_kinds():
        from app.config import NVIDIA_FREE_RPD, NVIDIA_FREE_RPM
        from app.providers.nvidia_client import NvidiaClient
        d = NvidiaClient(s, ctx.db, ctx.log).requests_last_day()
        m_ago = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%S")
        tok = ctx.db.one("SELECT SUM(CASE WHEN usage_source='actual' THEN total_tokens ELSE 0 END) actual, "
                         "SUM(CASE WHEN usage_source!='actual' THEN IFNULL(estimated_tokens,0) ELSE 0 END) est, "
                         "SUM(usage_source!='actual') n_est FROM api_requests WHERE provider='nvidia' AND started_at>=?",
                         (d["since"].rstrip("Z"),)) or {}
        out.append({"provider": "nvidia", "model": "*", "source": "app_count",
                    "requests_24h": d["requests"], "overload_rejected_24h": d.get("overload_rejected", 0),
                    "daily_request_limit": d["limit"] or None, "free_rpd": NVIDIA_FREE_RPD,
                    "requests_last_minute": int(ctx.db.scalar("SELECT COUNT(*) FROM api_requests WHERE provider='nvidia' "
                                                              "AND started_at>=?", (m_ago,)) or 0),
                    "rpm_limit": _conn_value(ctx, "nvidia", "rpm_limit") or None, "free_rpm": NVIDIA_FREE_RPM,
                    "tokens_actual_24h": int(tok.get("actual") or 0), "tokens_estimated_24h": int(tok.get("est") or 0),
                    "calls_without_usage_24h": int(tok.get("n_est") or 0),
                    "note": "제공자가 잔여량을 주지 않음 – 앱 기준 추정(최근 24시간 앱이 보낸 요청 수). 무료 한도(분당 약 40회·하루 약 "
                            "10,000회/계정)는 모델·혼잡에 따라 달라질 수 있습니다"})
    if s.alibaba_tts_enabled:
        from app.providers.tts import alibaba as AB
        u = AB.Usage(ctx)
        out.append({"provider": "alibaba", "model": s.alibaba_tts_model, "source": "app_count",
                    "today": u.today(), "month": u.month(), "remaining": AB.remaining(s, u.today(), u.month()),
                    "note": "앱이 센 글자 수·등록 수와 .env 단가로 계산한 추정. 무료 할당·실제 청구는 Alibaba 콘솔 기준이며 "
                            "앱 한도는 과금 방지를 보장하지 않습니다"})
    return out


def overview(ctx, period: str = "today", group: str = "provider", book_id: str | None = None) -> dict:
    if period not in PERIODS:
        raise ValueError(f"period must be one of {PERIODS}")
    if group not in GROUPS:
        raise ValueError(f"group must be one of {GROUPS}")
    return {"period": period, "group": group, "since": since(period), "text": text_usage(ctx, period, group, book_id),
            "tts": tts_usage(ctx, period, group), "limits": limits(ctx), "overloads": overloads(ctx, period),
            "notes": ["토큰은 제공자가 알려 준 값(실측)만 더하고, 추정·확인 불가는 따로 셉니다(확인 불가를 0으로 보지 않음).",
                      "실패·재요청 호출도 한도를 쓰므로 모두 셉니다. 한 줄 = 실제 HTTP 호출 1번(중복 합산 없음).",
                      "과부하(503) = 업체 쪽 대기열이 가득 차 거절된 호출(작업은 실패로 넘어가지 않고 자동으로 다시 시도), "
                      "형식 오류 = 200 응답이지만 JSON 형식을 지키지 않은 호출.",
                      "비용은 .env 가격표로 계산한 추정치입니다. 앱은 사용자 동의 없이 유료 모델·유료 업체로 바꾸지 않습니다."]}


def _conn_value(ctx, conn_id: str, fld: str):
    """A limit of the connection named after a kind (TASK-092: from the DB connection / built-in default, not .env)."""
    from app.providers import connections as C
    c = ctx.settings.connection(conn_id)
    return c.value(fld, ctx.settings) if c is not None else C.KIND_DEFAULTS.get(conn_id, {}).get(fld)
