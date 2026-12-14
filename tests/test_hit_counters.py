"""WP-I: retrieval hit counters (DG1 additive columns, no API surface change).

Contract under test:
  * migration v6 adds memories.recall_hits (INTEGER DEFAULT 0) and
    memories.last_recalled_at (INTEGER), idempotent re-run safe,
    user_version -> 6;
  * /api/recall bumps recall_hits + stamps last_recalled_at for RETURNED
    ids only (one batched UPDATE per response, fire-and-forget);
  * /api/boot bumps them the same way;
  * a pre-v6 DB (columns absent) still serves recall untouched -- the
    helper skips silently, no exception;
  * repeated recalls accumulate (hits=2 on the second pass).

Fixture style mirrors tests/test_ranking_decay.py: file DB via ARK_DB,
production build+migrate BEFORE inserts (migrations never run under
ASGITransport), MockTransport embedder, explicit vec0 sync because the
vec0 table is NOT trigger-maintained.
"""
import asyncio
import sqlite3

import pytest
from httpx import AsyncClient, ASGITransport

import ark_memory.app as app_module
from ark_memory.app import app
from ark_memory.db import init_db, now_ts
from ark_memory.schema_migration import _MIGRATIONS, apply_schema_migration


# --- fixtures / helpers (patterns from tests/test_ranking_decay.py) ---------


@pytest.fixture
def env_db(tmp_path, monkeypatch):
    """Isolated file DB + no API key; returns the DB path for direct SQL."""
    path = str(tmp_path / "hit_counters_test.db")
    monkeypatch.setenv("ARK_DB", path)
    monkeypatch.delenv("ARK_API_KEY", raising=False)
    return path


async def _make_migrated_db(path: str):
    """Build the file DB through the production migration path (async
    init_db + sync apply_schema_migration) so the v6 hit-counter columns
    exist. Same approach as tests/test_ranking_decay.py."""
    db = await init_db(path)
    await db.close()
    await asyncio.to_thread(apply_schema_migration, path)


async def _make_v5_db(path: str):
    """Simulate a pre-v6 production DB: raw SCHEMA via init_db, then the
    SAME loop apply_schema_migration uses but stopping at v5 -- so the
    hit-counter columns are absent while everything else is current."""
    db = await init_db(path)
    await db.close()
    conn = sqlite3.connect(path)
    try:
        cur = conn.cursor()
        for target in (2, 3, 4, 5):
            _MIGRATIONS[target](cur)
            cur.execute(f"PRAGMA user_version = {target}")
        conn.commit()
    finally:
        conn.close()


def _unit_vec(dim_index: int) -> list:
    v = [0.0] * app_module._EMBED_DIM
    v[dim_index] = 1.0
    return v


def _patch_embedder(monkeypatch, query_vec):
    """test_ranking_decay.py:_patch_embedder pattern: MockTransport-backed
    client + breaker reset, so no test can reach the real embedder network."""
    import httpx

    def handler(request):
        return httpx.Response(
            200, json={"data": [{"index": 0, "embedding": query_vec}]}
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(app_module, "_embed_client", client)
    monkeypatch.setattr(app_module, "_embed_state", {"failures": 0, "open_until": 0.0})


async def _seed_recall_rows(db_path: str, rows, pre_v6: bool = False) -> None:
    """rows: (id, content, vec_dim|None) where vec_dim is an index for a
    unit vector or None for an FTS-only row. Builds the DB (v6 by default,
    v5 when pre_v6), inserts the rows, then ensures + syncs vec0
    explicitly -- without the sync _ann_search returns [] and the hybrid
    tests would pass vacuously."""
    pytest.importorskip("sqlite_vec")
    import aiosqlite

    from ark_memory.app import _ensure_vec_table, _sync_vec_table, _vec_to_blob

    if pre_v6:
        await _make_v5_db(db_path)
    else:
        await _make_migrated_db(db_path)
    db = await aiosqlite.connect(db_path)
    try:
        db.row_factory = aiosqlite.Row
        ts = int(now_ts())
        for mid, content, vec_dim in rows:
            vec = None if vec_dim is None else _unit_vec(vec_dim)
            await db.execute(
                "INSERT INTO memories(id, tier, namespace, agent, kind, content,"
                " metadata_json, importance, frequency, created_at, updated_at,"
                " ttl_seconds, vec) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (mid, "episodic", "world", "test", "note", content, None,
                 0.8, 0, ts, ts, None,
                 _vec_to_blob(vec) if vec is not None else None),
            )
        await db.commit()
        assert await _ensure_vec_table(db)
        await _sync_vec_table(db)
    finally:
        await db.close()


def _hit_counters(db_path: str) -> dict:
    """Direct read-back of (recall_hits, last_recalled_at) keyed by id."""
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT id, recall_hits, last_recalled_at FROM memories"
        ).fetchall()
        return {r[0]: (r[1], r[2]) for r in rows}
    finally:
        conn.close()


# --- 1. migration ------------------------------------------------------------


