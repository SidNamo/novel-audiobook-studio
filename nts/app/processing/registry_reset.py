"""Hide (archive) character-registry entries nobody needs any more – never delete them (TASK-078).

Two callers:

* **S2 다시 진행 + "인물·임시 엔티티 목록 초기화"** (`rerun.request(..., reset_registry=True)`): every entry except
  the narrator/system (builtin) is hidden before the new S2 starts, so the new analysis builds the list from scratch
  (TASK-090, product decision 2026-12-16 "모두 지우게 해줘. 초기화잖아." – the keep reasons below no longer protect an
  entry from the reset; they are only reported, so the dialog can say how many user-edited / user-made / voiced
  entries it hides). Applied in `rerun.apply` – i.e. at the same safe unit boundary as the re-run itself.
* **S2 commit** (`s2_analysis.finalize_s2`): untouched model-made entries that this S2 gives no line (no speaker
  assignment) are hidden.

What the S2 commit cleanup keeps, and why (`keep_reasons`, decided from the tables that record product decisions):

    builtin        narrator / system
    user_created   origin 'user' (S3 [인물 추가])
    user_edited    manual=1 (name/description/aliases saved by the user), gender/age chosen by the user
                   (gender_source/age_source 'user'), or an `update_character`/`set_gender` review event by the user
    user_traits    description evidence the user added/edited (character_traits origin 'user')
    user_merge     a user merge (review event merge_character by the user, either side) or a decided S3
                   'character_merge' item (merged or "별개 인물")
    s3_override    a user speaker decision in S3 (source_overrides origin 'user') points at it
    perf_lock      a locked / user-edited TASK-077 acting row names it as speaker or listener
    voice          an S6 voice candidate or approved voice exists for it (any language edition)
    auto_scene     S3 automatic scene speaker (origin 'auto' – S3 rebuilds/reuses these itself)
    candidate      (commit cleanup only) a candidate of a line that still needs a speaker decision

Speaker saves (TASK-089, always part of the reset – product decision 2026-12-16; not of the commit cleanup): the book's
user speaker decisions (source_overrides origin 'user' – direct saves and TASK-087 bulk saves alike) are copied into
the reset's batch (`registry_archives.overrides`) and deleted. Restoring the batch (or one of its entries) writes the
saved rows back, never over a newer user save of the same segment.

Hidden rows keep their id, name, aliases, traits and every reference (older S2/S3 snapshots, speaker
reassignments) – older version screens still show the names. `registry_archives` keeps one row per reset/cleanup
(what was hidden, what was kept and why); a batch or single entries can be restored. When a later S2 meets the
same entity again (same name/alias, same descriptive label) the hidden entry is revived with its old id
(`revive_match`; reviving clears only the hidden mark – manual, gender_source and the other user values stay), so
voices/decisions made with that id stay connected. S3 reuses a hidden automatic scene speaker of the same scene the
same way (`s3_review.scene_speaker`).
"""
from __future__ import annotations

from app.context import Ctx
from app.domain.model import NARRATOR_ID, SYSTEM_ID
from app.processing.snapshots import review_event
from app.storage.db import jdump, jload, new_id, utcnow

KEEP_LABELS = {
    "builtin": "내레이터·시스템 기본 항목",
    "user_created": "직접 만든 인물",
    "user_edited": "이름·설명·별칭·성별·나이를 직접 고침",
    "user_traits": "묘사 근거를 직접 추가·수정함",
    "user_merge": "직접 합치기/별개 인물 결정에 관련됨",
    "s3_override": "S3에서 직접 정한 화자",
    "perf_lock": "연기 분석(잠금·직접 수정)에서 화자/청자로 지정됨",
    "voice": "S6 목소리 후보·승인이 있음",
    "auto_scene": "S3 자동 배정(장면) 화자 – S3가 따로 관리",
    "candidate": "화자 확인이 필요한 대사의 후보",
}
ARCHIVE_LABELS = {"reset": "S2 다시 진행 – 인물 목록 초기화", "no_lines": "S2 확정 – 대사·화자 지정 없음"}


def _live(ctx: Ctx, book_id: str) -> list[dict]:
    return ctx.db.all("SELECT * FROM characters WHERE book_id=? AND merged_into IS NULL AND archived_at IS NULL "
                      "ORDER BY id", (book_id,))


