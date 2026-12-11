"""WP-C: idempotent operator reindex of the local embedding space.

After a local embed model/dim swap the old memories.vec blobs belong to a
dead space; the startup gate (app.py) then serves BM25-only until this runs:
drop the vec0 index (skipped with a warning when sqlite-vec cannot load --
_sync_vec_table rebuilds it anyway), clear memories.vec, requeue live ids,
embed in committed batches (RAW text -- embed_local owns prefixes + L2 norm;
float32 LE blobs, mirror of app._vec_to_blob), upsert the LOCAL identity
into embed_meta, invalidate pending merge_suggestions, VACUUM only when
rows were processed.

Usage (stop the ark-memory service first):
    python scripts/reindex_vectors.py --dry-run        # planned counts, no writes
    python scripts/reindex_vectors.py --yes            # full reindex
    python scripts/reindex_vectors.py --yes --model <id> --batch-size 500

Exit: 0 ok / 2 usage refusal / 1 wall-budget abort (ARK_REINDEX_WALL_S,
default 3600s). Abort semantics: committed batches stay, but the
unconditional vec clear means a re-run CONVERGES, not resumes -- it
restarts the embed pass (requeue picks vec-IS-NULL live rows only).
Size ARK_REINDEX_WALL_S for the full pass on large DBs. (Reviewer
fix, merge-with-fixes #1: earlier "resume-safe" wording overstated.)

Pacing: sync CLI, so inter-batch pacing is a plain time.sleep -- the async
_backfill_sleep seam in app.py belongs to the asyncio maintenance loop and
is not reachable from here (deliberate divergence, WP-C).
"""
from __future__ import annotations

import argparse
import math
import os
import sqlite3
import struct
import sys
import time
from pathlib import Path

# Direct execution (`python scripts/reindex_vectors.py`) puts scripts/ on
# sys.path, not the repo root -- make `ark_memory` importable either way.
_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

_VEC_TABLE = "memory_vec_idx"  # mirror of app._VEC_TABLE
_PACING_SLEEP_S = 0.2          # inter-batch pacing (sync counterpart of BACKFILL_SLEEP_S)
_WALL_BUDGET_ENV = "ARK_REINDEX_WALL_S"


def _vec_to_blob(vec) -> bytes:
    """Mirror of app.py:_vec_to_blob -- float32 little-endian."""
    return struct.pack(f"<{len(vec)}f", *vec)


