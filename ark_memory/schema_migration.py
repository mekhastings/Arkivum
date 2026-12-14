import sqlite3


def _migrate_v2(cur):
    """user_version 1 -> 2: reflect_queue result/error/attempts + dead letter table."""
    _guarded_add_column(cur, "reflect_queue", "result", "TEXT")
    _guarded_add_column(cur, "reflect_queue", "error", "TEXT")
    _guarded_add_column(cur, "reflect_queue", "attempts", "INTEGER DEFAULT 0")
    cur.execute("""CREATE TABLE IF NOT EXISTS reflect_dead_letter (
        id INTEGER PRIMARY KEY, job_id INTEGER REFERENCES reflect_queue(id),
        error_message TEXT, attempt_count INTEGER, last_attempt_at INTEGER
    )""")
    # Verify columns exist before setting version
    col_check = [row[1] for row in cur.execute("PRAGMA table_info(reflect_queue)").fetchall()]
    if 'result' not in col_check or 'error' not in col_check:
        raise RuntimeError("Migration verification failed -- missing columns")
    # Verify dead_letter table exists
    dl_exists = cur.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reflect_dead_letter'"
    ).fetchone()
    if not dl_exists:
        raise RuntimeError("Migration verification failed -- reflect_dead_letter table missing")


def _guarded_add_column(cur, table: str, column: str, decl: str):
    cols = [row[1] for row in cur.execute(f"PRAGMA table_info({table})").fetchall()]
    if column not in cols:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def _migrate_v3(cur):
    """user_version 2 -> 3: hybrid-recall columns + dedup/ANN bookkeeping tables.

    Additive only (plan Phase 0): hash_sha256 (exact dedup), superseded_by
    (merge supersession), vec BLOB (embedding). `namespace` already exists;
    `id` stays the PK (no memory_id column anywhere). Consolidates the
    unused memory_vec table into memories.vec in the same transaction.
    """
    _guarded_add_column(cur, "memories", "hash_sha256", "TEXT")
    _guarded_add_column(cur, "memories", "superseded_by", "TEXT")
    _guarded_add_column(cur, "memories", "vec", "BLOB")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_memories_hash ON memories(hash_sha256)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_memories_superseded ON memories(superseded_by)")
    # Bookkeeping tables for ANN index consistency and merge suggestions.
    cur.execute("""CREATE TABLE IF NOT EXISTS ann_index_pending (
        id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
        created_at INTEGER NOT NULL
    )""")
    cur.execute("""CREATE TABLE IF NOT EXISTS merge_suggestions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        old_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
        new_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
        namespace TEXT NOT NULL,
        similarity REAL NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','merged','dismissed')),
        created_at INTEGER NOT NULL,
        UNIQUE(old_id, new_id)
    )""")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_merge_sugg_status ON merge_suggestions(status, created_at)")
    # Consolidate memory_vec -> memories.vec (table verified unused; single transaction).
    has_vec_table = cur.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_vec'"
    ).fetchone()
    if has_vec_table:
        cur.execute("""
            UPDATE memories SET vec = (
                SELECT mv.embedding FROM memory_vec mv WHERE mv.id = memories.id
            )
            WHERE vec IS NULL
              AND EXISTS (SELECT 1 FROM memory_vec mv WHERE mv.id = memories.id)
        """)
        cur.execute("DROP TABLE memory_vec")
    # Verify before bumping version.
    col_check = [row[1] for row in cur.execute("PRAGMA table_info(memories)").fetchall()]
    for col in ("hash_sha256", "superseded_by", "vec"):
        if col not in col_check:
            raise RuntimeError(f"Migration verification failed -- memories.{col} missing")


def _migrate_v4(cur):
    """user_version 3 -> 4: Phase 2 provenance-lite & rollback.

    Additive only: deleted_at (soft-delete tombstone; NULL = live) and
    harness (client-declared provenance label, recorded verbatim). No data
    movement; every read path treats a missing column as "no tombstones".
    """
    _guarded_add_column(cur, "memories", "deleted_at", "INTEGER")
    _guarded_add_column(cur, "memories", "harness", "TEXT")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_memories_deleted ON memories(deleted_at)")
    # Verify before bumping version.
    col_check = [row[1] for row in cur.execute("PRAGMA table_info(memories)").fetchall()]
    for col in ("deleted_at", "harness"):
        if col not in col_check:
            raise RuntimeError(f"Migration verification failed -- memories.{col} missing")


def _migrate_v5(cur):
    """user_version 4 -> 5: Phase 4 contradiction detection.

    Additive only: merge_suggestions.kind ('dup' | 'contradiction').
    Every pre-existing suggestion came from the near-dup band, so the
    'dup' default is factually correct, not a guess. The CHECK passes
    for all existing rows via that default (SQLite allows CHECK on
    ADD COLUMN when a non-null default satisfies it).
    """
    _guarded_add_column(
        cur,
        "merge_suggestions",
        "kind",
        "TEXT NOT NULL DEFAULT 'dup' CHECK(kind IN ('dup','contradiction'))",
    )
    # Verify before bumping version.
    col_check = [row[1] for row in cur.execute("PRAGMA table_info(merge_suggestions)").fetchall()]
    if "kind" not in col_check:
        raise RuntimeError("Migration verification failed -- merge_suggestions.kind missing")