def keep_reasons(ctx: Ctx, book_id: str) -> dict[str, list[str]]:
    """User decisions behind each live entry. They keep an entry at the S2 commit cleanup (and in
    s2_consolidate.normalize_registry); the reset (TASK-090) only reports them."""
    out: dict[str, list[str]] = {}

    def add(cid, code):
        if cid:
            out.setdefault(cid, [])
            if code not in out[cid]:
                out[cid].append(code)
    chars = _live(ctx, book_id)
    ids = {c["id"] for c in chars}
    for c in chars:
        if c["role"] in ("narrator", "system") or c["id"] in (NARRATOR_ID, SYSTEM_ID):
            add(c["id"], "builtin")
        if c["origin"] == "user":
            add(c["id"], "user_created")
        if c["origin"] == "auto":
            add(c["id"], "auto_scene")
        if c["manual"] or c.get("gender_source") == "user" or c.get("age_source") == "user":
            add(c["id"], "user_edited")
    for e in ctx.db.all("SELECT item_id, action, after_json FROM review_events WHERE book_id=? AND actor='user' AND "
                        "item_type='character'", (book_id,)):
        if e["action"] in ("update_character", "set_gender", "create_character"):
            add(e["item_id"], "user_edited")
        elif e["action"] == "merge_character":
            add(e["item_id"], "user_merge")
            add((jload(e["after_json"], {}) or {}).get("merged_into"), "user_merge")
    for r in ctx.db.all("SELECT resolution FROM source_review_items WHERE book_id=? AND item_type='character_merge' "
                        "AND status IN ('resolved','dismissed')", (book_id,)):
        for cid in str((jload(r["resolution"], {}) or {}).get("pair") or "").split("|"):
            add(cid, "user_merge")
    for r in ctx.db.all("SELECT DISTINCT character_id FROM character_traits WHERE book_id=? AND origin='user'",
                        (book_id,)):
        add(r["character_id"], "user_traits")
    for r in ctx.db.all("SELECT DISTINCT speaker_id FROM source_overrides WHERE book_id=? AND "
                        "IFNULL(origin,'user')='user'", (book_id,)):
        add(r["speaker_id"], "s3_override")
    for r in ctx.db.all("SELECT speaker_id, listener_ids FROM performance_annotations WHERE book_id=? AND "
                        "(locked=1 OR origin='user')", (book_id,)):
        add(r["speaker_id"], "perf_lock")
        for x in jload(r["listener_ids"], []) or []:
            if isinstance(x, str):
                add(x, "perf_lock")
    for t in ("voice_candidates", "voice_versions"):
        for r in ctx.db.all(f"SELECT DISTINCT character_id FROM {t} WHERE book_id=?", (book_id,)):
            add(r["character_id"], "voice")
    return {k: v for k, v in out.items() if k in ids}


def _row(c: dict, lines: dict | None = None) -> dict:
    return {"id": c["id"], "name": c["name"], "provisional": bool(c.get("provisional")), "origin": c["origin"],
            **({"lines": lines.get(c["id"], 0)} if lines is not None else {})}


def _line_counts(ctx: Ctx, snapshot_id: str | None) -> dict[str, int]:
    if not snapshot_id:
        return {}
    return {r["speaker_id"]: r["n"] for r in ctx.db.all(
        "SELECT speaker_id, COUNT(*) AS n FROM source_annotations WHERE snapshot_id=? GROUP BY speaker_id",
        (snapshot_id,))}


def _user_overrides(ctx: Ctx, book_id: str) -> list[dict]:
    return ctx.db.all("SELECT * FROM source_overrides WHERE book_id=? AND IFNULL(origin,'user')='user' "
                      "ORDER BY segment_id", (book_id,))


def _reset_split(ctx: Ctx, book_id: str, lines: dict) -> tuple[list[dict], list[dict]]:
    """TASK-090: the reset hides every live entry but the narrator/system. Each hidden row carries the keep reasons
    it had (product decisions, incl. speaker saves) – reported only, they do not keep it."""
    reasons = keep_reasons(ctx, book_id)
    archive, keep = [], []
    for c in _live(ctx, book_id):
        rs = reasons.get(c["id"], [])
        row = {**_row(c, lines), "reasons": rs, "labels": [KEEP_LABELS[r] for r in rs]}
        if "builtin" in rs:
            keep.append(row)
        else:
            archive.append(row)
    return archive, keep


