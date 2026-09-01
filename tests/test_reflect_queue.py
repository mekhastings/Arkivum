import pytest
from httpx import AsyncClient, ASGITransport
from ark_memory.app import app

@pytest.mark.unit
@pytest.mark.asyncio
async def test_reflect_queues_without_llm():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/api/reflect", params={"namespace": "coding", "goal": "summarize"})
        assert r.status_code == 200
        rid = r.json()["id"]
        assert r.json()["status"] == "pending"
        r2 = await ac.get(f"/api/reflect/{rid}")
        assert r2.status_code == 200
        assert r2.json()["status"] == "pending"
        r3 = await ac.get("/api/reflect", params={"namespace": "coding"})
        assert any(j["id"] == rid for j in r3.json()["jobs"])
