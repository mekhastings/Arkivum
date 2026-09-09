"""Unit tests for windowed graph - hops/limit/weight invariants."""
import pytest
import time
import os
import tempfile
import aiosqlite
from httpx import AsyncClient, ASGITransport
from ark_memory.app import app
from ark_memory.db import init_db

@pytest.mark.unit
@pytest.mark.asyncio
async def test_graph_ego_windowing_hops_and_limit():
    # seed via retain + direct db inserts for links
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        # Use temp file DB via env override - for unit we patch ARK_DB via monkeypatch
        pass  # placeholder for isolated logic below - actual test uses file DB

# isolated file DB test for graph invariants (close to question)

@pytest.mark.unit
@pytest.mark.asyncio
async def test_graph_ego_returns_limited_hops_window():
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
        path = tf.name
    os.environ["ARK_DB"] = path
    try:
        db = await init_db(path)
        # create chain A-B-C-D-E with weights
        for nid in ["A","B","C","D","E"]:
            await db.execute("INSERT INTO entities(id,label,type,namespace) VALUES (?,?,?,?)", (nid, nid, "node", "coding"))
        edges = [("A","B",1.0),("B","C",1.0),("C","D",1.0),("D","E",1.0)]
        for s,d,w in edges:
            await db.execute("INSERT INTO links(src,dst,weight) VALUES (?,?,?)", (s,d,w))
        await db.commit()
        await db.close()
        import time
        time.sleep(0.1) # Give aiosqlite a moment to release the file handle on Windows

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            r = await ac.get("/api/graph/ego", params={"center": "A", "hops": 1, "limit": 10})
            assert r.status_code == 200
            ids = {n["id"] for n in r.json()["nodes"]}
            assert ids == {"A","B"}  # hops=1 only

            r2 = await ac.get("/api/graph/ego", params={"center": "A", "hops": 2, "limit": 10})
            ids2 = {n["id"] for n in r2.json()["nodes"]}
            assert ids2 == {"A","B","C"}

            r3 = await ac.get("/api/graph/ego", params={"center": "A", "hops": 3, "limit": 2})
            # limit=2 should window to 2 closest nodes (A + B) even though 3 hops would be 4 nodes
            assert len(r3.json()["nodes"]) == 2
            assert r3.json()["nodes"][0]["id"] == "A"
    finally:
        try:
            os.unlink(path)
        except PermissionError:
            time.sleep(1.0) # Longer sleep for Windows file release
            os.unlink(path)
        os.environ.pop("ARK_DB", None)

@pytest.mark.unit
@pytest.mark.asyncio
async def test_graph_ego_respects_min_weight_and_namespace():
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
        path = tf.name
    os.environ["ARK_DB"] = path
    try:
        db = await init_db(path)
        for nid, ns in [("X","coding"),("Y","coding"),("Z","music")]:
            await db.execute("INSERT INTO entities(id,label,type,namespace) VALUES (?,?,?,?)", (nid, nid, "node", ns))
        await db.execute("INSERT INTO links(src,dst,weight) VALUES (?,?,?)", ("X","Y",0.9))
        await db.execute("INSERT INTO links(src,dst,weight) VALUES (?,?,?)", ("X","Z",0.1))
        await db.commit(); await db.close()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            r = await ac.get("/api/graph/ego", params={"center": "X", "hops": 1, "limit": 10, "min_weight": 0.5})
            ids = {n["id"] for n in r.json()["nodes"]}
            assert "Z" not in ids  # weight 0.1 filtered
            r2 = await ac.get("/api/graph/ego", params={"center": "X", "hops": 1, "limit": 10, "namespace": "coding"})
            ids2 = {n["id"] for n in r2.json()["nodes"]}
            assert "Z" not in ids2
    finally:
        try:
            os.unlink(path)
        except PermissionError:
            time.sleep(1.0) # Longer sleep for Windows file release
            os.unlink(path)
        os.environ.pop("ARK_DB", None)

@pytest.mark.unit
@pytest.mark.asyncio
async def test_graph_ego_404_for_missing_center():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/graph/ego", params={"center": "missing-id", "hops": 1})
        assert r.status_code == 404