@pytest.mark.asyncio
async def test_v6_migration_adds_columns_idempotent(tmp_path):
    """v5 DB -> apply_schema_migration adds both columns with the additive
    defaults on pre-existing rows, bumps user_version to >= 6 (currently 7 --
    remediation Phase 1 added v7; apply_schema_migration runs ALL pending
    migrations), and a second run is a safe no-op."""
    path = str(tmp_path / "v6_migration.db")
    await _make_v5_db(path)
    # Seed a pre-v6 row so the column defaults are pinned, not assumed.
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO memories(id, tier, namespace, agent, kind, content,"
            " metadata_json, importance, frequency, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("legacy-row", "episodic", "world", None, "note", "pre-v6 row",
             None, 0.5, 0, int(now_ts()), int(now_ts())),
        )
        conn.commit()
    finally:
        conn.close()

    await asyncio.to_thread(apply_schema_migration, path)

    conn = sqlite3.connect(path)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(memories)")}
        assert {"recall_hits", "last_recalled_at"} <= cols
        hits, last = conn.execute(
            "SELECT recall_hits, last_recalled_at FROM memories WHERE id='legacy-row'"
        ).fetchone()
        assert (hits, last) == (0, None)  # existing rows get the additive defaults
        # >= 6: later migrations (v7, remediation Phase 1) also apply here.
        assert conn.execute("PRAGMA user_version").fetchone()[0] >= 6
    finally:
        conn.close()

    # Idempotent re-run: no-op, columns + version unchanged.
    await asyncio.to_thread(apply_schema_migration, path)
    conn = sqlite3.connect(path)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(memories)")}
        assert {"recall_hits", "last_recalled_at"} <= cols
        assert conn.execute("PRAGMA user_version").fetchone()[0] >= 6
    finally:
        conn.close()


# --- 2. recall increments returned ids only ----------------------------------


@pytest.mark.asyncio
async def test_recall_increments_returned_ids_only(env_db, monkeypatch):
    """3 rows seeded; the query BM25-matches 2 of them (row-c has no vec and
    no FTS match, so it is never a candidate). Only the 2 RETURNED ids get
    recall_hits=1 + last_recalled_at stamped; row-c stays untouched."""
    await _seed_recall_rows(env_db, [
        ("row-a", "zebra deploy checklist for staging environments", 0),
        ("row-b", "zebra deploy checklist for prod environments", 0),
        ("row-c", "quarterly budget review notes", None),
    ])
    _patch_embedder(monkeypatch, _unit_vec(0))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/recall", params={"q": "zebra deploy checklist"})
    assert r.status_code == 200
    assert {row["id"] for row in r.json()["results"]} == {"row-a", "row-b"}
    counters = _hit_counters(env_db)
    assert counters["row-a"] == (1, counters["row-a"][1])
    assert counters["row-a"][1] is not None
    assert counters["row-b"] == (1, counters["row-b"][1])
    assert counters["row-b"][1] is not None
    assert counters["row-c"] == (0, None)


@pytest.mark.asyncio
async def test_second_recall_accumulates(env_db, monkeypatch):
    """The counter is additive, not a latch: a second recall of the same id
    lands hits=2."""
    await _seed_recall_rows(env_db, [
        ("row-a", "zebra deploy checklist for staging environments", 0),
    ])
    _patch_embedder(monkeypatch, _unit_vec(0))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r1 = await ac.get("/api/recall", params={"q": "zebra deploy checklist"})
        assert r1.status_code == 200
        assert {row["id"] for row in r1.json()["results"]} == {"row-a"}
        r2 = await ac.get("/api/recall", params={"q": "zebra deploy checklist"})
        assert r2.status_code == 200
    counters = _hit_counters(env_db)
    assert counters["row-a"][0] == 2
    assert counters["row-a"][1] is not None


# --- 3. boot increments -------------------------------------------------------


@pytest.mark.asyncio
async def test_boot_increments_hit_counters(env_db):
    """boot needs no embedder/vec (pure SQL ranking), yet its return path
    bumps the counters the same way as recall."""
    await _make_migrated_db(env_db)
    import aiosqlite

    db = await aiosqlite.connect(env_db)
    try:
        db.row_factory = aiosqlite.Row
        ts = int(now_ts())
        for mid in ("boot-a", "boot-b"):
            await db.execute(
                "INSERT INTO memories(id, tier, namespace, agent, kind, content,"
                " metadata_json, importance, frequency, created_at, updated_at,"
                " ttl_seconds) VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL)",
                (mid, "episodic", "world", "test", "note", f"boot row {mid}",
                 None, 0.8, 0, ts, ts),
            )
        await db.commit()
    finally:
        await db.close()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/boot")
    assert r.status_code == 200
    assert {row["id"] for row in r.json()["results"]} == {"boot-a", "boot-b"}
    counters = _hit_counters(env_db)
    assert counters["boot-a"][0] == 1 and counters["boot-a"][1] is not None
    assert counters["boot-b"][0] == 1 and counters["boot-b"][1] is not None