def preview(ctx: Ctx, book_id: str) -> dict:
    """What "인물·임시 엔티티 목록 초기화" would hide (everything but the narrator/system, TASK-090) and how many of
    those the user edited / made / gave a voice; `overrides`: the speaker saves the reset clears (TASK-089)."""
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    lines = _line_counts(ctx, book["s2_snapshot_id"] or book["s2_draft_id"])
    ovs = _user_overrides(ctx, book_id)
    archive, keep = _reset_split(ctx, book_id, lines)
    counts = {k: sum(1 for a in archive if k in a["reasons"]) for k in ("user_edited", "user_created", "voice")}
    counts["user_any"] = sum(1 for a in archive if a["reasons"])
    bulk = sum(1 for o in ovs if str(o.get("note") or "").startswith("bulk_confidence:"))
    hidden = ctx.db.scalar("SELECT COUNT(*) FROM characters WHERE book_id=? AND archived_at IS NOT NULL", (book_id,))
    return {"archive": archive, "keep": keep, "already_hidden": int(hidden or 0), "counts": counts,
            "overrides": {"count": len(ovs), "bulk": bulk, "direct": len(ovs) - bulk,
                          "note": "지우기 전에 이 초기화 묶음에 보관하고, 숨긴 인물을 복원하면 함께 되살립니다"
                                  "(같은 대사에 새로 저장한 화자가 있으면 덮지 않음)."},
            "note": "지우지 않고 숨깁니다(되돌리기 가능). 이전 S2/S3 버전은 같은 ID를 그대로 가리킵니다. 새 S2에서 같은 "
                    "인물이 다시 나오면 같은 ID로 되살리고, 직접 정한 성별·이름과 S6 목소리도 그 ID로 이어집니다."}


def archive(ctx: Ctx, book_id: str, ids: list[str], *, kind: str, kept: list[dict] | None = None,
            s2_snapshot_id: str | None = None, rerun_request_id: str | None = None, actor: str = "user",
            overrides: list[dict] | None = None) -> str | None:
    """Hide `ids` under one new batch. `overrides` (TASK-089): user speaker-decision rows to delete in the same
    transaction, kept whole in the batch so a restore can write them back."""
    ids = [i for i in dict.fromkeys(ids) if i not in (NARRATOR_ID, SYSTEM_ID)]
    rows = [c for c in (ctx.db.one("SELECT * FROM characters WHERE book_id=? AND id=? AND archived_at IS NULL",
                                   (book_id, i)) for i in ids) if c]
    if not rows and not overrides:
        return None
    bid = new_id("rga")
    now = utcnow()
    with ctx.db.tx():
        ctx.db.insert("registry_archives", {"id": bid, "book_id": book_id, "kind": kind, "s2_snapshot_id": s2_snapshot_id,
                                            "rerun_request_id": rerun_request_id,
                                            "archived": jdump([_row(c) for c in rows]), "kept": jdump(kept or []),
                                            "overrides": jdump(overrides) if overrides else None,
                                            "status": "applied", "created_at": now})
        for o in overrides or []:
            ctx.db.execute("DELETE FROM source_overrides WHERE book_id=? AND segment_id=? AND "
                           "IFNULL(origin,'user')='user'", (book_id, o["segment_id"]))
        for c in rows:
            ctx.db.update("characters", {"book_id": book_id, "id": c["id"]},
                          {"archived_at": now, "archive_reason": kind, "archive_batch": bid, "updated_at": now})
        review_event(ctx, book_id=book_id, stage="S2" if kind == "reset" else "S3", action="archive_characters",
                     item_type="registry", item_id=bid,
                     after={"kind": kind, "ids": [c["id"] for c in rows],
                            **({"overrides_cleared": len(overrides)} if overrides else {})}, actor=actor)
    ctx.log.app("registry_archived", book_id=book_id, stage_id="S2", checkpoint_id=s2_snapshot_id,
                message=f"{ARCHIVE_LABELS.get(kind, kind)}: {len(rows)}개 숨김 (삭제 아님, 복원 가능)"
                        + (f" · 예전 화자 저장 {len(overrides)}개 보관 후 지움" if overrides else ""),
                counts={"archived": len(rows), "kept": len(kept or []), "overrides_cleared": len(overrides or [])})
    return bid


