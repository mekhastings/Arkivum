"""Phase 4 criterion 6 (plan :150): low-value purge (scripts/nightly_maintenance.py).

Harness mirrors tests/test_nightly_archive.py: the script is a plain
sync-stdlib module loaded via importlib from its file path; DBs are built
through the production migration path (async init_db + apply_schema_migration)
on tmp_path, plus hand-built raw tables for the pre-v6/pre-v8 degrade paths.
NEVER touches the repo-root memory.db or a live server.

Contract under test (low_value_purge + _low_value_purge_days):

  * target: LIVE (deleted_at IS NULL), tier episodic/working, older than
    low_value_purge.days (default 90), never-recalled (recall_hits NULL/0)
    and never frequency-incremented (baseline 0 per the INSERT evidence in
    the script's comment block);
  * action: tombstone only (deleted_at + deleted_reason='low-value purge'),
    never a hard delete -- no row ever disappears from the table;
  * exempt: core tier, metadata_json "provenance", consolidated_at NOT NULL,
    already tombstoned (reason never overwritten), superseded;
  * degrade: pre-v3/v4/v6/v7 DBs SKIP with a status string; pre-v8 omits the
    consolidated_at guard (consolidation could not have stamped it);
  * config: days read from heuristics_config.json with a 90 fallback;
  * main(): the step rides the TTL-purge transaction (committed before the
    TRUNCATE checkpoint) and reports on the summary line.
"""
import importlib.util
import json
import sqlite3
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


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
    apply_schema_migration, same approach as tests/test_nightly_archive.py."""
    import asyncio

    from ark_memory.db import init_db
    from ark_memory.schema_migration import apply_schema_migration

    async def _build():
        db = await init_db(path)
        await db.close()

    asyncio.run(_build())
    apply_schema_migration(path)


def _insert(conn, mid, age_days, tier="episodic", frequency=0, recall_hits=0,
            metadata_json=None, consolidated_at=None, deleted_at=None,
            deleted_reason=None, superseded_by=None, ttl_seconds=None):
    now = int(time.time())
    created = now - int(age_days * 86400)
    conn.execute(
        "INSERT INTO memories "
        "(id, tier, namespace, agent, kind, content, metadata_json, importance, "
        " frequency, created_at, updated_at, ttl_seconds, deleted_at, "
        " deleted_reason, superseded_by, recall_hits, consolidated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (mid, tier, "world", None, "note", f"lvp row {mid}", metadata_json,
         0.3, frequency, created, created, ttl_seconds, deleted_at,
         deleted_reason, superseded_by, recall_hits, consolidated_at),
    )
    conn.commit()


_BASE_MEMORIES_COLS = [
    "id TEXT PRIMARY KEY",
    "tier TEXT NOT NULL",
    "namespace TEXT NOT NULL",
    "kind TEXT NOT NULL",
    "content TEXT NOT NULL",
    "metadata_json TEXT",
    "importance REAL NOT NULL",
    "frequency INTEGER DEFAULT 0",
    "created_at INTEGER NOT NULL",
    "updated_at INTEGER NOT NULL",
    "deleted_at INTEGER",
    "superseded_by TEXT",
]


def _raw_memories_db(path, extra_cols=(), drop=()):
    """Hand-built memories table with an exact column subset (no FTS, no
    migrations) so degrade tests can pin pre-v3/v4/v6/v7/v8 behavior without
    fighting _guarded_add_column."""
    drop = set(drop)
    cols = [c for c in _BASE_MEMORIES_COLS if c.split()[0] not in drop]
    cols += list(extra_cols)
    conn = sqlite3.connect(path)
    conn.execute(f"CREATE TABLE memories ({', '.join(cols)})")
    conn.commit()
    return conn


def _insert_raw(conn, mid, age_days, **overrides):
    now = int(time.time())
    created = now - int(age_days * 86400)
    vals = {
        "id": mid, "tier": "episodic", "namespace": "world", "kind": "note",
        "content": f"lvp raw row {mid}", "importance": 0.3, "frequency": 0,
        "created_at": created, "updated_at": created,
    }
    vals.update(overrides)
    cols = ", ".join(vals)
    ph = ", ".join("?" for _ in vals)
    conn.execute(f"INSERT INTO memories ({cols}) VALUES ({ph})", list(vals.values()))
    conn.commit()


# --- 1. criterion 6: classification + exemptions ----------------------------


def test_low_value_purge_criterion6(nm, tmp_path):
    path = str(tmp_path / "lvp_c6.db")
    _make_migrated_db(path)
    conn = sqlite3.connect(path)
    try:
        now = time.time()
        old_deleted = int(now - 86400)
        # targets: 91d old, never-recalled, never frequency-incremented
        _insert(conn, "purge-me", 91.0)
        _insert(conn, "purge-working", 91.0, tier="working")
        # survivors
        _insert(conn, "recalled", 91.0, recall_hits=2)  # hit counter > 0
        _insert(conn, "core-old", 91.0, tier="core")  # exempt tier
        _insert(conn, "provenance-old", 91.0,
                metadata_json=json.dumps({"provenance": ["a", "b"]}))
        _insert(conn, "consolidated-old", 91.0,
                consolidated_at=now - 86400)  # already consolidated
        _insert(conn, "fresh", 10.0)  # under the age floor
        _insert(conn, "learned-old", 91.0, tier="learned")  # tier not targeted
        _insert(conn, "superseded-old", 91.0, superseded_by="purge-me")
        # already-tombstoned: untouched, existing reason NOT overwritten
        _insert(conn, "tombstoned-old", 91.0, deleted_at=old_deleted,
                deleted_reason="auto-merged sim=0.93 into=x")

        status = nm.low_value_purge(conn, now)
        conn.commit()
        rows = {r[0]: r for r in conn.execute(
            "SELECT id, deleted_at, deleted_reason FROM memories").fetchall()}
    finally:
        conn.close()

    assert status == "purged=2"  # purge-me + purge-working, nothing else
    for mid in ("purge-me", "purge-working"):
        assert rows[mid][1] is not None, mid  # tombstoned (never hard-deleted)
        assert rows[mid][2] == "low-value purge", mid
    for survivor in ("recalled", "core-old", "provenance-old",
                     "consolidated-old", "fresh", "learned-old",
                     "superseded-old"):
        assert rows[survivor][1] is None, survivor  # still live
    # tombstone convention: no row was deleted, the pre-existing tombstone
    # kept its own stamp
    assert len(rows) == 10  # tombstone-only: every seeded row is still present
    assert rows["tombstoned-old"] == ("tombstoned-old", old_deleted,
                                      "auto-merged sim=0.93 into=x")


# --- 2. never-incremented frequency predicate -------------------------------


def test_low_value_purge_frequency_predicate(nm, tmp_path):
    """Baseline at INSERT is 0 (schema default; every production INSERT
    omits the column -- evidence comment in nightly_maintenance.py); a row
    frequency-incremented above that baseline (near-dupe fold or co-recall)
    survives."""
    path = str(tmp_path / "lvp_freq.db")
    _make_migrated_db(path)
    conn = sqlite3.connect(path)
    try:
        _insert(conn, "freq-baseline", 91.0, frequency=0)    # -> purged
        _insert(conn, "freq-null", 91.0, frequency=None)     # -> purged (defensive)
        _insert(conn, "freq-folded", 91.0, frequency=1)      # survives (one bump)
        _insert(conn, "freq-co-recalled", 91.0, frequency=5)  # survives
        status = nm.low_value_purge(conn, time.time())
        conn.commit()
        rows = {r[0]: r[1] for r in conn.execute(
            "SELECT id, deleted_at FROM memories").fetchall()}
    finally:
        conn.close()

    assert status == "purged=2"
    assert rows["freq-baseline"] is not None
    assert rows["freq-null"] is not None
    assert rows["freq-folded"] is None
    assert rows["freq-co-recalled"] is None


# --- 3. config surface -------------------------------------------------------


def test_low_value_purge_days_from_config(nm, tmp_path, monkeypatch):
    cfg = tmp_path / "heuristics_config.json"
    cfg.write_text(json.dumps({"low_value_purge": {"days": 30}}), encoding="utf-8")
    monkeypatch.setattr(nm, "CONFIG_PATH", str(cfg))
    assert nm._low_value_purge_days() == 30


def test_low_value_purge_days_fallback(nm, tmp_path, monkeypatch):
    # unreadable file -> 90
    monkeypatch.setattr(nm, "CONFIG_PATH", str(tmp_path / "missing_config.json"))
    assert nm._low_value_purge_days() == 90
    # readable file WITHOUT the key (parallel worker not landed yet) -> 90
    cfg = tmp_path / "heuristics_config.json"
    cfg.write_text(json.dumps({"decay_rate": 0.95}), encoding="utf-8")
    monkeypatch.setattr(nm, "CONFIG_PATH", str(cfg))
    assert nm._low_value_purge_days() == 90


def test_low_value_purge_honors_config_days(nm, tmp_path, monkeypatch):
    cfg = tmp_path / "heuristics_config.json"
    cfg.write_text(json.dumps({"low_value_purge": {"days": 30}}), encoding="utf-8")
    monkeypatch.setattr(nm, "CONFIG_PATH", str(cfg))
    path = str(tmp_path / "lvp_days.db")
    _make_migrated_db(path)
    conn = sqlite3.connect(path)
    try:
        _insert(conn, "days-45", 45.0)  # over a 30-day floor -> purged
        _insert(conn, "days-15", 15.0)  # under it -> survives
        status = nm.low_value_purge(conn, time.time())
        conn.commit()
        rows = {r[0]: r[1] for r in conn.execute(
            "SELECT id, deleted_at FROM memories").fetchall()}
    finally:
        conn.close()

    assert status == "purged=1"
    assert rows["days-45"] is not None
    assert rows["days-15"] is None


# --- 4. degrade paths (hand-built column subsets) ---------------------------


def test_low_value_purge_skips_pre_v6(nm, tmp_path):
    """No recall_hits column: "never recalled" is unprovable, so the step
    SKIPs entirely (chosen degrade) and the row survives untouched."""
    path = str(tmp_path / "lvp_prev6.db")
    conn = _raw_memories_db(path, extra_cols=["deleted_reason TEXT"])
    try:
        _insert_raw(conn, "old-unprovable", 91.0)
        status = nm.low_value_purge(conn, time.time())
        row = conn.execute(
            "SELECT deleted_at FROM memories WHERE id='old-unprovable'").fetchone()
    finally:
        conn.close()

    assert status.startswith("skipped: pre-v6")
    assert row[0] is None


def test_low_value_purge_runs_pre_v8_without_consolidated_at(nm, tmp_path):
    """recall_hits present (v6+), consolidated_at absent (pre-v8): the
    consolidation exemption guard is omitted -- consolidation could not have
    stamped the column -- and the purge proceeds normally."""
    path = str(tmp_path / "lvp_prev8.db")
    conn = _raw_memories_db(
        path, extra_cols=["recall_hits INTEGER DEFAULT 0", "deleted_reason TEXT"])
    try:
        _insert_raw(conn, "old-no-v8", 91.0)
        status = nm.low_value_purge(conn, time.time())
        row = conn.execute(
            "SELECT deleted_at, deleted_reason FROM memories WHERE id='old-no-v8'"
        ).fetchone()
    finally:
        conn.close()

    assert status == "purged=1"
    assert row[0] is not None
    assert row[1] == "low-value purge"


def test_low_value_purge_skips_pre_v4(nm, tmp_path):
    """No deleted_at (pre-v4): no tombstone to write -> SKIP, row untouched."""
    path = str(tmp_path / "lvp_prev4.db")
    conn = _raw_memories_db(
        path,
        extra_cols=["recall_hits INTEGER DEFAULT 0", "deleted_reason TEXT"],
        drop=["deleted_at"],
    )
    try:
        _insert_raw(conn, "old-no-v4", 91.0)
        status = nm.low_value_purge(conn, time.time())
        row = conn.execute("SELECT id FROM memories").fetchone()
    finally:
        conn.close()

    assert status.startswith("skipped: pre-v3/v4")
    assert row[0] == "old-no-v4"


# --- 5. main() end-to-end ----------------------------------------------------


def test_main_end_to_end_low_value_purge(nm, tmp_path, monkeypatch, capsys):
    path = str(tmp_path / "lvp_main.db")
    _make_migrated_db(path)
    conn = sqlite3.connect(path)
    try:
        _insert(conn, "lvp-old", 91.0)
        _insert(conn, "lvp-recalled", 91.0, recall_hits=3)
    finally:
        conn.close()

    monkeypatch.setenv("ARK_DB", path)
    monkeypatch.setattr(nm, "DB_PATH", path)  # module reads this global at call time

    rc = nm.main()
    out = capsys.readouterr().out
    assert rc == 0
    assert "low-value purge purged=1" in out

    # commit-before-checkpoint invariant: the tombstone landed in the same
    # transaction as the TTL purge and survived the checkpoint.
    conn = sqlite3.connect(path)
    try:
        rows = dict(conn.execute(
            "SELECT id, deleted_reason FROM memories").fetchall())
        assert rows["lvp-old"] == "low-value purge"
        assert rows["lvp-recalled"] is None  # never hard-deleted, never tombstoned
        conn.execute("PRAGMA integrity_check")
        fts_n = conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0]
        mem_n = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        assert fts_n == mem_n  # FTS rebuild left the mirror consistent
    finally:
        conn.close()