"""Phase 4: boot-ranking decay wiring (ark_memory/app.py).

Contract under test:
  * _load_decay_rate() reads heuristics_config.json next to app.py;
    any missing/unreadable/out-of-range value falls back to 0.95;
  * GET /api/boot scores each row with
        eff = importance(default 0.5) * _DECAY_RATE ** (age_days / 30)
    where _DECAY_RATE is loaded from heuristics_config.json ONCE at import
    time, but the request handler re-reads the module global on every
    request: overriding app_module._DECAY_RATE changes scores live
    (test_boot_wiring_is_live), while editing the config file alone only
    takes effect on the next import;
  * the decayed-importance ranking reorders vs the OLD exp(-age/30) curve:
    an old important memory now beats a fresh unimportant one (0.9025 > 0.5),
    which documents the intended Phase 4 behavior change;
  * WP-G: the hybrid recall fusion applies the SAME decay curve plus tier
    multipliers (recall_tier_multipliers) and a min_sim=0.3 ANN floor, so
    stale duplicates sink, durable tiers outrank episodic at equal relevance,
    and low-sim ANN filler / nonsense queries no longer return junk.
"""
import json
import sqlite3
import time
from pathlib import Path

import pytest
from httpx import AsyncClient, ASGITransport

import ark_memory.app as app_module
from ark_memory.app import app

FALLBACK_RATE = 0.95


# --- fixtures / helpers -----------------------------------------------------


@pytest.fixture
def env_db(tmp_path, monkeypatch):
    """Isolated file DB + no API key; returns the DB path for direct SQL."""
    path = str(tmp_path / "ranking_decay_test.db")
    monkeypatch.setenv("ARK_DB", path)
    monkeypatch.delenv("ARK_API_KEY", raising=False)
    return path


async def _make_migrated_db(path: str):
    """Build the file DB through the production migration path (async
    init_db + sync apply_schema_migration) so v3/v4 columns exist. Same
    approach as tests/test_retain_batch.py -- get_db re-applies only the raw
    canonical SCHEMA per request; migrations never run under ASGITransport."""
    import asyncio

    from ark_memory.db import init_db
    from ark_memory.schema_migration import apply_schema_migration

    db = await init_db(path)
    await db.close()
    await asyncio.to_thread(apply_schema_migration, path)


def _insert_memory(db_path: str, mid: str, importance: float, age_days: float,
                   tier: str = "episodic", namespace: str = "world") -> int:
    """Direct insert with a pinned created_at (epoch seconds). Returns the
    inserted created_at so tests can compute the expected age themselves."""
    created = int(time.time()) - int(age_days * 86400)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO memories "
            "(id, tier, namespace, agent, kind, content, metadata_json, "
            " importance, frequency, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,0,?,?)",
            (mid, tier, namespace, None, "note", f"ranking decay row {mid}",
             None, importance, created, created),
        )
        conn.commit()
    finally:
        conn.close()
    return created


# --- 1. config wiring -------------------------------------------------------


def test_load_decay_rate_reads_config():
    """Real heuristics_config.json ships decay_rate 0.95 -- the loader and the
    module global must both agree on the shipped value."""
    assert app_module._load_decay_rate() == FALLBACK_RATE
    assert app_module._DECAY_RATE == FALLBACK_RATE


# --- 2. fallback paths ------------------------------------------------------


class _StubPath:
    """Minimal stand-in for pathlib.Path: with_name(...) is a no-op chain and
    read_text returns a canned payload (or raises)."""

    def __init__(self, payload=None, raises=None):
        self._payload = payload
        self._raises = raises

    def with_name(self, name):
        return self

    def read_text(self, encoding=None):
        if self._raises is not None:
            raise self._raises
        return self._payload


def test_load_decay_rate_fallback(monkeypatch):
    # unreadable config -> shipped default
    monkeypatch.setattr(app_module, "Path", lambda p: _StubPath(raises=OSError("no config")))
    assert app_module._load_decay_rate() == FALLBACK_RATE

    # malformed JSON -> shipped default
    monkeypatch.setattr(app_module, "Path", lambda p: _StubPath(payload="{not json"))
    assert app_module._load_decay_rate() == FALLBACK_RATE

    # out-of-range value (decay_rate must be in (0, 1]) -> shipped default
    monkeypatch.setattr(
        app_module, "Path",
        lambda p: _StubPath(payload=json.dumps({"decay_rate": 1.5})),
    )
    assert app_module._load_decay_rate() == FALLBACK_RATE

    # zero is also out of range (would flatten every score to 0)
    monkeypatch.setattr(
        app_module, "Path",
        lambda p: _StubPath(payload=json.dumps({"decay_rate": 0.0})),
    )
    assert app_module._load_decay_rate() == FALLBACK_RATE


