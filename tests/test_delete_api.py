"""DELETE /api/memories/{id} contract tests.

Phase 2: DELETE is a soft delete (tombstone) -- the response shape and the
observable contract are unchanged: the id disappears from recall, a
double-delete 404s, and re-retaining the same content inserts a fresh row
(exact-dedup ignores tombstoned hashes). The row itself survives for the
90-day restore window; physical purge is the nightly GC's job
(tests/test_tombstones.py). These drive the real ASGI app against an
isolated file DB (ARK_DB override) so triggers, pragmas, and the SCHEMA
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
async def test_delete_roundtrip_tombstones_and_dedup_sees_through(env_db):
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

        # Gone from recall (read-path tombstone filter -- the FTS row survives
        # the soft delete by design).
        r = await ac.get("/api/recall", params={"q": "ephemeral memo deletion"})
        assert mid not in r.text

        # Tombstoned hash is invisible to exact-dedup: same content retains
        # as a fresh row (restore remains possible for the old one).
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
async def test_delete_pre_v4_db_hard_deletes(env_db):
    """Review L6: the pre-user_version=4 fallback (no deleted_at column) must
    keep the legacy physical purge -- old deployments never soft-delete. Also
    covers GC's pre-v4 no-op (nothing was ever tombstoned there)."""
    import os
    import sqlite3

    if sqlite3.sqlite_version_info < (3, 35):
        pytest.skip("ALTER TABLE DROP COLUMN needs SQLite 3.35+")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        mid = (await _retain(ac, "legacy hard delete fallback candidate")).json()["id"]
    # Simulate a pre-v4 DB: drop the tombstone column (get_db re-applies
    # CREATE TABLE IF NOT EXISTS, so the column stays gone across requests).
    db_path = os.environ["ARK_DB"]
    conn = sqlite3.connect(db_path)
    conn.execute("ALTER TABLE memories DROP COLUMN deleted_at")
    conn.commit()
    conn.close()

    from ark_memory.tombstone_gc import gc_tombstones
    assert gc_tombstones(db_path) == 0  # pre-v4: GC is a no-op

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.delete(f"/api/memories/{mid}")
        assert r.status_code == 200
        assert r.json() == {"status": "deleted", "id": mid}  # shape unchanged
        assert (await ac.post(f"/api/restore/{mid}")).status_code == 404
        assert mid not in (await ac.get("/api/recall", params={"q": "legacy hard delete"})).text
    # Physical purge: the row is gone from the table entirely.
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM memories WHERE id = ?", (mid,)).fetchone()[0] == 0
    conn.close()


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