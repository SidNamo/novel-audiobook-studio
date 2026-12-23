"""SQLite storage: schema, migrations, connections, online backup (§9.3, §10.3, §11).

The DB is the source of truth for state (jobs, snapshots, segments, usage).
WAL + busy_timeout + short IMMEDIATE transactions guard API/worker contention.
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterable, Iterator

SCHEMA_V1 = r"""
CREATE TABLE IF NOT EXISTS app_state(key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);

CREATE TABLE IF NOT EXISTS books(
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  upload_kind TEXT NOT NULL CHECK(upload_kind IN ('txt','zip')),
  original_filename TEXT,
  original_path TEXT NOT NULL,
  original_sha256 TEXT NOT NULL,
  original_size INTEGER NOT NULL,
  uploaded_at TEXT NOT NULL,
  source_language TEXT,
  source_language_confidence REAL,
  source_language_manual INTEGER NOT NULL DEFAULT 0,
  source_language_detail TEXT,
  requested_target_language TEXT NOT NULL,
  requested_style TEXT NOT NULL DEFAULT 'faithful',
  active_edition_id TEXT,
  priority INTEGER NOT NULL,
  import_confirmed INTEGER NOT NULL DEFAULT 0,
  settings_json TEXT NOT NULL DEFAULT '{}',
  s0_snapshot_id TEXT, s1_snapshot_id TEXT, s2_snapshot_id TEXT, s3_snapshot_id TEXT,
  s1_draft_id TEXT, s2_draft_id TEXT,
  deleted INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS volumes(
  id TEXT PRIMARY KEY,
  book_id TEXT NOT NULL REFERENCES books(id),
  ordinal INTEGER NOT NULL,
  original_name TEXT NOT NULL,
  rel_path TEXT NOT NULL,
  decoded_path TEXT,
  sha256 TEXT NOT NULL,
  size INTEGER NOT NULL,
  encoding TEXT, encoding_confidence REAL, encoding_manual INTEGER NOT NULL DEFAULT 0,
  encoding_candidates TEXT, decode_warnings TEXT, newline_style TEXT, char_count INTEGER,
  detected_language TEXT, language_confidence REAL, language_detail TEXT
);
CREATE INDEX IF NOT EXISTS ix_volumes_book ON volumes(book_id, ordinal);

CREATE TABLE IF NOT EXISTS stage_snapshots(
  id TEXT PRIMARY KEY,
  book_id TEXT NOT NULL REFERENCES books(id),
  edition_id TEXT,
  stage TEXT NOT NULL,
  scope_type TEXT NOT NULL CHECK(scope_type IN ('book','edition')),
  version INTEGER NOT NULL,
  status TEXT NOT NULL,
  input_snapshot_ids TEXT NOT NULL DEFAULT '{}',
  input_hash TEXT, config_hash TEXT, provider TEXT, model TEXT,
  schema_version INTEGER NOT NULL DEFAULT 1,
  output_manifest_sha256 TEXT,
  stats_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL, committed_at TEXT,
  UNIQUE(book_id, edition_id, stage, version)
);
CREATE INDEX IF NOT EXISTS ix_snap_scope ON stage_snapshots(book_id, edition_id, stage);

CREATE TABLE IF NOT EXISTS chapters(
  id TEXT NOT NULL,
  book_id TEXT NOT NULL, snapshot_id TEXT NOT NULL, volume_id TEXT NOT NULL,
  ordinal INTEGER NOT NULL, title TEXT, source_start INTEGER NOT NULL, source_end INTEGER NOT NULL,
  confidence REAL, evidence TEXT, virtual INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(snapshot_id, id)
);
CREATE INDEX IF NOT EXISTS ix_chapters_snap ON chapters(snapshot_id, volume_id, ordinal);

CREATE TABLE IF NOT EXISTS segments(
  snapshot_id TEXT NOT NULL, segment_id TEXT NOT NULL, book_id TEXT NOT NULL,
  volume_id TEXT NOT NULL, chapter_id TEXT,
  sequence INTEGER NOT NULL, para_index INTEGER, run_kind TEXT,
  source_start INTEGER NOT NULL, source_end INTEGER NOT NULL,
  base_text TEXT NOT NULL, preprocessed_text TEXT NOT NULL,
  spoken INTEGER NOT NULL, non_spoken_reason TEXT, possible_kind TEXT,
  detected_language TEXT, language_confidence REAL,
  offset_map TEXT, paragraph_start INTEGER NOT NULL DEFAULT 0, text_hash TEXT,
  PRIMARY KEY(snapshot_id, segment_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_segments_seq ON segments(snapshot_id, sequence);

CREATE TABLE IF NOT EXISTS protected_spans(
  id TEXT PRIMARY KEY, book_id TEXT NOT NULL, snapshot_id TEXT NOT NULL, segment_id TEXT NOT NULL,
  start INTEGER NOT NULL, end INTEGER NOT NULL, source_start INTEGER, source_end INTEGER,
  text TEXT NOT NULL, reason TEXT, origin TEXT NOT NULL, status TEXT NOT NULL, score REAL, reviewed_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_prot_snap ON protected_spans(snapshot_id, segment_id);

CREATE TABLE IF NOT EXISTS preprocess_items(
  id TEXT PRIMARY KEY, book_id TEXT NOT NULL, snapshot_id TEXT NOT NULL, segment_id TEXT,
  item_type TEXT NOT NULL, risk TEXT NOT NULL, original TEXT, proposed TEXT, start INTEGER, end INTEGER,
  reason TEXT, provider TEXT, model TEXT, confidence REAL, status TEXT NOT NULL, final_text TEXT,
  protected_span_id TEXT, reviewer TEXT, reviewed_at TEXT, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_pre_items ON preprocess_items(snapshot_id, status);

CREATE TABLE IF NOT EXISTS characters(
  id TEXT NOT NULL, book_id TEXT NOT NULL, name TEXT NOT NULL, description TEXT, gender TEXT, age TEXT,
  traits TEXT, role TEXT NOT NULL DEFAULT 'character', origin TEXT NOT NULL DEFAULT 'model',
  manual INTEGER NOT NULL DEFAULT 0, merged_into TEXT, first_segment_id TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  PRIMARY KEY(book_id, id)
);
CREATE TABLE IF NOT EXISTS character_aliases(
  book_id TEXT NOT NULL, character_id TEXT NOT NULL, alias TEXT NOT NULL, origin TEXT,
  PRIMARY KEY(book_id, character_id, alias)
);

CREATE TABLE IF NOT EXISTS source_annotations(
  snapshot_id TEXT NOT NULL, segment_id TEXT NOT NULL, book_id TEXT NOT NULL,
  kind TEXT, speaker_id TEXT, speaker_candidates TEXT, emotion TEXT, delivery TEXT, scene_id TEXT,
  evidence_segment_ids TEXT, confidence REAL, needs_review INTEGER NOT NULL DEFAULT 0, review_reason TEXT,
  manual_override INTEGER NOT NULL DEFAULT 0, review_status TEXT, model_values TEXT,
  PRIMARY KEY(snapshot_id, segment_id)
);

CREATE TABLE IF NOT EXISTS source_overrides(
  book_id TEXT NOT NULL, segment_id TEXT NOT NULL, text_hash TEXT,
  kind TEXT, speaker_id TEXT, emotion TEXT, delivery TEXT, decided_at TEXT NOT NULL, note TEXT,
  PRIMARY KEY(book_id, segment_id)
);

CREATE TABLE IF NOT EXISTS source_review_items(
  id TEXT PRIMARY KEY, book_id TEXT NOT NULL, s2_snapshot_id TEXT NOT NULL, segment_id TEXT,
  item_type TEXT NOT NULL, reason TEXT, status TEXT NOT NULL, resolution TEXT,
  created_at TEXT NOT NULL, resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_src_items ON source_review_items(s2_snapshot_id, status);

CREATE TABLE IF NOT EXISTS editions(
  id TEXT PRIMARY KEY, book_id TEXT NOT NULL REFERENCES books(id),
  target_language TEXT NOT NULL, style TEXT NOT NULL DEFAULT 'faithful',
  status TEXT NOT NULL CHECK(status IN ('active','inactive','deleted')),
  identity INTEGER NOT NULL DEFAULT 0,
  settings_json TEXT NOT NULL DEFAULT '{}',
  s4_snapshot_id TEXT, s5_snapshot_id TEXT, s6_snapshot_id TEXT, s7_snapshot_id TEXT,
  s8_snapshot_id TEXT, s9_snapshot_id TEXT,
  translation_completed INTEGER NOT NULL DEFAULT 0,
  tts_language_supported INTEGER,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  UNIQUE(book_id, target_language)
);

CREATE TABLE IF NOT EXISTS glossary_terms(
  id TEXT PRIMARY KEY, book_id TEXT NOT NULL, edition_id TEXT NOT NULL,
  source_term TEXT NOT NULL, target_term TEXT NOT NULL, term_type TEXT, character_id TEXT,
  origin TEXT NOT NULL DEFAULT 'user', updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS localized_profiles(
  edition_id TEXT NOT NULL, character_id TEXT NOT NULL, display_name TEXT, aliases TEXT,
  description TEXT, voice_hint TEXT, manual INTEGER NOT NULL DEFAULT 0, updated_at TEXT,
  PRIMARY KEY(edition_id, character_id)
);

CREATE TABLE IF NOT EXISTS localized_segments(
  snapshot_id TEXT NOT NULL, localized_segment_id TEXT NOT NULL, edition_id TEXT NOT NULL, book_id TEXT NOT NULL,
  sequence INTEGER NOT NULL, volume_id TEXT NOT NULL, chapter_id TEXT,
  source_segment_ids TEXT NOT NULL, alignment TEXT, localized_text TEXT NOT NULL, preserved_spans TEXT,
  language TEXT, speaker_id TEXT, kind TEXT, emotion TEXT, delivery TEXT,
  spoken INTEGER NOT NULL, non_spoken_reason TEXT, paragraph_start INTEGER NOT NULL DEFAULT 0,
  risk_flags TEXT, needs_review INTEGER NOT NULL DEFAULT 0, review_status TEXT,
  manual_override INTEGER NOT NULL DEFAULT 0, text_hash TEXT,
  PRIMARY KEY(snapshot_id, localized_segment_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_loc_seq ON localized_segments(snapshot_id, sequence);

CREATE TABLE IF NOT EXISTS localization_review_items(
  id TEXT PRIMARY KEY, edition_id TEXT NOT NULL, s4_snapshot_id TEXT NOT NULL, localized_segment_id TEXT,
  item_type TEXT NOT NULL, reason TEXT, status TEXT NOT NULL, resolution TEXT,
  created_at TEXT NOT NULL, resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_loc_items ON localization_review_items(s4_snapshot_id, status);

CREATE TABLE IF NOT EXISTS voice_candidates(
  id TEXT PRIMARY KEY, edition_id TEXT NOT NULL, book_id TEXT NOT NULL, character_id TEXT NOT NULL,
  prompt TEXT, extra_instruction TEXT, language TEXT, provider TEXT, model TEXT, seed INTEGER,
  ref_text TEXT, ref_audio_path TEXT, ref_sha256 TEXT, duration_ms INTEGER, sample_rate INTEGER,
  quality TEXT, valid INTEGER, invalid_reason TEXT, selected INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL, license TEXT, s6_snapshot_id TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS voice_samples(
  id TEXT PRIMARY KEY, candidate_id TEXT NOT NULL, sample_kind TEXT NOT NULL, text TEXT NOT NULL,
  audio_path TEXT, sha256 TEXT, duration_ms INTEGER, sample_rate INTEGER, quality TEXT
);
CREATE TABLE IF NOT EXISTS voice_requests(
  id TEXT PRIMARY KEY, edition_id TEXT NOT NULL, character_id TEXT NOT NULL, prompt TEXT,
  extra_instruction TEXT, status TEXT NOT NULL, created_at TEXT NOT NULL, done_at TEXT
);
CREATE TABLE IF NOT EXISTS voice_versions(
  id TEXT PRIMARY KEY, edition_id TEXT NOT NULL, book_id TEXT NOT NULL, character_id TEXT NOT NULL,
  candidate_id TEXT NOT NULL, version INTEGER NOT NULL, ref_audio_path TEXT, ref_text TEXT, ref_sha256 TEXT,
  model TEXT, approved_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, approval_batch TEXT
);

CREATE TABLE IF NOT EXISTS audio_segments(
  id TEXT PRIMARY KEY, edition_id TEXT NOT NULL, book_id TEXT NOT NULL, localized_segment_id TEXT NOT NULL,
  input_hash TEXT NOT NULL, voice_version_id TEXT, provider TEXT, model TEXT, sample_rate INTEGER,
  num_samples INTEGER, duration_ms INTEGER, rel_path TEXT, sha256 TEXT, status TEXT NOT NULL,
  diagnostics TEXT, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_audio_seg ON audio_segments(edition_id, input_hash);

CREATE TABLE IF NOT EXISTS tts_review_items(
  id TEXT PRIMARY KEY, edition_id TEXT NOT NULL, s8_snapshot_id TEXT, localized_segment_id TEXT,
  audio_segment_id TEXT, reason TEXT, status TEXT NOT NULL, created_at TEXT NOT NULL, resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS audio_parts(
  id TEXT PRIMARY KEY, edition_id TEXT NOT NULL, snapshot_id TEXT NOT NULL, part_no INTEGER NOT NULL,
  volume_id TEXT, chapter_id TEXT, base_name TEXT, rel_path TEXT, vtt_path TEXT, timings_path TEXT,
  sha256 TEXT, vtt_sha256 TEXT, size INTEGER, duration_ms INTEGER, probe_duration_ms INTEGER,
  first_segment_id TEXT, last_segment_id TEXT, segment_count INTEGER, exception_reason TEXT,
  status TEXT NOT NULL, verification TEXT
);
CREATE INDEX IF NOT EXISTS ix_parts ON audio_parts(snapshot_id, part_no);

CREATE TABLE IF NOT EXISTS audio_timings(
  edition_id TEXT NOT NULL, mp3_snapshot_id TEXT NOT NULL, part_id TEXT NOT NULL,
  localized_segment_id TEXT NOT NULL, cue_id TEXT NOT NULL, start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL,
  PRIMARY KEY(mp3_snapshot_id, localized_segment_id)
);

CREATE TABLE IF NOT EXISTS search_docs(
  rowid INTEGER PRIMARY KEY, book_id TEXT NOT NULL, edition_id TEXT, layer TEXT NOT NULL,
  snapshot_id TEXT NOT NULL, segment_id TEXT NOT NULL, volume_id TEXT, chapter_id TEXT,
  sequence INTEGER, text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_search_docs ON search_docs(snapshot_id, sequence);
CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(text, content='search_docs', content_rowid='rowid', tokenize='trigram');
CREATE TRIGGER IF NOT EXISTS search_docs_ai AFTER INSERT ON search_docs BEGIN
  INSERT INTO search_fts(rowid, text) VALUES (new.rowid, new.text);
END;
CREATE TRIGGER IF NOT EXISTS search_docs_ad AFTER DELETE ON search_docs BEGIN
  INSERT INTO search_fts(search_fts, rowid, text) VALUES('delete', old.rowid, old.text);
END;

CREATE TABLE IF NOT EXISTS jobs(
  id TEXT PRIMARY KEY, book_id TEXT NOT NULL REFERENCES books(id), edition_id TEXT,
  scope_type TEXT NOT NULL CHECK(scope_type IN ('book','edition')),
  stage TEXT NOT NULL, state TEXT NOT NULL, waiting_reason TEXT, detail TEXT, next_retry_at REAL,
  attempts INTEGER NOT NULL DEFAULT 0, lease_owner TEXT, lease_until REAL, heartbeat_at TEXT,
  completed_units INTEGER, total_units INTEGER, unit_type TEXT, checkpoint_id TEXT, last_completed_unit_id TEXT,
  last_error_id TEXT, eta_at TEXT, stage_started_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_jobs_scope ON jobs(book_id, scope_type, IFNULL(edition_id, ''));

CREATE TABLE IF NOT EXISTS job_units(
  scope_type TEXT NOT NULL, scope_id TEXT NOT NULL, stage TEXT NOT NULL, unit_id TEXT NOT NULL,
  input_hash TEXT NOT NULL, config_hash TEXT NOT NULL, status TEXT NOT NULL,
  result_path TEXT, result_sha256 TEXT, attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, updated_at TEXT NOT NULL,
  PRIMARY KEY(scope_type, scope_id, stage, unit_id, input_hash, config_hash)
);

CREATE TABLE IF NOT EXISTS api_requests(
  id TEXT PRIMARY KEY, book_id TEXT, edition_id TEXT, stage TEXT, purpose TEXT, provider TEXT, model TEXT,
  unit_id TEXT, snapshot_id TEXT, started_at TEXT NOT NULL, finished_at TEXT, status TEXT NOT NULL,
  http_status INTEGER, latency_ms INTEGER, prompt_tokens INTEGER, completion_tokens INTEGER, total_tokens INTEGER,
  usage_known INTEGER NOT NULL DEFAULT 0, estimated_tokens INTEGER, error_code TEXT, error_id TEXT, provider_request_id TEXT
);
CREATE INDEX IF NOT EXISTS ix_api_req_scope ON api_requests(book_id, edition_id, stage);

CREATE TABLE IF NOT EXISTS rate_limits(
  provider TEXT NOT NULL, model TEXT NOT NULL,
  limit_requests INTEGER, remaining_requests INTEGER, reset_requests_at REAL,
  limit_tokens INTEGER, remaining_tokens INTEGER, reset_tokens_at REAL,
  retry_after_until REAL, updated_at TEXT,
  PRIMARY KEY(provider, model)
);

CREATE TABLE IF NOT EXISTS review_events(
  id TEXT PRIMARY KEY, book_id TEXT, edition_id TEXT, stage TEXT NOT NULL, item_type TEXT, item_id TEXT,
  action TEXT NOT NULL, before_json TEXT, after_json TEXT, actor TEXT NOT NULL DEFAULT 'user', at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_review_events ON review_events(book_id, edition_id, stage);

CREATE TABLE IF NOT EXISTS artifacts(
  id TEXT PRIMARY KEY, book_id TEXT NOT NULL, edition_id TEXT, stage TEXT NOT NULL, snapshot_id TEXT,
  rel_path TEXT NOT NULL, kind TEXT NOT NULL, sha256 TEXT, size INTEGER, meta TEXT, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_artifacts ON artifacts(book_id, edition_id, stage, snapshot_id);

CREATE TABLE IF NOT EXISTS worker_status(
  worker_id TEXT PRIMARY KEY, role TEXT, heartbeat_at TEXT, info TEXT
);
"""

SCHEMA_V2 = r"""
CREATE TABLE IF NOT EXISTS chunk_plans(
  snapshot_id TEXT NOT NULL, unit_id TEXT NOT NULL, ordinal INTEGER NOT NULL, chapter_id TEXT,
  first_seq INTEGER NOT NULL, last_seq INTEGER NOT NULL, n_segments INTEGER NOT NULL, chars INTEGER NOT NULL,
  input_hash TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', updated_at TEXT,
  PRIMARY KEY(snapshot_id, unit_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_chunk_plans_ord ON chunk_plans(snapshot_id, ordinal);
CREATE INDEX IF NOT EXISTS ix_chunk_plans_status ON chunk_plans(snapshot_id, status, ordinal);
"""

SCHEMA_V3 = r"""
CREATE TABLE IF NOT EXISTS notifications(
  id INTEGER PRIMARY KEY AUTOINCREMENT, book_id TEXT, edition_id TEXT, job_id TEXT, stage TEXT,
  kind TEXT NOT NULL, title TEXT NOT NULL, message TEXT, link TEXT, dedupe_key TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, read_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_notif_unread ON notifications(read_at, id);
CREATE INDEX IF NOT EXISTS ix_notif_job ON notifications(job_id, read_at);
"""

SCHEMA_V4 = r"""
ALTER TABLE characters ADD COLUMN provisional INTEGER NOT NULL DEFAULT 0;
ALTER TABLE characters ADD COLUMN entity_type TEXT;
ALTER TABLE characters ADD COLUMN evidence TEXT;
CREATE TABLE IF NOT EXISTS speaker_reassignments(
  id TEXT PRIMARY KEY, book_id TEXT NOT NULL, s2_snapshot_id TEXT NOT NULL, segment_id TEXT,
  action TEXT NOT NULL, from_id TEXT, to_id TEXT, reason TEXT, evidence TEXT, confidence REAL,
  status TEXT NOT NULL, origin TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_reassign_snap ON speaker_reassignments(s2_snapshot_id, action, status);
CREATE TABLE IF NOT EXISTS rerun_requests(
  id TEXT PRIMARY KEY, book_id TEXT NOT NULL, edition_id TEXT, stage TEXT NOT NULL, status TEXT NOT NULL,
  plan TEXT, requested_at TEXT NOT NULL, applied_at TEXT, note TEXT
);
CREATE INDEX IF NOT EXISTS ix_rerun_book ON rerun_requests(book_id, status);
"""

SCHEMA_V5 = r"""
ALTER TABLE characters ADD COLUMN description_ko TEXT;
"""

# ----------------------------------------------------------------- v6: live change feed
# Every progress-relevant write – from the API *or* a worker process – bumps one global sequence and records
# it for a coarse scope ("s2:<book_id>", "jobs:<book_id>", "s8:<edition_id>", ...). Tables whose rows the UI
# fetches incrementally also get a per-row `rev` (= sequence of the row's last insert/update), so a list
# endpoint can return only rows with rev > the client's cursor. Triggers keep this entirely inside SQLite:
# no code path can forget to report a change, and the web process sees worker writes through the DB.
# Only metadata is recorded (scope names + numbers) – no text, no secrets.
_CHANGE_SCOPES: list[tuple[str, str, bool, str | None]] = [
    # table, scope expression over NEW./OLD. (written as {r}), has rev, UPDATE OF column list
    ("jobs", "'jobs:'||{r}.book_id", False,
     "stage, state, waiting_reason, detail, completed_units, total_units, unit_type, eta_at, last_error_id, "
     "last_completed_unit_id, next_retry_at"),
    ("books", "'book:'||{r}.id", False, None),
    ("editions", "'book:'||{r}.book_id", False, None),
    ("rerun_requests", "'book:'||{r}.book_id", False, None),
    ("stage_snapshots", "'snap:'||{r}.book_id", False, None),
    ("preprocess_items", "'s1:'||{r}.book_id", True, None),
    ("protected_spans", "'s1:'||{r}.book_id", False, None),
    ("source_annotations", "'s2:'||{r}.book_id", True, None),
    ("characters", "'chars:'||{r}.book_id", False, None),
    ("character_aliases", "'chars:'||{r}.book_id", False, None),
    ("source_review_items", "'s3:'||{r}.book_id", True, None),
    ("source_overrides", "'s3:'||{r}.book_id", True, None),
    ("speaker_reassignments", "'s3:'||{r}.book_id", False, None),
    ("localized_segments", "'s4:'||{r}.edition_id", True, None),
    ("glossary_terms", "'s4:'||{r}.edition_id", False, None),
    ("localized_profiles", "'s4:'||{r}.edition_id", False, None),
    ("localization_review_items", "'s5:'||{r}.edition_id", True, None),
    ("voice_candidates", "'voices:'||{r}.edition_id", False, None),
    ("voice_requests", "'voices:'||{r}.edition_id", False, None),
    ("voice_versions", "'voices:'||{r}.edition_id", False, None),
    ("audio_segments", "'s8:'||{r}.edition_id", True, None),
    ("tts_review_items", "'s8:'||{r}.edition_id", True, None),
    ("audio_parts", "'s9:'||{r}.edition_id", True, None),
    ("api_requests", "'usage:'||IFNULL({r}.book_id,'-')", False, None),
    ("rate_limits", "'groq'", False, None),
    ("notifications", "'notif'", False, None),
]
REV_TABLES = [t for t, _, rev, _ in _CHANGE_SCOPES if rev]


def _change_schema() -> str:
    bump = ("  UPDATE change_seq SET v=v+1 WHERE id=1;\n")
    rec = ("  INSERT INTO change_counters(scope,seq) VALUES({scope},(SELECT v FROM change_seq WHERE id=1)) "
           "ON CONFLICT(scope) DO UPDATE SET seq=excluded.seq;\n")
    out = ["CREATE TABLE IF NOT EXISTS change_seq(id INTEGER PRIMARY KEY CHECK(id=1), v INTEGER NOT NULL);",
           "INSERT OR IGNORE INTO change_seq(id,v) VALUES(1,0);",
           "CREATE TABLE IF NOT EXISTS change_counters(scope TEXT PRIMARY KEY, seq INTEGER NOT NULL);",
           "CREATE INDEX IF NOT EXISTS ix_change_counters_seq ON change_counters(seq);"]
    for t, scope, rev, cols in _CHANGE_SCOPES:
        if rev:
            out.append(f"ALTER TABLE {t} ADD COLUMN rev INTEGER NOT NULL DEFAULT 0;")
        setrev = (f"  UPDATE {t} SET rev=(SELECT v FROM change_seq WHERE id=1) WHERE rowid=NEW.rowid;\n" if rev else "")
        new, old = scope.format(r="NEW"), scope.format(r="OLD")
        out.append(f"CREATE TRIGGER IF NOT EXISTS chg_{t}_ai AFTER INSERT ON {t} BEGIN\n{bump}{setrev}"
                   f"{rec.format(scope=new)}END;")
        of = f" OF {cols}" if cols else ""
        guard = " WHEN NEW.rev IS OLD.rev" if rev else ""  # the trigger's own rev update must not re-fire it
        out.append(f"CREATE TRIGGER IF NOT EXISTS chg_{t}_au AFTER UPDATE{of} ON {t}{guard} BEGIN\n{bump}{setrev}"
                   f"{rec.format(scope=new)}END;")
        out.append(f"CREATE TRIGGER IF NOT EXISTS chg_{t}_ad AFTER DELETE ON {t} BEGIN\n{bump}"
                   f"{rec.format(scope=old)}END;")
    return "\n".join(out) + "\n"


SCHEMA_V6 = _change_schema()


def _table_triggers(t: str, scope: str) -> str:
    """Change-feed triggers (as in v6, without per-row rev) for a table added after v6."""
    bump = "  UPDATE change_seq SET v=v+1 WHERE id=1;\n"
    rec = ("  INSERT INTO change_counters(scope,seq) VALUES({scope},(SELECT v FROM change_seq WHERE id=1)) "
           "ON CONFLICT(scope) DO UPDATE SET seq=excluded.seq;\n")
    new, old = scope.format(r="NEW"), scope.format(r="OLD")
    return "\n".join([
        f"CREATE TRIGGER IF NOT EXISTS chg_{t}_ai AFTER INSERT ON {t} BEGIN\n{bump}{rec.format(scope=new)}END;",
        f"CREATE TRIGGER IF NOT EXISTS chg_{t}_au AFTER UPDATE ON {t} BEGIN\n{bump}{rec.format(scope=new)}END;",
        f"CREATE TRIGGER IF NOT EXISTS chg_{t}_ad AFTER DELETE ON {t} BEGIN\n{bump}{rec.format(scope=old)}END;"]) + "\n"


# ----------------------------------------------------------------- v7: character description evidence
# Text passages that describe a character (named or not): appearance, voice/manner of speech, age/gender cues,
# personality, status. Collected by S2 (model, same request) and by deterministic rules; the user can add, edit
# and delete them (origin 'user' – never overwritten automatically; deletions are soft so a re-collection does not
# bring a removed item back). `dedupe_key` = hash(category, quote, segment) so re-runs and merges never duplicate.
# source_overrides gains `origin` ('user' | 'auto') – S3 automatic speaker assignment for lines nobody could
# attribute – and the S2 snapshot an automatic value belongs to (an automatic value never outlives its S2 result).
SCHEMA_V7 = r"""
CREATE TABLE IF NOT EXISTS character_traits(
  id TEXT PRIMARY KEY, book_id TEXT NOT NULL, character_id TEXT, scene_id TEXT, category TEXT NOT NULL,
  quote TEXT NOT NULL, note_en TEXT, source_segment_id TEXT, confidence REAL, origin TEXT NOT NULL,
  s2_snapshot_id TEXT, status TEXT NOT NULL DEFAULT 'active', dedupe_key TEXT NOT NULL,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_traits_dedupe ON character_traits(book_id, dedupe_key);
CREATE INDEX IF NOT EXISTS ix_traits_char ON character_traits(book_id, character_id, status);
CREATE INDEX IF NOT EXISTS ix_traits_scene ON character_traits(book_id, scene_id);
ALTER TABLE source_overrides ADD COLUMN origin TEXT NOT NULL DEFAULT 'user';
ALTER TABLE source_overrides ADD COLUMN s2_snapshot_id TEXT;
""" + _table_triggers("character_traits", "'chars:'||{r}.book_id")

# ----------------------------------------------------------------- v8: stored Groq responses
# Every HTTP 200 answer (raw content, usage, finish_reason, the max_completion_tokens it was asked with) is stored
# BEFORE validation, keyed by a hash of the exact request (model + messages + parameters + scope). A unit that is
# restarted after a quota wait re-uses the stored answer instead of buying it again; a truncated answer
# (finish_reason "length") is never re-sent as is – the caller splits the unit. `sends` caps how often the same
# request is re-sent after an invalid answer. `n_units` (segments in the request) feeds the per-segment completion
# estimate used to size S2 requests before they are sent.
SCHEMA_V8 = r"""
CREATE TABLE IF NOT EXISTS groq_responses(
  request_hash TEXT PRIMARY KEY, stage TEXT, purpose TEXT, model TEXT, book_id TEXT, edition_id TEXT, unit_id TEXT,
  snapshot_id TEXT, n_units INTEGER, request_id TEXT, content TEXT, usage_json TEXT, finish_reason TEXT,
  max_completion_tokens INTEGER, prompt_estimate INTEGER, status TEXT NOT NULL, sends INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_groq_resp_purpose ON groq_responses(purpose, model, updated_at);
CREATE INDEX IF NOT EXISTS ix_groq_resp_unit ON groq_responses(snapshot_id, unit_id);
"""

# ----------------------------------------------------------------- v9: quota waits / pacing on jobs
# `pace_until` = epoch when an in-place per-minute wait (job still running) ends; `wait_scope` = WAIT_SCOPES code of
# the current wait (pacing or waiting_quota); `wait_since` = start of the current run of waits without progress
# (cleared by progress) – drives the "waiting for a long time" notification. `pending_action` ('pause'|'cancel') =
# the user asked while a worker still holds the job; cleared when the worker releases it (the screen shows
# "일시정지 요청됨" until then). The jobs change trigger also fires on
# the two display columns. Old per-minute quota notifications (one per short wait) are marked read.
_JOBS_COLS_V9 = [c for t, _, _, c in _CHANGE_SCOPES if t == "jobs"][0] + ", pace_until, wait_scope, pending_action"
SCHEMA_V9 = (r"""
ALTER TABLE jobs ADD COLUMN pace_until REAL;
ALTER TABLE jobs ADD COLUMN wait_scope TEXT;
ALTER TABLE jobs ADD COLUMN wait_since TEXT;
ALTER TABLE jobs ADD COLUMN pending_action TEXT;
ALTER TABLE jobs ADD COLUMN pending_at TEXT;
DROP TRIGGER IF EXISTS chg_jobs_au;
CREATE TRIGGER IF NOT EXISTS chg_jobs_au AFTER UPDATE OF """ + _JOBS_COLS_V9 + r""" ON jobs BEGIN
  UPDATE change_seq SET v=v+1 WHERE id=1;
  INSERT INTO change_counters(scope,seq) VALUES('jobs:'||NEW.book_id,(SELECT v FROM change_seq WHERE id=1)) ON CONFLICT(scope) DO UPDATE SET seq=excluded.seq;
END;
UPDATE notifications SET read_at=strftime('%Y-%m-%dT%H:%M:%f','now')||'+00:00'
  WHERE read_at IS NULL AND dedupe_key LIKE '%:waiting_quota:%' AND IFNULL(message,'') NOT LIKE '%per day%'
  AND IFNULL(message,'') NOT LIKE '%RPD%' AND IFNULL(message,'') NOT LIKE '%TPD%';
""")

# ----------------------------------------------------------------- v10: text-AI provider per stage
# Cloudflare Workers AI next to Groq: api_requests gets a neurons estimate (Cloudflare price table, NULL = unknown),
# stored answers record their provider (the table name stays groq_responses for compatibility).
SCHEMA_V10 = r"""
ALTER TABLE api_requests ADD COLUMN neurons_est REAL;
ALTER TABLE groq_responses ADD COLUMN provider TEXT;
UPDATE groq_responses SET provider='groq' WHERE provider IS NULL;
CREATE INDEX IF NOT EXISTS ix_api_req_provider ON api_requests(provider, model, started_at);
"""

# ----------------------------------------------------------------- v11: character gender/age estimate
# `gender`/`age` keep their meaning (the value S4/S6 use). Their provenance: gender_source 'user' (never overwritten
# by any estimate) | 'rule' (deterministic cues: name, aliases, descriptions, '그녀', attribution narration) |
# 'model' (S2) | 'ai' (consolidation / S3 button) | NULL (not estimated yet); gender_confidence 0–1; gender_review 1 =
# rule and AI disagree or the estimate is weak ("확인 필요"); gender_basis = JSON {rule, model, ai, guess, cues,
# conflict, estimated_at}. A gender written by the user before v11 (review event or a user-created character)
# becomes 'user'.
SCHEMA_V11 = r"""
ALTER TABLE characters ADD COLUMN gender_source TEXT;
ALTER TABLE characters ADD COLUMN gender_confidence REAL;
ALTER TABLE characters ADD COLUMN gender_review INTEGER NOT NULL DEFAULT 0;
ALTER TABLE characters ADD COLUMN gender_basis TEXT;
ALTER TABLE characters ADD COLUMN age_source TEXT;
UPDATE characters SET gender_source='user' WHERE IFNULL(gender,'') NOT IN ('','unknown') AND (origin='user' OR EXISTS(
  SELECT 1 FROM review_events e WHERE e.book_id=characters.book_id AND e.item_id=characters.id
  AND e.action='update_character' AND e.after_json LIKE '%"gender"%'));
UPDATE characters SET age_source='user' WHERE IFNULL(age,'') NOT IN ('','unknown') AND (origin='user' OR EXISTS(
  SELECT 1 FROM review_events e WHERE e.book_id=characters.book_id AND e.item_id=characters.id
  AND e.action='update_character' AND e.after_json LIKE '%"age"%'));
UPDATE characters SET gender_source='model' WHERE gender_source IS NULL AND IFNULL(gender,'') NOT IN ('','unknown');
UPDATE characters SET age_source='model' WHERE age_source IS NULL AND IFNULL(age,'') NOT IN ('','unknown');
"""

# ----------------------------------------------------------------- v12: what the TTS worker is doing (TASK-065)
# `activity` = JSON of the running S6/S8 unit as the screens show it (phase: model_loading / voice_prompt / synth …,
# k/N, current sentence head + speaker, elapsed, recent real-time factor, ETA, `alive_at` refreshed by the worker's
# lease thread); `crash_info` = JSON of abnormal worker exits on this job's units ({unit_key, count, …}) so a unit
# that keeps killing the worker is skipped or the job stops instead of restarting forever.
SCHEMA_V12 = (r"""
ALTER TABLE jobs ADD COLUMN activity TEXT;
ALTER TABLE jobs ADD COLUMN crash_info TEXT;
DROP TRIGGER IF EXISTS chg_jobs_au;
CREATE TRIGGER IF NOT EXISTS chg_jobs_au AFTER UPDATE OF """ + _JOBS_COLS_V9 + r""", activity ON jobs BEGIN
  UPDATE change_seq SET v=v+1 WHERE id=1;
  INSERT INTO change_counters(scope,seq) VALUES('jobs:'||NEW.book_id,(SELECT v FROM change_seq WHERE id=1)) ON CONFLICT(scope) DO UPDATE SET seq=excluded.seq;
END;
""")

# ----------------------------------------------------------------- v13: TTS tasks for nts-worker (TASK-066)
# With TTS_BACKEND=remote every Qwen3-TTS call of S6/S8 becomes one row: `task_key` = hash of the exact call (model,
# texts, voice + reference hash, language, seed, max_new_tokens), so asking again – after a restart of this server,
# a pause, a re-run – finds the same row and re-uses a finished result instead of synthesizing twice. A worker leases
# rows over HTTP (`worker_id`, `lease_until`, renewed by its heartbeat); a lease that runs out puts the row back in
# the queue for any worker (attempts + 1). `urgent` = a dispatcher waits on it now (prefetched rows come after).
# Results are float32 PCM files under data/tts_tasks/ (sha256 + clip lengths in result_meta), removed by the sweep
# once consumed.
SCHEMA_V13 = r"""
CREATE TABLE IF NOT EXISTS tts_tasks(
  id TEXT PRIMARY KEY, task_key TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, model TEXT NOT NULL,
  model_type TEXT NOT NULL, voice_id TEXT, language TEXT, payload TEXT NOT NULL, state TEXT NOT NULL,
  urgent INTEGER NOT NULL DEFAULT 0, job_id TEXT, book_id TEXT, edition_id TEXT, stage TEXT, snapshot_id TEXT,
  worker_id TEXT, lease_until REAL, claimed_at TEXT, attempts INTEGER NOT NULL DEFAULT 0,
  result_path TEXT, result_meta TEXT, error TEXT, error_code TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, done_at TEXT, consumed_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_tts_tasks_claim ON tts_tasks(state, urgent, created_at);
CREATE INDEX IF NOT EXISTS ix_tts_tasks_worker ON tts_tasks(worker_id, state);
CREATE INDEX IF NOT EXISTS ix_tts_tasks_job ON tts_tasks(job_id, state);
"""

# ----------------------------------------------------------------- v14: worker screen on the live feed (TASK-068)
# The worker screen (#/workers) refreshes from the SSE change feed instead of polling every 5 s: nts-worker
# connections (worker_status rows, written by the API process's WebSocket channel) and the remote TTS queue
# (tts_tasks) bump the scope 'workers'. No new columns.
SCHEMA_V14 = _table_triggers("worker_status", "'workers'") + _table_triggers("tts_tasks", "'workers'")

# ----------------------------------------------------------------- v15: cloud TTS voices (Alibaba, TASK-072)
# Voices registered in the Alibaba Cloud account (voice-enrollment): kind `clone` = an approved S6 reference clip,
# looked up by the clip's sha256 + synthesis model, so one clip is registered once. `unsupported` remembers a clip the
# cloud refused (its sentences stay with nts-worker). Rows stay after deletion (state 'deleted') as an audit trail.
SCHEMA_V15 = r"""
CREATE TABLE IF NOT EXISTS cloud_voices(
  id TEXT PRIMARY KEY, provider TEXT NOT NULL, kind TEXT NOT NULL, voice TEXT, target_model TEXT NOT NULL,
  ref_sha256 TEXT, state TEXT NOT NULL, error_code TEXT, created_at TEXT NOT NULL, last_used_at TEXT,
  deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_cloud_voices_ref ON cloud_voices(provider, kind, target_model, ref_sha256, state);
"""

# ----------------------------------------------------------------- v16: acting analysis S2P (TASK-077)
# A dialogue zone = consecutive speech lines of one scene (S2 chunk) with at most a few narration lines between them,
# cut deterministically. One request covers the zones of one scene. `performance_annotations` holds the current
# acting values of a segment (one row per book+segment; older values go to review_events); `locked` = the user edited
# the acting values (never overwritten by a re-run). Speaker decisions stay in source_overrides (S3).
SCHEMA_V16 = r"""
CREATE TABLE IF NOT EXISTS performance_runs(
  id TEXT PRIMARY KEY, book_id TEXT NOT NULL, s2_snapshot_id TEXT, status TEXT NOT NULL, actor TEXT,
  provider TEXT, model TEXT, lease_owner TEXT, lease_until REAL, next_retry_at REAL, detail TEXT, stats TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, finished_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_perf_runs ON performance_runs(book_id, status);
CREATE TABLE IF NOT EXISTS dialogue_zones(
  run_id TEXT NOT NULL, zone_id TEXT NOT NULL, book_id TEXT NOT NULL, scene_id TEXT, chapter_id TEXT,
  first_seq INTEGER NOT NULL, last_seq INTEGER NOT NULL, segment_ids TEXT NOT NULL, participants TEXT,
  end_state TEXT, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, input_hash TEXT, review_reason TEXT,
  updated_at TEXT NOT NULL,
  PRIMARY KEY(run_id, zone_id)
);
CREATE INDEX IF NOT EXISTS ix_zones_status ON dialogue_zones(run_id, status, first_seq);
CREATE INDEX IF NOT EXISTS ix_zones_book ON dialogue_zones(book_id, first_seq);
CREATE TABLE IF NOT EXISTS performance_annotations(
  book_id TEXT NOT NULL, segment_id TEXT NOT NULL, run_id TEXT, zone_id TEXT, speaker_id TEXT, listener_ids TEXT,
  speaker_confidence REAL, speaker_evidence TEXT, explicit INTEGER, suggested_speaker TEXT, needs_review INTEGER
  NOT NULL DEFAULT 0, review_reason TEXT, data TEXT NOT NULL, text_hash TEXT, origin TEXT NOT NULL DEFAULT 'model',
  locked INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
  PRIMARY KEY(book_id, segment_id)
);
""" + _table_triggers("performance_annotations", "'s3:' || {r}.book_id") \
    + _table_triggers("performance_runs", "'s3:' || {r}.book_id")

# ----------------------------------------------------------------- v17: engine preference of a TTS task (TASK-077)
# prefer = 'cloud': the call carries an acting instruction only Alibaba can use – nts-worker leaves it for
# ALIBABA_PREFER_WAIT_S while the cloud worker is up (then takes it, without the instruction).
SCHEMA_V17 = "ALTER TABLE tts_tasks ADD COLUMN prefer TEXT;\n"

# ----------------------------------------------------------------- v18: text-AI workers + usage attribution (TASK-077)
# llm_tasks: one row per text-AI call when LLM_WORKERS=on – the analysis engine queues it, an independent provider
# worker (worker-groq / worker-cloudflare) leases it (execution_id per lease; a late result of an expired lease is
# discarded) and stores the parsed answer; `task_key` makes a repeated ask after a restart find the same row.
# api_requests gains who made the call (worker_id, execution_id, task_id) and where its token numbers come from
# (usage_source actual | estimated | unknown – unknown is never shown as 0); cached_tokens when the provider says so.
SCHEMA_V18 = r"""
CREATE TABLE IF NOT EXISTS llm_tasks(
  id TEXT PRIMARY KEY, task_key TEXT NOT NULL UNIQUE, provider TEXT NOT NULL, model TEXT, stage TEXT, purpose TEXT,
  book_id TEXT, edition_id TEXT, unit_id TEXT, spec TEXT NOT NULL, state TEXT NOT NULL, worker_id TEXT,
  execution_id TEXT, lease_until REAL, attempts INTEGER NOT NULL DEFAULT 0, result TEXT, error TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, claimed_at TEXT, done_at TEXT, consumed_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_llm_tasks_claim ON llm_tasks(provider, state, created_at);
ALTER TABLE api_requests ADD COLUMN worker_id TEXT;
ALTER TABLE api_requests ADD COLUMN execution_id TEXT;
ALTER TABLE api_requests ADD COLUMN task_id TEXT;
ALTER TABLE api_requests ADD COLUMN usage_source TEXT;
ALTER TABLE api_requests ADD COLUMN cached_tokens INTEGER;
UPDATE api_requests SET usage_source = CASE WHEN usage_known=1 THEN 'actual'
  WHEN estimated_tokens IS NOT NULL THEN 'estimated' ELSE 'unknown' END WHERE usage_source IS NULL;
CREATE INDEX IF NOT EXISTS ix_api_req_time ON api_requests(started_at);
""" + _table_triggers("llm_tasks", "'workers'")

# ----------------------------------------------------------------- v19: hidden (archived) registry entries (TASK-078)
# A registry entry is never deleted: `archived_at` hides it from the live S2 registry / S3 character list (S2 re-run
# with "인물 목록 초기화", or an S2 commit where an untouched model entry has no line). archive_reason 'reset' |
# 'no_lines'; archive_batch = registry_archives.id (one row per reset/cleanup, with what was hidden and what was kept
# and why) so a batch or a single entry can be restored. Older S2/S3 versions keep pointing at the same ids.
SCHEMA_V19 = r"""
ALTER TABLE characters ADD COLUMN archived_at TEXT;
ALTER TABLE characters ADD COLUMN archive_reason TEXT;
ALTER TABLE characters ADD COLUMN archive_batch TEXT;
CREATE TABLE IF NOT EXISTS registry_archives(
  id TEXT PRIMARY KEY, book_id TEXT NOT NULL, kind TEXT NOT NULL, s2_snapshot_id TEXT, rerun_request_id TEXT,
  archived TEXT NOT NULL, kept TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'applied', created_at TEXT NOT NULL,
  restored_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_registry_archives_book ON registry_archives(book_id, created_at);
""" + _table_triggers("registry_archives", "'chars:' || {r}.book_id")

# ----------------------------------------------------------------- v20: who made each chunk (TASK-079)
# chunk_plans.made_by = {"provider", "model"} of the text-AI answer of a finished S2/S4 chunk ("cache" = re-used unit,
# "rules" = no model call) – with the provider router a draft can mix providers; finished chunks are never redone.
SCHEMA_V20 = "ALTER TABLE chunk_plans ADD COLUMN made_by TEXT;\n"

# ----------------------------------------------------------------- v21: bulk speaker decisions by confidence (TASK-087)
# '신뢰도 X 이상 일괄 저장' on the '확인 필요' card writes ordinary product decisions (source_overrides origin 'user', note
# 'bulk_confidence:<batch>') in one transaction; one bulk_decisions row per batch (stage, kind filter, threshold) and
# one bulk_decision_items row per segment with the override row it replaced (`before`, NULL = none), the values written
# (`after`) and the S3 review items it resolved – so [되돌리기] restores exactly that and skips segments the user changed
# again afterwards.
SCHEMA_V21 = r"""
CREATE TABLE IF NOT EXISTS bulk_decisions(
  id TEXT PRIMARY KEY, book_id TEXT NOT NULL, stage TEXT NOT NULL, kind TEXT, threshold REAL NOT NULL,
  source TEXT NOT NULL, count INTEGER NOT NULL, summary TEXT, created_at TEXT NOT NULL, undone_at TEXT,
  undo_restored INTEGER, undo_skipped INTEGER
);
CREATE INDEX IF NOT EXISTS ix_bulk_decisions_book ON bulk_decisions(book_id, created_at);
CREATE TABLE IF NOT EXISTS bulk_decision_items(
  batch_id TEXT NOT NULL, segment_id TEXT NOT NULL, before TEXT, after TEXT NOT NULL, item_ids TEXT,
  PRIMARY KEY(batch_id, segment_id)
);
""" + _table_triggers("bulk_decisions", "'s3:'||{r}.book_id")

# ----------------------------------------------------------------- v22: OCR import of PDFs and image ZIPs (TASK-088)
# books.upload_kind gains 'pdf' and 'images' (the CHECK constraint is widened in place – SQLite's documented
# writable_schema procedure for a constraint change that does not touch stored rows). One ocr_pages row per page
# of the upload (a PDF page or an image inside the ZIP): where it comes from, its folder, the reading order the user
# set, whether it is included, and the recognition result's status; the page text/lines live in files.
SCHEMA_V22 = r"""
CREATE TABLE IF NOT EXISTS ocr_pages(
  book_id TEXT NOT NULL, page_id TEXT NOT NULL, source TEXT NOT NULL, entry TEXT, pdf_index INTEGER,
  folder TEXT NOT NULL DEFAULT '', name TEXT NOT NULL, ordinal INTEGER NOT NULL, include INTEGER NOT NULL DEFAULT 1,
  mtime TEXT, width INTEGER, height INTEGER, size INTEGER, text_chars INTEGER, status TEXT NOT NULL DEFAULT 'listed',
  method TEXT, lang TEXT, confidence REAL, chars INTEGER, error TEXT, user_edited INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL,
  PRIMARY KEY(book_id, page_id)
);
CREATE INDEX IF NOT EXISTS ix_ocr_pages_order ON ocr_pages(book_id, ordinal);
""" + _table_triggers("ocr_pages", "'ocr:'||{r}.book_id")

# ----------------------------------------------------------------- v23: speaker saves cleared by a registry reset (TASK-089)
# S2 다시 진행 + 목록 초기화 + "예전 화자 저장(일괄 저장 포함)도 같이 지우기": the book's user speaker decisions
# (source_overrides origin 'user', bulk and direct) are copied here as a JSON list of whole rows before they are
# deleted, in the same transaction as the hide; restoring the batch writes them back (never over a newer user save).
SCHEMA_V23 = "ALTER TABLE registry_archives ADD COLUMN overrides TEXT;\n"

# ----------------------------------------------------------------- v24: text-AI provider connections (TASK-091)
# One row per provider account (several per kind). TASK-091 imported the .env providers once (first start after this
# version) with id = provider name (groq / cloudflare / nvidia, origin 'env') so the usage ledger, limits, switches
# and queued calls kept their keys; TASK-092 removed that import – a new installation starts with no row and the DB
# is the only source. secret_enc = Fernet-encrypted {"api_key", "account_id"} (never clear text); key_hint /
# account_hint = masked display values. overrides = the connection's own settings (others = the kind's built-in
# default). Models per connection with per-model options; routes live in app_state text_routes. key_env is unused
# since TASK-092 (kept: no schema change).
SCHEMA_V24 = """
CREATE TABLE IF NOT EXISTS text_connections(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('nvidia','groq','cloudflare','openai')),
  name TEXT NOT NULL, origin TEXT NOT NULL DEFAULT 'ui' CHECK(origin IN ('env','ui')), base_url TEXT,
  key_env TEXT, secret_enc TEXT, key_hint TEXT, account_hint TEXT, overrides TEXT NOT NULL DEFAULT '{}',
  ordinal INTEGER NOT NULL DEFAULT 0, deleted INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS text_conn_models(
  conn_id TEXT NOT NULL, model TEXT NOT NULL, options TEXT NOT NULL DEFAULT '{}', ordinal INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  PRIMARY KEY(conn_id, model)
);
"""

_UPLOAD_KIND_OLD = "CHECK(upload_kind IN ('txt','zip'))"
_UPLOAD_KIND_NEW = "CHECK(upload_kind IN ('txt','zip','pdf','images'))"


def _migrate_v22(c: sqlite3.Connection) -> None:
    for stmt in _split_sql(SCHEMA_V22):
        c.execute(stmt)
    sql = c.execute("SELECT sql FROM sqlite_schema WHERE type='table' AND name='books'").fetchone()[0]
    if _UPLOAD_KIND_OLD in sql:
        v = c.execute("PRAGMA schema_version").fetchone()[0]
        c.execute("PRAGMA writable_schema=ON")
        try:
            c.execute("UPDATE sqlite_schema SET sql=? WHERE type='table' AND name='books'",
                      (sql.replace(_UPLOAD_KIND_OLD, _UPLOAD_KIND_NEW),))
            c.execute(f"PRAGMA schema_version={int(v) + 1}")
        finally:
            c.execute("PRAGMA writable_schema=OFF")


MIGRATIONS: list[tuple[int, str, Any]] = [
    (1, "initial schema", SCHEMA_V1),
    (2, "persisted chunk plans (bounded-memory S2/S4 scheduling)", SCHEMA_V2),
    (3, "user notifications", SCHEMA_V3),
    (4, "provisional entities, speaker reassignment log, stage re-run requests", SCHEMA_V4),
    (5, "Korean display description for characters (UI only)", SCHEMA_V5),
    (6, "live change feed: change counters, per-row rev, triggers", SCHEMA_V6),
    (7, "character description evidence (traits), automatic S3 speaker assignment", SCHEMA_V7),
    (8, "stored Groq responses (reuse after waits, truncation detection, resend cap)", SCHEMA_V8),
    (9, "quota waits on jobs (in-place pacing, wait scope/start), short-wait notifications read", SCHEMA_V9),
    (10, "text-AI provider per stage (Cloudflare neurons estimate, provider of stored answers)", SCHEMA_V10),
    (11, "character gender/age estimate provenance, confidence and review flag", SCHEMA_V11),
    (12, "TTS worker activity / progress and abnormal-exit counters on jobs", SCHEMA_V12),
    (13, "TTS tasks leased by remote nts-worker processes", SCHEMA_V13),
    (14, "live change feed for the worker screen (worker_status, tts_tasks)", SCHEMA_V14),
    (15, "cloud TTS voices registered in the Alibaba Cloud account (voice id cache, cleanup)", SCHEMA_V15),
    (16, "acting analysis: dialogue zones, performance annotations and runs (TASK-077)", SCHEMA_V16),
    (17, "engine preference of a TTS task (acting instruction → Alibaba first)", SCHEMA_V17),
    (18, "text-AI worker queue (llm_tasks), usage attribution and usage source on api_requests", SCHEMA_V18),
    (19, "hidden (archived) character registry entries and archive batches (registry reset)", SCHEMA_V19),
    (20, "producing text-AI provider/model per chunk (provider router, TASK-079)", SCHEMA_V20),
    (21, "bulk speaker decisions by confidence, with undo (TASK-087)", SCHEMA_V21),
    (22, "OCR import: pdf / image uploads, ocr_pages (TASK-088)", _migrate_v22),
    (23, "speaker saves cleared by a registry reset, restorable with the batch (TASK-089)", SCHEMA_V23),
    (24, "text-AI provider connections and their models (TASK-091)", SCHEMA_V24),
]
LATEST_VERSION = MIGRATIONS[-1][0]


def utcnow() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def jdump(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, sort_keys=True, default=str)


def jload(v: str | None, default: Any = None) -> Any:
    if v in (None, ""):
        return default
    try:
        return json.loads(v)
    except (TypeError, json.JSONDecodeError):
        return default


def row_dict(r: sqlite3.Row | None) -> dict | None:
    return dict(r) if r is not None else None


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._local = threading.local()

    # ------------------------------------------------------------ connect
    def _new_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=30, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    @property
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = self._new_conn()
            self._local.conn = c
        return c

    def close(self) -> None:
        c = getattr(self._local, "conn", None)
        if c is not None:
            c.close()
            self._local.conn = None

    @contextlib.contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """Short write transaction (BEGIN IMMEDIATE) with retry on lock contention."""
        c = self.conn
        if c.in_transaction:  # nested: join outer transaction
            yield c
            return
        for attempt in range(20):
            try:
                c.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as e:
                if "locked" in str(e).lower() and attempt < 19:
                    time.sleep(0.1 * (attempt + 1))
                    continue
                raise
        try:
            yield c
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise

    # -------------------------------------------------------------- query
    def one(self, sql: str, params: Iterable = ()) -> dict | None:
        return row_dict(self.conn.execute(sql, tuple(params)).fetchone())

    def all(self, sql: str, params: Iterable = ()) -> list[dict]:
        return [dict(r) for r in self.conn.execute(sql, tuple(params)).fetchall()]

    def iter(self, sql: str, params: Iterable = (), batch: int = 2000) -> Iterator[dict]:
        cur = self._new_conn().execute(sql, tuple(params))
        try:
            while True:
                rows = cur.fetchmany(batch)
                if not rows:
                    break
                for r in rows:
                    yield dict(r)
        finally:
            cur.connection.close()

    def scalar(self, sql: str, params: Iterable = ()) -> Any:
        r = self.conn.execute(sql, tuple(params)).fetchone()
        return r[0] if r else None

    def execute(self, sql: str, params: Iterable = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, tuple(params))

    def insert(self, table: str, values: dict, *, or_replace: bool = False) -> None:
        cols = ",".join(values)
        qs = ",".join("?" for _ in values)
        verb = "INSERT OR REPLACE" if or_replace else "INSERT"
        self.conn.execute(f"{verb} INTO {table}({cols}) VALUES({qs})", tuple(values.values()))

    def insert_many(self, table: str, rows: list[dict]) -> None:
        if not rows:
            return
        cols = list(rows[0])
        qs = ",".join("?" for _ in cols)
        self.conn.executemany(f"INSERT INTO {table}({','.join(cols)}) VALUES({qs})",
                              [tuple(r[c] for c in cols) for r in rows])

    def update(self, table: str, where: dict, values: dict) -> int:
        sets = ",".join(f"{k}=?" for k in values)
        w = " AND ".join(f"{k}=?" for k in where)
        cur = self.conn.execute(f"UPDATE {table} SET {sets} WHERE {w}", (*values.values(), *where.values()))
        return cur.rowcount

    # ----------------------------------------------------------- state kv
    def get_state(self, key: str, default: Any = None) -> Any:
        r = self.one("SELECT value FROM app_state WHERE key=?", (key,))
        return jload(r["value"], default) if r else default

    def set_state(self, key: str, value: Any) -> None:
        self.execute("INSERT INTO app_state(key,value,updated_at) VALUES(?,?,?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                     (key, jdump(value), utcnow()))

    # ---------------------------------------------------------- migrations
    def current_version(self) -> int:
        self.conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, name TEXT, applied_at TEXT)")
        return int(self.scalar("SELECT IFNULL(MAX(version),0) FROM schema_migrations") or 0)

    def migrate(self, backups_dir: Path | None = None) -> list[int]:
        current = self.current_version()
        pending = [m for m in MIGRATIONS if m[0] > current]
        if not pending:
            return []
        if current > 0 and backups_dir is not None:  # upgrade: back up first (§11)
            online_backup(self, Path(backups_dir) / f"pre_migrate_v{current}_{int(time.time())}.db")
        applied = []
        for version, name, sql in pending:
            c = self.conn
            try:
                c.execute("BEGIN IMMEDIATE")
                if callable(sql):  # a step that needs Python (e.g. v22's in-place CHECK change)
                    sql(c)
                else:
                    for stmt in _split_sql(sql):
                        c.execute(stmt)
                c.execute("INSERT INTO schema_migrations(version,name,applied_at) VALUES(?,?,?)",
                          (version, name, utcnow()))
                c.execute("COMMIT")
                applied.append(version)
            except Exception:
                c.execute("ROLLBACK")
                raise
        return applied


def _split_sql(sql: str) -> list[str]:
    """Split a schema script into statements, keeping trigger bodies intact."""
    out, buf, in_trigger = [], [], False
    for line in sql.splitlines():
        s = line.strip()
        if not s:
            continue
        buf.append(line)
        up = s.upper()
        if up.startswith("CREATE TRIGGER"):
            in_trigger = True
        if in_trigger:
            if up == "END;":
                out.append("\n".join(buf))
                buf, in_trigger = [], False
        elif s.endswith(";"):
            out.append("\n".join(buf))
            buf = []
    if buf:
        out.append("\n".join(buf))
    return out


def online_backup(db: Database, dest: Path) -> Path:
    """Consistent backup via the SQLite online backup API (includes WAL content)."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    if tmp.exists():
        tmp.unlink()
    src = db._new_conn()
    dst = sqlite3.connect(str(tmp))
    try:
        src.backup(dst)
        ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
        if ok != "ok":
            raise RuntimeError(f"backup integrity check failed: {ok}")
    finally:
        dst.close()
        src.close()
    tmp.replace(dest)
    return dest


def restore_backup(backup: Path, db_path: Path) -> None:
    """Restore a backup file into db_path (service must be stopped). Validates first."""
    backup = Path(backup)
    chk = sqlite3.connect(str(backup))
    try:
        if chk.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("backup failed integrity check")
    finally:
        chk.close()
    src = sqlite3.connect(str(backup))
    dst = sqlite3.connect(str(db_path))
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()
