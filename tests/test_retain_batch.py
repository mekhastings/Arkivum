"""Phase 3 (Branch A): POST /api/retain_batch -- the hook-spool-flush endpoint.

Contract under test:
  * every item runs the identical single-retain pipeline (scrim, tier policy,
    dedup, entities, pending-queue) via the shared _retain_one core;
  * the batch commits once (durability is all-or-nothing per batch);
  * poison items (never_persist, unexpected errors) are reported per-item and
    never fail the rest of the batch;
  * the SINGLE retain response shape is unchanged (contract gate).
"""
import pytest
from httpx import AsyncClient, ASGITransport

from ark_memory.app import app


@pytest.fixture
def env_db(tmp_path, monkeypatch):
    """Isolated file DB + no API key; returns the DB path for direct SQL."""
    path = str(tmp_path / "batch_test.db")
    monkeypatch.setenv("ARK_DB", path)
    monkeypatch.delenv("ARK_API_KEY", raising=False)
    return path


def _item(content, **kw):
    return {"namespace": "world", "content": content, **kw}


async def _make_migrated_db(path: str):
    """Build the file DB through the production migration path so the v3
    dedup columns (hash_sha256/superseded_by) exist. get_db re-applies the
    raw canonical SCHEMA per request and migrations only run at lifespan
    (which ASGITransport does not trigger) -- without this, dedup is silently
    skipped on these test DBs."""
    import asyncio

    from ark_memory.db import init_db
    from ark_memory.schema_migration import apply_schema_migration
    db = await init_db(path)
    await db.close()
    await asyncio.to_thread(apply_schema_migration, path)


@pytest.mark.asyncio
async def test_batch_creates_all_items_and_is_recallable(env_db):
    items = [_item(f"batch alpha row {i} unique-token-{i}") for i in range(3)]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/api/retain_batch", json={"items": items})
        assert r.status_code == 201
        results = r.json()["results"]
        assert [x["index"] for x in results] == [0, 1, 2]
        assert all(x["status"] == "created" for x in results)
        ids = [x["id"] for x in results]
        assert len(set(ids)) == 3
        # durable: recall sees every row
        out = (await ac.get("/api/recall", params={"q": "batch alpha row unique-token"})).text
        for mid in ids:
            assert mid in out


