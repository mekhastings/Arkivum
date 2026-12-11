"""WP1: tier visibility in the retain response (additive fields only).

Contract under test:
  * a client can tell when its requested tier was server-gated/adjusted:
    every created (201) and duplicate (200) response carries additive
    "requested_tier" and "tier_adjusted" keys;
  * gating/storage behavior is unchanged: tier="learned" is still ignored
    (promotion-only), tier="episodic" is still honored, and the legacy
    {id, duplicate, tier, redacted} response keys are untouched.
"""
import os
import sqlite3

import pytest
from httpx import AsyncClient, ASGITransport

from ark_memory.app import app


@pytest.fixture
def env_db(tmp_path, monkeypatch):
    """Isolated file DB + no API key; returns the DB path for direct SQL."""
    path = str(tmp_path / "tier_visibility_test.db")
    monkeypatch.setenv("ARK_DB", path)
    monkeypatch.delenv("ARK_API_KEY", raising=False)
    return path


async def _make_migrated_db(path: str):
    """Build the file DB through the production migration path so the v3
    dedup columns (hash_sha256/superseded_by) exist (mirrors
    tests/test_retain_batch.py; ASGITransport does not trigger lifespan)."""
    import asyncio

    from ark_memory.db import init_db
    from ark_memory.schema_migration import apply_schema_migration
    db = await init_db(path)
    await db.close()
    await asyncio.to_thread(apply_schema_migration, path)


def _stored_tier(db_path: str, mem_id: str) -> str:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT tier FROM memories WHERE id = ?", (mem_id,)
        ).fetchone()
    finally:
        conn.close()
    return row[0]


@pytest.mark.asyncio
async def test_learned_tier_request_is_gated_and_reported(env_db):
    """tier="learned" is accepted by the request model but server-gated at
    retain: the stored tier is NOT learned, and the client is told."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/api/retain", json={
            "namespace": "world",
            "content": "wp1 learned gate row visibility",
            "tier": "learned",
        })
        assert r.status_code == 201
        body = r.json()
        assert body["requested_tier"] == "learned"
        assert body["tier_adjusted"] is True
        # server policy decided the actual tier (default fact -> episodic)
        assert body["tier"] != "learned"
        assert body["tier"] == _stored_tier(env_db, body["id"])


@pytest.mark.asyncio
async def test_episodic_tier_request_is_honored(env_db):
    """Explicit tier="episodic" is honored; tier_adjusted is False."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/api/retain", json={
            "namespace": "world",
            "content": "wp1 episodic honored row visibility",
            "tier": "episodic",
        })
        assert r.status_code == 201
        body = r.json()
        assert body["requested_tier"] == "episodic"
        assert body["tier_adjusted"] is False
        assert body["tier"] == "episodic"
        assert body["tier"] == _stored_tier(env_db, body["id"])


@pytest.mark.asyncio
async def test_duplicate_response_carries_visibility_fields(env_db):
    """Duplicate retain: additive fields present, computed against the
    existing record's tier; legacy {id, duplicate} keys intact."""
    await _make_migrated_db(env_db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        first = await ac.post("/api/retain", json={
            "namespace": "world",
            "content": "wp1 duplicate visibility row",
        })
        assert first.status_code == 201
        assert first.json()["duplicate"] is False

        second = await ac.post("/api/retain", json={
            "namespace": "world",
            "content": "wp1 duplicate visibility row",
            "tier": "learned",
        })
        assert second.status_code == 200
        body = second.json()
        # legacy keys intact
        assert body["id"] == first.json()["id"]
        assert body["duplicate"] is True
        assert body["tier"] == "episodic"
        # additive WP1 fields vs the existing record's tier
        assert body["requested_tier"] == "learned"
        assert body["tier_adjusted"] is True
        assert body["redacted"] is False
        # batch-only "status" key still stripped by the single endpoint
        assert "status" not in body


@pytest.mark.asyncio
async def test_no_tier_requested_reports_absent(env_db):
    """No explicit tier: requested_tier is null, tier_adjusted is False
    (nothing was requested, nothing was adjusted)."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/api/retain", json={
            "namespace": "world",
            "content": "wp1 no tier row visibility",
        })
        assert r.status_code == 201
        body = r.json()
        assert body["requested_tier"] is None
        assert body["tier_adjusted"] is False