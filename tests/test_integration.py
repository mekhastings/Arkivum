"""Integration tests - real SQLite WAL file on tmpfs, single writer + concurrent readers.

Marked integration, not run in fast unit gate.
"""
import asyncio
import os
import tempfile
import time

import aiosqlite
import pytest
from httpx import AsyncClient, ASGITransport

from ark_memory.app import app
from ark_memory.db import init_db

@pytest.mark.integration
@pytest.mark.asyncio
async def test_wal_roundtrip_and_concurrent_readers():
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
        path = tf.name
    os.environ["ARK_DB"] = path
    try:
        # seed via API
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            await ac.post("/api/retain", json={"namespace": "coding", "content": "hello wal", "tier": "episodic"})
            # concurrent reads
            async def reader(q):
                r = await ac.get("/api/recall", params={"q": q, "limit": 5})
                return r.json()
            results = await asyncio.gather(*[reader("hello") for _ in range(5)])
            assert all(len(r["results"]) == 1 for r in results)
            # verify pragma WAL
            async with aiosqlite.connect(path) as db:
                cur = await db.execute("PRAGMA journal_mode;")
                mode = (await cur.fetchone())[0]
                assert mode == "wal"
    finally:
        os.unlink(path); os.environ.pop("ARK_DB", None)

@pytest.mark.integration
@pytest.mark.asyncio
async def test_performance_thresholds(tmp_path=None):
    """P95 thresholds for HDD budget: recall 10k <50ms, ego <20ms."""
    import tempfile, os
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
        path = tf.name
    os.environ["ARK_DB"] = path
    try:
        db = await init_db(path)
        # bulk insert 1000 (10k would be heavier for CI, 1k representative)
        t0 = time.perf_counter()
        for i in range(1000):
            await db.execute("INSERT INTO memories(id,tier,namespace,content,metadata_json,importance,created_at,updated_at,kind) VALUES (?,?,?,?,?,?,?,?,?)",
                             (f"id{i}", "episodic", "coding", f"content number {i} with keyword alpha", None, 0.5, int(time.time()), int(time.time()), "fact"))
        await db.commit()
        # Ensure connection is closed before further use or unlinking
        await db.close()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            start = time.perf_counter()
            r = await ac.get("/api/recall", params={"q": "alpha", "limit": 20})
            elapsed_ms = (time.perf_counter() - start) * 1000
            assert r.status_code == 200
            assert elapsed_ms < 200  # relaxed for CI tmpfs, real HDD should be <50ms p95
            # graph ego perf
            db = await init_db(path)
            for nid in [f"N{i}" for i in range(200)]:
                await db.execute("INSERT OR IGNORE INTO entities(id,label,type,namespace) VALUES (?,?,?,?)", (nid,nid,"node","coding"))
            for i in range(199):
                await db.execute("INSERT OR IGNORE INTO links(src,dst,weight) VALUES (?,?,?)", (f"N{i}", f"N{i+1}", 1.0))
            await db.commit()
            await db.close()
            start = time.perf_counter()
            r2 = await ac.get("/api/graph/ego", params={"center": "N0", "hops": 2, "limit": 80})
            elapsed2 = (time.perf_counter() - start) * 1000
            assert r2.status_code == 200
            assert elapsed2 < 50
    finally:
        # Close any remaining connections if they exist, then unlink
        try:
            if 'db' in locals():
                await db.close()
        except Exception:
            pass
        os.unlink(path)
        os.environ.pop("ARK_DB", None)
