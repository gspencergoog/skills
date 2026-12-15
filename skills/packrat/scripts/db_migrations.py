"""Versioned schema migrations and reader-view maintenance for the packrat database.

`apply_migrations()` brings a database to `LATEST_SCHEMA_VERSION`, running each
pending migration in its own `BEGIN IMMEDIATE` transaction, and then recreates
the reader views from `views.sql` only when a migration ran or the file's
SHA-256 changed. An up-to-date database is opened without any DDL, so
short-lived CLI calls take no write lock and don't invalidate prepared
statements held by read-only readers.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path

try:
    from .db_schema import BACKFILL_COLUMN_DECLS, SCHEMA_SQL
    from .models import (
        REPO_MODE_ITEMS,
        iso_at,
        parse_item_key,
        quantize_u8_vector,
        unpack_f32_vector,
    )
except ImportError:
    from db_schema import BACKFILL_COLUMN_DECLS, SCHEMA_SQL  # type: ignore[no-redef]
    from models import (  # type: ignore[no-redef]
        REPO_MODE_ITEMS,
        iso_at,
        parse_item_key,
        quantize_u8_vector,
        unpack_f32_vector,
    )

VIEWS_SQL_PATH = Path(__file__).resolve().parent / "views.sql"
_VIEWS_VERSION_RE = re.compile(r"^\s*--\s*packrat-views-version:\s*([0-9]+)\s*$")
_VIEWS_FILE_CACHE: dict[Path, tuple[int, int, int, str]] = {}

CONNECTION_PRAGMAS = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;
PRAGMA journal_size_limit = 67108864;
PRAGMA temp_store = MEMORY;
PRAGMA cache_size = -16000;
"""

LIVE_GITHUB_SQL = """
CREATE TABLE IF NOT EXISTS pr_rollup (
  repo_id INTEGER NOT NULL REFERENCES repos(repo_id) ON DELETE CASCADE,
  pr_number INTEGER NOT NULL,
  head_oid TEXT NOT NULL,
  state TEXT,
  total INTEGER,
  checks_etag TEXT,
  status_etag TEXT,
  fetched_at TEXT NOT NULL,
  PRIMARY KEY (repo_id, pr_number)
);
CREATE TABLE IF NOT EXISTS check_runs (
  repo_id INTEGER NOT NULL REFERENCES repos(repo_id) ON DELETE CASCADE,
  pr_number INTEGER NOT NULL,
  head_oid TEXT NOT NULL,
  name TEXT NOT NULL,
  kind TEXT NOT NULL,
  status TEXT,
  conclusion TEXT,
  details_url TEXT,
  started_at TEXT,
  completed_at TEXT,
  is_required INTEGER,
  workflow_run_id INTEGER,
  PRIMARY KEY (repo_id, pr_number, head_oid, kind, name)
);
CREATE TABLE IF NOT EXISTS review_requests (
  repo_id INTEGER NOT NULL REFERENCES repos(repo_id) ON DELETE CASCADE,
  pr_number INTEGER NOT NULL,
  reviewer TEXT NOT NULL,
  reviewer_kind TEXT NOT NULL,
  PRIMARY KEY (repo_id, pr_number, reviewer)
);
CREATE TABLE IF NOT EXISTS latest_opinionated_reviews (
  repo_id INTEGER NOT NULL REFERENCES repos(repo_id) ON DELETE CASCADE,
  pr_number INTEGER NOT NULL,
  author TEXT NOT NULL,
  author_type TEXT,
  state TEXT NOT NULL,
  submitted_at TEXT,
  PRIMARY KEY (repo_id, pr_number, author)
);
CREATE TABLE IF NOT EXISTS thread_activity (
  thread_id TEXT PRIMARY KEY,
  repo_id INTEGER NOT NULL REFERENCES repos(repo_id) ON DELETE CASCADE,
  pr_number INTEGER NOT NULL,
  is_resolved INTEGER,
  is_outdated INTEGER,
  last_author TEXT,
  last_author_type TEXT,
  last_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_thread_activity_pr ON thread_activity(repo_id, pr_number);
CREATE TABLE IF NOT EXISTS notifications (
  thread_id TEXT PRIMARY KEY,
  reason TEXT,
  subject_type TEXT,
  item_key TEXT,
  updated_at TEXT,
  unread INTEGER,
  seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS viewer_sets (
  set_name TEXT NOT NULL,
  item_key TEXT NOT NULL,
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  PRIMARY KEY (set_name, item_key)
);
CREATE TABLE IF NOT EXISTS watches (
  consumer TEXT NOT NULL,
  consumer_id TEXT NOT NULL,
  item_key TEXT NOT NULL,
  freshness_s INTEGER NOT NULL,
  lease_expires_at TEXT NOT NULL,
  PRIMARY KEY (consumer, consumer_id, item_key)
);
CREATE INDEX IF NOT EXISTS idx_watches_expiry ON watches(lease_expires_at);
CREATE TABLE IF NOT EXISTS refresh_requests (
  item_key TEXT PRIMARY KEY,
  requested_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS changes (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  item_key TEXT NOT NULL,
  kind TEXT NOT NULL,
  fields TEXT NOT NULL,
  at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS api_calls (
  at TEXT NOT NULL,
  worker TEXT NOT NULL,
  resource TEXT NOT NULL,
  cost INTEGER,
  remaining INTEGER,
  reset_at INTEGER,
  status INTEGER
);
CREATE INDEX IF NOT EXISTS idx_api_calls_at ON api_calls(at);
CREATE TABLE IF NOT EXISTS service_heartbeat (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  pid INTEGER,
  started_at TEXT,
  beat_at TEXT,
  version TEXT
);
CREATE TABLE IF NOT EXISTS service_state (
  key TEXT PRIMARY KEY,
  value TEXT,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS views_meta (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  views_sha256 TEXT NOT NULL
);
"""

