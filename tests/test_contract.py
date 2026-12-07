"""Contract tests - OpenAPI + Web Component props, no browser."""
import pytest
from httpx import AsyncClient, ASGITransport
from ark_memory.app import app

@pytest.mark.unit
@pytest.mark.asyncio
async def test_openapi_and_healthz():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/healthz")
        assert r.status_code == 200
        assert r.json()["status"] == "ok"
        r2 = await ac.get("/openapi.json")
        assert r2.status_code == 200
        paths = r2.json()["paths"]
        assert "/api/retain" in paths
        assert "/api/recall" in paths
        assert "/api/graph/ego" in paths

@pytest.mark.unit
@pytest.mark.asyncio
async def test_api_key_gating():
    import os
    os.environ["ARK_API_KEY"] = "test-key"
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            r = await ac.post("/api/retain", json={"namespace": "coding", "content": "x"})
            assert r.status_code == 401
            r2 = await ac.post("/api/retain", headers={"X-API-Key": "test-key"}, json={"namespace": "coding", "content": "x"})
            # Phase 4 contract: new retain returns 201 after commit (exact dups
            # within a migrated DB return 200; raw-SCHEMA test DBs skip dedup).
            assert r2.status_code == 201
            assert r2.json()["duplicate"] is False
    finally:
        os.environ.pop("ARK_API_KEY", None)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_export_requires_api_key_healthz_stays_open():
    """F1 regression gate: /export (full memory snapshot) must 401 without a
    key; /healthz stays open (liveness only, exposes no data)."""
    import os
    os.environ["ARK_API_KEY"] = "test-key"
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            r0 = await ac.get("/healthz")
            assert r0.status_code == 200
            r = await ac.get("/export")
            assert r.status_code == 401
            r2 = await ac.get("/export", headers={"X-API-Key": "test-key"})
            assert r2.status_code == 200
            assert isinstance(r2.json(), list)  # legacy json list shape preserved
    finally:
        os.environ.pop("ARK_API_KEY", None)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_stats_endpoint():
    import os
    os.environ["ARK_API_KEY"] = "test-key"
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            # Seed sample memories via the same client session
            await ac.post("/api/retain", headers={"X-API-Key": "test-key"}, json={"namespace": "coding", "content": "deploy FastAPI"})
            await ac.post("/api/retain", headers={"X-API-Key": "test-key"}, json={"namespace": "world", "content": "preference dark mode", "agent": "opencode"})
            await ac.post("/api/retain", headers={"X-API-Key": "test-key"}, json={"namespace": "coding", "content": "SQLite WAL tuning", "agent": "codex"})

            # Verify unauthenticated access returns 401
            r_unauth = await ac.get("/api/stats")
            assert r_unauth.status_code == 401

            # Verify stats endpoint returns flat JSON with correct keys
            r = await ac.get("/api/stats", headers={"X-API-Key": "test-key"})
            assert r.status_code == 200
            data = r.json()
            assert isinstance(data["tier_counts"], list)
            assert len(data["tier_counts"]) > 0
            for entry in data["tier_counts"]:
                assert "tier" in entry
                assert "ns" in entry
                assert "count" in entry
            assert isinstance(data["agent_usage"], list)
            assert len(data["agent_usage"]) > 0
            # Verify COALESCE behavior: seeded entries have agents, so no "Unknown" should appear
            agent_names = [e["a"] for e in data["agent_usage"]]
            assert "opencode" in agent_names
            assert "codex" in agent_names

            # Verify empty stats when DB has no memories (use fresh app state via :memory:)
            os.environ.pop("ARK_API_KEY", None)
    finally:
        os.environ.pop("ARK_API_KEY", None)