def _restore_overrides(ctx: Ctx, book_id: str, batch: dict, speakers: set[str] | None) -> dict:
    """Write back the speaker saves a batch cleared (all of them, or those naming `speakers`). A segment that has a
    user save again (made after the reset) is left alone; an automatic S3 value is replaced by the user's decision.
    Each stored row is marked 'restored' / 'skipped' so it is handled once. Runs inside the caller's transaction."""
    items = jload(batch.get("overrides"), []) or []
    done = {"restored": 0, "skipped": 0}
    changed = False
    for o in items:
        if o.get("_state") or (speakers is not None and o.get("speaker_id") not in speakers):
            continue
        cur = ctx.db.one("SELECT origin FROM source_overrides WHERE book_id=? AND segment_id=?",
                         (book_id, o["segment_id"]))
        if cur and (cur["origin"] or "user") == "user":
            o["_state"] = "skipped"
            done["skipped"] += 1
        else:
            row = {k: v for k, v in o.items() if not k.startswith("_") and k != "rev"}
            ctx.db.execute("DELETE FROM source_overrides WHERE book_id=? AND segment_id=?", (book_id, o["segment_id"]))
            ctx.db.insert("source_overrides", row)
            o["_state"] = "restored"
            done["restored"] += 1
        changed = True
    if changed:
        ctx.db.update("registry_archives", {"id": batch["id"]}, {"overrides": jdump(items)})
    return done


def restore(ctx: Ctx, book_id: str, ids: list[str] | None = None, batch: str | None = None,
            actor: str = "user", detail: bool = False) -> int | dict:
    """Show hidden entries again (a batch, or single ids). The speaker saves a reset batch cleared (TASK-089) come
    back with it: the whole batch's on a batch restore, those naming the restored entries on a single restore.
    Only a user restore brings speaker saves back – the automatic revival during a new S2 (actor 'auto') does not.
    `detail=True` returns {"restored", "overrides_restored", "overrides_skipped"} instead of the count."""
    q = "SELECT id, archive_batch FROM characters WHERE book_id=? AND archived_at IS NOT NULL"
    args: list = [book_id]
    if batch:
        q += " AND archive_batch=?"
        args.append(batch)
    elif ids is not None:
        if not ids:
            return {"restored": 0, "overrides_restored": 0, "overrides_skipped": 0} if detail else 0
        q += f" AND id IN ({','.join('?' * len(ids))})"
        args += list(ids)
    found = ctx.db.all(q, args)
    rows = [r["id"] for r in found]
    ov = {"restored": 0, "skipped": 0}
    if actor != "user":
        batches: dict = {}
    elif batch:
        batches = {batch: None}
    else:
        batches = {}
        for r in found:
            if r["archive_batch"]:
                batches.setdefault(r["archive_batch"], set()).add(r["id"])
    brows = {b: ctx.db.one("SELECT * FROM registry_archives WHERE id=? AND book_id=?", (b, book_id)) for b in batches}
    has_ovs = any(br and br.get("overrides") for br in brows.values())
    if not rows and not has_ovs:
        return {"restored": 0, "overrides_restored": 0, "overrides_skipped": 0} if detail else 0
    now = utcnow()
    with ctx.db.tx():
        for cid in rows:
            ctx.db.update("characters", {"book_id": book_id, "id": cid},
                          {"archived_at": None, "archive_reason": None, "archive_batch": None, "updated_at": now})
        for b, who in batches.items():
            if brows.get(b) and brows[b].get("overrides"):
                d = _restore_overrides(ctx, book_id, brows[b], who)
                ov["restored"] += d["restored"]
                ov["skipped"] += d["skipped"]
        if batch:
            ctx.db.update("registry_archives", {"id": batch}, {"status": "restored", "restored_at": now})
        review_event(ctx, book_id=book_id, stage="S3", action="restore_characters", item_type="registry",
                     item_id=batch, after={"ids": rows, **({"overrides_restored": ov["restored"],
                                                            "overrides_skipped": ov["skipped"]}
                                                           if (ov["restored"] or ov["skipped"]) else {})},
                     actor=actor)
    ctx.log.app("registry_restored", book_id=book_id, stage_id="S3",
                message=f"숨긴 인물 {len(rows)}개 복원"
                        + (f" · 화자 저장 {ov['restored']}개 되살림" if ov["restored"] else "")
                        + (f" · 새 저장이 있어 {ov['skipped']}개는 그대로 둠" if ov["skipped"] else ""),
                counts={"restored": len(rows), "overrides_restored": ov["restored"],
                        "overrides_skipped": ov["skipped"]})
    if detail:
        return {"restored": len(rows), "overrides_restored": ov["restored"], "overrides_skipped": ov["skipped"]}
    return len(rows)


