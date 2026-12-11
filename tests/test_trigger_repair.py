"""Legacy FTS trigger repair regression tests.

Databases created before 8af95fb carry FTS5 triggers built with the
'delete' special-command syntax. That command raises "SQL logic error" on
current SQLite for any invocation, so every UPDATE/DELETE against memories
failed (vec backfill, merge, delete API) -- and CREATE TRIGGER IF NOT EXISTS
never replaces an existing trigger, so fresh-DB tests stayed green while the
live server broke. These tests pin the production symptom, the repair, and
its idempotency.
"""
import sqlite3

import pytest

from ark_memory.schema_migration import repair_legacy_fts_triggers

# The exact legacy trigger bodies found on the memory server (pre-8af95fb).
_LEGACY_SCHEMA = """
CREATE TABLE memories (
  id TEXT PRIMARY KEY,
  tier TEXT NOT NULL,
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
CREATE VIRTUAL TABLE memories_fts USING fts5(content, namespace, tier, tokenize='porter unicode61');
CREATE TRIGGER memories_ai AFTER INSERT ON memories BEGIN
  INSERT INTO memories_fts(rowid, content, namespace, tier) VALUES (new.rowid, new.content, new.namespace, new.tier);
END;
CREATE TRIGGER memories_ad AFTER DELETE ON memories BEGIN
  INSERT INTO memories_fts(memories_fts, rowid, content) VALUES('delete', old.rowid, old.content);
END;
CREATE TRIGGER memories_au AFTER UPDATE ON memories BEGIN
  INSERT INTO memories_fts(memories_fts, rowid, content) VALUES('delete', old.rowid, old.content);
  INSERT INTO memories_fts(rowid, content, namespace, tier) VALUES (new.rowid, new.content, new.namespace, new.tier);
END;
"""


def _seed_legacy_db(path):
    conn = sqlite3.connect(path)
    conn.executescript(_LEGACY_SCHEMA)
    conn.execute(
        "INSERT INTO memories (id, tier, namespace, kind, content, importance, created_at, updated_at) "
        "VALUES ('m1', 'episodic', 'world', 'note', 'original content', 0.5, 1, 1)"
    )
    conn.commit()
    return conn


def test_legacy_update_fails_before_repair(tmp_path):
    """Pin the production symptom: UPDATE dies with SQL logic error."""
    db_path = str(tmp_path / "legacy.db")
    conn = _seed_legacy_db(db_path)
    with pytest.raises(sqlite3.OperationalError, match="SQL logic error"):
        conn.execute("UPDATE memories SET content = 'changed' WHERE id = 'm1'")
    conn.close()


def test_repair_replaces_triggers_and_unblocks_writes(tmp_path):
    db_path = str(tmp_path / "legacy.db")
    conn = _seed_legacy_db(db_path)
    conn.close()

    repaired = repair_legacy_fts_triggers(db_path)
    # memories_ai never used the 'delete' command (it is identical across
    # versions); only ad/au are legacy.
    assert sorted(repaired) == ["memories_ad", "memories_au"]

    conn = sqlite3.connect(db_path)
    # Repaired triggers now use the DELETE syntax.
    for name in ("memories_ad", "memories_au"):
        sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)
        ).fetchone()[0]
        assert "VALUES('delete'" not in sql
        assert "DELETE FROM memories_fts" in sql
    # The untouched ai trigger is still the plain INSERT form.
    ai_sql = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='memories_ai'"
    ).fetchone()[0]
    assert "INSERT INTO memories_fts(rowid" in ai_sql

    # UPDATE works (the vec-backfill statement shape) and FTS stays in sync.
    conn.execute("UPDATE memories SET content = 'changed content' WHERE id = 'm1'")
    conn.commit()
    hits = conn.execute(
        "SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH 'changed'"
    ).fetchone()[0]
    assert hits == 1  # old entry gone, new entry present, no duplicate

    # DELETE works (the delete-API shape) and purges the FTS entry.
    conn.execute("DELETE FROM memories WHERE id = 'm1'")
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0] == 0
    conn.close()


def test_repair_is_idempotent(tmp_path):
    db_path = str(tmp_path / "legacy.db")
    conn = _seed_legacy_db(db_path)
    conn.close()
    assert repair_legacy_fts_triggers(db_path)  # first pass repairs
    assert repair_legacy_fts_triggers(db_path) == []  # second pass no-op


def test_repair_noop_on_fresh_db(tmp_path):
    """A DB built by the current SCHEMA needs no repair."""
    from ark_memory.db import SCHEMA

    db_path = str(tmp_path / "fresh.db")
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA)
    conn.close()
    assert repair_legacy_fts_triggers(db_path) == []