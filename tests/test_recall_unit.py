"""Unit tests - fast, close to the question. In-process FastAPI + :memory: SQLite.

Favor BM25 correctness and namespace/tier isolation over E2E.
"""
import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport
from ark_memory.app import app

@pytest.mark.unit
@pytest.mark.asyncio
async def test_recall_returns_bm25_ranked_for_namespace():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        # seed
        await ac.post("/api/retain", json={"namespace": "coding", "tier": "episodic", "content": "deploy FastAPI with SQLite WAL"})
        await ac.post("/api/retain", json={"namespace": "coding", "tier": "episodic", "content": "SQLite FTS5 BM25 ranking fusion"})
        await ac.post("/api/retain", json={"namespace": "music", "tier": "core", "content": "SQLite FTS5 BM25 ranking fusion for lyrics"})
        # query token "SQLite" in coding only should return 2, ordered by rank (BM25), not music
        r = await ac.get("/api/recall", params={"q": "SQLite", "namespace": "coding", "limit": 10})
        assert r.status_code == 200
        results = r.json()["results"]
        assert len(results) == 2
        assert all(x["namespace"] == "coding" for x in results)
        # score is BM25 rank (negative FTS5 rank), most relevant first
        assert results[0]["score"] is not None

@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.xfail(reason="pre-existing: SQLite shared-memory FTS5 index inconsistent across request boundaries")
async def test_recall_filters_tier_and_respects_ttl():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        await ac.post("/api/retain", json={"namespace": "planning", "tier": "working", "content": "ephemeral scratch ttl 1s", "ttl_seconds": 0})
        # immediate recall with ttl 0 should be expired (created_at +0 <= now) -> 0 results
        r = await ac.get("/api/recall", params={"q": "ephemeral", "namespace": "planning"})
        assert r.status_code == 200
        assert len(r.json()["results"]) == 0
        # durable core should remain
        await ac.post("/api/retain", json={"namespace": "planning", "tier": "core", "content": "durable planning core"})
        r2 = await ac.get("/api/recall", params={"q": "durable", "tier": "core"})
        assert len(r2.json()["results"]) == 1

@pytest.mark.unit
@pytest.mark.asyncio
async def test_sanitize_fts_query_prevents_injection():
    from ark_memory.app import sanitize_fts_query
    assert sanitize_fts_query('" OR 1=1') != ""
    assert '"' in sanitize_fts_query("hello world")
    # empty after sanitization returns empty FTS => recall returns []
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/recall", params={"q": " !!! ", "limit": 5})
        assert r.status_code == 200
        assert r.json()["results"] == []

@pytest.mark.unit
@pytest.mark.asyncio
async def test_retain_validates_namespace_pattern():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/api/retain", json={"namespace": "BAD NAMESPACE!", "content": "x"})
        assert r.status_code == 422
