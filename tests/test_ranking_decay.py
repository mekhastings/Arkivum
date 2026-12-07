"""Phase 4: boot-ranking decay wiring (ark_memory/app.py).

Contract under test:
  * _load_decay_rate() reads heuristics_config.json next to app.py;
    any missing/unreadable/out-of-range value falls back to 0.95;
  * GET /api/boot scores each row with
        eff = importance(default 0.5) * _DECAY_RATE ** (age_days / 30)
    and reads _DECAY_RATE from the module global per request (live wiring,
    not baked in at import time);
  * the decayed-importance ranking reorders vs the OLD exp(-age/30) curve:
    an old important memory now beats a fresh unimportant one (0.9025 > 0.5),
    which documents the intended Phase 4 behavior change.
"""
import json
import sqlite3
import time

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