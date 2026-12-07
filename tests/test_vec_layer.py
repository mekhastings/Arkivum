"""v4.2 sqlite-vec layer tests.

Sync + KNN narrowing against a temp file DB built through the production
migration path (init_db + apply_schema_migration). Skipped wholesale when
sqlite-vec is not installed -- that is exactly the guarded-import degraded
path production runs (BM25-only), covered implicitly by the rest of the suite.
"""
import asyncio

import pytest

pytest.importorskip("sqlite_vec")

import aiosqlite
from httpx import AsyncClient, ASGITransport

from ark_memory.app import (
    _EMBED_DIM,
    _VEC_TABLE,
    _ann_search,
    _ensure_vec_table,
    _sync_vec_table,
    _vec_needs_resync,
    _vec_to_blob,
    app,
)
from ark_memory.db import init_db, now_ts
from ark_memory.schema_migration import apply_schema_migration


def _unit_vec(dim_index: int) -> list:
    v = [0.0] * _EMBED_DIM
    v[dim_index] = 1.0
    return v


async def _insert_memory(db, mid: str, vec: list | None, superseded_by: str | None = None):
    ts = now_ts()
    await db.execute(
        "INSERT INTO memories(id, tier, namespace, agent, kind, content, metadata_json,"
        " importance, frequency, created_at, updated_at, ttl_seconds, vec, superseded_by)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            mid, "episodic", "world", "test", "note", f"content {mid}", None,
            0.5, 0, ts, ts, None,
            _vec_to_blob(vec) if vec is not None else None,
            superseded_by,
        ),
    )
    await db.commit()


@pytest.fixture
async def vec_db(tmp_path):
    db_path = str(tmp_path / "ark_vec_test.db")
    db = await init_db(db_path)
    await db.close()
    await asyncio.to_thread(apply_schema_migration, db_path)
    db = await aiosqlite.connect(db_path)
    db.row_factory = aiosqlite.Row
    yield db
    await db.close()


@pytest.mark.unit
async def test_sync_and_knn_roundtrip(vec_db):
    await _insert_memory(vec_db, "m1", _unit_vec(0))
    await _insert_memory(vec_db, "m2", _unit_vec(1))
    await _insert_memory(vec_db, "m3", _unit_vec(2), superseded_by="m1")
    assert await _sync_vec_table(vec_db) == 2  # superseded excluded
    hits = await _ann_search(vec_db, _unit_vec(0), 5)
    assert hits[0] == "m1"  # exact match first
    assert set(hits) == {"m1", "m2"}  # superseded never surfaces


@pytest.mark.unit
async def test_sync_skips_wrong_dimension(vec_db):
    await _insert_memory(vec_db, "m1", _unit_vec(0))
    await _insert_memory(vec_db, "bad", [1.0, 0.0, 0.0, 0.0])  # 4-dim legacy row
    assert await _sync_vec_table(vec_db) == 1
    assert await _ann_search(vec_db, _unit_vec(0), 5) == ["m1"]


@pytest.mark.unit
async def test_ann_search_empty_table(vec_db):
    assert await _ensure_vec_table(vec_db)
    assert await _ann_search(vec_db, _unit_vec(0), 5) == []


@pytest.mark.unit
async def test_dimension_guard_blocks_mismatched_table(vec_db):
    # _ensure_vec_table loads the extension and creates the correct table;
    # then swap in a mismatched-dimension table and confirm the guard fires.
    assert await _ensure_vec_table(vec_db)
    await vec_db.execute(f"DROP TABLE {_VEC_TABLE}")
    await vec_db.execute(
        f"CREATE VIRTUAL TABLE {_VEC_TABLE} "
        f"USING vec0(memory_rowid INTEGER PRIMARY KEY, embedding FLOAT[4])"
    )
    assert await _ensure_vec_table(vec_db) is False


# ---------------------------------------------------------------------------
# 2026-12-07 live regressions: the restart exposed three bugs the suite
# missed because the test fixtures set row_factory / never create the vec0
# table, while production connections do neither (or create it out-of-band).
# ---------------------------------------------------------------------------


@pytest.fixture
def vec_env_db(tmp_path, monkeypatch):
    """Isolated file DB via ARK_DB for ASGI-level tests (no API key)."""
    db_path = str(tmp_path / "ark_vec_api.db")
    monkeypatch.setenv("ARK_DB", db_path)
    monkeypatch.delenv("ARK_API_KEY", raising=False)
    return db_path


async def _seed_vec_db(db_path: str, mid: str, dim: int):
    """Build the DB through the production path and insert one memory WITH a
    vector -- the state the backfill leaves behind (vec written, index not
    necessarily synced)."""
    db = await init_db(db_path)
    await db.close()
    await asyncio.to_thread(apply_schema_migration, db_path)
    db = await aiosqlite.connect(db_path)
    try:
        db.row_factory = aiosqlite.Row
        await _insert_memory(db, mid, _unit_vec(dim))
    finally:
        await db.close()