@pytest.mark.asyncio
async def test_batch_dedup_within_batch_and_against_existing(env_db):
    await _make_migrated_db(env_db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        seed = _item("batch dedup seed row shared-across-paths")
        single = await ac.post("/api/retain", json=seed)
        assert single.status_code == 201
        seed_id = single.json()["id"]

        items = [
            seed,                                    # dup of the pre-existing row
            _item("batch dedup seed row shared-across-paths"),  # dup WITHIN batch (of item 0)
            _item("batch dedup fresh row only-once"),
            _item("batch dedup fresh row only-once"),  # dup within batch (of item 2)
        ]
        r = await ac.post("/api/retain_batch", json={"items": items})
        assert r.status_code == 201
        results = r.json()["results"]
        assert results[0]["status"] == "duplicate" and results[0]["id"] == seed_id
        assert results[1]["status"] == "duplicate" and results[1]["id"] == results[0]["id"]
        assert results[2]["status"] == "created"
        assert results[3]["status"] == "duplicate" and results[3]["id"] == results[2]["id"]
        # no stray inserts: exactly the seed + the one fresh content exist
        import os, sqlite3
        conn = sqlite3.connect(os.environ["ARK_DB"])
        n = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        conn.close()
        assert n == 2


@pytest.mark.asyncio
async def test_batch_never_persist_item_is_isolated(env_db):
    items = [
        _item("batch poison guard row before"),
        _item("batch poison guard row drop me", metadata={"never_persist": True}),
        _item("batch poison guard row after"),
    ]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/api/retain_batch", json={"items": items})
        assert r.status_code == 201
        results = r.json()["results"]
        assert results[0]["status"] == "created"
        assert results[1]["status"] == "rejected"
        assert "never_persist" in results[1]["detail"]
        assert results[2]["status"] == "created"
        # rejected item stored nothing; neighbors survived
        out = (await ac.get("/api/recall", params={"q": "batch poison guard row"})).text
        assert out.count('"id"') >= 2
        assert "drop me" not in out


@pytest.mark.asyncio
async def test_batch_validation_bounds(env_db):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        assert (await ac.post("/api/retain_batch", json={"items": []})).status_code == 422
        assert (await ac.post("/api/retain_batch",
                              json={"items": [_item(f"bound probe {i}") for i in range(101)]})
                ).status_code == 422
        # malformed item fails the whole request up-front (spool flush sends
        # already-validated rows; partial validation is not the contract)
        bad = {"items": [_item("bound probe ok"), {"namespace": "world"}]}
        assert (await ac.post("/api/retain_batch", json=bad)).status_code == 422


@pytest.mark.asyncio
async def test_batch_requires_api_key(env_db, monkeypatch):
    monkeypatch.setenv("ARK_API_KEY", "s3cret-batch")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/api/retain_batch", json={"items": [_item("auth probe row")]})
        assert r.status_code == 401
        r2 = await ac.post("/api/retain_batch",
                           headers={"Authorization": "Bearer s3cret-batch"},
                           json={"items": [_item("auth probe row")]})
        assert r2.status_code == 201


@pytest.mark.asyncio
async def test_batch_carries_harness_and_explicit_tier(env_db):
    items = [_item("batch provenance row", harness="opencode", tier="working")]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/api/retain_batch", json={"items": items})
        res = r.json()["results"][0]
        assert res["status"] == "created" and res["tier"] == "working"
        import os, sqlite3
        conn = sqlite3.connect(os.environ["ARK_DB"])
        row = conn.execute(
            "SELECT harness, tier FROM memories WHERE id = ?", (res["id"],)
        ).fetchone()
        conn.close()
        assert row == ("opencode", "working")


@pytest.mark.asyncio
async def test_batch_accepts_exactly_100_items(env_db):
    """L1: the upper bound is inclusive -- 100 items must succeed."""
    items = [_item(f"batch boundary row {i} token-{i}") for i in range(100)]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/api/retain_batch", json={"items": items})
        assert r.status_code == 201
        results = r.json()["results"]
        assert len(results) == 100
        assert all(x["status"] == "created" for x in results)


@pytest.mark.asyncio
async def test_batch_error_items_reported_not_persisted(env_db, monkeypatch):
    """M1 contract pin: a disk-full-style fault surfaces as 201 with
    per-item status "error" -- NOT a transport failure. Clients must
    re-send error items (they were not persisted); the documented spool
    contract drops only "rejected" items."""
    import aiosqlite

    real_connect = aiosqlite.connect
    state = {"fail": 1}

    def connect(*a, **k):
        conn = real_connect(*a, **k)
        orig_execute = conn.execute

        async def execute(sql, *args, **kw):
            if (state["fail"] > 0
                    and sql.lstrip().upper().startswith("INSERT INTO MEMORIES")):
                state["fail"] -= 1
                raise aiosqlite.OperationalError("database or disk is full")
            return await orig_execute(sql, *args, **kw)

        conn.execute = execute
        return conn

    monkeypatch.setattr(aiosqlite, "connect", connect)
    items = [_item(f"batch fault contract row {i}") for i in range(3)]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/api/retain_batch", json={"items": items})
    assert r.status_code == 201
    results = r.json()["results"]
    statuses = [x["status"] for x in results]
    assert statuses.count("error") == 1
    assert statuses.count("created") == 2
    errored = next(x for x in results if x["status"] == "error")
    assert "disk is full" in errored["error"]
    # the failed item stored nothing; the two healthy items committed
    import os, sqlite3
    conn = sqlite3.connect(os.environ["ARK_DB"])
    n = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
    conn.close()
    assert n == 2


@pytest.mark.asyncio
async def test_batch_re_retain_of_tombstoned_content_inserts_fresh(env_db):
    """L3: tombstoned rows must not block a re-retain inside a batch --
    the fresh insert wins by hash only among LIVE rows (Phase 2 semantics
    through the batch path)."""
    await _make_migrated_db(env_db)  # needs deleted_at (v4)
    content = "batch tombstone interplay row shared"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        first = await ac.post("/api/retain", json=_item(content))
        assert first.status_code == 201
        mid = first.json()["id"]
        assert (await ac.delete(f"/api/memories/{mid}")).status_code == 200

        r = await ac.post("/api/retain_batch", json={"items": [_item(content)]})
        res = r.json()["results"][0]
        assert res["status"] == "created"
        assert res["id"] != mid  # fresh row, not a resurrection


@pytest.mark.asyncio
async def test_single_retain_shape_unchanged(env_db):
    """Contract gate: the refactor into _retain_one must not change the single
    endpoint's legacy shapes (201 created / 200 duplicate / 422 never_persist).
    """
    await _make_migrated_db(env_db)  # dedup needs the v3 hash column
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        body = _item("single shape contract row")
        r1 = await ac.post("/api/retain", json=body)
        assert r1.status_code == 201
        # WP1 additive: requested_tier/tier_adjusted join the legacy shape
        assert set(r1.json()) == {"id", "duplicate", "tier", "redacted", "requested_tier", "tier_adjusted"}
        assert r1.json()["duplicate"] is False

        r2 = await ac.post("/api/retain", json=body)
        assert r2.status_code == 200
        assert set(r2.json()) == {"id", "duplicate", "tier", "redacted", "requested_tier", "tier_adjusted"}
        assert r2.json()["duplicate"] is True
        assert r2.json()["id"] == r1.json()["id"]

        r3 = await ac.post("/api/retain",
                           json=_item("single shape contract row np",
                                      metadata={"never_persist": True}))
        assert r3.status_code == 422
        assert set(r3.json()) == {"detail"}