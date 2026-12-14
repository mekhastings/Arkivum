"""Remediation Phase 2: write-time near-dupe probe in _retain_one.

Pins the acceptance criteria from docs/remediation-plan-phases-1-5.md
(lines 71-77):

  1. sim >= dedup_near_threshold (0.92): 200 duplicate fold -- row count
     unchanged, frequency incremented, updated_at bumped.
  2. dedup_link_threshold (0.85) <= sim < 0.92: fresh 201 insert plus
     exactly ONE advisory merge_suggestions row (kind='dup').
  3. Embedding failure (raise / None): degrade open -- plain 201, no
     "near" key, no suggestion rows, no exception surfaces.
  4. frequency >= 3 + importance > 0.8 is learned-eligible via
     identify_content_type (unit-level; tiering.py:25-26).
  6. Exact sha256 dedup fires FIRST: identical content keeps the legacy
     200 with NO "near" key and frequency is NOT incremented.

Plus: best-candidate selection (highest sim wins) and the namespace
filter (a foreign-namespace near match never folds).

Hermeticity: every test stubs app.embed_texts with a deterministic fake
(never real fastembed / network), keeps _EMBED_GATE_OK True, resets the
_embed_state breaker, and runs on a tmp file DB built through the
production migration path (vec/merge_suggestions columns only exist after
migration -- test_retain_batch.py:30-42 pattern). Vector bands are
constructed with known cosine (unit e0 query vs angle vectors), away from
the 0.92/0.85 thresholds, so fold/link decisions are deterministic
without touching the configured thresholds.
"""
import asyncio
import math

import pytest

pytest.importorskip("sqlite_vec")

import aiosqlite
from httpx import ASGITransport, AsyncClient

from ark_memory import app as app_mod
from ark_memory.app import (
    _EMBED_DIM,
    _retain_one,
    _sync_vec_table,
    _vec_to_blob,
    app,
)
from ark_memory.db import init_db, now_ts
from ark_memory.models import RetainRequest
from ark_memory.schema_migration import apply_schema_migration
from ark_memory.tiering import identify_content_type
from ark_memory.util import content_hash


def _unit_e0() -> list:
    """Query axis: the stubbed embedder always returns this vector."""
    v = [0.0] * _EMBED_DIM
    v[0] = 1.0
    return v


def _angle_vec(cos_target: float) -> list:
    """Unit vector whose cosine against _unit_e0() is cos_target (float32
    blob rounding moves it by ~1e-6 -- margins below keep bands stable)."""
    v = [0.0] * _EMBED_DIM
    v[0] = cos_target
    v[1] = math.sqrt(max(0.0, 1.0 - cos_target * cos_target))
    return v


QUERY_VEC = _unit_e0()


@pytest.fixture
async def near_db(tmp_path, monkeypatch):
    """Isolated migrated file DB via ARK_DB + hermetic embed state.
    Returns the DB path for direct SQL assertions."""
    db_path = str(tmp_path / "ark_near_dupe.db")
    monkeypatch.setenv("ARK_DB", db_path)
    monkeypatch.delenv("ARK_API_KEY", raising=False)
    # gate open (lifespan never runs under ASGITransport) + breaker closed,
    # so no test can trip into the degraded path by accident.
    monkeypatch.setattr(app_mod, "_EMBED_GATE_OK", True)
    monkeypatch.setattr(app_mod, "_embed_state", {"failures": 0, "open_until": 0.0})
    db = await init_db(db_path)
    await db.close()
    await asyncio.to_thread(apply_schema_migration, db_path)
    return db_path


def _stub_embedder(monkeypatch, vec):
    """Replace app.embed_texts with a deterministic fake recording calls.
    Signature matches the probe call site: embed_texts([content], leg="passage")
    (app.py:1408)."""
    calls = []

    async def fake(texts, leg=None):
        calls.append((list(texts), leg))
        return [list(vec)]

    monkeypatch.setattr(app_mod, "embed_texts", fake)
    return calls


async def _seed_row(
    db_path: str,
    mid: str,
    vec: list,
    *,
    ns: str = "world",
    freq: int = 0,
    imp: float = 0.5,
    updated: int = 1,
    content: str | None = None,
    hash_: str | None = None,
):
    """Insert one memory WITH a vec blob and populate the vec0 KNN index
    (test_vec_layer.py seeding pattern)."""
    db = await aiosqlite.connect(db_path)
    try:
        ts = now_ts()
        await db.execute(
            "INSERT INTO memories(id, tier, namespace, agent, kind, content,"
            " metadata_json, importance, frequency, created_at, updated_at,"
            " ttl_seconds, vec, hash_sha256)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                mid, "episodic", ns, "test", "note",
                content if content is not None else f"seeded content {mid}",
                None, imp, freq, ts, updated, None,
                _vec_to_blob(vec), hash_,
            ),
        )
        await db.commit()
        assert await _sync_vec_table(db) >= 1
    finally:
        await db.close()


