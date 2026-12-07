"""Regression tests for scripts/enable_auto_vacuum.py.

The live v4.2 DB carries a sqlite-vec (vec0) memory_vec_idx table. Two bugs made
the rebuild unusable and are pinned here:

1. auto_vacuum constants were backwards -- FULL reads back as 1, INCREMENTAL as
   2. The old code validated ``got != 2`` after ``PRAGMA auto_vacuum=FULL`` (so
   it failed on every DB) and skipped ``av == 2`` as "already FULL" (that is
   INCREMENTAL).
2. The rebuild recreated/queried every virtual table, but the vec0 table needs
   the sqlite-vec extension just to be created or read. It must be skipped: the
   vec0 index is derived from memories.vec, which the app resyncs on startup
   (lifespan -> _sync_vec_table). FTS5 (built in) keeps its rowid-preserving
   copy because the recall join depends on it.
"""
import importlib.util
import os
import sqlite3
import struct
from pathlib import Path

import pytest

sqlite_vec = pytest.importorskip("sqlite_vec")

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "enable_auto_vacuum.py"
_VEC_BLOB = struct.pack("4f", 1.0, 0.0, 0.0, 0.0)


def _load_module():
    spec = importlib.util.spec_from_file_location("enable_auto_vacuum", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _build_src_db(path: str, with_vec: bool = True) -> None:
    """Source DB shaped like the live one: plain + FTS5 (+ vec0), auto_vacuum NONE."""
    for suffix in ("", "-wal", "-shm", ".new", ".pre-autovac.bak"):
        p = path + suffix
        if os.path.exists(p):
            os.remove(p)
    src = sqlite3.connect(path)
    if with_vec:
        src.enable_load_extension(True)
        src.load_extension(sqlite_vec.loadable_path())
        src.enable_load_extension(False)
    src.execute("CREATE TABLE memories(id INTEGER PRIMARY KEY, content TEXT, vec BLOB)")
    src.execute("CREATE VIRTUAL TABLE memories_fts USING fts5(content)")
    if with_vec:
        src.execute(
            "CREATE VIRTUAL TABLE memory_vec_idx USING vec0("
            "memory_rowid INTEGER PRIMARY KEY, embedding FLOAT[4])"
        )
    src.execute("INSERT INTO memories(id, content, vec) VALUES (1, 'hello world', ?)", (_VEC_BLOB,))
    src.execute("INSERT INTO memories_fts(rowid, content) VALUES (1, 'hello world')")
    if with_vec:
        src.execute(
            "INSERT INTO memory_vec_idx(memory_rowid, embedding) VALUES (1, ?)", (_VEC_BLOB,)
        )
    src.commit()
    src.close()


def _table_names(db_path: str) -> set:
    con = sqlite3.connect(db_path)
    try:
        return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        con.close()


def test_rebuild_sets_full_skips_vec_and_preserves_data(tmp_path):
    mod = _load_module()
    db_path = str(tmp_path / "memory.db")
    _build_src_db(db_path, with_vec=True)
    con = sqlite3.connect(db_path)
    try:
        assert con.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
    finally:
        con.close()

    # dry run must succeed (old code died here on the got != 2 check)
    assert mod.rebuild(db_path, apply_swap=False) == 0
    new_path = db_path + ".new"
    assert os.path.exists(new_path)

    con = sqlite3.connect(new_path)
    try:
        assert con.execute("PRAGMA auto_vacuum").fetchone()[0] == 1  # FULL
        # plain data preserved, incl. the vec BLOB that feeds the app resync
        assert con.execute("SELECT id, content, vec FROM memories").fetchall() == [
            (1, "hello world", _VEC_BLOB)
        ]
        # FTS5 preserved with its rowid (recall join)
        assert con.execute("SELECT rowid, content FROM memories_fts").fetchall() == [
            (1, "hello world")
        ]
    finally:
        con.close()
    # vec0 is skipped entirely; the app recreates + resyncs it on startup
    assert "memory_vec_idx" not in _table_names(new_path)

    # --yes swaps atomically and keeps the original as a backup
    assert mod.rebuild(db_path, apply_swap=True) == 0
    assert os.path.exists(db_path)
    assert os.path.exists(db_path + ".pre-autovac.bak")
    con = sqlite3.connect(db_path)
    try:
        assert con.execute("PRAGMA auto_vacuum").fetchone()[0] == 1
    finally:
        con.close()
    assert "memory_vec_idx" not in _table_names(db_path)


def test_rerun_on_full_db_is_noop(tmp_path):
    mod = _load_module()
    db_path = str(tmp_path / "memory.db")
    _build_src_db(db_path, with_vec=True)
    assert mod.rebuild(db_path, apply_swap=True) == 0  # now FULL
    # second run detects FULL (av == 1) and does nothing
    assert mod.rebuild(db_path, apply_swap=True) == 0
    con = sqlite3.connect(db_path)
    try:
        assert con.execute("PRAGMA auto_vacuum").fetchone()[0] == 1
        assert con.execute("SELECT id, content FROM memories").fetchall() == [(1, "hello world")]
    finally:
        con.close()


def test_db_without_vec_still_rebuilds(tmp_path):
    """Backward compat: a pre-v4.2 DB (no vec0 table) rebuilds as before."""
    mod = _load_module()
    db_path = str(tmp_path / "memory.db")
    _build_src_db(db_path, with_vec=False)
    assert mod.rebuild(db_path, apply_swap=True) == 0
    con = sqlite3.connect(db_path)
    try:
        assert con.execute("PRAGMA auto_vacuum").fetchone()[0] == 1
        assert con.execute("SELECT id, content FROM memories").fetchall() == [(1, "hello world")]
    finally:
        con.close()