def _live_filters(con: sqlite3.Connection):
    """Mirror _sync_vec_table's exclusions (superseded + tombstoned), guarded
    on column existence like app.py does. None when memories.vec is absent."""
    cols = [r[1] for r in con.execute("PRAGMA table_info(memories)")]
    if "vec" not in cols:
        return None
    sup = " AND superseded_by IS NULL" if "superseded_by" in cols else ""
    dele = " AND deleted_at IS NULL" if "deleted_at" in cols else ""
    return sup, dele


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Rebuild the local embedding space (WP-C).")
    ap.add_argument("--yes", action="store_true", help="required for any writes")
    ap.add_argument("--batch-size", type=int, default=500)
    ap.add_argument("--dry-run", action="store_true", help="counts only, no writes")
    ap.add_argument("--model", default=None, help="override ARK_EMBED_LOCAL_MODEL")
    args = ap.parse_args(argv)

    if not args.yes and not args.dry_run:
        print("refusing: pass --yes to reindex (or --dry-run for counts)", file=sys.stderr)
        return 2

    if args.model:
        # Set BEFORE any embed_local import (app.py imports it at module
        # level, so the override must land before `from ark_memory.app ...`).
        os.environ["ARK_EMBED_LOCAL_MODEL"] = args.model

    from ark_memory.app import get_db_path
    db_path = get_db_path()
    if not db_path or db_path.startswith("file:") or ":memory:" in db_path or not os.path.exists(db_path):
        print(f"refusing: a real file DB is required, got {db_path!r}", file=sys.stderr)
        return 2

    con = sqlite3.connect(db_path)
    con.execute("PRAGMA busy_timeout=5000")
    filt = _live_filters(con)
    if filt is None:
        print("refusing: memories.vec missing (pre-v3 DB; migrate first)", file=sys.stderr)
        con.close()
        return 2
    sup, dele = filt

    if args.dry_run:
        live = con.execute(
            f"SELECT COUNT(*) FROM memories WHERE vec IS NULL{sup}{dele}"
        ).fetchone()[0]
        print(f"dry-run: {live} rows need embedding -> "
              f"{math.ceil(live / args.batch_size)} batch(es) of {args.batch_size}; no writes")
        con.close()
        return 0

    # --- real run ---------------------------------------------------------
    ext_ok = True
    try:
        import sqlite_vec
        con.enable_load_extension(True)
        con.load_extension(sqlite_vec.loadable_path())
    except Exception as exc:
        ext_ok = False
        print(f"warning: sqlite-vec unavailable ({exc}); skipping {_VEC_TABLE} DROP", file=sys.stderr)
    if ext_ok:
        con.execute(f"DROP TABLE IF EXISTS {_VEC_TABLE}")
    con.execute("UPDATE memories SET vec=NULL")
    con.execute("DELETE FROM ann_index_pending")
    con.execute(
        "INSERT OR IGNORE INTO ann_index_pending(id, created_at) SELECT id, created_at"
        f" FROM memories WHERE vec IS NULL{sup}{dele}"
    )
    con.commit()

    from ark_memory import embed_local  # lazy: env override must land first

    budget = float(os.environ.get(_WALL_BUDGET_ENV, "3600"))
    start = time.time()
    rows_processed = 0
    while True:
        batch = con.execute(
            "SELECT p.id, m.content FROM ann_index_pending p"
            " JOIN memories m ON m.id = p.id ORDER BY p.created_at LIMIT ?",
            (args.batch_size,),
        ).fetchall()
        if not batch:
            break
        if time.time() - start > budget:
            print(f"wall budget {budget:.0f}s exceeded after {rows_processed} rows; "
                  "committed batches persist -- re-run to converge", file=sys.stderr)
            con.close()
            return 1
        ids = [r[0] for r in batch]
        vecs = embed_local.embed_passages([r[1] for r in batch])  # RAW text; module owns prefixes/norm
        if len(vecs) != len(ids):
            con.rollback()
            print(f"error: embedder returned {len(vecs)} vectors for {len(ids)} rows", file=sys.stderr)
            con.close()
            return 1
        for mid, vec in zip(ids, vecs):
            con.execute("UPDATE memories SET vec=? WHERE id=?", (_vec_to_blob(vec), mid))
        con.execute(f"DELETE FROM ann_index_pending WHERE id IN ({','.join('?' * len(ids))})", ids)
        con.commit()
        rows_processed += len(ids)
        time.sleep(_PACING_SLEEP_S)

    # embed_meta: pin the new LOCAL identity (same upsert shape as app._seed_embed_meta).
    con.execute(
        "CREATE TABLE IF NOT EXISTS embed_meta(model_id TEXT PRIMARY KEY, dim INTEGER NOT NULL,"
        " prefix_scheme TEXT NOT NULL, normalize TEXT NOT NULL, updated_at INTEGER NOT NULL)"
    )
    con.execute(
        "INSERT INTO embed_meta(model_id, dim, prefix_scheme, normalize, updated_at)"
        " VALUES (?,?,?,?,?) ON CONFLICT(model_id) DO UPDATE SET"
        " dim=excluded.dim, prefix_scheme=excluded.prefix_scheme,"
        " normalize=excluded.normalize, updated_at=excluded.updated_at",
        (embed_local.model_id(), embed_local.DIM, "search_document:+search_query:", "l2", int(time.time())),
    )

    # Stale-space advisories: pending suggestions were computed in the old space.
    invalidated = 0
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='merge_suggestions'").fetchone():
        try:
            cur = con.execute("UPDATE merge_suggestions SET status='invalidated' WHERE status='pending'")
        except sqlite3.IntegrityError:
            # v3 CHECK(status IN ('pending','merged','dismissed')) rejects
            # 'invalidated'; 'dismissed' is the schema-legal stale marker.
            cur = con.execute("UPDATE merge_suggestions SET status='dismissed' WHERE status='pending'")
            print("warning: schema CHECK rejects 'invalidated'; marked pending suggestions 'dismissed'", file=sys.stderr)
        invalidated = cur.rowcount
    con.commit()

    if rows_processed > 0:  # documented guard: never VACUUM an empty/aborted run
        con.execute("VACUUM")
    con.close()
    print(f"reindex done: {rows_processed} rows embedded, {invalidated} suggestions invalidated")
    return 0


if __name__ == "__main__":
    sys.exit(main())