@pytest.mark.unit
async def test_sync_vec_table_without_row_factory(tmp_path):
    """The maintenance loop and lifespan call _sync_vec_table on connections
    WITHOUT row_factory; the old r["vec"]/r["rowid"] access died with
    "tuple indices must be integers or slices, not str" on every cycle that
    had rows to sync. The vec_db fixture sets row_factory, which is exactly
    why the suite stayed green while the live loop failed every cycle."""
    db_path = str(tmp_path / "no_factory.db")
    db = await init_db(db_path)
    await db.close()
    await asyncio.to_thread(apply_schema_migration, db_path)
    db = await aiosqlite.connect(db_path)  # deliberately NO row_factory
    try:
        await _insert_memory(db, "wf1", _unit_vec(1))
        await _insert_memory(db, "wf2", None)
        assert await _sync_vec_table(db) == 1
        cur = await db.execute(f"SELECT COUNT(*) FROM {_VEC_TABLE}")
        assert (await cur.fetchone())[0] == 1
    finally:
        await db.close()


@pytest.mark.unit
async def test_vec_needs_resync_detects_and_clears_drift(vec_db):
    await _insert_memory(vec_db, "d1", _unit_vec(2))
    await _insert_memory(vec_db, "d2", _unit_vec(3), superseded_by="d1")
    assert await _vec_needs_resync(vec_db) is True  # index missing rows
    assert await _sync_vec_table(vec_db) == 1  # superseded excluded
    assert await _vec_needs_resync(vec_db) is False
    # Out-of-band index loss (the live failure mode) reads as drift.
    await vec_db.execute(f"DELETE FROM {_VEC_TABLE}")
    await vec_db.commit()
    assert await _vec_needs_resync(vec_db) is True
    await _sync_vec_table(vec_db)
    assert await _vec_needs_resync(vec_db) is False


@pytest.mark.unit
async def test_export_serializes_with_vec_column(vec_env_db):
    """Review P1 (confirmed live 2026-12-07): on migrated DBs the vec BLOB
    made SELECT * /export 500 (json.dumps cannot serialize bytes). The
    explicit column list must exclude vec -- index state, not content."""
    await _seed_vec_db(vec_env_db, "exp1", 2)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/export", params={"format": "json"})
        assert r.status_code == 200
        rows = r.json()
        assert any(x["id"] == "exp1" for x in rows)
        assert all("vec" not in x for x in rows)
        r2 = await ac.get("/export", params={"format": "md"})
        assert r2.status_code == 200


@pytest.mark.unit
async def test_reindex_resyncs_on_drift(vec_env_db):
    """Live state 2026-12-07: backfill wrote memories.vec but the resync kept
    failing, leaving vec0 empty. reindex used to rebuild only when it wrote
    new vectors -- with none to write it reported rebuilt:false and changed
    nothing, forever."""
    await _seed_vec_db(vec_env_db, "drift1", 3)
    db = await aiosqlite.connect(vec_env_db)
    try:
        assert await _ensure_vec_table(db)  # table exists, empty
    finally:
        await db.close()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/api/admin/reindex")
        assert r.status_code == 200
        assert r.json()["rebuilt"] is True
    db = await aiosqlite.connect(vec_env_db)
    try:
        assert await _ensure_vec_table(db)  # extension load for the vec0 count
        cur = await db.execute(f"SELECT COUNT(*) FROM {_VEC_TABLE}")
        assert (await cur.fetchone())[0] == 1
    finally:
        await db.close()


@pytest.mark.unit
async def test_delete_purges_vec0_row_when_index_exists(vec_env_db):
    """Live 2026-12-07: DELETE /api/memories/{id} committed the delete, then
    500'd on the vec0 cleanup -- _table_exists sees the table in
    sqlite_master, but the DELETE needs the extension loaded on the SAME
    connection ("no such module: vec0"). The ASGI request connection here is
    exactly that: get_db never loads the extension.

    Phase 2: DELETE is a soft delete -- the memories row survives as a
    tombstone (deleted_at stamped), but the vec0 entry must STILL be purged
    immediately (belt-and-braces ANN tombstone exclusion)."""
    await _seed_vec_db(vec_env_db, "vdel1", 4)
    db = await aiosqlite.connect(vec_env_db)
    try:
        assert await _ensure_vec_table(db)
        assert await _sync_vec_table(db) == 1
    finally:
        await db.close()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.delete("/api/memories/vdel1")
        assert r.status_code == 200
        assert r.json() == {"status": "deleted", "id": "vdel1"}
    db = await aiosqlite.connect(vec_env_db)
    try:
        # Row survives the soft delete, stamped with deleted_at.
        cur = await db.execute("SELECT deleted_at FROM memories WHERE id = 'vdel1'")
        row = await cur.fetchone()
        assert row is not None and row[0] is not None
        assert await _ensure_vec_table(db)  # extension load for the vec0 count
        cur = await db.execute(f"SELECT COUNT(*) FROM {_VEC_TABLE}")
        assert (await cur.fetchone())[0] == 0
    finally:
        await db.close()