# --- 3. score formula pinned ------------------------------------------------


@pytest.mark.asyncio
async def test_boot_score_formula_pinned(env_db):
    """score == importance * 0.95 ** (age_days/30) exactly: a 30-day-old
    importance-1.0 memory scores ~0.95; a fresh importance-0.7 memory ~0.7."""
    await _make_migrated_db(env_db)
    _insert_memory(env_db, "old-30d", 1.0, 30.0)
    _insert_memory(env_db, "fresh", 0.7, 0.0)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/boot")
    assert r.status_code == 200
    results = {x["id"]: x for x in r.json()["results"]}
    assert set(results) == {"old-30d", "fresh"}
    # 1e-3 relative slack absorbs the seconds of elapsed time between insert
    # and request (age_days drifts by ~1e-5/day-of-elapsed -- far under slack).
    assert abs(results["old-30d"]["score"] - 1.0 * FALLBACK_RATE ** 1.0) < 0.01
    assert abs(results["fresh"]["score"] - 0.7) < 0.01


# --- 4. wiring is live (module global read per request) ---------------------


@pytest.mark.asyncio
async def test_boot_wiring_is_live(env_db, monkeypatch):
    """Overriding the module global at request time must change scores: proves
    the config value is read live per request, not baked into a closure."""
    await _make_migrated_db(env_db)
    _insert_memory(env_db, "old-30d", 1.0, 30.0)
    monkeypatch.setattr(app_module, "_DECAY_RATE", 0.5)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/boot")
    assert r.status_code == 200
    score = r.json()["results"][0]["score"]
    assert abs(score - 0.5) < 0.01  # 1.0 * 0.5 ** 1.0, +/- seconds drift


# --- 5. Phase 4 behavior change documented ----------------------------------


@pytest.mark.asyncio
async def test_boot_ranking_decay_favours_old_important(env_db):
    """Under the NEW decayed-importance ranking a 60d imp-1.0 memory (eff
    1.0*0.95^2 = 0.9025) ranks ABOVE a fresh imp-0.5 memory (0.5). Under the
    OLD exp(-age/30) curve the fresh one would win (0.5 vs 0.135) -- this test
    pins the intended Phase 4 reorder."""
    await _make_migrated_db(env_db)
    _insert_memory(env_db, "old-important", 1.0, 60.0)
    _insert_memory(env_db, "fresh-weak", 0.5, 0.0)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/boot")
    assert r.status_code == 200
    ids = [x["id"] for x in r.json()["results"]]
    assert ids[0] == "old-important"
    assert ids[1] == "fresh-weak"
    scores = {x["id"]: x["score"] for x in r.json()["results"]}
    assert abs(scores["old-important"] - 0.9025) < 0.01  # 0.95^2
    assert abs(scores["fresh-weak"] - 0.5) < 0.01


# --- 6. WP-G: hybrid recall fusion (decay + tier + min_sim floor) ------------
#
# Fixture style follows tests/test_recall_source.py (file DB via ARK_DB,
# production build+migrate BEFORE inserts -- migrations never run under
# ASGITransport -- MockTransport embedder, explicit vec0 sync because the
# vec0 table is NOT trigger-maintained).


def _unit_vec(dim_index: int) -> list:
    v = [0.0] * app_module._EMBED_DIM
    v[dim_index] = 1.0
    return v


def _vec_with_cos(cos: float) -> list:
    """Unit vector whose cosine with the mocked query (_unit_vec(0)) is
    ``cos``: [cos, sqrt(1-cos^2), 0, ...]. Note the vec blob is float32
    (app.py _vec_to_blob), so cos 0.3 rounds to 0.30000001... and lands
    safely AT/above the 0.3 default floor; 0.29 stays below it."""
    v = [0.0] * app_module._EMBED_DIM
    v[0] = cos
    v[1] = (1.0 - cos * cos) ** 0.5
    return v