async def _fetch_memory(db_path: str, mid: str):
    db = await aiosqlite.connect(db_path)
    db.row_factory = aiosqlite.Row
    try:
        cur = await db.execute(
            "SELECT * FROM memories WHERE id = ?", (mid,)
        )
        return await cur.fetchone()
    finally:
        await db.close()


async def _count_memories(db_path: str) -> int:
    db = await aiosqlite.connect(db_path)
    try:
        cur = await db.execute("SELECT COUNT(*) FROM memories")
        return (await cur.fetchone())[0]
    finally:
        await db.close()


async def _suggestions(db_path: str) -> list:
    db = await aiosqlite.connect(db_path)
    db.row_factory = aiosqlite.Row
    try:
        cur = await db.execute(
            "SELECT old_id, new_id, namespace, similarity, kind"
            " FROM merge_suggestions"
        )
        return [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_near_fold_returns_duplicate_and_increments_frequency(near_db, monkeypatch):
    """Criterion 1: sim >= 0.92 folds -- 200, duplicate/near/id, no new row,
    frequency +1, updated_at bumped, importance = MAX(old, new)."""
    await _seed_row(near_db, "fold_target", QUERY_VEC, freq=2, imp=0.5, updated=1)
    _stub_embedder(monkeypatch, QUERY_VEC)  # cosine 1.0 -> fold band

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post(
            "/api/retain",
            json={"namespace": "world", "content": "paraphrase of seeded content",
                  "importance": 0.7},
        )
    assert r.status_code == 200
    body = r.json()
    assert body["duplicate"] is True
    assert body["near"] is True  # the Phase 2 additive marker
    assert body["id"] == "fold_target"

    assert await _count_memories(near_db) == 1  # no fresh insert
    row = await _fetch_memory(near_db, "fold_target")
    assert row["frequency"] == 3  # 2 + 1 (app.py:1419-1423)
    assert row["updated_at"] > 1  # bumped to now_ts()
    assert row["importance"] == pytest.approx(0.7)  # MAX(0.5, 0.7)


@pytest.mark.asyncio
async def test_near_fold_retain_one_status_dict(near_db, monkeypatch):
    """Criterion 1 (body status): _retain_one returns (200, {...,
    "status": "duplicate", "near": True ...}). The HTTP endpoint strips the
    "status" key (app.py:1499-1501), so the dict shape is pinned here."""
    await _seed_row(near_db, "fold_direct", QUERY_VEC, freq=0)
    _stub_embedder(monkeypatch, QUERY_VEC)

    db = await aiosqlite.connect(near_db)
    try:
        status, res = await _retain_one(
            db, RetainRequest(namespace="world", content="another paraphrase")
        )
        await db.commit()
    finally:
        await db.close()
    assert status == 200
    assert res["status"] == "duplicate"
    assert res["duplicate"] is True
    assert res["near"] is True
    assert res["id"] == "fold_direct"


@pytest.mark.asyncio
async def test_link_band_fresh_insert_with_one_merge_suggestion(near_db, monkeypatch):
    """Criterion 2: 0.85 <= sim < 0.92 -- fresh 201 (no "near" key) plus
    exactly ONE advisory merge_suggestions row, kind='dup', similarity in
    band, old_id/new_id correct."""
    await _seed_row(near_db, "link_old", _angle_vec(0.88), freq=0)
    _stub_embedder(monkeypatch, QUERY_VEC)  # cosine ~0.88 -> link band

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/api/retain", json={"namespace": "world", "content": "loosely related note"})
    assert r.status_code == 201
    body = r.json()
    assert body["duplicate"] is False
    assert "near" not in body  # fold marker only on the near path
    new_id = body["id"]

    assert await _count_memories(near_db) == 2  # seed + fresh insert
    sugg = await _suggestions(near_db)
    assert len(sugg) == 1
    s = sugg[0]
    assert s["kind"] == "dup"
    assert s["old_id"] == "link_old"
    assert s["new_id"] == new_id
    assert s["namespace"] == "world"
    assert 0.85 <= s["similarity"] < 0.92
    assert s["similarity"] == pytest.approx(0.88, abs=0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_mode", ["raise", "none"])
async def test_embed_failure_degrades_open(near_db, monkeypatch, fail_mode):
    """Criterion 3: embedder raises OR returns None -- plain 201, no "near"
    key, no suggestion rows, no exception surfaces."""
    await _seed_row(near_db, "degrade_target", QUERY_VEC, freq=0)

    calls = []

    async def fake(texts, leg=None):
        calls.append(list(texts))
        if fail_mode == "raise":
            raise RuntimeError("embedder down")
        return None  # noqa: RET501, PLR1711 -- the "none" fail mode IS the
        # contract under test: embed_texts returning None must degrade open.

    monkeypatch.setattr(app_mod, "embed_texts", fake)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/api/retain", json={"namespace": "world", "content": "unrelated fresh note"})
    assert r.status_code == 201
    body = r.json()
    assert body["duplicate"] is False
    assert "near" not in body
    assert len(calls) == 1  # probe was attempted, failure absorbed

    assert await _count_memories(near_db) == 2
    assert await _suggestions(near_db) == []
    # the pre-existing row is untouched
    row = await _fetch_memory(near_db, "degrade_target")
    assert row["frequency"] == 0


@pytest.mark.asyncio
async def test_exact_dedup_fires_first_legacy_shape(near_db, monkeypatch):
    """Criterion 6 (ordering): identical content re-retain hits the sha256
    dedup BEFORE the near-dupe probe -- legacy 200 WITHOUT "near", frequency
    NOT incremented, embedder never even called."""
    content = "exact identical content for ordering"
    await _seed_row(
        near_db, "exact_target", QUERY_VEC, freq=5, updated=1,
        content=content, hash_=content_hash(content),
    )
    calls = _stub_embedder(monkeypatch, QUERY_VEC)  # would match if probed

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/api/retain", json={"namespace": "world", "content": content})
    assert r.status_code == 200
    body = r.json()
    assert body["duplicate"] is True
    assert body["id"] == "exact_target"
    assert "near" not in body  # legacy response shape preserved
    assert calls == []  # exact dedup returned before the probe (app.py:1389-1398)

    assert await _count_memories(near_db) == 1
    row = await _fetch_memory(near_db, "exact_target")
    assert row["frequency"] == 5  # no fold increment on the exact path
    assert row["updated_at"] == 1  # untouched
    assert await _suggestions(near_db) == []


@pytest.mark.asyncio
async def test_best_candidate_wins_link_band(near_db, monkeypatch):
    """Multiple candidates: the suggestion records the HIGHEST-sim row
    (_near_dup_match keeps only best, app.py:652-653)."""
    await _seed_row(near_db, "mid_row", _angle_vec(0.70), freq=0)
    await _seed_row(near_db, "best_row", _angle_vec(0.88), freq=0)
    _stub_embedder(monkeypatch, QUERY_VEC)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/api/retain", json={"namespace": "world", "content": "related to both seeds"})
    assert r.status_code == 201
    sugg = await _suggestions(near_db)
    assert len(sugg) == 1
    assert sugg[0]["old_id"] == "best_row"  # not "mid_row"
    assert sugg[0]["new_id"] == r.json()["id"]
    assert sugg[0]["similarity"] == pytest.approx(0.88, abs=0.01)


@pytest.mark.asyncio
async def test_cross_namespace_near_match_does_not_fold(near_db, monkeypatch):
    """Namespace filter: a cosine-1.0 row in another namespace is never a
    fold/link candidate (app.py:646)."""
    await _seed_row(near_db, "foreign_row", QUERY_VEC, ns="coding", freq=0)
    _stub_embedder(monkeypatch, QUERY_VEC)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/api/retain", json={"namespace": "world", "content": "world-side note near a coding row"})
    assert r.status_code == 201
    body = r.json()
    assert "near" not in body
    assert await _count_memories(near_db) == 2
    assert await _suggestions(near_db) == []
    row = await _fetch_memory(near_db, "foreign_row")
    assert row["frequency"] == 0


def test_learned_eligibility_frequency_live():
    """Criterion 4 (unit-level): frequency >= 3 AND importance > 0.8 makes a
    row learned-eligible via identify_content_type (tiering.py:25-26). The
    retain write path feeds this branch live: a fresh row starts at
    frequency 1 (app.py:1334) and each near-dupe fold increments it
    (app.py:1419-1423), so three occurrences reach the threshold."""
    # below threshold after one occurrence: still episodic
    assert identify_content_type(0.9, "fact", 1) == "episodic"
    assert identify_content_type(0.9, "fact", 2) == "episodic"
    # two fold increments (freq 1 -> 3) cross the learned threshold
    assert identify_content_type(0.9, "fact", 3) == "learned"
    # boundaries: importance must be STRICTLY above 0.8; frequency is >= 3
    assert identify_content_type(0.8, "fact", 5) == "episodic"
    assert identify_content_type(0.95, "note", 3) == "learned"
    # explicit core/procedural kinds bypass the learned branch entirely
    assert identify_content_type(0.1, "core", 1) == "core"