def _migrate_v6(cur):
    """user_version 5 -> 6: WP-I retrieval hit counters.

    Forward-only additive (DG1): recall_hits (bumped by recall-family REST
    responses -- /api/recall and its /api/search alias -- and /api/boot
    only; MCP read surfaces -- direct recall and boot -- are a known blind
    spot, wiring deferred) and last_recalled_at
    (unix seconds of the most recent return). No data movement; no new
    table; pre-v6 callers skip hit logging when the columns are absent."""
    _guarded_add_column(cur, "memories", "recall_hits", "INTEGER DEFAULT 0")
    _guarded_add_column(cur, "memories", "last_recalled_at", "INTEGER")
    # Verify before bumping version.
    col_check = [row[1] for row in cur.execute("PRAGMA table_info(memories)").fetchall()]
    for col in ("recall_hits", "last_recalled_at"):
        if col not in col_check:
            raise RuntimeError(f"Migration verification failed -- memories.{col} missing")


def _migrate_v7(cur):
    """user_version 6 -> 7: remediation Phase 1 -- applied merge tracking.

    Additive only: memories.deleted_reason (why a row was tombstoned; set by
    merge_apply auto-merges as 'auto-merged sim=<s> into=<id>', NULL for
    manual deletes) and merge_suggestions.applied_at/applied_by (which
    suggestions the auto-merge worker consumed). No data movement; pre-v7
    callers ignore the columns and merge_apply guards on their absence.
    """
    _guarded_add_column(cur, "memories", "deleted_reason", "TEXT")
    _guarded_add_column(cur, "merge_suggestions", "applied_at", "REAL")
    _guarded_add_column(cur, "merge_suggestions", "applied_by", "TEXT")
    # Verify before bumping version.
    mem_cols = [row[1] for row in cur.execute("PRAGMA table_info(memories)").fetchall()]
    if "deleted_reason" not in mem_cols:
        raise RuntimeError("Migration verification failed -- memories.deleted_reason missing")
    sugg_cols = [row[1] for row in cur.execute("PRAGMA table_info(merge_suggestions)").fetchall()]
    for col in ("applied_at", "applied_by"):
        if col not in sugg_cols:
            raise RuntimeError(f"Migration verification failed -- merge_suggestions.{col} missing")


def _migrate_v8(cur):
    """user_version 7 -> 8: remediation Phase 3 -- consolidation tracking.

    Additive only: memories.consolidated_at (REAL; unix seconds of the most
    recent consolidation pass that included this row, NULL = never). One
    guarded column per plan 3.6 -- no new table. The nightly consolidate
    worker (ark_memory/consolidate.py) sets it on cluster members in the
    same transaction as its summary insert and treats a missing column
    (pre-v8 DB) as "consolidation unavailable" -- it skips that DB and
    logs (degrade-open). No data movement.
    """
    _guarded_add_column(cur, "memories", "consolidated_at", "REAL")
    # Verify before bumping version.
    col_check = [row[1] for row in cur.execute("PRAGMA table_info(memories)").fetchall()]
    if "consolidated_at" not in col_check:
        raise RuntimeError("Migration verification failed -- memories.consolidated_at missing")


_MIGRATIONS = {
    2: _migrate_v2,
    3: _migrate_v3,
    4: _migrate_v4,
    5: _migrate_v5,
    6: _migrate_v6,
    7: _migrate_v7,
    8: _migrate_v8,
}


def apply_schema_migration(db_path):
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()

    # Check current schema version from PRAGMA
    cur.execute("PRAGMA user_version")
    current_version = cur.fetchone()[0] or 0

    todo = sorted(v for v, fn in _MIGRATIONS.items() if current_version < v)
    if not todo:
        conn.close()
        return  # Already up to date; idempotent re-run safe

    try:
        cur.execute("BEGIN IMMEDIATE")
        cur.execute("PRAGMA busy_timeout=5000")
        for target in todo:
            _MIGRATIONS[target](cur)
            cur.execute(f"PRAGMA user_version = {target}")
        conn.commit()
    except Exception as e:
        conn.rollback()
        raise RuntimeError(f"Schema migration failed: {e}")
    finally:
        conn.close()


# Legacy FTS5 triggers (pre-8af95fb) used the 'delete' special-command syntax:
#   INSERT INTO memories_fts(memories_fts, rowid, content) VALUES('delete', ...)
# That command raises "SQL logic error" on current SQLite builds for ANY
# invocation (verified on 3.45.x and newer, even with exact content match),
# so every UPDATE/DELETE against memories -- vec backfill, merge supersession,
# the delete API -- failed on databases created before the syntax fix. The
# replacement triggers use plain DELETE statements, but
# CREATE TRIGGER IF NOT EXISTS never replaces an existing trigger, so old
# databases keep the broken ones forever unless something drops them.
_LEGACY_FTS_TRIGGER_MARKER = "VALUES('delete'"
_FTS_TRIGGER_NAMES = ("memories_ai", "memories_ad", "memories_au")


def repair_legacy_fts_triggers(db_path) -> list:
    """Drop and recreate legacy 'delete'-command FTS triggers. Idempotent;
    safe to run on every startup. Returns the names of repaired triggers
    (empty when the database is already correct)."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        cur = conn.cursor()
        repaired = []
        for name in _FTS_TRIGGER_NAMES:
            cur.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
                (name,),
            )
            row = cur.fetchone()
            if row is None:
                continue  # absent: SCHEMA creates the correct version
            if _LEGACY_FTS_TRIGGER_MARKER in (row[0] or ""):
                cur.execute(f"DROP TRIGGER IF EXISTS {name}")
                repaired.append(name)
        if not repaired:
            return repaired
        # Recreate immediately from the canonical SCHEMA (every statement is
        # IF NOT EXISTS, so re-running it wholesale is safe) instead of
        # waiting for the next request's get_db to re-apply it.
        from .db import SCHEMA

        cur.executescript(SCHEMA)
        for name in repaired:
            cur.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
                (name,),
            )
            row = cur.fetchone()
            if row is None or _LEGACY_FTS_TRIGGER_MARKER in (row[0] or ""):
                raise RuntimeError(f"FTS trigger repair failed for {name}")
        return repaired
    finally:
        conn.close()