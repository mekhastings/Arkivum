"""UI contract: props -> correct /api calls for windowing. Lightweight, no browser E2E."""
import pytest
from httpx import AsyncClient, ASGITransport
from ark_memory.app import app

@pytest.mark.unit
@pytest.mark.asyncio
async def test_ui_views_map_to_api():
    # contract: list view uses /api/recall, graph uses /api/graph/ego with hops/limit
    # verify those routes exist and handle windowing params (already unit-tested, this is UI->API contract)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        # simulate <ark-memory-browser namespace="art" view="graph" hops="2" limit="80" center="A">
        # but center missing -> 404 is expected contract
        r = await ac.get("/api/graph/ego", params={"center": "missing", "hops": 2, "limit": 80})
        assert r.status_code == 404
        # list view contract: recall with namespace
        await ac.post("/api/retain", json={"namespace": "art", "content": "canvas texture", "tier": "core"})
        r2 = await ac.get("/api/recall", params={"q": "canvas", "namespace": "art"})
        assert r2.status_code == 200
        assert r2.json()["results"][0]["namespace"] == "art"
