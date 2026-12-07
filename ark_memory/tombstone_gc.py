"""Phase 2 tombstone GC: hard-delete soft-deleted rows past the restore window.

Nightly cron entry point (deploy/cron-nightly.sh runs
``python -m ark_memory.tombstone_gc <db-path>``). Single writer: the server
owns the write queue, but this runs in the maintenance window (ionice/nice)
against the same DB the service uses -- busy_timeout guarded, one short
transaction. The memories_ad FTS trigger fires per deleted row; vec0 orphans
are dropped by the next _sync_vec_table resync (it reads memories.vec ground
truth and excludes tombstoned rows).

Stdlib-only on purpose: the cron path must work even if the server venv is
mid-repair. The gc function is importable so tests drive the same code the
cron runs (fixture timestamps, injected ``now``).
"""
import logging
import os
import sqlite3
import sys
import time

TOMBSTONE_MAX_AGE_DAYS = 90  # plan Phase 2: restore window == GC horizon
TOMBSTONE_MAX_AGE_S = TOMBSTONE_MAX_AGE_DAYS * 86400


def gc_tombstones(db_path: str, max_age_days: int = TOMBSTONE_MAX_AGE_DAYS, now: int | None = None) -> int:
    """Delete memories tombstoned older than max_age_days. Returns rows purged.

    ``now`` (epoch seconds) is injectable for deterministic tests. Pre-v4 DBs
    (no deleted_at column) are a no-op -- nothing was ever soft-deleted there.
    """
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        # FK hygiene: entities.memory_id SET NULL and merge_suggestions /
        # ann_index_pending CASCADE only fire when foreign_keys is ON
        # (SQLite defaults it OFF per connection); without this the purge
        # leaves orphan dependents behind (review M3).
        conn.execute("PRAGMA foreign_keys=ON")
        cur = conn.cursor()
        cols = [row[1] for row in cur.execute("PRAGMA table_info(memories)").fetchall()]
        if "deleted_at" not in cols:
            return 0
        cutoff = (now if now is not None else int(time.time())) - max_age_days * 86400
        cur.execute(
            "DELETE FROM memories WHERE deleted_at IS NOT NULL AND deleted_at < ?",
            (cutoff,),
        )
        purged = cur.rowcount
        conn.commit()
        return purged
    finally:
        conn.close()


def main(argv: list) -> int:
    db_path = argv[1] if len(argv) > 1 else os.getenv("ARK_DB")
    if not db_path:
        print("usage: python -m ark_memory.tombstone_gc <db-path>  (or set ARK_DB)", file=sys.stderr)
        return 2
    purged = gc_tombstones(db_path)
    print(f"tombstone GC: {purged} row(s) purged from {db_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))