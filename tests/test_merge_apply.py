"""merge_apply (Phase 1 auto-merge worker) + merge_ops unit tests.

Fixture builds a tmp file DB through the production path (init_db +
apply_schema_migration) and then guards the migration v7 columns in itself
via guarded ALTERs, so the tests are green regardless of whether v7 has
landed on disk yet. Nothing here ever touches a DB outside tmp_path.
"""
import asyncio
import glob
import json
import os
import sqlite3
import time

import pytest

from ark_memory.db import init_db
from ark_memory.merge_apply import load_min_sim, run
from ark_memory.merge_ops import (
    MERGE_SUPERSEDE_SQL,
    TOMBSTONE_SQL,
    MergeError,
    auto_merge_reason,
    check_mergeable,
)
from ark_memory.schema_migration import apply_schema_migration

pytestmark = pytest.mark.unit


def _ensure_v7_columns(conn):
    """Add the migration v7 columns if absent (guarded ALTERs).

    v7 adds memories.deleted_reason, merge_suggestions.applied_at and
    merge_suggestions.applied_by. The orchestrator lands v7 in parallel with
    these tests; this helper keeps the fixture green either way.
    """
    mem_cols = {r[1] for r in conn.execute("PRAGMA table_info(memories)")}
    if "deleted_reason" not in mem_cols:
        conn.execute("ALTER TABLE memories ADD COLUMN deleted_reason TEXT")
    sugg_cols = {r[1] for r in conn.execute("PRAGMA table_info(merge_suggestions)")}
    if "applied_at" not in sugg_cols:
        conn.execute("ALTER TABLE merge_suggestions ADD COLUMN applied_at REAL")
    if "applied_by" not in sugg_cols:
        conn.execute("ALTER TABLE merge_suggestions ADD COLUMN applied_by TEXT")
    conn.commit()


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "ark_merge_test.db")

    async def _build():
        handle = await init_db(path)
        await handle.close()
        await asyncio.to_thread(apply_schema_migration, path)

    asyncio.run(_build())
    conn = sqlite3.connect(path)
    _ensure_v7_columns(conn)
    yield path, conn
    conn.close()


def _add_memory(conn, mid, namespace="world", deleted_at=None, superseded_by=None):
    ts = time.time()
    conn.execute(
        "INSERT INTO memories(id, tier, namespace, agent, kind, content, metadata_json,"
        " importance, frequency, created_at, updated_at, ttl_seconds, deleted_at,"
        " superseded_by) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            mid, "episodic", namespace, "test", "note", f"content of {mid}", None,
            0.5, 1, ts, ts, None, deleted_at, superseded_by,
        ),
    )
    conn.commit()


def _add_suggestion(conn, old_id, new_id, similarity, namespace="world",
                    status="pending", kind="dup"):
    conn.execute(
        "INSERT INTO merge_suggestions(old_id, new_id, namespace, similarity,"
        " status, created_at, kind) VALUES (?,?,?,?,?,?,?)",
        (old_id, new_id, namespace, similarity, status, time.time(), kind),
    )
    conn.commit()


def _audit_files(tmp_path):
    return glob.glob(
        os.path.join(str(tmp_path / "backups"), "merged-away-*-W*.md")
    )


def test_apply_at_threshold(db, tmp_path, monkeypatch):
    path, conn = db
    monkeypatch.setenv("ARK_BACKUP_DIR", str(tmp_path / "backups"))
    _add_memory(conn, "old1")
    _add_memory(conn, "new1")
    _add_suggestion(conn, "old1", "new1", 0.95)

    result = run(path, min_sim=0.92, now=1_000_000.0)

    assert result["applied"] == 1
    assert result["skipped"] == 0
    assert result["pending_total"] == 1

    old = conn.execute(
        "SELECT deleted_at, deleted_reason, superseded_by FROM memories WHERE id='old1'"
    ).fetchone()
    assert old[0] is not None
    assert "auto-merged" in old[1]
    assert "new1" in old[1]
    assert old[2] == "new1"

    sugg = conn.execute(
        "SELECT status, applied_at, applied_by FROM merge_suggestions"
        " WHERE old_id='old1' AND new_id='new1'"
    ).fetchone()
    assert sugg[0] == "merged"
    assert sugg[1] == pytest.approx(1_000_000.0)
    assert sugg[2] == "auto"

    # The canonical (new) row is untouched: still live, not superseded.
    new = conn.execute(
        "SELECT deleted_at, superseded_by FROM memories WHERE id='new1'"
    ).fetchone()
    assert new == (None, None)

    files = _audit_files(tmp_path)
    assert len(files) == 1
    with open(files[0], encoding="utf-8") as f:
        text = f.read()
    assert "old1" in text
    assert "new1" in text
    assert "content of old1" in text


