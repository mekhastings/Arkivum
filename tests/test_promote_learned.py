"""Nightly episodic->learned promotion (ark_memory/promote_learned.py).

Harness mirrors tests/test_low_value_purge.py: tmp-DB fixtures on tmp_path
only -- NEVER the repo-root memory.db or a live server. The memories table
is built minimally, mirroring the NOT NULL columns of the real schema
(ark_memory/db.py SCHEMA): id, tier (CHECK), namespace, kind, content,
importance, created_at, updated_at, plus frequency / deleted_at which the
promotion UPDATE reads.

Contract under test:

  * qualifying row (tier episodic, live, frequency >= 3, importance >= 0.8)
    -> tier='learned', promote() returns 1;
  * non-qualifying rows untouched: frequency below threshold, importance
    below threshold, non-episodic tiers (working/core) even when they would
    otherwise qualify;
  * tombstoned rows (deleted_at set) are NEVER promoted even when they
    qualify -- hidden on every recall surface;
  * idempotent: a second run promotes 0;
  * load_thresholds reads heuristics_config.json (override path supported),
    degrades to (3, 0.8) on corrupt/missing files -- never raises;
  * main() prints "ark: promoted N episodic->learned" and returns 0 ALWAYS
    (missing db file, sqlite errors included);
  * pre-init DB (no memories table) -> promote() returns 0, no exception.
"""
import json
import sqlite3
import time

import pytest

from ark_memory import promote_learned


# --- fixtures / helpers -----------------------------------------------------


@pytest.fixture
def db_path(tmp_path):
    """Tmp DB with a minimal memories table mirroring the real NOT NULL
    columns (ark_memory/db.py:36-53) minus FTS/triggers (not needed here)."""
    path = str(tmp_path / "memories.db")
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE memories ("
        "  id TEXT PRIMARY KEY,"
        "  tier TEXT CHECK(tier IN ('working','episodic','learned','core',"
        "    'procedural')) NOT NULL,"
        "  namespace TEXT NOT NULL,"
        "  agent TEXT,"
        "  kind TEXT NOT NULL,"
        "  content TEXT NOT NULL,"
        "  metadata_json TEXT,"
        "  importance REAL NOT NULL,"
        "  frequency INTEGER DEFAULT 0,"
        "  created_at INTEGER NOT NULL,"
        "  updated_at INTEGER NOT NULL,"
        "  ttl_seconds INTEGER,"
        "  deleted_at INTEGER,"
        "  harness TEXT"
        ")"
    )
    conn.commit()
    conn.close()
    return path


def _insert(conn, mid, tier="episodic", importance=0.5, frequency=0,
            deleted_at=None):
    now = int(time.time())
    conn.execute(
        "INSERT INTO memories "
        "(id, tier, namespace, kind, content, importance, frequency, "
        " created_at, updated_at, deleted_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (mid, tier, "world", "note", f"row {mid}", importance, frequency,
         now, now, deleted_at),
    )
    conn.commit()


def _tier(conn, mid):
    return conn.execute(
        "SELECT tier FROM memories WHERE id = ?", (mid,)
    ).fetchone()[0]


# --- promotion behavior -----------------------------------------------------


def test_qualifying_row_promoted(db_path):
    conn = sqlite3.connect(db_path)
    _insert(conn, "q1", tier="episodic", importance=0.8, frequency=3)
    conn.close()

    assert promote_learned.promote(db_path) == 1

    conn = sqlite3.connect(db_path)
    assert _tier(conn, "q1") == "learned"
    conn.close()


def test_below_thresholds_untouched(db_path):
    conn = sqlite3.connect(db_path)
    _insert(conn, "low_freq", importance=0.9, frequency=2)   # freq below 3
    _insert(conn, "low_imp", importance=0.79, frequency=5)   # imp below 0.8
    _insert(conn, "working", tier="working", importance=0.9, frequency=9)
    _insert(conn, "core", tier="core", importance=0.9, frequency=9)
    conn.close()

    assert promote_learned.promote(db_path) == 0

    conn = sqlite3.connect(db_path)
    assert _tier(conn, "low_freq") == "episodic"
    assert _tier(conn, "low_imp") == "episodic"
    assert _tier(conn, "working") == "working"
    assert _tier(conn, "core") == "core"
    conn.close()


def test_tombstoned_qualifying_row_not_promoted(db_path):
    conn = sqlite3.connect(db_path)
    _insert(conn, "dead", importance=0.95, frequency=10,
            deleted_at=int(time.time()))
    conn.close()

    assert promote_learned.promote(db_path) == 0

    conn = sqlite3.connect(db_path)
    assert _tier(conn, "dead") == "episodic"
    conn.close()


def test_idempotent_second_run_promotes_zero(db_path):
    conn = sqlite3.connect(db_path)
    _insert(conn, "q1", importance=0.8, frequency=3)
    conn.close()

    assert promote_learned.promote(db_path) == 1
    assert promote_learned.promote(db_path) == 0  # re-run: nothing new

    conn = sqlite3.connect(db_path)
    assert _tier(conn, "q1") == "learned"
    conn.close()


def test_preinit_db_without_memories_table_returns_zero(tmp_path):
    path = str(tmp_path / "empty.db")

    assert promote_learned.promote(path) == 0


# --- load_thresholds --------------------------------------------------------


def test_load_thresholds_reads_config(tmp_path):
    cfg = tmp_path / "heuristics.json"
    cfg.write_text(json.dumps({
        "promotion_thresholds": {
            "episodic_to_learned": 5,
            "episodic_to_learned_importance": 0.6,
        }
    }), encoding="utf-8")

    assert promote_learned.load_thresholds(str(cfg)) == (5, 0.6)


def test_load_thresholds_degrades_on_corrupt_or_missing_config(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    missing = str(tmp_path / "nope.json")

    assert promote_learned.load_thresholds(str(bad)) == (3, 0.8)
    assert promote_learned.load_thresholds(missing) == (3, 0.8)


# --- main() CLI -------------------------------------------------------------


def test_main_nonexistent_db_returns_zero(tmp_path, capsys):
    assert promote_learned.main(["promote_learned", str(tmp_path / "no.db")]) == 0


def test_main_normal_run_returns_zero_and_prints_count(db_path, capsys):
    conn = sqlite3.connect(db_path)
    _insert(conn, "q1", importance=0.9, frequency=4)
    _insert(conn, "q2", importance=0.9, frequency=4)
    conn.close()

    assert promote_learned.main(["promote_learned", db_path]) == 0
    out = capsys.readouterr().out
    assert "ark: promoted 2 episodic->learned" in out