# --- 4. pre-v6 DB: recall still works, logger skips silently ------------------


@pytest.mark.asyncio
async def test_recall_on_pre_v6_db_skips_hit_logging(env_db, monkeypatch):
    """A DB whose migrations stop at v5 (no hit-counter columns): recall
    serves normally -- no exception, no response change, and the fixture
    really stays column-free (the helper skipped, it did not create them).
    N9: a spy proves the endpoint DID invoke _log_recall_hits exactly once
    for this recall -- the skip is the helper's early return, not a missing
    call site -- and the spy delegates to the real helper."""
    await _seed_recall_rows(env_db, [
        ("old-a", "zebra deploy checklist for staging environments", 0),
    ], pre_v6=True)
    _patch_embedder(monkeypatch, _unit_vec(0))
    calls = []
    original = app_module._log_recall_hits

    async def spy(db, results, mem_cols):
        calls.append((len(results), "recall_hits" in mem_cols))
        return await original(db, results, mem_cols)

    monkeypatch.setattr(app_module, "_log_recall_hits", spy)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/recall", params={"q": "zebra deploy checklist"})
    assert r.status_code == 200
    assert {row["id"] for row in r.json()["results"]} == {"old-a"}
    # N9 spy: invoked exactly once for this recall, with results present and
    # the pre-v6 mem_cols (no recall_hits) -> the helper early-returned.
    assert calls == [(1, False)]
    conn = sqlite3.connect(env_db)
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(memories)")}
        assert "recall_hits" not in cols and "last_recalled_at" not in cols
    finally:
        conn.close()


# --- 5. Phase 3: co-recall frequency (plan :100, criterion :115) --------------


def _frequencies(db_path: str) -> dict:
    """Direct read-back of memories.frequency keyed by id."""
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute("SELECT id, frequency FROM memories").fetchall()
        return {r[0]: r[1] for r in rows}
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_co_recall_bumps_frequency_beyond_first(env_db, monkeypatch):
    """Phase 3 co-recall frequency: 3 rows co-match one query; the rows
    co-returned beyond the first (results[1:]) get frequency + 1 per recall
    while the top-ranked row never self-reinforces; a second recall
    increments again; recall_hits behavior is unchanged."""
    await _seed_recall_rows(env_db, [
        ("row-a", "zebra deploy checklist for staging environments", 0),
        ("row-b", "zebra deploy checklist for prod environments", 1),
        ("row-c", "zebra deploy checklist for dev environments", 2),
    ])
    # Phase 2 hermeticity pin (same as tests/test_ranking_decay.py): MODE
    # defaults to "local" (in-process fastembed); pin "remote" so the
    # _patch_embedder MockTransport stub is the ONLY embedding path.
    monkeypatch.setattr(app_module, "MODE", "remote")
    _patch_embedder(monkeypatch, _unit_vec(0))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r1 = await ac.get("/api/recall", params={"q": "zebra deploy checklist"})
    assert r1.status_code == 200
    order = [row["id"] for row in r1.json()["results"]]
    assert set(order) == {"row-a", "row-b", "row-c"}
    top, co = order[0], order[1:]
    freqs = _frequencies(env_db)
    assert freqs[top] == 0  # first row never self-reinforces
    assert all(freqs[mid] == 1 for mid in co)
    # recall_hits behavior unchanged: every returned row bumped exactly once.
    counters = _hit_counters(env_db)
    assert all(counters[mid][0] == 1 for mid in order)
    assert all(counters[mid][1] is not None for mid in order)
    # Second recall: same deterministic order (ranking ignores the counters
    # this helper writes), frequency increments again, top row still 0.
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r2 = await ac.get("/api/recall", params={"q": "zebra deploy checklist"})
    assert r2.status_code == 200
    assert [row["id"] for row in r2.json()["results"]] == order
    freqs = _frequencies(env_db)
    assert freqs[top] == 0
    assert all(freqs[mid] == 2 for mid in co)
    counters = _hit_counters(env_db)
    assert all(counters[mid][0] == 2 for mid in order)


@pytest.mark.asyncio
async def test_single_result_recall_does_not_bump_frequency(env_db, monkeypatch):
    """A recall returning exactly one row carries no co-relevance signal:
    frequency stays 0 while recall_hits still bumps normally."""
    await _seed_recall_rows(env_db, [
        ("solo-a", "zebra deploy checklist for staging environments", 0),
        ("solo-b", "quarterly budget review notes", None),
    ])
    monkeypatch.setattr(app_module, "MODE", "remote")  # hermeticity pin (see above)
    _patch_embedder(monkeypatch, _unit_vec(0))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/recall", params={"q": "zebra deploy checklist"})
    assert r.status_code == 200
    assert [row["id"] for row in r.json()["results"]] == ["solo-a"]
    freqs = _frequencies(env_db)
    assert freqs["solo-a"] == 0
    counters = _hit_counters(env_db)
    assert counters["solo-a"] == (1, counters["solo-a"][1])
    assert counters["solo-b"] == (0, None)  # never returned, untouched
