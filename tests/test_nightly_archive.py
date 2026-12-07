"""Phase 4: nightly archival sweep (scripts/nightly_maintenance.py).

The script is a plain sync-stdlib module (no package wiring); it is loaded
directly via importlib from its file path. Contract under test:

  * archive_candidates(): live, non-superseded, non-core-tier, TTL-non-expired
    rows older than the 30-day age floor whose effective importance
    (importance(default 0.5) * decay_rate ** (age_days/30)) falls below 0.05,
    sorted ascending by eff, capped at ARCHIVE_REPORT_LIMIT;
  * _decay_rate() falls back to 0.95 when the config file is unreadable;
  * main() runs end-to-end (TTL purge -> advisory report -> FTS rebuild ->
    commit -> wal_checkpoint(TRUNCATE)) and exits 0 with the DB intact.
    This also pins the branch fix: commit BEFORE the TRUNCATE checkpoint.
"""
import importlib.util
import sqlite3
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
FALLBACK_RATE = 0.95


def _load_nightly_module():
    spec = importlib.util.spec_from_file_location(
        "nightly_maintenance", REPO_ROOT / "scripts" / "nightly_maintenance.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def nm():
    return _load_nightly_module()


# --- fixtures / helpers -----------------------------------------------------


def _make_migrated_db(path: str):
    """Production migration path: async init_db (aiosqlite) then sync
    apply_schema_migration, same approach as tests/test_retain_batch.py."""
    import asyncio

    from ark_memory.db import init_db
    from ark_memory.schema_migration import apply_schema_migration

    async def _build():
        db = await init_db(path)
        await db.close()

    asyncio.run(_build())
    apply_schema_migration(path)


def _relax_importance_not_null(conn):
    """The canonical SCHEMA declares `importance REAL NOT NULL`, so a NULL
    importance row cannot be inserted without rebuilding the table with the
    constraint dropped. Only the classification tests need this (to pin the
    COALESCE-to-0.5 defensive branch); every other column/constraint is kept.
    DROP TABLE removes the memories_* FTS triggers with it -- harmless here,
    these tests never assert FTS content."""
    conn.executescript("""
    CREATE TABLE memories_relaxed (
      id TEXT PRIMARY KEY,
      tier TEXT CHECK(tier IN ('working','episodic','learned','core','procedural')) NOT NULL,
      namespace TEXT NOT NULL,
      agent TEXT,
      kind TEXT NOT NULL,
      content TEXT NOT NULL,
      metadata_json TEXT,
      importance REAL,
      frequency INTEGER DEFAULT 0,
      created_at INTEGER NOT NULL,
      updated_at INTEGER NOT NULL,
      ttl_seconds INTEGER,
      deleted_at INTEGER,
      harness TEXT,
      hash_sha256 TEXT,
      superseded_by TEXT,
      vec BLOB
    );
    INSERT INTO memories_relaxed
      SELECT id, tier, namespace, agent, kind, content, metadata_json,
             importance, frequency, created_at, updated_at, ttl_seconds,
             deleted_at, harness, hash_sha256, superseded_by, vec
      FROM memories;
    DROP TABLE memories;
    ALTER TABLE memories_relaxed RENAME TO memories;
    """)


def _insert(conn, mid, age_days, importance=0.3, tier="episodic",
            namespace="world", deleted_at=None, superseded_by=None,
            ttl_seconds=None):
    now = int(time.time())
    created = now - int(age_days * 86400)
    conn.execute(
        "INSERT INTO memories "
        "(id, tier, namespace, agent, kind, content, metadata_json, "
        " importance, frequency, created_at, updated_at, ttl_seconds, "
        " deleted_at, superseded_by) "
        "VALUES (?,?,?,?,?,?,?,?,0,?,?,?,?,?)",
        (mid, tier, namespace, None, "note", f"nightly row {mid}", None,
         importance, created, created, ttl_seconds, deleted_at, superseded_by),
    )
    conn.commit()


# --- 1. classification ------------------------------------------------------


def test_archive_candidates_classification(nm, tmp_path):
    path = str(tmp_path / "archive_classify.db")
    _make_migrated_db(path)
    conn = sqlite3.connect(path)
    try:
        _relax_importance_not_null(conn)  # for row (h): NULL importance
        now = time.time()
        # (a) fresh 1d -- under the age floor, excluded
        _insert(conn, "a-fresh", 1.0, importance=0.9)
        # (b) 2000d imp 0.3 -- eff ~ 0.3*0.95^(2000/30) ~ 0.010, INCLUDED
        _insert(conn, "b-old-weak", 2000.0, importance=0.3)
        # (c) exempt tier 'core' -- never a candidate
        _insert(conn, "c-core", 2000.0, importance=0.3, tier="core")
        # (d) tombstoned -- excluded
        _insert(conn, "d-tombstoned", 2000.0, importance=0.3, deleted_at=int(now))
        # (e) superseded -- excluded
        _insert(conn, "e-superseded", 2000.0, importance=0.3, superseded_by="b-old-weak")
        # (f) TTL-expired -- excluded
        _insert(conn, "f-expired", 2000.0, importance=0.3, ttl_seconds=10)
        # (g) 100d imp 1.0 -- eff ~ 0.843, above threshold, excluded
        _insert(conn, "g-old-important", 100.0, importance=1.0)
        # (h) 2000d NULL importance -- coalesced to 0.5, eff ~ 0.017, INCLUDED
        _insert(conn, "h-null-imp", 2000.0, importance=None)

        cands = nm.archive_candidates(conn, FALLBACK_RATE, now)
    finally:
        conn.close()

    ids = [c[0] for c in cands]
    assert set(ids) == {"b-old-weak", "h-null-imp"}
    # sorted ascending by eff
    assert ids == sorted(ids, key=lambda i: next(c[5] for c in cands if c[0] == i))

    by_id = {c[0]: c for c in cands}
    b = by_id["b-old-weak"]
    assert b[1] == "world" and b[2] == "episodic"
    assert b[3] == pytest.approx(0.3)
    assert b[4] == pytest.approx(2000.0, abs=0.01)  # age_days
    assert b[5] == pytest.approx(0.3 * FALLBACK_RATE ** (2000.0 / 30.0), rel=1e-6)

    h = by_id["h-null-imp"]
    assert h[3] == pytest.approx(0.5)  # NULL importance coalesced to 0.5
    assert h[5] == pytest.approx(0.5 * FALLBACK_RATE ** (2000.0 / 30.0), rel=1e-6)
    # b decays below h (same age, lower base importance)
    assert b[5] < h[5]


# --- 2. report limit --------------------------------------------------------


def test_archive_candidates_respects_limit(nm, tmp_path, monkeypatch):
    path = str(tmp_path / "archive_limit.db")
    _make_migrated_db(path)
    conn = sqlite3.connect(path)
    try:
        now = time.time()
        _insert(conn, "lim-1500", 1500.0, importance=0.3)  # highest eff
        _insert(conn, "lim-2000", 2000.0, importance=0.3)
        _insert(conn, "lim-2500", 2500.0, importance=0.3)  # lowest eff
        monkeypatch.setattr(nm, "ARCHIVE_REPORT_LIMIT", 2)
        cands = nm.archive_candidates(conn, FALLBACK_RATE, now)
    finally:
        conn.close()
    assert len(cands) == 2
    # the two LOWEST-eff (oldest) rows win the report, ascending
    assert [c[0] for c in cands] == ["lim-2500", "lim-2000"]


# --- 3. decay-rate fallback -------------------------------------------------


def test_decay_rate_fallback(nm, tmp_path, monkeypatch):
    monkeypatch.setattr(nm, "CONFIG_PATH", str(tmp_path / "missing_config.json"))
    assert nm._decay_rate() == FALLBACK_RATE


# --- 4. main() end-to-end ---------------------------------------------------


def test_main_end_to_end_reports_and_exits_zero(nm, tmp_path, monkeypatch, capsys):
    path = str(tmp_path / "nightly_main.db")
    _make_migrated_db(path)
    conn = sqlite3.connect(path)
    try:
        now = time.time()
        _insert(conn, "main-candidate", 2000.0, importance=0.3)   # sweep candidate
        _insert(conn, "main-ttl-expired", 2000.0, importance=0.3,
                ttl_seconds=10)  # purged by the TTL step
    finally:
        conn.close()

    monkeypatch.setenv("ARK_DB", path)
    monkeypatch.setattr(nm, "DB_PATH", path)  # module reads this global at call time

    rc = nm.main()
    out = capsys.readouterr().out
    assert rc == 0
    assert "archive sweep" in out
    assert "main-candidate" in out
    assert "main-ttl-expired" not in out

    # commit-before-checkpoint ordering fix: no lock error, DB fully intact
    conn = sqlite3.connect(path)
    try:
        remaining = {r[0] for r in conn.execute("SELECT id FROM memories").fetchall()}
        assert remaining == {"main-candidate"}  # advisory only -- nothing archived
        fts_n = conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0]
        mem_n = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        assert fts_n == mem_n  # FTS rebuild left the mirror consistent
        conn.execute("PRAGMA integrity_check")
    finally:
        conn.close()