def _patch_embedder(monkeypatch, query_vec):
    """test_recall_source.py:_patch_embed pattern: MockTransport-backed client
    + breaker reset, so no test can reach the real embedder network. Also pin
    MODE="remote": Phase 2 flipped the default to "local", where the local
    fastembed leg would succeed in a different embedding space before this
    stub fires and the mocked ANN query vector never applies."""
    import httpx

    monkeypatch.setattr(app_module, "MODE", "remote")

    def handler(request):
        return httpx.Response(
            200, json={"data": [{"index": 0, "embedding": query_vec}]}
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(app_module, "_embed_client", client)
    monkeypatch.setattr(app_module, "_embed_state", {"failures": 0, "open_until": 0.0})


async def _seed_recall_rows(db_path: str, rows) -> None:
    """rows: (id, content, tier, age_days, importance, vec), where vec is a
    dim index (int) for a unit vector, an explicit vector (list), or None
    for an FTS-only row. Builds the migrated DB, inserts the rows, then
    ensures + syncs vec0 explicitly -- without the sync _ann_search returns
    [] and every fusion test below would pass vacuously."""
    pytest.importorskip("sqlite_vec")
    import aiosqlite

    from ark_memory.app import _ensure_vec_table, _sync_vec_table, _vec_to_blob
    from ark_memory.db import now_ts

    await _make_migrated_db(db_path)
    db = await aiosqlite.connect(db_path)
    try:
        db.row_factory = aiosqlite.Row
        ts = int(now_ts())
        for mid, content, tier, age_days, importance, vec_dim in rows:
            created = ts - int(age_days * 86400)
            if vec_dim is None:
                vec = None
            elif isinstance(vec_dim, int):
                vec = _unit_vec(vec_dim)
            else:
                vec = list(vec_dim)
            await db.execute(
                "INSERT INTO memories(id, tier, namespace, agent, kind, content,"
                " metadata_json, importance, frequency, created_at, updated_at,"
                " ttl_seconds, vec) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (mid, tier, "world", "test", "note", content, None,
                 importance, 0, created, created, None,
                 _vec_to_blob(vec) if vec is not None else None),
            )
        await db.commit()
        assert await _ensure_vec_table(db)
        await _sync_vec_table(db)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_recall_fusion_fresh_outranks_stale(env_db, monkeypatch):
    """WP-G: two rows identical in every ranking input (content, importance,
    tier, vec) but 60 days apart in age: the fusion decay factor
    _DECAY_RATE ** (age_days/30) -- the SAME curve as boot's _score -- must
    put the fresh copy first and scale the stale score by 0.95**2."""
    content = "zebra deploy checklist for staging environments"
    await _seed_recall_rows(env_db, [
        ("stale-60d", content, "episodic", 60.0, 0.8, 0),
        ("fresh-0d", content, "episodic", 0.0, 0.8, 0),
    ])
    _patch_embedder(monkeypatch, _unit_vec(0))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/recall", params={"q": "zebra deploy checklist"})
    assert r.status_code == 200
    rows = {row["id"]: row for row in r.json()["results"]}
    ids = [row["id"] for row in r.json()["results"]]
    assert ids == ["fresh-0d", "stale-60d"]
    # Identical base score -> the stale score is exactly 0.95**2 of the fresh
    # one (seconds of insert-to-request drift stay far under the slack).
    assert rows["stale-60d"]["score"] == pytest.approx(
        rows["fresh-0d"]["score"] * FALLBACK_RATE ** 2, abs=0.01
    )


@pytest.mark.asyncio
async def test_recall_fusion_core_outranks_episodic(env_db, monkeypatch):
    """WP-G: at equal relevance the tier multiplier decides -- core (1.5)
    must outrank episodic (1.0) by exactly that ratio, per the shipped
    recall_tier_multipliers in heuristics_config.json."""
    content = "wal synchronous setting production"
    await _seed_recall_rows(env_db, [
        ("core-row", content, "core", 0.0, 0.8, 0),
        ("episodic-row", content, "episodic", 0.0, 0.8, 0),
    ])
    _patch_embedder(monkeypatch, _unit_vec(0))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/recall", params={"q": "wal synchronous setting"})
    assert r.status_code == 200
    rows = {row["id"]: row for row in r.json()["results"]}
    assert rows["core-row"]["score"] == pytest.approx(
        rows["episodic-row"]["score"] * 1.5, abs=0.01
    )


