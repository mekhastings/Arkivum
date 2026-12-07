"""Phase 0 F5: atomic feedback increments (no lost updates) + dedup/404 contract."""
import asyncio

import pytest
from httpx import AsyncClient, ASGITransport

from ark_memory.app import app


@pytest.mark.unit
@pytest.mark.asyncio
async def test_feedback_increments_dedups_and_404s():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/api/retain", json={"namespace": "coding", "content": "feedback target zeta"})
        assert r.status_code == 201
        mid = r.json()["id"]

        r2 = await ac.post("/api/feedback", json={"memory_id": mid, "score": 1})
        assert r2.status_code == 200
        assert r2.json()["status"] == "ok"
        assert r2.json()["importance"] == pytest.approx(0.55)

        # same (ip, memory_id, hour) bucket -> dedup, no second increment
        r3 = await ac.post("/api/feedback", json={"memory_id": mid, "score": 1})
        assert r3.status_code == 200
        assert r3.json()["status"] == "duplicate"

        # unknown memory -> 404 (atomic UPDATE rowcount path)
        r4 = await ac.post("/api/feedback", json={"memory_id": "deadbeef000", "score": 1})
        assert r4.status_code == 404


@pytest.mark.unit
@pytest.mark.asyncio
async def test_feedback_concurrent_increments_both_land():
    """F5 regression: the old read-then-write-absolute dropped concurrent
    votes. Two concurrent +1 votes (dedup cleared) must BOTH land: 0.5 -> 0.6.

    Runs against a temp FILE DB (WAL + busy_timeout, the production config):
    the shared-mem test DB uses cache=shared, where a second concurrent writer
    gets an immediate SQLITE_LOCKED ("database table is locked") instead of
    busy-waiting -- an artifact of the test transport, not of the write path."""
    import os
    import tempfile

    import ark_memory.app as appmod

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
        path = tf.name
    os.environ["ARK_DB"] = path
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            r = await ac.post("/api/retain", json={"namespace": "coding", "content": "concurrent feedback target eta"})
            assert r.status_code == 201
            mid = r.json()["id"]

            # Neutralize the in-process dedup lookup so BOTH votes reach the
            # atomic UPDATE regardless of thread scheduling. (Clearing the
            # dict is not enough: the check runs after the full get_db
            # dependency round-trips, so one request can record before the
            # other checks -- observed as a spurious "duplicate".)
            class _NoDedup(dict):
                def __contains__(self, k):
                    return False

            saved = appmod._feedback_seen
            appmod._feedback_seen = _NoDedup()
            try:
                res = await asyncio.gather(
                    ac.post("/api/feedback", json={"memory_id": mid, "score": 1}),
                    ac.post("/api/feedback", json={"memory_id": mid, "score": 1}),
                )
                assert all(x.status_code == 200 for x in res), [x.text for x in res]
                assert all(x.json()["status"] == "ok" for x in res), [x.json() for x in res]

                # final importance reflects BOTH increments
                r2 = await ac.get("/api/recall", params={"q": "concurrent feedback", "namespace": "coding"})
                assert r2.status_code == 200
                results = r2.json()["results"]
                assert len(results) == 1
                assert results[0]["importance"] == pytest.approx(0.6)
            finally:
                appmod._feedback_seen = saved
    finally:
        os.unlink(path)
        os.environ.pop("ARK_DB", None)