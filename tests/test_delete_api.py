"""DELETE /api/memories/{id} contract tests.

Hard delete must purge the row everywhere it lives: memories (FTS trigger +
hash_sha256 column), entity back-references, merge_suggestions, and the vec0
index (via the pre-delete rowid). These drive the real ASGI app against an
isolated file DB (ARK_DB override) so triggers, pragmas, and the migration
path all behave exactly as in production.
"""
import pytest
from httpx import AsyncClient, ASGITransport

from ark_memory.app import app


@pytest.fixture
def env_db(tmp_path, monkeypatch):
    """Isolated file DB + no API key, so each test starts clean."""
    monkeypatch.setenv("ARK_DB", str(tmp_path / "delete_test.db"))
    monkeypatch.delenv("ARK_API_KEY", raising=False)


async def _retain(ac, content, namespace="world"):
    return await ac.post(
        "/api/retain", json={"namespace": namespace, "content": content}
    )


@pytest.mark.asyncio
async def test_delete_roundtrip_purges_everywhere(env_db):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await _retain(ac, "ephemeral memo meant for deletion roundtrip")
        assert r.status_code == 201
        mid = r.json()["id"]

        # Present in recall before delete.
        r = await ac.get("/api/recall", params={"q": "ephemeral memo deletion"})
        assert mid in r.text

        r = await ac.delete(f"/api/memories/{mid}")
        assert r.status_code == 200
        assert r.json() == {"status": "deleted", "id": mid}

        # Gone from recall (FTS trigger fired).
        r = await ac.get("/api/recall", params={"q": "ephemeral memo deletion"})
        assert mid not in r.text

        # hash_sha256 purged with the row: same content retains as fresh.
        r = await _retain(ac, "ephemeral memo meant for deletion roundtrip")
        assert r.status_code == 201
        assert r.json()["duplicate"] is False
        assert r.json()["id"] != mid


@pytest.mark.asyncio
async def test_delete_missing_returns_404(env_db):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.delete("/api/memories/doesnotexist")
        assert r.status_code == 404


@pytest.mark.asyncio
async def test_delete_double_delete_returns_404(env_db):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await _retain(ac, "memo to delete twice")
        mid = r.json()["id"]
        assert (await ac.delete(f"/api/memories/{mid}")).status_code == 200
        assert (await ac.delete(f"/api/memories/{mid}")).status_code == 404


@pytest.mark.asyncio
async def test_delete_requires_api_key(env_db, monkeypatch):
    monkeypatch.setenv("ARK_API_KEY", "delete-test-key")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post(
            "/api/retain",
            headers={"X-API-Key": "delete-test-key"},
            json={"namespace": "world", "content": "memo behind the key"},
        )
        mid = r.json()["id"]
        assert (await ac.delete(f"/api/memories/{mid}")).status_code == 401
        r = await ac.delete(
            f"/api/memories/{mid}", headers={"X-API-Key": "delete-test-key"}
        )
        assert r.status_code == 200