@pytest.mark.asyncio
async def test_recall_fusion_pins_all_five_tier_multipliers(env_db, monkeypatch):
    """DG2 contract, fully pinned: the core-vs-episodic ratio above is not
    enough -- ALL five recall_tier_multipliers must be pinned against the
    shipped config (read at test time), against exact literals, and against
    the import-time global the fusion actually reads. Rows identical in
    every input but tier, so each score must equal the episodic baseline
    times its config multiplier."""
    config = json.loads(
        Path(app_module.__file__).with_name("heuristics_config.json")
        .read_text(encoding="utf-8")
    )
    mult = config["recall_tier_multipliers"]
    # DG2 literals -- a config edit fails here even if the loader follows it.
    assert mult == {"core": 1.5, "procedural": 1.5, "learned": 1.25,
                    "episodic": 1.0, "working": 0.8}
    assert app_module._TIER_MULTIPLIERS == mult  # import-time global tracks config

    content = "wal synchronous setting production"
    tiers = ["core", "procedural", "learned", "episodic", "working"]
    await _seed_recall_rows(env_db, [
        (f"row-{t}", content, t, 0.0, 0.8, 0) for t in tiers
    ])
    _patch_embedder(monkeypatch, _unit_vec(0))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/recall", params={"q": "wal synchronous setting"})
    assert r.status_code == 200
    scores = {row["id"]: row["score"] for row in r.json()["results"]}
    base = scores["row-episodic"]
    for tier in tiers:
        assert scores[f"row-{tier}"] == pytest.approx(base * mult[tier], abs=0.01)


@pytest.mark.asyncio
async def test_recall_min_sim_floor_excludes_low_sim_ann_rows(env_db, monkeypatch):
    """WP-G: min_sim (now default 0.3) gates the ANN candidate leg only. An
    ANN-only row orthogonal to the query vector (cos 0.0) is filler: dropped
    at the default floor, present when the caller opts out with min_sim=0.0
    (proves the floor -- not the fixture -- does the filtering). Boundary
    pin: the filter is ``if sim < min_sim: continue`` (app.py recall), so a
    row at exactly the 0.3 floor is INCLUDED and one just below (0.29) is
    EXCLUDED under the default -- a 0.25 or 0.5 default fails one of the two."""
    await _seed_recall_rows(env_db, [
        ("fts-row", "zebra deploy checklist for staging environments",
         "episodic", 0.0, 0.8, None),          # FTS-only leg
        ("ann-filler", "quarterly budget review notes",
         "episodic", 0.0, 0.8, 1),             # ANN-only, cos 0.0 vs query
        ("ann-at-floor", "quarterly budget review notes",
         "episodic", 0.0, 0.8, _vec_with_cos(0.3)),   # cos 0.3 -> INCLUDED
        ("ann-below-floor", "quarterly budget review notes",
         "episodic", 0.0, 0.8, _vec_with_cos(0.29)),  # cos 0.29 -> EXCLUDED
    ])
    _patch_embedder(monkeypatch, _unit_vec(0))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/recall", params={"q": "zebra deploy checklist"})
        assert r.status_code == 200
        assert {row["id"] for row in r.json()["results"]} == {
            "fts-row", "ann-at-floor",
        }  # ann-filler (cos 0.0) + ann-below-floor (cos 0.29) dropped
        r2 = await ac.get(
            "/api/recall",
            params={"q": "zebra deploy checklist", "min_sim": 0.0},
        )
        assert r2.status_code == 200
    sources = {row["id"]: row["source"] for row in r2.json()["results"]}
    assert sources == {
        "fts-row": "fts", "ann-filler": "vector",
        "ann-at-floor": "vector", "ann-below-floor": "vector",
    }


@pytest.mark.asyncio
async def test_recall_nonsense_query_returns_empty_not_junk(env_db, monkeypatch):
    """WP-G: nonsense query with the embedder mocked UP -- FTS matches
    nothing and the only ANN candidates are orthogonal filler (cos 0.0 <
    0.3 default floor), so the response is empty rather than junk."""
    await _seed_recall_rows(env_db, [
        ("fts-row", "zebra deploy checklist for staging environments",
         "episodic", 0.0, 0.8, None),
        ("ann-filler", "quarterly budget review notes",
         "episodic", 0.0, 0.8, 1),
    ])
    _patch_embedder(monkeypatch, _unit_vec(0))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/recall", params={"q": "zzzqqqxyz"})
    assert r.status_code == 200
    body = r.json()
    assert body["results"] == []
    assert body["low_confidence"] is False