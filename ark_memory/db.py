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
    "PRAGMA busy_timeout=5000;"
]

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
  ttl_seconds INTEGER
);

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(content, namespace, tier, tokenize='porter unicode61');

CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
  INSERT INTO memories_fts(rowid, content, namespace, tier) VALUES (new.rowid, new.content, new.namespace, new.tier);
END;

CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
  INSERT INTO memories_fts(memories_fts, rowid, content) VALUES('delete', old.rowid, old.content);
END;

-- Trigger for updates is removed to prevent SQL logic errors during batch migrations.
-- Manual sync will be handled by the migration engine.
-- NOTE: FTS5 synchronization is now manual; triggers are disabled to ensure consistency during large-scale migrations.

CREATE TABLE IF NOT EXISTS memory_vec (id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE, embedding BLOB);

CREATE TABLE IF NOT EXISTS entities (id TEXT PRIMARY KEY, label TEXT NOT NULL, type TEXT, namespace TEXT, memory_id TEXT REFERENCES memories(id) ON DELETE SET NULL);

CREATE TABLE IF NOT EXISTS links (src TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE, dst TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE, label TEXT, weight REAL DEFAULT 1.0, PRIMARY KEY(src,dst));

CREATE INDEX IF NOT EXISTS idx_mem_ns_tier ON memories(namespace,tier,created_at);

CREATE INDEX IF NOT EXISTS idx_links_src ON links(src);

CREATE INDEX IF NOT EXISTS idx_links_dst ON links(dst);

CREATE INDEX IF NOT EXISTS idx_entities_ns ON entities(namespace);

CREATE TABLE IF NOT EXISTS reflect_queue (
  id TEXT PRIMARY KEY,
  namespace TEXT NOT NULL,
  goal TEXT,
  status TEXT CHECK(status IN ('pending','processing','done','failed')) NOT NULL DEFAULT 'pending',
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reflect_status ON reflect_queue(status, created_at);
"""

async def init_db(db_path: str | Path) -> aiosqlite.Connection:  # type: ignore[no-any-unimported]
    db = await aiosqlite.connect(str(db_path))
    db.row_factory = aiosqlite.Row
    for pragma in HDD_PRAGMAS:
        await db.execute(pragma)
    # Re-run schema to ensure it's correct after pragmas are set
    await db.executescript(SCHEMA)
    await db.commit()
    return db

def new_id() -> str:
    return uuid.uuid4().hex[:12]

def now_ts() -> int:
    return int(time.time())