LIVE_GITHUB_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("repos", "mode", "TEXT NOT NULL DEFAULT 'mirror'"),
    ("pull_requests", "merge_state_status", "TEXT"),
    ("pull_requests", "auto_merge_enabled_at", "TEXT"),
    ("pull_requests", "head_committed_date", "TEXT"),
    ("pull_requests", "head_repo_owner", "TEXT"),
    ("pull_requests", "is_cross_repository", "INTEGER"),
    ("pull_requests", "author_type", "TEXT"),
    ("pull_requests", "live_fetched_at", "TEXT"),
    ("reviews", "author_type", "TEXT"),
    ("comments", "author_type", "TEXT"),
)
"""Columns added by migration 2. `pull_requests.node_id` already exists in the baseline."""

REFETCH_OPEN_PRS_KEY_PREFIX = "refetch_open_prs:"
"""`service_state` key prefix (plus repo_id) marking a pending one-time open-PR refetch."""


class SchemaTooNewError(RuntimeError):
    """Raised when a database was migrated by a newer packrat than this one."""


def _iter_statements(sql: str) -> Iterator[str]:
    """Splits a SQL script into complete statements."""
    buf: list[str] = []
    for line in sql.splitlines(keepends=True):
        buf.append(line)
        candidate = "".join(buf)
        if sqlite3.complete_statement(candidate):
            if candidate.strip():
                yield candidate
            buf = []
    tail = "".join(buf).strip()
    if tail and not all(
        ln.strip().startswith("--") for ln in tail.splitlines() if ln.strip()
    ):
        yield tail


def _execute_script(conn: sqlite3.Connection, sql: str) -> None:
    """Executes every statement in `sql` inside the caller's open transaction."""
    for stmt in _iter_statements(sql):
        conn.execute(stmt)


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """Returns the column names of `table`."""
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}


