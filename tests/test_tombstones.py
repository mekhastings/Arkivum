"""Phase 2 provenance-lite & rollback: tombstone leak tests, restore
round-trip, GC with fixture timestamps, and the additive harness field.

Plan requirement (step 6): a tombstoned memory must not appear in ANY read
surface -- recall (BM25 + ANN candidate filter), boot, graph/ego, export
(json + md). Drives the real ASGI app against an isolated file DB so FTS
triggers and SCHEMA columns behave as in production (get_db re-applies the
canonical SCHEMA, which now carries deleted_at/harness).
"""
import asyncio
import json
import time

import aiosqlite
import pytest
from httpx import ASGITransport, AsyncClient

from ark_memory.app import app
from ark_memory.tombstone_gc import gc_tombstones


@pytest.fixture
def env_db(tmp_path, monkeypatch):
    """Isolated file DB + no API key; returns the DB path for direct SQL."""
    path = str(tmp_path / "tomb_test.db")
    monkeypatch.setenv("ARK_DB", path)
    monkeypatch.delenv("ARK_API_KEY", raising=False)
    return path


async def _retain(ac, content, **kw):
    return await ac.post("/api/retain", json={"namespace": "world", "content": content, **kw})


async def _backdate_deleted(env_db: str, memory_id: str, seconds_ago: int):
    now = int(time.time())
    async with aiosqlite.connect(env_db) as db:
        await db.execute(
            "UPDATE memories SET deleted_at = ? WHERE id = ?",
            (now - seconds_ago, memory_id),
        )
        await db.commit()