def reset_for_rerun(ctx: Ctx, book_id: str, rerun_request_id: str | None) -> dict:
    """Hide every entry but the narrator/system (TASK-090) and clear (after archiving them in the same batch) the
    user speaker saves – evaluated at apply time, since state may have changed after the preview."""
    book = ctx.db.one("SELECT * FROM books WHERE id=?", (book_id,))
    lines = _line_counts(ctx, book["s2_snapshot_id"] or book["s2_draft_id"])
    ovs = _user_overrides(ctx, book_id)
    to_hide, kept = _reset_split(ctx, book_id, lines)
    bid = archive(ctx, book_id, [a["id"] for a in to_hide], kind="reset", kept=kept,
                  s2_snapshot_id=book["s2_snapshot_id"], rerun_request_id=rerun_request_id, overrides=ovs)
    return {"batch": bid, "archived": len(to_hide), "kept": len(kept), "overrides_cleared": len(ovs)}


def cleanup_no_lines(ctx: Ctx, book: dict, draft: dict) -> dict:
    """S2 commit: hide untouched model entries with no line in this S2 (speaker of no annotation and not a
    candidate of a line that still needs a decision)."""
    lines = _line_counts(ctx, draft["id"])
    cands: set[str] = set()
    for r in ctx.db.all("SELECT speaker_candidates FROM source_annotations WHERE snapshot_id=? AND "
                        "(needs_review=1 OR speaker_id='unknown')", (draft["id"],)):
        cands.update(x for x in (jload(r["speaker_candidates"], []) or []) if isinstance(x, str))
    reasons = keep_reasons(ctx, book["id"])
    todo, kept = [], []
    for c in _live(ctx, book["id"]):
        if c["role"] != "character" or lines.get(c["id"]):
            continue
        rs = list(reasons.get(c["id"], []))
        if c["id"] in cands:
            rs.append("candidate")
        if rs or c["origin"] != "model":
            kept.append({**_row(c, lines), "reasons": rs, "labels": [KEEP_LABELS[r] for r in rs]})
        else:
            todo.append(c["id"])
    bid = archive(ctx, book["id"], todo, kind="no_lines", kept=kept, s2_snapshot_id=draft["id"], actor="auto")
    return {"batch": bid, "archived": len(todo), "kept_without_lines": len(kept)}


def revive_match(ctx: Ctx, book_id: str, keys: set[str], label: str, provisional: bool) -> str | None:
    """A hidden entry the new S2 meets again → the same id comes back (named: name/alias match; descriptive: the
    same label). Returns the revived id."""
    from app.processing.s2_analysis import norm_name
    al: dict[str, list] = {}
    for a in ctx.db.all("SELECT character_id, alias FROM character_aliases WHERE book_id=?", (book_id,)):
        al.setdefault(a["character_id"], []).append(a["alias"])
    for c in ctx.db.all("SELECT * FROM characters WHERE book_id=? AND archived_at IS NOT NULL AND merged_into IS NULL "
                        "AND role='character' ORDER BY id", (book_id,)):
        if provisional or c["provisional"]:
            hit = norm_name(c["name"]) == label
        else:
            hit = bool(keys & {norm_name(c["name"]), *(norm_name(a) for a in al.get(c["id"], []))})
        if hit:
            now = utcnow()
            with ctx.db.tx():
                ctx.db.update("characters", {"book_id": book_id, "id": c["id"]},
                              {"archived_at": None, "archive_reason": None, "archive_batch": None, "updated_at": now})
            ctx.log.app("registry_revived", book_id=book_id, stage_id="S2",
                        message=f"숨긴 인물 {c['id']} '{c['name']}'이(가) 새 S2에 다시 나와 같은 ID로 되살림")
            return c["id"]
    return None


def hidden(ctx: Ctx, book_id: str) -> list[dict]:
    return ctx.db.all("SELECT id, name, provisional, origin, archive_reason, archive_batch, archived_at FROM characters "
                      "WHERE book_id=? AND archived_at IS NOT NULL ORDER BY id", (book_id,))
