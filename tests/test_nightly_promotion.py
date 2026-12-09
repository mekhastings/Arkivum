"""WP-J2: nightly digest promotion (scripts/nightly_promotion.py).

The script is a plain sync-stdlib module (no package wiring); it is loaded
directly via importlib from its file path, same approach as
tests/test_nightly_archive.py. Contract under test (rule DG4):

  * working-tier digests with recall_hits >= 1 whose last_recalled_at falls
    inside their own ttl window (last_recalled_at + ttl_seconds >= now) are
    promoted: tier -> 'episodic', ttl_seconds -> NULL, one advisory log line
    per promotion;
  * zero-hit digests are untouched (TTL purge owns expiry -- no deletes here);
  * non-digest rows with hits are never touched;
  * an expired ttl window (last hit too old) is not promoted;
  * a NULL ttl (or NULL last_recalled_at) with hits >= 1 is still promoted,
    with the skipped ttl-window check logged (adjudicated in the docstring);
  * a tombstoned digest (deleted_at set) with hits is never promoted, and
    promotion log lines carry the row's namespace as `ns=`;
  * a row tombstoned BETWEEN candidate selection and update is not promoted
    (UPDATE-side guard, EGM R2-3 TOCTOU re-check);
  * double-run is a no-op the second time (promoted rows leave 'working');
  * pre-v6 DBs (no recall_hits/last_recalled_at columns) exit cleanly (rc 0);
  * a missing DB file exits 1 (mirrors nightly_maintenance).
"""
import importlib.util
import sqlite3
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_promotion_module():
    spec = importlib.util.spec_from_file_location(
        "nightly_promotion", REPO_ROOT / "scripts" / "nightly_promotion.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def promo():
    return _load_promotion_module()


# --- fixtures / helpers -----------------------------------------------------


def _make_migrated_db(path: str):
    """Production migration path: async init_db (aiosqlite) then sync
    apply_schema_migration, same approach as tests/test_nightly_archive.py."""
    import asyncio

    from ark_memory.db import init_db
    from ark_memory.schema_migration import apply_schema_migration

    async def _build():
        db = await init_db(path)
        await db.close()

    asyncio.run(_build())
    apply_schema_migration(path)


def _insert(conn, mid, *, tier="working", kind="digest", hits=0,
            last_recalled_at=None, ttl_seconds=None, age_days=1.0):
    now = int(time.time())
    created = now - int(age_days * 86400)
    conn.execute(
        "INSERT INTO memories "
        "(id, tier, namespace, agent, kind, content, metadata_json, "
        " importance, frequency, created_at, updated_at, ttl_seconds, "
        " recall_hits, last_recalled_at) "
        "VALUES (?,?,?,?,?,?,?, 0.5, 0, ?, ?, ?, ?, ?)",
        (mid, tier, "world", None, kind, f"row {mid}", None,
         created, created, ttl_seconds, hits, last_recalled_at),
    )
    conn.commit()


def _make_pre_v6_db(path: str):
    """A memories table WITHOUT the v6 hit-counter columns (user_version
    stays 0 -- the script must never care, only the columns matter)."""
    conn = sqlite3.connect(path)
    conn.executescript("""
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
      ttl_seconds INTEGER,
      deleted_at INTEGER,
      harness TEXT
    );
    """)
    conn.commit()
    return conn


def _row(conn, mid):
    return conn.execute(
        "SELECT tier, ttl_seconds, recall_hits FROM memories WHERE id=?", (mid,)
    ).fetchone()


def _run_main(mod, db_path, monkeypatch):
    monkeypatch.setenv("ARK_DB", db_path)
    monkeypatch.setattr(mod, "DB_PATH", db_path)  # module reads this global at call time
    return mod.main()


# --- tests ------------------------------------------------------------------


def test_hit_digest_promoted(promo, tmp_path, monkeypatch, capsys):
    path = str(tmp_path / "promote_hit.db")
    _make_migrated_db(path)
    conn = sqlite3.connect(path)
    try:
        now = int(time.time())
        _insert(conn, "dig-hot", hits=3, last_recalled_at=now - 60, ttl_seconds=3600)
    finally:
        conn.close()

    rc = _run_main(promo, path, monkeypatch)
    out = capsys.readouterr().out
    assert rc == 0
    assert "promoted=1" in out
    assert "dig-hot" in out and "kind=digest" in out and "hits=3" in out
    assert "ns=world" in out  # EGM NIT-4: namespace on the advisory log line

    conn = sqlite3.connect(path)
    try:
        tier, ttl, hits = _row(conn, "dig-hot")
        assert tier == "episodic"
        assert ttl is None
        assert hits == 3  # counters untouched
    finally:
        conn.close()


def test_zero_hit_digest_untouched(promo, tmp_path, monkeypatch, capsys):
    path = str(tmp_path / "promote_zero.db")
    _make_migrated_db(path)
    conn = sqlite3.connect(path)
    try:
        _insert(conn, "dig-cold", hits=0, ttl_seconds=3600)
    finally:
        conn.close()

    rc = _run_main(promo, path, monkeypatch)
    out = capsys.readouterr().out
    assert rc == 0
    assert "dig-cold" not in out  # never deleted, never promoted, never logged
    assert "promoted=0" in out

    conn = sqlite3.connect(path)
    try:
        assert _row(conn, "dig-cold") == ("working", 3600, 0)
    finally:
        conn.close()


def test_non_digest_with_hits_untouched(promo, tmp_path, monkeypatch, capsys):
    path = str(tmp_path / "promote_nondigest.db")
    _make_migrated_db(path)
    conn = sqlite3.connect(path)
    try:
        now = int(time.time())
        _insert(conn, "fact-hot", kind="fact", hits=5,
                last_recalled_at=now - 60, ttl_seconds=3600)
    finally:
        conn.close()

    rc = _run_main(promo, path, monkeypatch)
    assert rc == 0
    assert "promoted=0" in capsys.readouterr().out

    conn = sqlite3.connect(path)
    try:
        assert _row(conn, "fact-hot") == ("working", 3600, 5)
    finally:
        conn.close()


def test_expired_ttl_window_not_promoted(promo, tmp_path, monkeypatch, capsys):
    path = str(tmp_path / "promote_expired.db")
    _make_migrated_db(path)
    conn = sqlite3.connect(path)
    try:
        now = int(time.time())
        # last hit 2h ago, ttl window 1h -> window expired, no promotion
        _insert(conn, "dig-stale", hits=2,
                last_recalled_at=now - 7200, ttl_seconds=3600)
    finally:
        conn.close()

    rc = _run_main(promo, path, monkeypatch)
    assert rc == 0
    assert "promoted=0" in capsys.readouterr().out
    conn = sqlite3.connect(path)
    try:
        assert _row(conn, "dig-stale") == ("working", 3600, 2)
    finally:
        conn.close()


def test_tombstoned_digest_not_promoted(promo, tmp_path, monkeypatch, capsys):
    """EGM NIT-3: deleted_at set (tombstone) -> never promoted, even with
    hits inside the ttl window. `deleted_at` is base-schema (db.py:51), so
    the migrated fixture DB has it; the guard in digest_candidates is
    defensive for pre-v4 DBs."""
    path = str(tmp_path / "promote_tomb.db")
    _make_migrated_db(path)
    conn = sqlite3.connect(path)
    try:
        now = int(time.time())
        _insert(conn, "dig-tomb", hits=3,
                last_recalled_at=now - 60, ttl_seconds=3600)
        conn.execute(
            "UPDATE memories SET deleted_at=? WHERE id='dig-tomb'",
            (now - 30,),
        )
        conn.commit()
    finally:
        conn.close()

    rc = _run_main(promo, path, monkeypatch)
    out = capsys.readouterr().out
    assert rc == 0
    assert "promoted=0" in out
    assert "dig-tomb" not in out  # not promoted, not logged

    conn = sqlite3.connect(path)
    try:
        row = conn.execute(
            "SELECT tier, ttl_seconds, deleted_at FROM memories WHERE id='dig-tomb'"
        ).fetchone()
        assert row == ("working", 3600, now - 30)  # untouched, tombstone intact
    finally:
        conn.close()


def test_tombstoned_between_select_and_update_not_promoted(promo, tmp_path):
    """EGM R2-3: TOCTOU re-check -- a row tombstoned AFTER candidate
    selection must not be promoted by apply_promotions' UPDATE guard, and
    must be excluded from the returned promotion log lines."""
    path = str(tmp_path / "promote_toctou.db")
    _make_migrated_db(path)
    conn = sqlite3.connect(path)
    try:
        now = int(time.time())
        _insert(conn, "dig-race", hits=3,
                last_recalled_at=now - 60, ttl_seconds=3600)
        # candidate selection sees the row (no tombstone yet)
        candidates = promo.digest_candidates(conn, now)
        assert candidates and candidates[0][0] == "dig-race"
        # ... then the tombstone lands between SELECT and UPDATE
        conn.execute(
            "UPDATE memories SET deleted_at=? WHERE id='dig-race'", (now,))
        conn.commit()
        lines = promo.apply_promotions(conn, candidates, now)
        conn.commit()
        assert lines == []  # excluded from the promotion log
        row = conn.execute(
            "SELECT tier, ttl_seconds, deleted_at FROM memories WHERE id='dig-race'"
        ).fetchone()
        assert row == ("working", 3600, now)  # untouched, tombstone intact
    finally:
        conn.close()


def test_null_ttl_with_hits_promotes_and_logs_skip(promo, tmp_path, monkeypatch, capsys):
    path = str(tmp_path / "promote_nullttl.db")
    _make_migrated_db(path)
    conn = sqlite3.connect(path)
    try:
        now = int(time.time())
        # adjudicated choice: hits >= 1 with no ttl -> promote, log the skip
        _insert(conn, "dig-nottl", hits=1, last_recalled_at=now - 60, ttl_seconds=None)
    finally:
        conn.close()

    rc = _run_main(promo, path, monkeypatch)
    out = capsys.readouterr().out
    assert rc == 0
    assert "promoted=1" in out
    assert "dig-nottl" in out and "skipped" in out
    assert "ns=world" in out  # EGM NIT-4: also on the skip-log line

    conn = sqlite3.connect(path)
    try:
        assert _row(conn, "dig-nottl") == ("episodic", None, 1)
    finally:
        conn.close()


def test_idempotent_double_run_promotes_once(promo, tmp_path, monkeypatch, capsys):
    path = str(tmp_path / "promote_twice.db")
    _make_migrated_db(path)
    conn = sqlite3.connect(path)
    try:
        now = int(time.time())
        _insert(conn, "dig-twice", hits=1, last_recalled_at=now - 60, ttl_seconds=3600)
    finally:
        conn.close()

    assert _run_main(promo, path, monkeypatch) == 0
    assert "promoted=1" in capsys.readouterr().out

    assert _run_main(promo, path, monkeypatch) == 0  # second run: no-op
    out = capsys.readouterr().out
    assert "promoted=0" in out
    assert "dig-twice" not in out

    conn = sqlite3.connect(path)
    try:
        assert _row(conn, "dig-twice") == ("episodic", None, 1)
    finally:
        conn.close()


def test_pre_v6_db_exits_cleanly(promo, tmp_path, monkeypatch, capsys):
    path = str(tmp_path / "promote_prev6.db")
    conn = _make_pre_v6_db(path)
    try:
        now = int(time.time())
        conn.execute(
            "INSERT INTO memories (id, tier, namespace, kind, content, "
            " importance, created_at, updated_at, ttl_seconds) "
            "VALUES ('old-dig','working','world','digest','old digest', 0.5, ?, ?, 3600)",
            (now, now),
        )
        conn.commit()
    finally:
        conn.close()

    rc = _run_main(promo, path, monkeypatch)  # must not raise
    out = capsys.readouterr().out
    assert rc == 0
    assert "pre-v6" in out

    conn = sqlite3.connect(path)
    try:
        row = conn.execute(
            "SELECT tier, ttl_seconds FROM memories WHERE id='old-dig'"
        ).fetchone()
        assert row == ("working", 3600)  # untouched
    finally:
        conn.close()


def test_missing_db_returns_one(promo, tmp_path, monkeypatch):
    rc = _run_main(promo, str(tmp_path / "nope.db"), monkeypatch)
    assert rc == 1  # mirrors nightly_maintenance's missing-DB convention
