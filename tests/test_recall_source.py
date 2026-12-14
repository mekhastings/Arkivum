"""Finding 2: recall honesty signalling on /api/recall.

Pins the per-row ``source`` provenance ("fts" / "fts+vector" / "vector") and
the top-level ``low_confidence`` flag, plus the unchanged /api/boot shape.

Fixture notes (why this file does NOT reuse test_recall_unit.py's style):
- env-vars-only is not enough: the base SCHEMA (db.py) has no ``vec`` column
  and migrations run only in lifespan (app.py), NOT under ASGITransport -- so
  the DB is built through the production path (init_db +
  apply_schema_migration) BEFORE any inserts (the _seed_vec_db sequence,
  test_vec_layer.py:119-131).
- file-based DB via ARK_DB (the vec_env_db pattern, test_vec_layer.py:110-116),
  NOT shared-memory ASGI: the FTS5 index is documented inconsistent across
  request boundaries for shared memory (xfail reason, test_recall_unit.py:32).
"""
import asyncio

import httpx
import pytest

pytest.importorskip("sqlite_vec")

import aiosqlite
from httpx import AsyncClient, ASGITransport

from ark_memory import app as app_mod
from ark_memory.app import (
    _EMBED_DIM,
    _ensure_vec_table,
    _sync_vec_table,
    _vec_to_blob,
    app,
)
from ark_memory.db import init_db, now_ts
from ark_memory.schema_migration import apply_schema_migration


def _unit_vec(dim_index: int) -> list:
    v = [0.0] * _EMBED_DIM
    v[dim_index] = 1.0
    return v


async def _insert_memory(
    db, mid: str, content: str, vec: list | None, importance: float = 0.8
):
    """Local insert helper (the test_vec_layer.py:37-50 one hardcodes generic
    content and cannot create the FTS-matchable rows these tests need).
    ``vec=None`` yields an FTS-only row; otherwise store the unit-vector blob."""
    ts = now_ts()
    await db.execute(
        "INSERT INTO memories(id, tier, namespace, agent, kind, content, metadata_json,"
        " importance, frequency, created_at, updated_at, ttl_seconds, vec)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            mid, "episodic", "world", "test", "note", content, None,
            importance, 0, ts, ts, None,
            _vec_to_blob(vec) if vec is not None else None,
        ),
    )
    await db.commit()


def _patch_embed(monkeypatch, handler):
    """test_embed_client.py:17-20 pattern: swap _embed_client for a
    MockTransport-backed AsyncClient and reset the _embed_state breaker dict,
    so no test can hit the real embedder network or trip the breaker cold.
    Also pin MODE="remote": Phase 2 flipped the default to "local", where
    the local fastembed leg would succeed before this stub fires. Every test
    using this helper exercises the REMOTE embedder path -- including the
    embedder-DOWN case, whose intent is the remote handler erroring."""
    monkeypatch.setattr(app_mod, "MODE", "remote")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(app_mod, "_embed_client", client)
    monkeypatch.setattr(app_mod, "_embed_state", {"failures": 0, "open_until": 0.0})


def _embedder_vA():
    """Mock returning row A's OWN unit vector: cosine 1.0, never dropped by
    ``sim < min_sim`` (app.py recall; default min_sim=0.3 since WP-G)."""

    def handler(request):
        return httpx.Response(
            200, json={"data": [{"index": 0, "embedding": _unit_vec(0)}]}
        )

    return handler


def _down_handler(request):
    raise httpx.ConnectError("down")


@pytest.fixture
def recall_env_db(tmp_path, monkeypatch):
    """Isolated file DB via ARK_DB (vec_env_db pattern, no API key)."""
    db_path = str(tmp_path / "ark_recall_source.db")
    monkeypatch.setenv("ARK_DB", db_path)
    monkeypatch.delenv("ARK_API_KEY", raising=False)
    return db_path