@pytest.mark.asyncio
async def test_tombstoned_memory_hidden_from_every_surface(env_db):
    """Per-surface leak tests (plan step 6): recall, boot, graph/ego, export."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await _retain(ac, "sensitive deploy token rotation plan for @alice ops")
        assert r.status_code == 201
        mid = r.json()["id"]
        # Phase 5: retain no longer extracts @mentions into entities; seed the
        # entity row directly (as test_graph_unit does) so the graph/ego
        # tombstone filter below stays exercised.
        async with aiosqlite.connect(env_db) as db:
            await db.execute(
                "INSERT OR IGNORE INTO entities(id,label,type,namespace,memory_id)"
                " VALUES (?,?,?,?,?)",
                ("world:alice", "alice", "mention", "world", mid),
            )
            await db.commit()

        # Visible on every surface before the tombstone.
        assert mid in (await ac.get("/api/recall", params={"q": "sensitive deploy"})).text
        assert mid in (await ac.get("/api/boot")).text
        assert mid in (await ac.get("/export")).text
        assert mid in (await ac.get("/export", params={"format": "md"})).text
        ego = await ac.get("/api/graph/ego", params={"center": "world:alice"})
        assert any(n["id"] == "world:alice" for n in ego.json()["nodes"])

        d = await ac.delete(f"/api/memories/{mid}")
        assert d.status_code == 200
        assert d.json() == {"status": "deleted", "id": mid}  # legacy shape kept

        # Gone from recall (BM25 join + ANN candidate filter).
        assert mid not in (await ac.get("/api/recall", params={"q": "sensitive deploy"})).text
        # Gone from session bootstrap.
        assert mid not in (await ac.get("/api/boot")).text
        # Gone from both export formats (snapshots are live rows only).
        assert mid not in (await ac.get("/export")).text
        assert mid not in (await ac.get("/export", params={"format": "md"})).text
        # Gone from the graph window: the entity survives for provenance, but
        # a tombstoned-memory center is treated as absent (404), matching the
        # "tombstoned rows are absent everywhere" semantics.
        ego2 = await ac.get("/api/graph/ego", params={"center": "world:alice"})
        assert ego2.status_code == 404


@pytest.mark.asyncio
async def test_restore_roundtrip(env_db):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await _retain(ac, "rollback candidate memo for restore roundtrip")
        mid = r.json()["id"]
        assert (await ac.delete(f"/api/memories/{mid}")).status_code == 200
        assert mid not in (await ac.get("/api/recall", params={"q": "rollback candidate"})).text

        rr = await ac.post(f"/api/restore/{mid}")
        assert rr.status_code == 200
        assert rr.json() == {"status": "restored", "id": mid}

        # Live again everywhere: recall surfaces it, tombstone cleared.
        assert mid in (await ac.get("/api/recall", params={"q": "rollback candidate"})).text
        # Restoring a LIVE row is a 404 (nothing to restore).
        assert (await ac.post(f"/api/restore/{mid}")).status_code == 404


@pytest.mark.asyncio
async def test_restore_unknown_and_expired_tombstone_404(env_db):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        assert (await ac.post("/api/restore/doesnotexist")).status_code == 404

        r = await _retain(ac, "stale tombstone beyond the ninety day window")
        mid = r.json()["id"]
        assert (await ac.delete(f"/api/memories/{mid}")).status_code == 200
        # 91 days old: past the 90-day restore window -> 404.
        await _backdate_deleted(env_db, mid, 91 * 86400)
        assert (await ac.post(f"/api/restore/{mid}")).status_code == 404
        # 89 days old: still restorable.
        r2 = await _retain(ac, "fresh enough tombstone memo")
        mid2 = r2.json()["id"]
        assert (await ac.delete(f"/api/memories/{mid2}")).status_code == 200
        await _backdate_deleted(env_db, mid2, 89 * 86400)
        assert (await ac.post(f"/api/restore/{mid2}")).status_code == 200


@pytest.mark.asyncio
async def test_gc_purges_only_expired_tombstones(env_db):
    """Fixture-timestamp GC test (plan validation): exactly the tombstones
    older than 90 days are hard-deleted; live and fresh-tombstone rows stay.
    Drives the same gc_tombstones() the deployment calls."""
    now = int(time.time())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r_old = await _retain(ac, "tombstone that will expire and be garbage collected")
        r_fresh = await _retain(ac, "tombstone still inside the restore window")
        r_live = await _retain(ac, "row that was never deleted at all")
        old, fresh, live = r_old.json()["id"], r_fresh.json()["id"], r_live.json()["id"]
        assert (await ac.delete(f"/api/memories/{old}")).status_code == 200
        assert (await ac.delete(f"/api/memories/{fresh}")).status_code == 200
        await _backdate_deleted(env_db, old, 91 * 86400)

        purged = gc_tombstones(env_db, now=now)
        assert purged == 1
        # Idempotent re-run.
        assert gc_tombstones(env_db, now=now) == 0

        # The expired tombstone is physically gone: restore 404s and direct
        # SQL proves the purge (not just read-path hiding).
        assert (await ac.post(f"/api/restore/{old}")).status_code == 404
        async with aiosqlite.connect(env_db) as db:
            cur = await db.execute("SELECT id, deleted_at FROM memories")
            rows = {row[0]: row[1] for row in await cur.fetchall()}
        assert old not in rows               # hard-deleted by GC
        assert rows[fresh] is not None       # still tombstoned, inside window
        assert rows[live] is None            # untouched


def _mcp_text(result) -> str:
    """Unwrap an mcp CallToolResult (or legacy list) to its text payload."""
    content = getattr(result, "content", result)
    if isinstance(content, (list, tuple)):
        return "".join(getattr(c, "text", str(c)) for c in content)
    return str(content)


async def _make_migrated_db(path: str):
    """Build a file DB through the production migration path so the v3/v4
    columns (superseded_by, deleted_at, ...) exist -- merge guards refuse on
    pre-v3 DBs, which the canonical raw SCHEMA lacks."""
    from ark_memory.db import init_db
    from ark_memory.schema_migration import apply_schema_migration
    db = await init_db(path)
    await db.close()
    await asyncio.to_thread(apply_schema_migration, path)


@pytest.mark.asyncio
async def test_mcp_direct_surfaces_hide_tombstones(monkeypatch, tmp_path):
    """The MCP direct-DB path (writer host + embedded /mcp mode) is a read
    surface too: recall, boot, graph_ego, merge and feedback must all treat
    tombstoned rows as absent -- REST parity (review findings H1/M2/L1)."""
    pytest.importorskip("mcp")
    import ark_memory.mcp as mcpmod

    db_path = str(tmp_path / "tomb_mcp.db")
    monkeypatch.setenv("ARK_DB", db_path)
    monkeypatch.delenv("ARK_API_KEY", raising=False)
    await _make_migrated_db(db_path)
    monkeypatch.delenv("ARK_MEMORY_URL", raising=False)
    monkeypatch.setattr(mcpmod, "_use_http_proxy", lambda: None)  # force direct DB
    server = mcpmod.create_mcp_server()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await _retain(ac, "bait memo for the mcp direct surfaces @bob")
        mid = r.json()["id"]
        other = (await _retain(ac, "second bait memo for mcp merge checks")).json()["id"]

    # Visible on every surface before the tombstone.
    assert mid in _mcp_text(await server.call_tool("recall", {"q": "bait memo mcp direct", "namespace": "world"}))
    assert mid in _mcp_text(await server.call_tool("boot", {"namespace": "world"}))
    assert "world:bob" in _mcp_text(await server.call_tool("graph_ego", {"center": "world:bob", "namespace": "world"}))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        assert (await ac.delete(f"/api/memories/{mid}")).status_code == 200

    # Gone from recall + boot.
    assert mid not in _mcp_text(await server.call_tool("recall", {"q": "bait memo mcp direct", "namespace": "world"}))
    assert mid not in _mcp_text(await server.call_tool("boot", {"namespace": "world"}))
    # graph_ego: a tombstoned-memory center is absent (parity with REST 404).
    assert "center not found" in _mcp_text(await server.call_tool("graph_ego", {"center": "world:bob", "namespace": "world"}))
    # merge with a tombstoned id refuses (would hide the old row with no undo).
    m_out = json.loads(_mcp_text(await server.call_tool("merge", {"old_id": other, "new_id": mid})))
    assert m_out == {"error": "memory not found"}
    # feedback on a tombstoned id is a not-found (no existence oracle).
    f_out = json.loads(_mcp_text(await server.call_tool("feedback", {"memory_id": mid, "score": 1})))
    assert f_out.get("error") == "memory not found"


@pytest.mark.asyncio
async def test_merge_and_feedback_reject_tombstoned_ids(tmp_path, monkeypatch):
    """Review M2/L1: tombstoned ids behave as absent on the mutation paths --
    merging with a tombstoned canonical would hide the old row from every read
    path with no undo, and feedback on a deleted row is an id-existence oracle."""
    db_path = str(tmp_path / "tomb_merge.db")
    monkeypatch.setenv("ARK_DB", db_path)
    monkeypatch.delenv("ARK_API_KEY", raising=False)
    await _make_migrated_db(db_path)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        a = (await _retain(ac, "merge source row for tombstone rejection")).json()["id"]
        b = (await _retain(ac, "tombstoned canonical row for merge rejection")).json()["id"]
        c = (await _retain(ac, "live canonical row for merge acceptance")).json()["id"]
        assert (await ac.delete(f"/api/memories/{b}")).status_code == 200

        # tombstoned new_id -> 404 (the canonical must be live).
        assert (await ac.post("/api/merge", json={"old_id": a, "new_id": b})).status_code == 404
        # tombstoned old_id -> 404 (deleted rows are absent).
        assert (await ac.post("/api/merge", json={"old_id": b, "new_id": c})).status_code == 404
        # a live pair still merges.
        assert (await ac.post("/api/merge", json={"old_id": a, "new_id": c})).status_code == 200

        # feedback: tombstoned 404s, live still works.
        d = (await _retain(ac, "feedback target row for tombstone rejection")).json()["id"]
        e = (await _retain(ac, "feedback target row for live acceptance")).json()["id"]
        assert (await ac.delete(f"/api/memories/{d}")).status_code == 200
        assert (await ac.post("/api/feedback", json={"memory_id": d, "score": 1})).status_code == 404
        assert (await ac.post("/api/feedback", json={"memory_id": e, "score": 1})).status_code == 200


@pytest.mark.asyncio
async def test_harness_recorded_verbatim_and_additive(env_db):
    """Phase 2 step 5: client-declared harness label stored verbatim; legacy
    requests without it keep working (additive-only contract)."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await _retain(ac, "memo written by a specific harness", harness="codex-cli")
        assert r.status_code == 201
        mid = r.json()["id"]
        rows = (await ac.get("/export")).json()
        row = next(x for x in rows if x["id"] == mid)
        assert row["harness"] == "codex-cli"

        r2 = await _retain(ac, "legacy shaped retain without harness")
        assert r2.status_code == 201
        rows2 = (await ac.get("/export")).json()
        row2 = next(x for x in rows2 if x["id"] == r2.json()["id"])
        assert row2["harness"] is None


