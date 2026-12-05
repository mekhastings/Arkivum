"""Nightly cron maintenance (plan Phase 3 item 2).

Run from cron on the server (memory-server), e.g.:
    15 3 * * * /usr/bin/python3 /opt/ark-memory/scripts/nightly_maintenance.py

Tasks:
  1. DELETE expired working-tier rows (TTL purge).
  2. Rebuild memories_fts (keeps the FTS5 index compact).
  3. PRAGMA wal_checkpoint(TRUNCATE) so the WAL file does not grow unbounded.

The 6h incremental_vacuum pacing lives in the server's asyncio loop
(ark_memory/app.py); this script covers the nightly items only.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time

DB_PATH = os.getenv("ARK_DB", "/opt/ark-memory/memory.db")


def main() -> int:
    if not os.path.exists(DB_PATH):
        print(f"nightly_maintenance: DB not found at {DB_PATH}", file=sys.stderr)
        return 1
    db = sqlite3.connect(DB_PATH, timeout=10.0)
    db.execute("PRAGMA busy_timeout = 5000")
    try:
        t0 = time.time()
        cur = db.execute(
            "DELETE FROM memories WHERE ttl_seconds IS NOT NULL "
            "AND created_at + ttl_seconds < ?",
            (time.time(),),
        )
        purged = cur.rowcount
        # FTS mirror rows are removed by the DELETE trigger on memories;
        # rebuild keeps the index physically compact.
        db.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.commit()
        print(
            f"nightly_maintenance: purged={purged} ttl-expired rows, "
            f"fts rebuilt, wal checkpointed in {time.time() - t0:.2f}s"
        )
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())