def _add_missing_columns(
    conn: sqlite3.Connection, columns: tuple[tuple[str, str, str], ...]
) -> None:
    """Adds each `(table, column, decl)` that the table doesn't have yet."""
    for table, column, decl in columns:
        if column not in _table_columns(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def migrate_0001_baseline(conn: sqlite3.Connection) -> None:
    """Creates the pre-migration schema and adds backfill columns old databases lack."""
    _execute_script(conn, SCHEMA_SQL)
    _add_missing_columns(conn, BACKFILL_COLUMN_DECLS)


def migrate_0002_live_github(conn: sqlite3.Connection) -> None:
    """Adds live GitHub tables and columns, and queues the open-PR fork-field refetch."""
    _add_missing_columns(conn, LIVE_GITHUB_COLUMNS)
    _execute_script(conn, LIVE_GITHUB_SQL)
    conn.execute(
        """
        INSERT OR REPLACE INTO service_state (key, value, updated_at)
        SELECT ? || repo_id, '1', strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
        FROM repos WHERE mode = 'mirror'
        """,
        (REFETCH_OPEN_PRS_KEY_PREFIX,),
    )


CHECK_RUNS_V3_SQL = """
CREATE TABLE check_runs_v3 (
  repo_id INTEGER NOT NULL REFERENCES repos(repo_id) ON DELETE CASCADE,
  pr_number INTEGER NOT NULL,
  head_oid TEXT NOT NULL,
  run_key TEXT NOT NULL,
  name TEXT NOT NULL,
  kind TEXT NOT NULL,
  status TEXT,
  conclusion TEXT,
  details_url TEXT,
  started_at TEXT,
  completed_at TEXT,
  is_required INTEGER,
  workflow_run_id INTEGER,
  PRIMARY KEY (repo_id, pr_number, head_oid, run_key)
);
INSERT INTO check_runs_v3 (
  repo_id, pr_number, head_oid, run_key, name, kind, status, conclusion, details_url,
  started_at, completed_at, is_required, workflow_run_id
)
SELECT repo_id, pr_number, head_oid, kind || ':' || name, name, kind, status, conclusion,
  details_url, started_at, completed_at, is_required, workflow_run_id
FROM check_runs;
DROP VIEW IF EXISTS v_pr_checks;
DROP TABLE check_runs;
ALTER TABLE check_runs_v3 RENAME TO check_runs;
"""


def migrate_0003_check_run_keys(conn: sqlite3.Connection) -> None:
    """Re-keys `check_runs` by `run_key` so same-named check runs are all kept.

    Version 2 keyed rows by `(head_oid, kind, name)`, so re-runs or the same
    job name in two workflows collapsed into one row and a failing duplicate
    could hide behind a passing one. Existing rows get `run_key = kind:name`;
    the hot worker writes `CheckRun:<databaseId>` from then on. The reader view
    is dropped here and recreated from views.sql after the migration.
    """
    _execute_script(conn, CHECK_RUNS_V3_SQL)


READER_INDEXES_SQL = """
CREATE INDEX IF NOT EXISTS idx_prs_live ON pull_requests(repo_id, number)
  WHERE live_fetched_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_changes_at ON changes(at);
"""


def migrate_0004_reader_indexes(conn: sqlite3.Connection) -> None:
    """Indexes live PRs (for `v_pr_live`) and `changes.at` (for `prune()`)."""
    _execute_script(conn, READER_INDEXES_SQL)


CHUNK_EMBEDDINGS_V5_DDL = """
CREATE TABLE chunk_embeddings_v5 (
  chunk_id TEXT PRIMARY KEY REFERENCES chunks(chunk_id) ON DELETE CASCADE,
  model_id TEXT NOT NULL,
  dim INTEGER NOT NULL DEFAULT 384,
  scale REAL NOT NULL DEFAULT 1.0,
  vector_u8 BLOB NOT NULL,
  content_sha256 TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
"""


def _quantize_legacy_f32_row(
    row: sqlite3.Row | tuple[object, ...],
) -> tuple[str, str, int, float, bytes, str, str] | None:
    """Converts one legacy vector_f32 row into a quantized v5 tuple, or None if corrupt."""
    try:
        vec = unpack_f32_vector(bytes(row[3]))  # type: ignore[arg-type]
        u8_blob, scale = quantize_u8_vector(vec)
    except (ValueError, TypeError):
        return None
    return (
        str(row[0]),
        str(row[1]),
        int(row[2]),  # type: ignore[arg-type]
        scale,
        u8_blob,
        str(row[4]),
        str(row[5]),
    )


def _copy_legacy_f32_batches(conn: sqlite3.Connection) -> None:
    """Converts legacy vector_f32 rows into chunk_embeddings_v5 in 2,000-row batches."""
    cursor = conn.execute(
        """
        SELECT chunk_id, model_id, dim, vector_f32, content_sha256, updated_at
        FROM chunk_embeddings
        ORDER BY rowid ASC
        """
    )
    while True:
        batch = cursor.fetchmany(2000)
        if not batch:
            break
        converted = [
            item for row in batch if (item := _quantize_legacy_f32_row(row)) is not None
        ]
        if converted:
            conn.executemany(
                """
                INSERT INTO chunk_embeddings_v5 (
                  chunk_id, model_id, dim, scale, vector_u8, content_sha256, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                converted,
            )


def migrate_0005_quantized_embeddings(conn: sqlite3.Connection) -> None:
    """Rebuilds `chunk_embeddings` with per-vector scaled offset `uint8` blobs (`388 B/row`).

    Converts existing `vector_f32` rows in place in batches of 2,000 and drops
    `vector_f32` and `vector_json`. Fresh databases created with the v5
    `SCHEMA_SQL` already have `vector_u8` and `scale`, so they return early.
    """
    cols = _table_columns(conn, "chunk_embeddings")
    if "vector_u8" in cols and "vector_f32" not in cols:
        return
    conn.execute("DROP TABLE IF EXISTS chunk_embeddings_v5")
    conn.execute(CHUNK_EMBEDDINGS_V5_DDL)
    if "vector_f32" in cols:
        _copy_legacy_f32_batches(conn)
    conn.execute("DROP TABLE chunk_embeddings")
    conn.execute("ALTER TABLE chunk_embeddings_v5 RENAME TO chunk_embeddings")
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'service_state'"
    ).fetchone():
        conn.execute(
            """
            INSERT INTO service_state (key, value, updated_at)
            VALUES ('vector_cache_seq', '1', '')
            ON CONFLICT(key) DO UPDATE SET
              value = CAST(CAST(service_state.value AS INTEGER) + 1 AS TEXT)
            """
        )


REPO_ALIASES_SQL = """
CREATE TABLE IF NOT EXISTS repo_aliases (
  alias_full_name TEXT PRIMARY KEY COLLATE NOCASE,
  repo_id INTEGER NOT NULL REFERENCES repos(repo_id) ON DELETE CASCADE,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_repo_aliases_repo_id ON repo_aliases(repo_id);
"""


def migrate_0006_repo_aliases(conn: sqlite3.Connection) -> None:
    """Adds `repo_aliases` for repository rename and redirect resolution."""
    _execute_script(conn, REPO_ALIASES_SQL)


TIMELINE_SQL = """
CREATE TABLE IF NOT EXISTS timeline_events (
  event_id TEXT PRIMARY KEY,
  repo_id INTEGER NOT NULL REFERENCES repos(repo_id) ON DELETE CASCADE,
  item_kind TEXT NOT NULL,
  item_number INTEGER NOT NULL,
  event_type TEXT NOT NULL,
  created_at TEXT NOT NULL,
  actor TEXT,
  actor_type TEXT,
  subject TEXT,
  subject_type TEXT,
  payload_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_timeline_item
  ON timeline_events(repo_id, item_kind, item_number, created_at);
CREATE INDEX IF NOT EXISTS idx_timeline_type ON timeline_events(repo_id, event_type, created_at);
CREATE INDEX IF NOT EXISTS idx_timeline_subject ON timeline_events(subject);
CREATE TABLE IF NOT EXISTS timeline_dirty (
  repo_id INTEGER NOT NULL REFERENCES repos(repo_id) ON DELETE CASCADE,
  item_number INTEGER NOT NULL,
  reason TEXT NOT NULL,
  queued_at TEXT NOT NULL,
  PRIMARY KEY (repo_id, item_number)
);
CREATE INDEX IF NOT EXISTS idx_prs_timeline_pending ON pull_requests(repo_id)
  WHERE timeline_synced_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_issues_timeline_pending ON issues(repo_id)
  WHERE timeline_synced_at IS NULL;
"""

TIMELINE_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("pull_requests", "timeline_synced_at", "TEXT"),
    ("pull_requests", "xref_synced_at", "TEXT"),
    ("issues", "timeline_synced_at", "TEXT"),
    ("issues", "xref_synced_at", "TEXT"),
)
"""Per-item timeline progress columns added by migration 7."""


def migrate_0007_timeline_events(conn: sqlite3.Connection) -> None:
    """Adds `timeline_events`, the `timeline_dirty` queue, and per-item timeline progress.

    `timeline_synced_at IS NULL` means an item's timeline has never been
    fetched, so the partial indexes keep backfill candidate scans cheap.
    """
    _add_missing_columns(conn, TIMELINE_COLUMNS)
    _execute_script(conn, TIMELINE_SQL)


LATEST_REVIEWS_SQL = """
CREATE TABLE IF NOT EXISTS latest_reviews (
  repo_id INTEGER NOT NULL REFERENCES repos(repo_id) ON DELETE CASCADE,
  pr_number INTEGER NOT NULL,
  author TEXT NOT NULL,
  author_type TEXT,
  state TEXT NOT NULL,
  submitted_at TEXT,
  commit_oid TEXT,
  PRIMARY KEY (repo_id, pr_number, author)
);
"""


def migrate_0008_latest_reviews(conn: sqlite3.Connection) -> None:
    """Adds `latest_reviews` storing the latest non-pending review per author and commit OID."""
    _execute_script(conn, LATEST_REVIEWS_SQL)
    conn.execute(
        """
        INSERT OR IGNORE INTO latest_reviews (
          repo_id, pr_number, author, author_type, state, submitted_at, commit_oid
        )
        SELECT repo_id, pr_number, author, author_type, state, submitted_at, NULL
        FROM latest_opinionated_reviews
        """
    )


REVIEW_TURN_SIGNALS_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("thread_activity", "participants_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("review_requests", "requested_at", "TEXT"),
)
"""Columns added by migration 9 for thread participants and review request timestamps."""


def migrate_0009_review_turn_signals(conn: sqlite3.Connection) -> None:
    """Adds `thread_activity.participants_json` and `review_requests.requested_at`."""
    _add_missing_columns(conn, REVIEW_TURN_SIGNALS_COLUMNS)


def migrate_0010_fts_rowid_and_file_index(conn: sqlite3.Connection) -> None:
    """Indexes `chunks(repo_id, file_path)` and aligns `chunks_fts.rowid` with `chunks.rowid`."""
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_chunks_repo_file ON chunks(repo_id, file_path)"
    )
    mismatch = conn.execute(
        """
        SELECT 1
        WHERE (SELECT COUNT(*) FROM chunks) <> (SELECT COUNT(*) FROM chunks_fts)
           OR EXISTS (
             SELECT 1 FROM chunks c
             LEFT JOIN chunks_fts f ON f.rowid = c.rowid
             WHERE f.chunk_id IS NULL OR f.chunk_id <> c.chunk_id
           )
        """
    ).fetchone()
    if mismatch is not None:
        conn.execute("DELETE FROM chunks_fts")
        conn.execute(
            """
            INSERT INTO chunks_fts (rowid, chunk_id, source_kind, source_ref, title, text)
            SELECT rowid, chunk_id, source_kind, source_ref, title, text
            FROM chunks
            """
        )


def migrate_0011_external_content_chunks_fts(conn: sqlite3.Connection) -> None:
    """Converts `chunks_fts` into an external-content FTS5 table backed by `chunks`."""
    has_content_shadow = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'chunks_fts_content'"
    ).fetchone()
    if has_content_shadow is not None:
        conn.execute("DROP TABLE IF EXISTS chunks_fts")
        conn.execute(
            """
            CREATE VIRTUAL TABLE chunks_fts USING fts5(
              chunk_id UNINDEXED,
              source_kind UNINDEXED,
              source_ref UNINDEXED,
              title,
              text,
              content='chunks',
              content_rowid='rowid',
              tokenize='porter unicode61'
            )
            """
        )
        conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")


V12_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("repos", "commits_backfill_cursor", "TEXT"),
    ("repos", "commits_backfill_done_at", "TEXT"),
    ("code_symbols", "blob_oid", "TEXT"),
    ("doc_sections", "blob_oid", "TEXT"),
    ("review_threads", "participants_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("service_heartbeat", "last_ok_at", "TEXT"),
    ("service_heartbeat", "consecutive_failed_ticks", "INTEGER NOT NULL DEFAULT 0"),
    ("views_meta", "views_version", "INTEGER NOT NULL DEFAULT 1"),
)

V12_INDEXES_AND_TABLES_SQL = """
CREATE INDEX IF NOT EXISTS idx_prs_node_id ON pull_requests(node_id) WHERE node_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_issues_node_id ON issues(node_id) WHERE node_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS indexed_files (
  repo_id INTEGER NOT NULL REFERENCES repos(repo_id) ON DELETE CASCADE,
  file_path TEXT NOT NULL,
  blob_oid TEXT NOT NULL,
  sha TEXT NOT NULL,
  PRIMARY KEY (repo_id, file_path)
);
"""


def _login_from_comment_entry(entry: object) -> str | None:
    """Extracts a trimmed author login from one serialized review-thread comment object."""
    if not isinstance(entry, dict):
        return None
    author = entry.get("author")
    login = author.get("login") if isinstance(author, dict) else author
    if isinstance(login, str) and login.strip():
        return login.strip()
    return None


def _parse_comment_entries(comments_json: object) -> list[object]:
    """Parses `comments_json` as a JSON list, returning `[]` on invalid or empty input."""
    if not isinstance(comments_json, str) or not comments_json.strip():
        return []
    try:
        parsed = json.loads(comments_json)
    except json.JSONDecodeError:
        return []
    return parsed if isinstance(parsed, list) else []


def _extract_thread_participants(reviewer: object, comments_json: object) -> str:
    """Extracts a sorted JSON login list from a review thread's reviewer and comments_json."""
    logins: set[str] = set()
    if isinstance(reviewer, str) and reviewer.strip():
        logins.add(reviewer.strip())
    for entry in _parse_comment_entries(comments_json):
        login = _login_from_comment_entry(entry)
        if login is not None:
            logins.add(login)
    return json.dumps(sorted(logins))


def _backfill_review_thread_participants(
    conn: sqlite3.Connection, repo_id: int | None = None
) -> None:
    """Populates `review_threads.participants_json` for pre-v12 rows (optionally one repo)."""
    scope_sql, scope_params = _repo_scope("", repo_id)
    rows = conn.execute(
        f"""
        SELECT thread_id, reviewer, comments_json FROM review_threads
        WHERE participants_json = '[]'
          AND ((reviewer IS NOT NULL AND reviewer <> '') OR comments_json <> '[]')
          {scope_sql}
        """,
        scope_params,
    ).fetchall()
    if not rows:
        return
    updates = [(_extract_thread_participants(r[1], r[2]), str(r[0])) for r in rows]
    conn.executemany(
        "UPDATE review_threads SET participants_json = ? WHERE thread_id = ?",
        updates,
    )


def _repo_scope(prefix: str, repo_id: int | None) -> tuple[str, tuple[int, ...]]:
    """Returns an `AND <prefix>repo_id = ?` clause and params, or an empty pair."""
    if repo_id is None:
        return "", ()
    return f" AND {prefix}repo_id = ?", (int(repo_id),)


def apply_v12_repo_fixups(conn: sqlite3.Connection, repo_id: int | None = None) -> None:
    """Applies Migration 12's idempotent row rewrites, optionally scoped to one repository.

    Normalizes `commits.committed_at` and commit `chunks.updated_at` to UTC
    `Z` form, backfills `review_threads.participants_json`, and deletes
    `check_runs` whose `head_oid` no longer matches the PR's `head_sha`.
    `packrat import` runs this on rows copied from pre-v12 sources.
    """
    utc_glob = (
        "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z"
    )
    scope_sql, scope_params = _repo_scope("", repo_id)
    conn.execute(
        f"""
        UPDATE commits
        SET committed_at = COALESCE(strftime('%Y-%m-%dT%H:%M:%SZ', committed_at), committed_at)
        WHERE committed_at NOT GLOB '{utc_glob}'{scope_sql}
        """,
        scope_params,
    )
    conn.execute(
        f"""
        UPDATE chunks
        SET updated_at = COALESCE(strftime('%Y-%m-%dT%H:%M:%SZ', updated_at), updated_at)
        WHERE source_kind = 'commit' AND updated_at <> '' AND updated_at NOT GLOB '{utc_glob}'
          {scope_sql}
        """,
        scope_params,
    )
    _backfill_review_thread_participants(conn, repo_id)
    check_scope_sql, check_scope_params = _repo_scope("check_runs.", repo_id)
    conn.execute(
        f"""
        DELETE FROM check_runs
        WHERE EXISTS (
          SELECT 1 FROM pull_requests p
          WHERE p.repo_id = check_runs.repo_id
            AND p.number = check_runs.pr_number
            AND p.head_sha IS NOT NULL
            AND p.head_sha <> check_runs.head_oid
        ){check_scope_sql}
        """,
        check_scope_params,
    )


def migrate_0012_utc_indexes_and_health(conn: sqlite3.Connection) -> None:
    """Normalizes UTC commit dates, adds node_id indexes, indexed_files, and health columns."""
    _add_missing_columns(conn, V12_COLUMNS)
    _execute_script(conn, V12_INDEXES_AND_TABLES_SQL)
    apply_v12_repo_fixups(conn)


V13_TABLES_DDL = """
DROP TABLE IF EXISTS watches_v13;
CREATE TABLE watches_v13 (
  consumer TEXT NOT NULL,
  consumer_id TEXT NOT NULL,
  repo_id INTEGER NOT NULL REFERENCES repos(repo_id) ON DELETE CASCADE,
  item_number INTEGER NOT NULL,
  freshness_s INTEGER NOT NULL,
  lease_expires_at TEXT NOT NULL,
  PRIMARY KEY (consumer, consumer_id, repo_id, item_number)
);
DROP TABLE IF EXISTS viewer_sets_v13;
CREATE TABLE viewer_sets_v13 (
  set_name TEXT NOT NULL,
  repo_id INTEGER NOT NULL REFERENCES repos(repo_id) ON DELETE CASCADE,
  item_number INTEGER NOT NULL,
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  PRIMARY KEY (set_name, repo_id, item_number)
);
DROP TABLE IF EXISTS refresh_requests_v13;
CREATE TABLE refresh_requests_v13 (
  repo_id INTEGER NOT NULL REFERENCES repos(repo_id) ON DELETE CASCADE,
  item_number INTEGER NOT NULL,
  requested_at TEXT NOT NULL,
  PRIMARY KEY (repo_id, item_number)
);
"""


def _resolve_migration_repo_id(
    conn: sqlite3.Connection,
    owner: str,
    name: str,
    cache: dict[str, int],
    now_iso: str,
) -> int:
    """Resolves or inserts an `items`-mode repository during Migration 13."""
    full_name = f"{owner}/{name}"
    key = full_name.lower()
    cached = cache.get(key)
    if cached is not None:
        return cached
    alias_row = conn.execute(
        """
        SELECT r.repo_id FROM repo_aliases a
        JOIN repos r ON r.repo_id = a.repo_id
        WHERE a.alias_full_name = ?
        """,
        (full_name,),
    ).fetchone()
    if alias_row is not None:
        repo_id = int(alias_row[0])
        cache[key] = repo_id
        return repo_id
    repo_row = conn.execute(
        "SELECT repo_id FROM repos WHERE lower(full_name) = lower(?)",
        (full_name,),
    ).fetchone()
    if repo_row is not None:
        repo_id = int(repo_row[0])
        cache[key] = repo_id
        return repo_id
    cur = conn.execute(
        """
        INSERT INTO repos (owner, name, full_name, created_at, updated_at, mode)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (owner, name, full_name, now_iso, now_iso, REPO_MODE_ITEMS),
    )
    repo_id = int(cur.lastrowid or 0)
    cache[key] = repo_id
    return repo_id


def _parse_migration_item_key(
    conn: sqlite3.Connection,
    raw_key: object,
    cache: dict[str, int],
    now_iso: str,
) -> tuple[int, int] | None:
    """Maps an `owner/name#number` key to `(repo_id, item_number)`, or None if malformed."""
    if not isinstance(raw_key, str):
        return None
    try:
        owner, name, number = parse_item_key(raw_key)
    except ValueError:
        return None
    return _resolve_migration_repo_id(conn, owner, name, cache, now_iso), number


def migrate_0013_normalize_live_state_keys(conn: sqlite3.Connection) -> None:
    """Normalizes `watches`, `viewer_sets`, and `refresh_requests` to `(repo_id, item_number)`."""
    if "repo_id" in _table_columns(conn, "watches"):
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_watches_expiry ON watches(lease_expires_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_watches_repo_item ON watches(repo_id, item_number)"
        )
        return
    now_iso = iso_at()
    cache: dict[str, int] = {}
    watch_rows = conn.execute(
        "SELECT consumer, consumer_id, item_key, freshness_s, lease_expires_at FROM watches"
    ).fetchall()
    viewer_rows = conn.execute(
        "SELECT set_name, item_key, first_seen_at, last_seen_at FROM viewer_sets"
    ).fetchall()
    refresh_rows = conn.execute(
        "SELECT item_key, requested_at FROM refresh_requests"
    ).fetchall()

    _execute_script(conn, V13_TABLES_DDL)
    for row in watch_rows:
        parsed = _parse_migration_item_key(conn, row[2], cache, now_iso)
        if parsed is not None:
            conn.execute(
                """
                INSERT INTO watches_v13 (
                  consumer, consumer_id, repo_id, item_number, freshness_s, lease_expires_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(consumer, consumer_id, repo_id, item_number) DO UPDATE SET
                  freshness_s = MIN(watches_v13.freshness_s, excluded.freshness_s),
                  lease_expires_at = MAX(watches_v13.lease_expires_at, excluded.lease_expires_at)
                """,
                (
                    str(row[0]),
                    str(row[1]),
                    parsed[0],
                    parsed[1],
                    int(row[3]),
                    str(row[4]),
                ),
            )
    for row in viewer_rows:
        parsed = _parse_migration_item_key(conn, row[1], cache, now_iso)
        if parsed is not None:
            conn.execute(
                """
                INSERT INTO viewer_sets_v13 (
                  set_name, repo_id, item_number, first_seen_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(set_name, repo_id, item_number) DO UPDATE SET
                  first_seen_at = MIN(viewer_sets_v13.first_seen_at, excluded.first_seen_at),
                  last_seen_at = MAX(viewer_sets_v13.last_seen_at, excluded.last_seen_at)
                """,
                (str(row[0]), parsed[0], parsed[1], str(row[2]), str(row[3])),
            )
    for row in refresh_rows:
        parsed = _parse_migration_item_key(conn, row[0], cache, now_iso)
        if parsed is not None:
            conn.execute(
                """
                INSERT INTO refresh_requests_v13 (repo_id, item_number, requested_at)
                VALUES (?, ?, ?)
                ON CONFLICT(repo_id, item_number) DO UPDATE SET
                  requested_at = MIN(refresh_requests_v13.requested_at, excluded.requested_at)
                """,
                (parsed[0], parsed[1], str(row[1])),
            )

    conn.execute("DROP VIEW IF EXISTS v_watches")
    conn.execute("DROP VIEW IF EXISTS v_viewer_items")
    conn.execute("DROP VIEW IF EXISTS v_service_health")
    conn.execute("DROP TABLE watches")
    conn.execute("ALTER TABLE watches_v13 RENAME TO watches")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_watches_expiry ON watches(lease_expires_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_watches_repo_item ON watches(repo_id, item_number)"
    )
    conn.execute("DROP TABLE viewer_sets")
    conn.execute("ALTER TABLE viewer_sets_v13 RENAME TO viewer_sets")
    conn.execute("DROP TABLE refresh_requests")
    conn.execute("ALTER TABLE refresh_requests_v13 RENAME TO refresh_requests")


V14_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("repos", "parser_fingerprint", "TEXT"),
    ("indexed_files", "parser_id", "TEXT NOT NULL DEFAULT 'regex@1'"),
)

V14_CODE_SYMBOLS_DDL = """
DROP TABLE IF EXISTS code_symbols_v14;
CREATE TABLE code_symbols_v14 (
  repo_id INTEGER NOT NULL REFERENCES repos(repo_id) ON DELETE CASCADE,
  file_path TEXT NOT NULL,
  symbol_name TEXT NOT NULL,
  qualified_name TEXT NOT NULL DEFAULT '',
  parent TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  line_start INTEGER NOT NULL,
  line_end INTEGER NOT NULL,
  signature TEXT NOT NULL,
  docstring TEXT NOT NULL DEFAULT '',
  visibility TEXT NOT NULL DEFAULT '',
  sha TEXT NOT NULL,
  blob_oid TEXT,
  PRIMARY KEY (repo_id, file_path, kind, qualified_name, line_start)
);
"""


def _rewrite_v14_chunk_ids(conn: sqlite3.Connection, repo_id: int | None = None) -> int:
    """Rewrites pre-v14 symbol `chunk_id`s in place on `chunk_embeddings` and `chunks`."""
    conn.execute("PRAGMA defer_foreign_keys = ON")
    conn.execute("DROP TABLE IF EXISTS temp.chunk_id_map")
    conn.execute(
        "CREATE TEMP TABLE chunk_id_map (old_id TEXT PRIMARY KEY, new_id TEXT NOT NULL)"
    )
    scope_sql, scope_params = _repo_scope("cs.", repo_id)
    conn.execute(
        f"""
        INSERT INTO temp.chunk_id_map (old_id, new_id)
        SELECT
          r.full_name || '@symbol:' || cs.file_path || ':' || cs.symbol_name || ':' || cs.line_start AS old_id,
          MIN(
            r.full_name || '@symbol:' || cs.file_path || ':' || cs.kind || ':'
            || cs.qualified_name || ':' || cs.line_start
          ) AS new_id
        FROM code_symbols cs
        JOIN repos r ON r.repo_id = cs.repo_id
        WHERE 1 = 1{scope_sql}
        GROUP BY old_id
        """,
        scope_params,
    )
    emb_cur = conn.execute(
        """
        UPDATE chunk_embeddings
        SET chunk_id = (
          SELECT m.new_id FROM temp.chunk_id_map m WHERE m.old_id = chunk_embeddings.chunk_id
        )
        WHERE chunk_id IN (SELECT old_id FROM temp.chunk_id_map)
        """
    )
    chk_cur = conn.execute(
        """
        UPDATE chunks
        SET chunk_id = (
          SELECT m.new_id FROM temp.chunk_id_map m WHERE m.old_id = chunks.chunk_id
        )
        WHERE chunk_id IN (SELECT old_id FROM temp.chunk_id_map)
        """
    )
    conn.execute("DROP TABLE temp.chunk_id_map")
    return int(emb_cur.rowcount or 0) + int(chk_cur.rowcount or 0)


def apply_v14_symbol_fixups(
    conn: sqlite3.Connection, repo_id: int | None = None
) -> None:
    """Applies Migration 14's idempotent row fixups, optionally scoped to one repository."""
    scope_sql, scope_params = _repo_scope("", repo_id)
    conn.execute(
        f"""
        UPDATE indexed_files
        SET parser_id = 'md-sections@1'
        WHERE (file_path LIKE '%.md' OR file_path LIKE '%.mdx')
          AND parser_id = 'regex@1'{scope_sql}
        """,
        scope_params,
    )
    conn.execute(
        f"""
        UPDATE code_symbols
        SET qualified_name = symbol_name
        WHERE qualified_name = ''{scope_sql}
        """,
        scope_params,
    )
    _rewrite_v14_chunk_ids(conn, repo_id)


def migrate_0014_symbol_parsers(conn: sqlite3.Connection) -> None:
    """Adds v14 parser tracking columns and rebuilds `code_symbols` on `(kind, qualified_name)`."""
    conn.execute("PRAGMA defer_foreign_keys = ON")
    _add_missing_columns(conn, V14_COLUMNS)
    conn.execute(
        """
        UPDATE indexed_files
        SET parser_id = 'md-sections@1'
        WHERE (file_path LIKE '%.md' OR file_path LIKE '%.mdx')
          AND parser_id = 'regex@1'
        """
    )
    if "qualified_name" not in _table_columns(conn, "code_symbols"):
        _execute_script(conn, V14_CODE_SYMBOLS_DDL)
        conn.execute(
            """
            INSERT OR IGNORE INTO code_symbols_v14 (
              repo_id, file_path, symbol_name, qualified_name, parent, kind,
              line_start, line_end, signature, docstring, visibility, sha, blob_oid
            )
            SELECT
              repo_id, file_path, symbol_name, symbol_name, '', kind,
              line_start, line_end, signature, COALESCE(docstring, ''), '', sha,
              blob_oid
            FROM code_symbols
            """
        )
        conn.execute("DROP TABLE code_symbols")
        conn.execute("ALTER TABLE code_symbols_v14 RENAME TO code_symbols")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_code_symbols_name "
            "ON code_symbols(repo_id, symbol_name)"
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_code_symbols_qualified "
        "ON code_symbols(repo_id, qualified_name)"
    )
    conn.execute(
        "UPDATE code_symbols SET qualified_name = symbol_name WHERE qualified_name = ''"
    )
    rewritten = _rewrite_v14_chunk_ids(conn)
    if (
        rewritten
        and conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'service_state'"
        ).fetchone()
    ):
        conn.execute(
            """
            INSERT INTO service_state (key, value, updated_at)
            VALUES ('vector_cache_seq', '1', '')
            ON CONFLICT(key) DO UPDATE SET
              value = CAST(CAST(service_state.value AS INTEGER) + 1 AS TEXT)
            """
        )


V15_COLUMNS: tuple[tuple[str, str, str], ...] = (
    (
        "repos",
        "git_source",
        "TEXT NOT NULL DEFAULT 'none' CHECK (git_source IN ('none', 'path', 'managed'))",
    ),
    ("repos", "git_url", "TEXT"),
)


def migrate_0015_managed_git(conn: sqlite3.Connection) -> None:
    """Adds `git_source` and `git_url` columns and backfills existing repositories."""
    _add_missing_columns(conn, V15_COLUMNS)
    conn.execute(
        """
        UPDATE repos SET git_source = CASE
            WHEN local_path IS NOT NULL THEN 'path'
            WHEN last_indexed_sha IS NOT NULL THEN 'managed'
            ELSE 'none'
        END
        """
    )


V16_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("review_requests", "as_code_owner", "INTEGER"),
)


def migrate_0016_review_request_code_owner(conn: sqlite3.Connection) -> None:
    """Adds `review_requests.as_code_owner` to track CODEOWNERS review requests."""
    _add_missing_columns(conn, V16_COLUMNS)


V17_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("pr_rollup", "pending_workflow_approvals", "INTEGER"),
    ("pr_rollup", "pending_workflow_runs_json", "TEXT"),
)


def migrate_0017_pending_workflow_approvals(conn: sqlite3.Connection) -> None:
    """Adds pending fork workflow-approval count and run metadata columns to `pr_rollup`."""
    _add_missing_columns(conn, V17_COLUMNS)


Migration = Callable[[sqlite3.Connection], None]

def migrate_0018_chunks_repo_chunk_index(conn: sqlite3.Connection) -> None:
    """Adds a covering `(repo_id, chunk_id)` index on `chunks` for fast per-repo counts.

    Additive-only (expand-contract): existing tables and columns stay untouched so
    data remains compatible with prior readers if the index and version row are reverted.
    """
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_chunks_repo_chunk ON chunks(repo_id, chunk_id)"
    )


MIGRATIONS: tuple[tuple[int, Migration], ...] = (
    (1, migrate_0001_baseline),
    (2, migrate_0002_live_github),
    (3, migrate_0003_check_run_keys),
    (4, migrate_0004_reader_indexes),
    (5, migrate_0005_quantized_embeddings),
    (6, migrate_0006_repo_aliases),
    (7, migrate_0007_timeline_events),
    (8, migrate_0008_latest_reviews),
    (9, migrate_0009_review_turn_signals),
    (10, migrate_0010_fts_rowid_and_file_index),
    (11, migrate_0011_external_content_chunks_fts),
    (12, migrate_0012_utc_indexes_and_health),
    (13, migrate_0013_normalize_live_state_keys),
    (14, migrate_0014_symbol_parsers),
    (15, migrate_0015_managed_git),
    (16, migrate_0016_review_request_code_owner),
    (17, migrate_0017_pending_workflow_approvals),
    (18, migrate_0018_chunks_repo_chunk_index),
)

LATEST_SCHEMA_VERSION = MIGRATIONS[-1][0]

MIN_IMPORT_SCHEMA_VERSION = 11
"""Oldest source schema version that `packrat import` accepts."""

RowFixup = Callable[[sqlite3.Connection, int], None]

IMPORT_ROW_FIXUPS: dict[int, RowFixup | None] = {
    12: apply_v12_repo_fixups,
    13: None,
    14: apply_v14_symbol_fixups,
    15: None,
    16: None,
    17: None,
    18: None,
}
"""Per-migration row rewrites that `packrat import` replays on rows copied from older sources.

Every version above `MIN_IMPORT_SCHEMA_VERSION` must have an entry: a callable
that fixes one repository's rows in place, or `None` when the migration only
touched tables that import never copies.
"""


def read_schema_version(conn: sqlite3.Connection) -> int:
    """Returns the applied schema version, or 0 when `schema_version` doesn't exist."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'"
    ).fetchone()
    if exists is None:
        return 0
    row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def _views_file_meta(path: Path = VIEWS_SQL_PATH) -> tuple[int, str]:
    """Returns memoized `(views_version, sha256)` keyed by `(resolved_path, mtime_ns, size)`."""
    resolved = path.resolve()
    st = resolved.stat()
    cached = _VIEWS_FILE_CACHE.get(resolved)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2], cached[3]
    raw = resolved.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    version = 1
    for line in raw.decode("utf-8", errors="replace").splitlines()[:20]:
        match = _VIEWS_VERSION_RE.match(line)
        if match is not None:
            version = int(match.group(1))
            break
    _VIEWS_FILE_CACHE[resolved] = (st.st_mtime_ns, st.st_size, version, digest)
    return version, digest


def read_views_version(path: Path = VIEWS_SQL_PATH) -> int:
    """Returns the monotonic `-- packrat-views-version:` integer declared in `path`."""
    return _views_file_meta(path)[0]


def views_sha256(path: Path = VIEWS_SQL_PATH) -> str:
    """Returns the SHA-256 hex digest of the reader views script."""
    return _views_file_meta(path)[1]


def _stored_views_meta(conn: sqlite3.Connection) -> tuple[str | None, int]:
    """Returns `(views_sha256, views_version)` from `views_meta`, or `(None, 0)` before v2."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'views_meta'"
    ).fetchone()
    if exists is None:
        return None, 0
    if "views_version" in _table_columns(conn, "views_meta"):
        row = conn.execute(
            "SELECT views_sha256, views_version FROM views_meta WHERE id = 1"
        ).fetchone()
        if row is None:
            return None, 0
        return str(row[0]), int(row[1] if row[1] is not None else 1)
    row = conn.execute("SELECT views_sha256 FROM views_meta WHERE id = 1").fetchone()
    return (str(row[0]), 1) if row else (None, 0)


def read_stored_views_version(conn: sqlite3.Connection) -> int:
    """Returns the `views_version` recorded in `views_meta`, or 0 when unset."""
    return _stored_views_meta(conn)[1]


def _run_migration(conn: sqlite3.Connection, version: int, migrate: Migration) -> bool:
    """Runs one migration in its own write transaction unless another process already did.

    Returns:
        True when this call applied the migration.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        if read_schema_version(conn) >= version:
            conn.execute("ROLLBACK")
            return False
        migrate(conn)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_version "
            "(version INTEGER NOT NULL, applied_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO schema_version (version, applied_at) "
            "VALUES (?, strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))",
            (version,),
        )
        conn.execute("COMMIT")
        return True
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def refresh_views(conn: sqlite3.Connection, path: Path = VIEWS_SQL_PATH) -> None:
    """Recreates every reader view from `path` and records its version and hash."""
    version, digest = _views_file_meta(path)
    conn.execute("BEGIN IMMEDIATE")
    try:
        _execute_script(conn, path.read_text(encoding="utf-8"))
        if "views_version" in _table_columns(conn, "views_meta"):
            conn.execute(
                "INSERT OR REPLACE INTO views_meta (id, views_sha256, views_version) "
                "VALUES (1, ?, ?)",
                (digest, version),
            )
        else:
            conn.execute(
                "INSERT OR REPLACE INTO views_meta (id, views_sha256) VALUES (1, ?)",
                (digest,),
            )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def apply_migrations(
    conn: sqlite3.Connection, views_path: Path = VIEWS_SQL_PATH
) -> list[int]:
    """Brings `conn`'s database to `LATEST_SCHEMA_VERSION` and refreshes stale views.

    Args:
        conn: Connection in autocommit-compatible state (no open transaction).
        views_path: Reader views script, overridable for tests.

    Returns:
        The migration versions this call applied (empty when already current).

    Raises:
        SchemaTooNewError: If the database's schema version is newer than
            `LATEST_SCHEMA_VERSION`.
    """
    current = read_schema_version(conn)
    if current > LATEST_SCHEMA_VERSION:
        raise SchemaTooNewError(
            f"packrat database schema version {current} is newer than this packrat supports "
            f"({LATEST_SCHEMA_VERSION}); update packrat (git pull) before opening it."
        )
    applied = [
        version
        for version, migrate in MIGRATIONS
        if version > current and _run_migration(conn, version, migrate)
    ]
    stored_sha, stored_version = _stored_views_meta(conn)
    file_version, file_sha = _views_file_meta(views_path)
    if applied or (stored_sha != file_sha and file_version >= stored_version):
        refresh_views(conn, views_path)
    return applied