# ---------------------------------------------------------------------------
# Remediation Phase 1: migration v7 adds memories.deleted_reason (why a row
# was tombstoned; set by merge_apply auto-merges, NULL for manual deletes).
# Both tests skip cleanly if the parallel v7 migration is not on disk yet --
# never fabricate the migration here.
# ---------------------------------------------------------------------------


def _migration_v7_present(db_path: str) -> bool:
    """user_version >= 7 AND the deleted_reason column exists (belt and
    braces: the version bump is only set after _migrate_v7 verification)."""
    import sqlite3

    conn = sqlite3.connect(db_path)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0] or 0
        cols = [row[1] for row in conn.execute("PRAGMA table_info(memories)").fetchall()]
    finally:
        conn.close()
    return version >= 7 and "deleted_reason" in cols


@pytest.mark.asyncio
async def test_v7_migration_adds_deleted_reason(tmp_path, monkeypatch):
    """A DB built through the production migration path must carry
    memories.deleted_reason (TEXT, additive) at user_version >= 7."""
    db_path = str(tmp_path / "tomb_v7.db")
    monkeypatch.setenv("ARK_DB", db_path)
    monkeypatch.delenv("ARK_API_KEY", raising=False)
    await _make_migrated_db(db_path)
    if not _migration_v7_present(db_path):
        pytest.skip("migration v7 not yet on disk (deleted_reason absent)")
    import sqlite3

    conn = sqlite3.connect(db_path)
    try:
        cols = {row[1]: row for row in conn.execute("PRAGMA table_info(memories)").fetchall()}
    finally:
        conn.close()
    assert "deleted_reason" in cols
    assert cols["deleted_reason"][2].upper() == "TEXT"


