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

from ark_memory.app import (
    _EMBED_DIM,
    _VEC_TABLE,
    _ann_search,
    _ensure_vec_table,
    _sync_vec_table,
    _vec_to_blob,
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