def test_below_threshold_untouched(db, tmp_path, monkeypatch):
    path, conn = db
    monkeypatch.setenv("ARK_BACKUP_DIR", str(tmp_path / "backups"))
    _add_memory(conn, "old1")
    _add_memory(conn, "new1")
    _add_suggestion(conn, "old1", "new1", 0.91)

    result = run(path, min_sim=0.92)

    assert result["applied"] == 0
    assert result["pending_total"] == 0  # filtered out at collection, not skipped
    sugg = conn.execute(
        "SELECT status, applied_at FROM merge_suggestions WHERE old_id='old1'"
    ).fetchone()
    assert sugg[0] == "pending"
    assert sugg[1] is None
    rows = conn.execute(
        "SELECT deleted_at, superseded_by FROM memories WHERE id='old1'"
    ).fetchone()
    assert rows == (None, None)
    assert _audit_files(tmp_path) == []


def test_cross_namespace_untouched(db):
    path, conn = db
    # Rows live in different namespaces: the join (both rows must equal the
    # suggestion namespace) refuses the merge.
    _add_memory(conn, "old1", namespace="world")
    _add_memory(conn, "new1", namespace="project")
    _add_suggestion(conn, "old1", "new1", 0.99, namespace="world")
    result = run(path, min_sim=0.92)
    assert result["applied"] == 0
    rows = conn.execute(
        "SELECT deleted_at, superseded_by FROM memories"
        " WHERE id IN ('old1', 'new1')"
    ).fetchall()
    assert rows == [(None, None), (None, None)]

    # Variant: rows share a namespace but the SUGGESTION namespace mismatches.
    _add_memory(conn, "old2", namespace="project")
    _add_memory(conn, "new2", namespace="project")
    _add_suggestion(conn, "old2", "new2", 0.99, namespace="world")
    result2 = run(path, min_sim=0.92)
    assert result2["applied"] == 0
    rows2 = conn.execute(
        "SELECT deleted_at, superseded_by FROM memories"
        " WHERE id IN ('old2', 'new2')"
    ).fetchall()
    assert rows2 == [(None, None), (None, None)]


def test_idempotent_second_run(db, tmp_path, monkeypatch):
    path, conn = db
    monkeypatch.setenv("ARK_BACKUP_DIR", str(tmp_path / "backups"))
    _add_memory(conn, "old1")
    _add_memory(conn, "new1")
    _add_suggestion(conn, "old1", "new1", 0.95)

    first = run(path, min_sim=0.92)
    assert first["applied"] == 1
    second = run(path, min_sim=0.92)
    assert second["applied"] == 0
    assert second["pending_total"] == 0
    assert second["entries"] == []

    # Audit heading is written exactly once across both runs.
    files = _audit_files(tmp_path)
    assert len(files) == 1
    with open(files[0], encoding="utf-8") as f:
        text = f.read()
    assert text.count("# Auto-merges week") == 1


def test_tombstoned_new_row_skipped(db):
    path, conn = db
    _add_memory(conn, "old1")
    _add_memory(conn, "new1", deleted_at=time.time())
    _add_suggestion(conn, "old1", "new1", 0.95)

    result = run(path, min_sim=0.92)

    assert result["applied"] == 0
    rows = conn.execute(
        "SELECT deleted_at, superseded_by FROM memories WHERE id='old1'"
    ).fetchone()
    assert rows == (None, None)