@pytest.mark.asyncio
async def test_deleted_reason_roundtrip(env_db):
    """deleted_at + deleted_reason round-trip exactly through SQL, and the
    tombstoned row stays PHYSICALLY present (soft delete -- only GC purge
    removes rows). A second untouched row reads deleted_reason IS NULL."""
    await _make_migrated_db(env_db)
    if not _migration_v7_present(env_db):
        pytest.skip("migration v7 not yet on disk (deleted_reason absent)")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        mid = (await _retain(ac, "row destined for auto-merge tombstoning")).json()["id"]
        mid2 = (await _retain(ac, "plain row never tombstoned")).json()["id"]
    reason = "auto-merged sim=0.95 into=x2"
    ts = int(time.time())
    async with aiosqlite.connect(env_db) as db:
        await db.execute(
            "UPDATE memories SET deleted_at = ?, deleted_reason = ? WHERE id = ?",
            (ts, reason, mid),
        )
        await db.commit()
        cur = await db.execute(
            "SELECT deleted_at, deleted_reason FROM memories WHERE id = ?", (mid,)
        )
        row = await cur.fetchone()
        # Round-trips exactly AND the row is still physically present.
        assert row is not None
        assert row[0] == ts
        assert row[1] == reason
        # Untouched row: no tombstone, no reason.
        cur = await db.execute(
            "SELECT deleted_at, deleted_reason FROM memories WHERE id = ?", (mid2,)
        )
        row2 = await cur.fetchone()
        assert row2 is not None
        assert row2[0] is None
        assert row2[1] is None