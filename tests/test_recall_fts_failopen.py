"""Phase 1 criterion 4/5: recall fail-open across the FTS/ANN legs.

Criterion 4: a query with ZERO FTS matches but >=1 ANN candidate above
min_sim must still return that candidate, flagged ``low_confidence: true``
(before Phase 1 this returned an empty list -- the FTS leg short-circuited).
Criterion 5: zero FTS AND zero ANN must still return an empty result.

Fixture notes (same discipline as test_recall_source.py):
- file-based DB via ARK_DB (never shared memory: FTS5 index consistency),
- built through the production path (init_db + apply_schema_migration) so
  the vec column + vec0 bookkeeping exist, then vec0 explicitly ensured and
  synced -- vec0 is NOT trigger-maintained, so without _sync_vec_table the
  ANN leg would return nothing and criterion 4 would pass vacuously,
- the embedder is stubbed at the ``embed_texts`` module attribute (the exact
  call site the recall handler uses, ``vecs = await embed_texts([q])``),
  following tests/test_backfill_pacing.py:81-90, so no test can touch the
  real embedder network.
"""
import asyncio

import pytest

pytest.importorskip("sqlite_vec")

import aiosqlite
from httpx import ASGITransport, AsyncClient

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

# Nonsense token verified not to collide with the seeded content tokens
# ("alpha beta gamma") -- see test 1's explicit FTS zero-match precondition.
ZERO_FTS_QUERY = "zzxqquunn"


def _unit_vec(dim_index: int) -> list:
    v = [0.0] * _EMBED_DIM
    v[dim_index] = 1.0
    return v


async def _seed_one(db_path: str, mid: str, content: str, vec: list | None):
    """Build + migrate through the production path BEFORE any inserts, then
    insert exactly one memory. ``vec=None`` yields an FTS-only row. Finally
    ensure + sync vec0 so the ANN leg is NOT vacuously empty."""
    db = await init_db(db_path)
    await db.close()
    await asyncio.to_thread(apply_schema_migration, db_path)
    db = await aiosqlite.connect(db_path)
    try:
        db.row_factory = aiosqlite.Row
        ts = now_ts()
        await db.execute(
            "INSERT INTO memories(id, tier, namespace, agent, kind, content, metadata_json,"
            " importance, frequency, created_at, updated_at, ttl_seconds, vec)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                mid, "episodic", "world", "test", "note", content, None,
                0.5, 0, ts, ts, None,
                _vec_to_blob(vec) if vec is not None else None,
            ),
        )
        await db.commit()
        assert await _ensure_vec_table(db)
        assert await _sync_vec_table(db) == (1 if vec is not None else 0)
    finally:
        await db.close()


def _stub_embed_texts(monkeypatch, vec: list | None):
    """Swap ark_memory.app.embed_texts for a deterministic stub (the recall
    handler calls the module global ``embed_texts([q])``). ``vec=None``
    simulates the embedder-down / breaker-open path (return None)."""
    async def fake_embed(texts, leg="query"):
        if vec is None:
            return None
        return [vec] * len(texts)

    monkeypatch.setattr(app_mod, "embed_texts", fake_embed)


@pytest.fixture
def recall_env_db(tmp_path, monkeypatch):
    """Isolated file DB via ARK_DB (recall_env_db pattern, no API key)."""
    db_path = str(tmp_path / "ark_recall_failopen.db")
    monkeypatch.setenv("ARK_DB", db_path)
    monkeypatch.delenv("ARK_API_KEY", raising=False)
    return db_path


@pytest.mark.unit
@pytest.mark.asyncio
async def test_zero_fts_match_returns_ann_candidate_low_confidence(recall_env_db, monkeypatch):
    """Criterion 4: the query matches ZERO FTS rows, but the seeded row's vec
    scores cosine 1.0 against the stubbed query vector (>= default min_sim
    0.3). Recall must fail open: return the ANN candidate with
    low_confidence=true instead of an empty list."""
    await _seed_one(recall_env_db, "fo1", "alpha beta gamma", _unit_vec(0))
    # Precondition, stated not assumed: the query really has zero FTS matches.
    db = await aiosqlite.connect(recall_env_db)
    try:
        cur = await db.execute(
            "SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH ?",
            (ZERO_FTS_QUERY,),
        )
        assert (await cur.fetchone())[0] == 0
    finally:
        await db.close()
    _stub_embed_texts(monkeypatch, _unit_vec(0))  # cosine 1.0 vs the seeded row
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/recall", params={"q": ZERO_FTS_QUERY})
    assert r.status_code == 200
    body = r.json()
    assert len(body["results"]) == 1, (
        "ANN leg must fail open over zero FTS matches (criterion 4)"
    )
    assert body["results"][0]["id"] == "fo1"
    assert body["results"][0]["source"] == "vector"
    assert body["low_confidence"] is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_zero_fts_zero_ann_returns_empty(recall_env_db, monkeypatch):
    """Criterion 5 (ANN-path variant): zero FTS matches AND the ANN leg yields
    nothing (stubbed query vector orthogonal to the seeded row's vec ->
    cosine 0.0 < default min_sim 0.3). Must return empty, low_confidence
    false -- unchanged behavior."""
    await _seed_one(recall_env_db, "fo2", "alpha beta gamma", _unit_vec(0))
    _stub_embed_texts(monkeypatch, _unit_vec(1))  # orthogonal -> cosine 0.0
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/recall", params={"q": ZERO_FTS_QUERY})
    assert r.status_code == 200
    body = r.json()
    assert body["results"] == []
    assert body["low_confidence"] is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_zero_fts_no_embedded_rows_returns_empty(recall_env_db, monkeypatch):
    """Criterion 5 (no-embed variant): zero FTS matches and NO row carries a
    vec at all -> the recall handler's BM25-only early return (no embedded
    rows yet, pre-backfill; NOT a degraded condition). Empty, low_confidence
    false, and the embedder is never consulted (no degraded key needed)."""
    await _seed_one(recall_env_db, "fo3", "alpha beta gamma", None)

    async def _no_embed(texts, leg="query"):
        raise AssertionError("embed_texts must not be called on the BM25-only path")

    monkeypatch.setattr(app_mod, "embed_texts", _no_embed)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/recall", params={"q": ZERO_FTS_QUERY})
    assert r.status_code == 200
    body = r.json()
    assert body["results"] == []
    assert body["low_confidence"] is False
    assert "degraded" not in body


@pytest.mark.unit
@pytest.mark.asyncio
async def test_zero_fts_embedder_down_degraded(recall_env_db, monkeypatch):
    """Documented CURRENT behavior (app.py embedder-down early return):
    embed_texts -> None hits the degraded branch: BM25-only results (empty
    here), degraded=true, low_confidence=false. Both flags coexist on purpose
    -- degraded says the vector leg is unreachable; the BM25 rows stay
    authoritative (matches test_recall_source.py Finding 2 semantics)."""
    await _seed_one(recall_env_db, "fo4", "alpha beta gamma", _unit_vec(0))
    _stub_embed_texts(monkeypatch, None)  # embedder down / breaker open
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/recall", params={"q": ZERO_FTS_QUERY})
    assert r.status_code == 200
    body = r.json()
    assert body["results"] == []
    assert body["degraded"] is True
    assert body["low_confidence"] is False
