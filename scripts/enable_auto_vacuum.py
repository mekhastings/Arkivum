"""One-off maintenance: rebuild an existing Arkivum DB with auto_vacuum=FULL.

Plan v4.1 Phase 0 item 2: SQLite forbids changing auto_vacuum once tables
exist, so fresh DBs get it automatically (db.ensure_fresh_auto_vacuum) and
existing DBs must be copy-and-rebuilt with this script.

Usage (stop the ark-memory service first):
    python -m scripts.enable_auto_vacuum /srv/ark-memory/memory.db        # dry run -> memory.db.new
    python -m scripts.enable_auto_vacuum /srv/ark-memory/memory.db --yes  # verify + atomic swap

Copy strategy: replay full schema DDL from sqlite_master (plain tables and
FTS5 virtual tables first, then indexes/triggers/views so AFTER INSERT
triggers do not double-populate FTS during the data copy), re-insert data
preserving rowids (critical: memories_fts.rowid must equal memories.rowid
for the recall join), then preserve user_version. Row counts are verified
before any swap. With --yes the original is kept as <db>.pre-autovac.bak.
"""
from __future__ import annotations

import os
import sqlite3
import sys

_BAK_SUFFIX = ".pre-autovac.bak"


def _list_tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [r[0] for r in rows]


def _virtual_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND sql LIKE 'CREATE VIRTUAL TABLE%'"
    ).fetchall()
    return {r[0] for r in rows}


def _vtab_ddl(conn: sqlite3.Connection, name: str) -> str:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return (row[0] or "") if row else ""


def _shadow_tables(all_tables: list[str], virtuals: set[str]) -> set[str]:
    """FTS5 shadow tables are named <vtab>_<suffix>; they are rebuilt when
    rows are inserted into the virtual table itself, never copied directly."""
    shadows: set[str] = set()
    for t in all_tables:
        for v in virtuals:
            if t != v and t.startswith(v + "_"):
                shadows.add(t)
                break
    return shadows


def _ddl_objects(conn: sqlite3.Connection, kind: str) -> list[str]:
    rows = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type=? AND sql IS NOT NULL", (kind,)
    ).fetchall()
    return [r[0] for r in rows]


def rebuild(src_path: str, apply_swap: bool) -> int:
    src = sqlite3.connect(src_path)
    try:
        av = src.execute("PRAGMA auto_vacuum").fetchone()[0]
        if av == 1:  # 1=FULL, 2=INCREMENTAL, 0=NONE
            print(f"{src_path}: auto_vacuum already FULL - nothing to do")
            return 0

        user_version = src.execute("PRAGMA user_version").fetchone()[0]
        all_tables = _list_tables(src)
        virtuals = _virtual_tables(src)
        shadows = _shadow_tables(all_tables, virtuals)
        # plain = real (non-virtual) tables that are not FTS5 shadow tables.
        plain = [t for t in all_tables if t not in virtuals and t not in shadows]
        # vec0 tables are derived ANN indexes: the app recreates and resyncs
        # them from memories.vec on every startup (lifespan -> _sync_vec_table),
        # and sqlite-vec must be loaded just to CREATE or query them -- which
        # this stdlib-only script must not assume. Skip them entirely; the
        # memories.vec BLOBs ride along with the plain-table data copy, so the
        # next app start rebuilds the index. FTS5 (built in) keeps its
        # rowid-preserving copy because the recall join needs that rowid.
        vec_virtuals = {t for t in virtuals if "vec0" in _vtab_ddl(src, t).lower()}
        fts_virtuals = sorted(virtuals - vec_virtuals)

        new_path = src_path + ".new"
        if os.path.exists(new_path):
            os.remove(new_path)
        dst = sqlite3.connect(new_path)
        try:
            # must be set before any table exists
            dst.execute("PRAGMA auto_vacuum=FULL")
            got = dst.execute("PRAGMA auto_vacuum").fetchone()[0]
            if got != 1:  # FULL reads back as 1 (2 would be INCREMENTAL)
                print(f"ERROR: could not enable auto_vacuum on {new_path} (got {got})")
                return 1

            # 1) create plain tables + virtual tables (no triggers/indexes yet)
            for t in plain:
                ddl = src.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (t,)
                ).fetchone()[0]
                dst.execute(ddl)
            for v in fts_virtuals:
                ddl = src.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (v,)
                ).fetchone()[0]
                dst.execute(ddl)

            # 2) copy plain table data (identical DDL => SELECT * is safe)
            for t in plain:
                rows = src.execute(f'SELECT * FROM "{t}"').fetchall()
                if rows:
                    cols = [d[0] for d in src.execute(f'SELECT * FROM "{t}" LIMIT 0').description]
                    collist = ",".join(f'"{c}"' for c in cols)
                    marks = ",".join("?" for _ in cols)
                    dst.executemany(f'INSERT INTO "{t}"({collist}) VALUES ({marks})', rows)

            # 3) copy FTS data preserving rowid (recall joins on rowid)
            for v in fts_virtuals:
                cols = [r[1] for r in src.execute(f'PRAGMA table_info("{v}")').fetchall()]
                if not cols:
                    continue
                collist = ",".join(f'"{c}"' for c in cols)
                rows = src.execute(f'SELECT rowid,{collist} FROM "{v}"').fetchall()
                if rows:
                    marks = ",".join("?" for _ in cols)
                    dst.executemany(f'INSERT INTO "{v}"(rowid,{collist}) VALUES (?,{marks})', rows)

            # 4) indexes, triggers, views after data is in place
            for stmt in _ddl_objects(src, "index") + _ddl_objects(src, "trigger") + _ddl_objects(src, "view"):
                dst.execute(stmt)

            dst.execute(f"PRAGMA user_version={int(user_version)}")
            dst.commit()

            # 5) verify row counts before any swap
            mismatches = []
            for t in plain + fts_virtuals:
                n_src = src.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]
                n_dst = dst.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]
                if n_src != n_dst:
                    mismatches.append((t, n_src, n_dst))
            if mismatches:
                print(f"ERROR: row-count mismatch, keeping {new_path} for inspection: {mismatches}")
                return 1
            dst_vac = dst.execute("PRAGMA auto_vacuum").fetchone()[0]
            print(f"OK: rebuilt with auto_vacuum={dst_vac}, user_version={user_version}, "
                  f"tables verified: {len(plain) + len(fts_virtuals)}")
        finally:
            dst.close()
        # Release the source file handle before the rename below: Windows
        # refuses os.replace() on a file with an open connection (Linux allows
        # it, but closing here is correct and portable). The outer finally
        # re-closes defensively; sqlite3 close() is idempotent.
        src.close()

        if apply_swap:
            bak_path = src_path + _BAK_SUFFIX
            if os.path.exists(bak_path):
                os.remove(bak_path)
            os.replace(src_path, bak_path)
            os.replace(new_path, src_path)
            for leftover in (src_path + "-wal", src_path + "-shm"):
                if os.path.exists(leftover):
                    os.remove(leftover)
            print(f"SWAPPED: original kept at {bak_path}")
        else:
            print(f"dry run: {new_path} ready. Re-run with --yes to swap (service stopped).")
        return 0
    finally:
        src.close()


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    apply_swap = "--yes" in argv[2:]
    if not os.path.exists(argv[1]):
        print(f"ERROR: no such file: {argv[1]}")
        return 2
    return rebuild(argv[1], apply_swap)


if __name__ == "__main__":
    sys.exit(main(sys.argv))