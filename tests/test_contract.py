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
            if r.status_code == 422:
                print(f"DEBUG 422 Error Body: {r.json()}")
            assert r.status_code == 401
            r2 = await ac.post("/api/retain", headers={"X-API-Key": "test-key"}, json={"namespace": "coding", "content": "x"})
            if r2.status_code == 422:
                print(f"DEBUG 422 Error Body: {r2.json()}")
            assert r2.status_code == 200
    finally:
        os.environ.pop("ARK_API_KEY", None)
