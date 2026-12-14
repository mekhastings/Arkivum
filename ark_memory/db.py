from __future__ import annotations

import time
import uuid
from pathlib import Path

import aiosqlite

HDD_PRAGMAS = [
    "PRAGMA journal_mode=WAL;",
    "PRAGMA synchronous=NORMAL;",
    "PRAGMA temp_store=MEMORY;",
    "PRAGMA cache_size=-8192;",
    "PRAGMA foreign_keys=ON;",
    "PRAGMA journal_size_limit=33554432;",
    "PRAGMA busy_timeout=5000;",
]


async def ensure_fresh_auto_vacuum(db: aiosqlite.Connection) -> None:  # type: ignore[no-any-unimported]
    """Enable auto_vacuum=FULL on fresh DBs only (plan Phase 0 item 2).

    SQLite forbids changing auto_vacuum once tables exist, so we check
    sqlite_master first and silently skip existing DBs. Existing DBs get
    auto_vacuum via scripts/enable_auto_vacuum.py (documented copy-and-rebuild).
    """
    try:
        cur = await db.execute("SELECT count(*) FROM sqlite_master WHERE type='table'")
        row = await cur.fetchone()
        if row is not None and row[0] == 0:
            await db.execute("PRAGMA auto_vacuum=FULL")
    except Exception:
        pass  # never block a write path on the vacuum preference

SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
  id TEXT PRIMARY KEY,
  tier TEXT CHECK(tier IN ('working','episodic','learned','core','procedural')) NOT NULL,
  namespace TEXT NOT NULL,
  agent TEXT,
  kind TEXT NOT NULL,
  content TEXT NOT NULL,
  metadata_json TEXT,
  importance REAL NOT NULL,
  frequency INTEGER DEFAULT 0,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  ttl_seconds INTEGER,
  -- Phase 2: soft-delete tombstone (NULL = live; set = hidden from every
  -- read path, restorable until the 90-day GC) + client-declared provenance.
  deleted_at INTEGER,
  harness TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(content, namespace, tier, tokenize='porter unicode61');
CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
  INSERT INTO memories_fts(rowid, content, namespace, tier) VALUES (new.rowid, new.content, new.namespace, new.tier);
END;
CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
  DELETE FROM memories_fts WHERE rowid=old.rowid;
END;
CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
  DELETE FROM memories_fts WHERE rowid=old.rowid;
  INSERT INTO memories_fts(rowid, content, namespace, tier) VALUES (new.rowid, new.content, new.namespace, new.tier);
END;
CREATE TABLE IF NOT EXISTS entities (id TEXT PRIMARY KEY, label TEXT NOT NULL, type TEXT, namespace TEXT, memory_id TEXT REFERENCES memories(id) ON DELETE SET NULL);
CREATE TABLE IF NOT EXISTS links (src TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE, dst TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE, label TEXT, weight REAL DEFAULT 1.0, PRIMARY KEY(src,dst));
CREATE INDEX IF NOT EXISTS idx_mem_ns_tier ON memories(namespace,tier,created_at);
CREATE INDEX IF NOT EXISTS idx_links_src ON links(src);
CREATE INDEX IF NOT EXISTS idx_links_dst ON links(dst);
CREATE INDEX IF NOT EXISTS idx_entities_ns ON entities(namespace);
-- DEPRECATED (remediation Phase 3): reflect_worker was excised -- nightly
-- consolidation (ark_memory.consolidate) replaces it -- and no code path
-- writes here anymore (tombstone-by-never-write). Table retained so schema
-- stability and any external queries keep working.
CREATE TABLE IF NOT EXISTS reflect_queue (
  id TEXT PRIMARY KEY,
  namespace TEXT NOT NULL,
  goal TEXT,
  status TEXT CHECK(status IN ('pending','processing','done','failed')) NOT NULL DEFAULT 'pending',
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reflect_status ON reflect_queue(status, created_at);
-- F2: audit trail for the tier-migration CLI (ark_memory/migration.py). This
-- table was referenced but never created, so every audit INSERT failed and
-- was swallowed. Bounded by usage (one row per batch migration action), not
-- a hot path.
CREATE TABLE IF NOT EXISTS migration_audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  timestamp INTEGER NOT NULL,
  namespace TEXT NOT NULL,
  action_type TEXT NOT NULL,
  count INTEGER NOT NULL,
  success INTEGER NOT NULL
);
-- WP-C: embedding-space version pin. One row records the identity of the
-- embedding backend that produced the current memories.vec blobs; the
-- startup gate in app.py compares it against the ACTIVE backend and
-- disables ANN (BM25-only) on mismatch until an operator reindexes
-- (scripts/reindex_vectors.py). Never auto-drops anything.
CREATE TABLE IF NOT EXISTS embed_meta(model_id TEXT PRIMARY KEY, dim INTEGER NOT NULL, prefix_scheme TEXT NOT NULL, normalize TEXT NOT NULL, updated_at INTEGER NOT NULL);
"""

async def init_db(db_path: str | Path) -> aiosqlite.Connection:  # type: ignore[no-any-unimported]
    db = await aiosqlite.connect(str(db_path))
    db.row_factory = aiosqlite.Row
    # auto_vacuum must be set BEFORE journal_mode=WAL: SQLite silently ignores
    # the change while WAL is active (verified empirically, Python 3.14/SQLite).
    await ensure_fresh_auto_vacuum(db)
    for pragma in HDD_PRAGMAS:
        await db.execute(pragma)
    await db.executescript(SCHEMA)
    await db.commit()
    return db

def new_id() -> str:
    return uuid.uuid4().hex[:12]

def now_ts() -> int:
    return int(time.time())