def test_superseded_old_row_skipped(db):
    path, conn = db
    _add_memory(conn, "old1", superseded_by="elsewhere")
    _add_memory(conn, "new1")
    _add_suggestion(conn, "old1", "new1", 0.95)

    result = run(path, min_sim=0.92)

    assert result["applied"] == 0
    new = conn.execute(
        "SELECT deleted_at, superseded_by FROM memories WHERE id='new1'"
    ).fetchone()
    assert new == (None, None)
    sugg = conn.execute(
        "SELECT status FROM merge_suggestions WHERE old_id='old1'"
    ).fetchone()
    assert sugg[0] == "pending"


def test_contradiction_kind_never_auto_applied(db, tmp_path, monkeypatch):
    path, conn = db
    monkeypatch.setenv("ARK_BACKUP_DIR", str(tmp_path / "backups"))
    _add_memory(conn, "cold")
    _add_memory(conn, "cnew")
    _add_suggestion(conn, "cold", "cnew", 0.99, kind="contradiction")
    _add_memory(conn, "dold")
    _add_memory(conn, "dnew")
    _add_suggestion(conn, "dold", "dnew", 0.99, kind="dup")

    result = run(path, min_sim=0.92)

    assert result["applied"] == 1  # only the dup suggestion
    cold = conn.execute(
        "SELECT deleted_at, superseded_by FROM memories WHERE id='cold'"
    ).fetchone()
    assert cold == (None, None)
    csugg = conn.execute(
        "SELECT status FROM merge_suggestions WHERE old_id='cold'"
    ).fetchone()
    assert csugg[0] == "pending"
    dold = conn.execute(
        "SELECT deleted_at, superseded_by FROM memories WHERE id='dold'"
    ).fetchone()
    assert dold[0] is not None
    assert dold[1] == "dnew"


def test_check_mergeable_unit():
    live = {"namespace": "world", "superseded_by": None, "deleted_at": None}
    assert check_mergeable(dict(live), dict(live)) is None
    # Missing keys behave like None (pre-migration row mappings).
    assert check_mergeable({"namespace": "world"}, {"namespace": "world"}) is None

    # Check order: tombstoned beats cross_namespace and already_superseded.
    with pytest.raises(MergeError) as excinfo:
        check_mergeable(
            {"namespace": "world", "deleted_at": 1.0, "superseded_by": "x"},
            {"namespace": "project"},
        )
    assert excinfo.value.code == "tombstoned"
    with pytest.raises(MergeError) as excinfo:
        check_mergeable(
            {"namespace": "world"},
            {"namespace": "project", "deleted_at": 2.0},
        )
    assert excinfo.value.code == "tombstoned"

    with pytest.raises(MergeError) as excinfo:
        check_mergeable(
            {"namespace": "world", "superseded_by": "x"},
            {"namespace": "project"},
        )
    assert excinfo.value.code == "cross_namespace"

    with pytest.raises(MergeError) as excinfo:
        check_mergeable(
            {"namespace": "world", "superseded_by": "x"},
            {"namespace": "world"},
        )
    assert excinfo.value.code == "already_superseded"

    assert auto_merge_reason(0.95, "new1") == "auto-merged sim=0.95 into=new1"
    assert MERGE_SUPERSEDE_SQL
    assert TOMBSTONE_SQL


def test_load_min_sim_guarded(tmp_path):
    assert load_min_sim(str(tmp_path / "missing.json")) == 0.92
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"auto_merge_min_sim": 0.2}), encoding="utf-8")
    assert load_min_sim(str(bad)) == 0.92  # sanity clamp -> fallback
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"auto_merge_min_sim": 0.9}), encoding="utf-8")
    assert load_min_sim(str(good)) == 0.9
    empty = tmp_path / "empty.json"
    empty.write_text("{}", encoding="utf-8")
    assert load_min_sim(str(empty)) == 0.92  # key absent -> fallback
