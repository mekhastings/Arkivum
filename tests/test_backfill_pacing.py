# WP-B3: backfill pacing named constants + test seam.
#
# Pins the OBSERVED sleep count of _drain_and_backfill (the drain loop sleeps
# after EVERY chunk including the last) and proves the env overrides
# (ARK_BACKFILL_CHUNK / ARK_BACKFILL_SLEEP_S) in a subprocess so importing
# app under a polluted env never leaks into other tests.
# Sync tests + asyncio.run on purpose: pytest-asyncio auto mode would make
# asyncio.run fail inside an already-running loop.
import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import aiosqlite

import ark_memory.app as app
from ark_memory.db import init_db
from ark_memory.schema_migration import apply_schema_migration

REPO_ROOT = str(Path(__file__).resolve().parents[1])


def _init_fixture(db_path: str, n_rows: int) -> None:
    """Temp FILE db through the production path: SCHEMA via init_db, then the
    v3+ migration that adds memories.vec and ann_index_pending, then n_rows
    minimal-but-valid memory rows with matching pending-queue entries."""

    async def _setup() -> None:
        db = await init_db(db_path)
        await db.close()
        apply_schema_migration(db_path)  # sync sqlite3; adds vec + ann_index_pending
        db = await aiosqlite.connect(db_path)
        try:
            ts = int(time.time())
            for i in range(n_rows):
                mid = f"mem-{i:05d}"
                await db.execute(
                    "INSERT INTO memories (id, tier, namespace, kind, content,"
                    " importance, created_at, updated_at)"
                    " VALUES (?, 'episodic', 'world', 'note', ?, 0.5, ?, ?)",
                    (mid, f"backfill pacing fixture row {i}", ts + i, ts + i),
                )
                await db.execute(
                    "INSERT INTO ann_index_pending (id, created_at) VALUES (?, ?)",
                    (mid, ts + i),
                )
            await db.commit()
        finally:
            await db.close()

    asyncio.run(_setup())


def test_seam_runs_and_is_patchable(monkeypatch):
    """The real seam completes; monkeypatching _backfill_sleep redirects the
    single pacing owner (this is how the loop-shape test observes sleeps)."""
    asyncio.run(app._backfill_sleep(0))  # real sleep, zero duration

    recorded = []

    async def recorder(s):
        recorded.append(s)

    monkeypatch.setattr(app, "_backfill_sleep", recorder)
    asyncio.run(app._backfill_sleep(0.2))
    assert recorded == [0.2]


def test_drain_and_backfill_chunk_sizes_and_sleep_count(tmp_path, monkeypatch):
    """1200 rows -> embed chunks [500, 500, 200]; sleep count pinned to the
    OBSERVED 3 (drain loop sleeps after every chunk incl. the last; the
    backfill while-loop adds 0 because every row already has a vec)."""
    db_path = str(tmp_path / "backfill_pacing.db")
    _init_fixture(db_path, 1200)
    monkeypatch.setenv("ARK_DB", db_path)

    chunk_sizes = []

    async def fake_embed(texts, leg="query"):  # WP-D1: leg kwarg added to embed_texts
        chunk_sizes.append(len(texts))
        return [[0.01] * 4] * len(texts)

    sleep_calls = []

    async def fake_sleep(s):
        sleep_calls.append(s)

    monkeypatch.setattr(app, "embed_texts", fake_embed)
    monkeypatch.setattr(app, "_backfill_sleep", fake_sleep)

    wrote = asyncio.run(app._drain_and_backfill())

    assert chunk_sizes == [500, 500, 200]
    assert len(sleep_calls) == 3  # OBSERVED count, pinned (see docstring)
    assert sleep_calls == [app.BACKFILL_SLEEP_S] * 3
    assert wrote is True

    async def _count_vecs():
        db = await aiosqlite.connect(db_path)
        try:
            cur = await db.execute("SELECT COUNT(*) FROM memories")
            total = (await cur.fetchone())[0]
            cur = await db.execute("SELECT COUNT(*) FROM memories WHERE vec IS NULL")
            missing = (await cur.fetchone())[0]
        finally:
            await db.close()
        return total, missing

    total, missing = asyncio.run(_count_vecs())
    assert total == 1200
    assert missing == 0


def test_env_overrides_subprocess_isolation():
    """ARK_BACKFILL_CHUNK / ARK_BACKFILL_SLEEP_S are read at import time, so
    they are verified in a subprocess -- importing app in-process under a
    polluted env would leak into every other test."""
    code = (
        "import os; "
        "os.environ['ARK_BACKFILL_CHUNK']='7'; "
        "os.environ['ARK_BACKFILL_SLEEP_S']='0.01'; "
        "from ark_memory import app; "
        "assert app._BACKFILL_CHUNK == 7, app._BACKFILL_CHUNK; "
        "assert app.BACKFILL_SLEEP_S == 0.01, app.BACKFILL_SLEEP_S; "
        "print('override ok')"
    )
    env = {**os.environ, "ARK_BACKFILL_CHUNK": "7", "ARK_BACKFILL_SLEEP_S": "0.01"}
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, env=env, cwd=REPO_ROOT,
    )
    assert proc.returncode == 0, proc.stderr
    assert "override ok" in proc.stdout