async def _seed_locked_fixture(db_path: str):
    """Build + migrate through the production path BEFORE any inserts, then
    insert the locked example rows:

    - Row A (FTS+ANN): matches the query tokens AND carries vec vA
    - Row B (FTS-only): matches the query tokens, vec=None
    - Row C (ANN-only): vec vA but NO query token (AND semantics, app.py:43)

    Finally ensure + sync vec0 explicitly: the vec0 table is NOT
    trigger-maintained, so without _ensure_vec_table + _sync_vec_table the
    index stays empty, _ann_search returns [] and the vector cases would pass
    vacuously."""
    db = await init_db(db_path)
    await db.close()
    await asyncio.to_thread(apply_schema_migration, db_path)
    db = await aiosqlite.connect(db_path)
    try:
        db.row_factory = aiosqlite.Row
        vA = _unit_vec(0)
        await _insert_memory(
            db, "rowA", "zebra deploy checklist for staging environments", vA
        )
        await _insert_memory(
            db, "rowB", "zebra deploy checklist for prod environments", None
        )
        # Contains NO query token (zebra/deploy/checklist) -- ANN-only.
        await _insert_memory(db, "rowC", "quarterly budget review notes", vA)
        assert await _ensure_vec_table(db)
        assert await _sync_vec_table(db) == 2
    finally:
        await db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_recall_source_labels_per_row(recall_env_db, monkeypatch):
    """Case 1: exact-match query over the locked fixture -- A is "fts+vector",
    B (vec=None, pure FTS) is "fts", C (ANN-only) is "vector"; BM25 leg
    present => low_confidence false."""
    await _seed_locked_fixture(recall_env_db)
    _patch_embed(monkeypatch, _embedder_vA())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/recall", params={"q": "zebra deploy checklist"})
    assert r.status_code == 200
    body = r.json()
    by_id = {row["id"]: row for row in body["results"]}
    assert by_id["rowA"]["source"] == "fts+vector"
    assert by_id["rowB"]["source"] == "fts"
    assert by_id["rowC"]["source"] == "vector"
    assert body["low_confidence"] is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_recall_low_confidence_when_all_rows_vector_only(recall_env_db, monkeypatch):
    """Case 2: nonsense query -- "zzzqqqxyz" survives sanitize_fts_query but
    matches nothing (precondition: same locked fixture, embedder mocked, vec0
    synced). Only ANN rows can return, all "vector" => low_confidence true."""
    await _seed_locked_fixture(recall_env_db)
    _patch_embed(monkeypatch, _embedder_vA())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/recall", params={"q": "zzzqqqxyz"})
    assert r.status_code == 200
    body = r.json()
    assert body["results"], "ANN leg must return rows (vec0 synced, embedder mocked)"
    assert all(row["source"] == "vector" for row in body["results"])
    assert body["low_confidence"] is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_recall_embedder_down_keeps_bm25_and_degraded(recall_env_db, monkeypatch):
    """Case 3: embedder unreachable -- ConnectError propagates to embed_texts'
    except branch (ark_memory/app.py -- cite the anchor ``except Exception as
    exc:`` inside ``embed_texts``, not line numbers: they drift with edits)
    -> None, hitting the degraded branch. BM25 rows stay authoritative there:
    low_confidence false alongside degraded true (the two flags have
    different meanings -- do not reconcile them)."""
    await _seed_locked_fixture(recall_env_db)
    _patch_embed(monkeypatch, _down_handler)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/recall", params={"q": "zebra deploy checklist"})
    assert r.status_code == 200
    body = r.json()
    by_id = {row["id"]: row for row in body["results"]}
    # FTS-only row proves source signalling on the degraded path.
    assert by_id["rowB"]["source"] == "fts"
    assert body["low_confidence"] is False
    assert body["degraded"] is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_recall_sanitize_empty_returns_low_confidence_false(recall_env_db):
    """Case 4: punctuation-only query sanitizes to empty FTS -> the sanitize-
    empty return site: {"results": [], "low_confidence": false} exactly."""
    await _seed_locked_fixture(recall_env_db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/recall", params={"q": "..."})
    assert r.status_code == 200
    assert r.json() == {"results": [], "low_confidence": False}


@pytest.mark.unit
@pytest.mark.asyncio
async def test_boot_shape_unchanged(recall_env_db):
    """Case 5: /api/boot is out of contract -- rows carry no "source" key and
    the response carries no "low_confidence" key."""
    await _seed_locked_fixture(recall_env_db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/boot")
    assert r.status_code == 200
    body = r.json()
    assert body["results"], "boot must return the seeded rows"
    assert "low_confidence" not in body
    assert all("source" not in row for row in body["results"])
