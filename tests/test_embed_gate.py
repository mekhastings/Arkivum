# WP-C: embedding-space version gate + operator reindex CLI.
#
# Mirrors tests/test_backfill_pacing.py: sync tests + asyncio.run on purpose
# (pytest-asyncio auto mode would make asyncio.run fail inside an
# already-running loop). The reindex CLI is driven through main(argv) with a
# stubbed embed_local.embed_passages so no model ever loads; the gate global
# is restored in fixture teardown so a closed gate never leaks between tests.
import asyncio
import importlib.util
import logging
import math
import sqlite3
import time
from pathlib import Path

import aiosqlite
import pytest

import ark_memory.app as app
from ark_memory import embed_local
from ark_memory.db import init_db
from ark_memory.schema_migration import apply_schema_migration

REPO_ROOT = str(Path(__file__).resolve().parents[1])


def _load_reindex_module():
    """scripts/ has no __init__.py -- load reindex_vectors.py by path."""
    spec = importlib.util.spec_from_file_location(
        "reindex_vectors", Path(REPO_ROOT) / "scripts" / "reindex_vectors.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _init_db(db_path: str) -> None:
    """Temp FILE db through the production path: SCHEMA via init_db, then the
    v3+ migration that adds memories.vec / ann_index_pending / merge_suggestions."""

    async def _setup() -> None:
        db = await init_db(db_path)
        await db.close()
        apply_schema_migration(db_path)

    asyncio.run(_setup())


@pytest.fixture
def gate_db(tmp_path, monkeypatch):
    db_path = str(tmp_path / "gate.db")
    _init_db(db_path)
    monkeypatch.setenv("ARK_DB", db_path)
    monkeypatch.delenv("ARK_EMBED_LOCAL_MODEL", raising=False)
    yield db_path
    app._EMBED_GATE_OK = True  # restore the process-global gate


def test_version_gate_mismatch(gate_db, caplog):
    """Stored identity != active identity => gate closes (BM25-only), the
    verbatim warning fires, and the _ensure_vec_table chokepoint refuses."""
    db_path = gate_db
    con = sqlite3.connect(db_path)
    con.execute(
        "INSERT INTO embed_meta(model_id, dim, prefix_scheme, normalize, updated_at)"
        " VALUES ('old-model', 512, 'x', 'y', ?)", (int(time.time()),),
    )
    con.commit()
    con.close()

    with caplog.at_level(logging.WARNING):
        asyncio.run(app._embed_gate_check(db_path))
    assert app._EMBED_GATE_OK is False
    assert "embed model/dim mismatch" in caplog.text

    # While the gate is closed the chokepoint returns False on a real
    # connection (no vec table is created or touched).
    async def _ensure():
        db = await aiosqlite.connect(db_path)
        try:
            return await app._ensure_vec_table(db)
        finally:
            await db.close()

    assert asyncio.run(_ensure()) is False


def test_seed_clean_boot(gate_db, monkeypatch, caplog):
    """No embed_meta row => the helper seeds the ACTIVE backend's identity,
    gate stays True, and a second call sees stored==cur (no warning)."""
    db_path = gate_db
    monkeypatch.setattr(app, "MODE", "auto")  # determinism: local identity leg
    app._EMBED_GATE_OK = True
    with caplog.at_level(logging.INFO):
        asyncio.run(app._embed_gate_check(db_path))
        assert app._EMBED_GATE_OK is True
        con = sqlite3.connect(db_path)
        try:
            row = con.execute(
                "SELECT model_id, dim, prefix_scheme, normalize FROM embed_meta"
            ).fetchone()
        finally:
            con.close()
        assert row == (
            embed_local.model_id(), embed_local.DIM,
            "search_document:+search_query:", "l2",
        )
        # Second call: stored == current -> no mismatch warning, gate stays open.
        asyncio.run(app._embed_gate_check(db_path))
        assert app._EMBED_GATE_OK is True
        assert "mismatch" not in caplog.text


def _unit_stub_embed(texts):
    """Stub for embed_local.embed_passages: one 768-dim L2-unit vector per
    text (the script must pass RAW text; the stub is prefix-agnostic)."""
    out = []
    for _t in texts:
        v = [0.01] * embed_local.DIM
        n = math.sqrt(sum(x * x for x in v))
        out.append([x / n for x in v])
    return out


def _seed_memories(db_path: str, n_rows: int) -> None:
    async def _seed() -> None:
        db = await aiosqlite.connect(db_path)
        try:
            ts = int(time.time())
            for i in range(n_rows):
                await db.execute(
                    "INSERT INTO memories (id, tier, namespace, kind, content,"
                    " importance, created_at, updated_at)"
                    " VALUES (?, 'episodic', 'world', 'note', ?, 0.5, ?, ?)",
                    (f"mem-{i:05d}", f"reindex fixture row {i}", ts + i, ts + i),
                )
            await db.commit()
        finally:
            await db.close()

    asyncio.run(_seed())


def test_reindex_5rows(tmp_path, monkeypatch):
    """--yes on 5 vec-less rows: batches of 2 -> all embedded (768*4-byte
    blobs), embed_meta pinned to the local identity, queue drained, and a
    second run converges (exit 0, counts unchanged)."""
    db_path = str(tmp_path / "reindex.db")
    _init_db(db_path)
    monkeypatch.setenv("ARK_DB", db_path)
    monkeypatch.delenv("ARK_EMBED_LOCAL_MODEL", raising=False)
    _seed_memories(db_path, 5)
    # The script imports embed_local lazily (and app.py already imported it);
    # patching the module attribute is what the script picks up.
    monkeypatch.setattr(embed_local, "embed_passages", _unit_stub_embed)
    monkeypatch.setattr(time, "sleep", lambda s: None)  # skip pacing in tests

    rv = _load_reindex_module()
    assert rv.main(["--yes", "--batch-size", "2"]) == 0

    con = sqlite3.connect(db_path)
    try:
        rows = con.execute("SELECT id, vec FROM memories ORDER BY id").fetchall()
        assert len(rows) == 5
        for _mid, vec in rows:
            assert vec is not None and len(vec) == embed_local.DIM * 4
        meta = con.execute(
            "SELECT model_id, dim, prefix_scheme, normalize FROM embed_meta"
        ).fetchone()
        assert meta == (
            "nomic-ai/nomic-embed-text-v1.5-Q", 768,
            "search_document:+search_query:", "l2",
        )
        assert con.execute("SELECT COUNT(*) FROM ann_index_pending").fetchone()[0] == 0
    finally:
        con.close()

    # Second run: no-op in effect -- exit 0, every row still embedded.
    assert rv.main(["--yes", "--batch-size", "2"]) == 0
    con = sqlite3.connect(db_path)
    try:
        n = con.execute("SELECT COUNT(*) FROM memories WHERE vec IS NOT NULL").fetchone()[0]
        assert n == 5
    finally:
        con.close()


def test_invalidation(tmp_path, monkeypatch):
    """Pending suggestions computed in the old space are invalidated by
    reindex; non-pending rows are untouched."""
    db_path = str(tmp_path / "invalidation.db")
    _init_db(db_path)
    monkeypatch.setenv("ARK_DB", db_path)
    monkeypatch.delenv("ARK_EMBED_LOCAL_MODEL", raising=False)

    # Parent rows for the FK references + 2 pending + 1 merged suggestion.
    con = sqlite3.connect(db_path)
    ts = int(time.time())
    for i in range(3):
        for side in ("a", "b"):
            mid = f"{side}{i}"
            con.execute(
                "INSERT INTO memories (id, tier, namespace, kind, content,"
                " importance, created_at, updated_at)"
                " VALUES (?, 'episodic', 'world', 'note', ?, 0.5, ?, ?)",
                (mid, f"invalidation fixture {mid}", ts + i, ts + i),
            )
    con.execute(
        "INSERT INTO merge_suggestions(old_id, new_id, namespace, similarity, created_at)"
        " VALUES ('a0', 'b0', 'world', 0.99, ?)", (ts,),
    )
    con.execute(
        "INSERT INTO merge_suggestions(old_id, new_id, namespace, similarity, created_at)"
        " VALUES ('a1', 'b1', 'world', 0.99, ?)", (ts,),
    )
    con.execute(
        "INSERT INTO merge_suggestions(old_id, new_id, namespace, similarity, status, created_at)"
        " VALUES ('a2', 'b2', 'world', 0.99, 'merged', ?)", (ts,),
    )
    con.commit()

    # Pin the schema reality: the v3 CHECK(status IN ('pending','merged',
    # 'dismissed')) rejects 'invalidated', so the script's fallback to
    # 'dismissed' is the live path today. If a future migration widens the
    # CHECK this assert fails and the expectation below must be revisited.
    probe = sqlite3.connect(db_path)
    try:
        try:
            probe.execute("UPDATE merge_suggestions SET status='invalidated' WHERE old_id='a2'")
            check_blocks = False
        except sqlite3.IntegrityError:
            check_blocks = True
    finally:
        probe.close()
    assert check_blocks

    monkeypatch.setattr(embed_local, "embed_passages", _unit_stub_embed)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    rv = _load_reindex_module()
    assert rv.main(["--yes"]) == 0

    by_old = dict(con.execute("SELECT old_id, status FROM merge_suggestions"))
    con.close()
    assert by_old["a2"] == "merged"  # non-pending untouched
    # pending -> invalidated when the CHECK allows it; 'dismissed' (the
    # schema-legal stale marker) with today's v3 CHECK.
    assert by_old["a0"] in ("invalidated", "dismissed")
    assert by_old["a1"] in ("invalidated", "dismissed")


def test_no_yes_exit2(tmp_path, monkeypatch):
    """No --yes and no --dry-run => refusal exit 2; --dry-run => exit 0 with
    no writes (embed_meta stays empty)."""
    db_path = str(tmp_path / "noyes.db")
    _init_db(db_path)
    monkeypatch.setenv("ARK_DB", db_path)
    rv = _load_reindex_module()
    assert rv.main([]) == 2
    assert rv.main(["--dry-run"]) == 0
    con = sqlite3.connect(db_path)
    try:
        assert con.execute("SELECT COUNT(*) FROM embed_meta").fetchone()[0] == 0
    finally:
        con.close()
