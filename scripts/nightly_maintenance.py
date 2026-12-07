"""Nightly cron maintenance (plan Phase 3 item 2).

Run from cron on the server (memory-server), e.g.:
    15 3 * * * /usr/bin/python3 /opt/ark-memory/scripts/nightly_maintenance.py

Tasks:
  1. DELETE expired working-tier rows (TTL purge).
  2. Rebuild memories_fts (keeps the FTS5 index compact).
  3. PRAGMA wal_checkpoint(TRUNCATE) so the WAL file does not grow unbounded.
  4. Report archival sweep candidates (advisory; effective-importance decay signal).

The 6h incremental_vacuum pacing lives in the server's asyncio loop
(ark_memory/app.py); this script covers the nightly items only.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time

DB_PATH = os.getenv("ARK_DB", "/opt/ark-memory/memory.db")

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(REPO_ROOT, "ark_memory", "heuristics_config.json")

# Phase 4 archival sweep: a row is a CANDIDATE when its decayed importance
# effective_importance = importance * decay_rate ** (age_days / 30)
# (same formula as /api/boot ranking) falls below ARCHIVE_EFF_THRESHOLD
# after ARCHIVE_AGE_FLOOR_DAYS. Advisory report only -- a human decides;
# archiving = tombstone via DELETE /api/memories/{id}, never a hard delete.
ARCHIVE_EFF_THRESHOLD = 0.05
ARCHIVE_AGE_FLOOR_DAYS = 30.0
ARCHIVE_REPORT_LIMIT = 50
# 'core' tier is manual-policy (heuristics promotion_thresholds.learned_to_core);
# it is never an archival candidate.
ARCHIVE_EXEMPT_TIERS = ("core",)


def _decay_rate() -> float:
    """decay_rate from heuristics_config.json; any failure falls back to 0.95."""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            rate = float(json.load(f).get("decay_rate", 0.95))
        return rate if 0.0 < rate <= 1.0 else 0.95
    except Exception:
        return 0.95


def archive_candidates(db, decay_rate: float, now: float) -> list:
    """Live, non-superseded, non-exempt rows older than ARCHIVE_AGE_FLOOR_DAYS
    whose effective importance decayed below ARCHIVE_EFF_THRESHOLD. Returns
    (id, namespace, tier, importance, age_days, effective) sorted ascending by
    effective. Guarded for pre-v3/v4 deployments: a missing deleted_at or
    superseded_by column WIDENS the candidate set (tombstoned/superseded
    rows become candidates) -- advisory-only impact, and production DBs
    have carried both columns since migration v3/v4."""
    cols = {row[1] for row in db.execute("PRAGMA table_info(memories)").fetchall()}
    # Build the WHERE list and params in the SAME order: optional ttl guard
    # first, then tier placeholders, then the created_at age cutoff last.
    where = []
    params = []
    if "deleted_at" in cols:
        where.append("deleted_at IS NULL")
    if "superseded_by" in cols:
        where.append("superseded_by IS NULL")
    if "ttl_seconds" in cols:
        where.append("(ttl_seconds IS NULL OR created_at + ttl_seconds > ?)")
        params.append(now)
    placeholders = ",".join("?" for _ in ARCHIVE_EXEMPT_TIERS)
    where.append(f"COALESCE(tier,'') NOT IN ({placeholders})")
    params.extend(ARCHIVE_EXEMPT_TIERS)
    where.append("created_at <= ?")
    params.append(now - ARCHIVE_AGE_FLOOR_DAYS * 86400.0)
    sql = (
        "SELECT id, namespace, tier, importance, created_at FROM memories WHERE "
        + " AND ".join(where)
    )
    rows = db.execute(sql, params).fetchall()
    out = []
    for mid, ns, tier, imp, created in rows:
        age_days = max(0.0, (now - created) / 86400.0)
        eff = (imp if imp is not None else 0.5) * decay_rate ** (age_days / 30.0)
        if eff < ARCHIVE_EFF_THRESHOLD:
            out.append((mid, ns, tier, imp if imp is not None else 0.5, age_days, eff))
    out.sort(key=lambda t: t[5])
    return out[:ARCHIVE_REPORT_LIMIT]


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
        # Phase 4: archival sweep candidate signal (advisory report only).
        candidates = archive_candidates(db, _decay_rate(), time.time())
        # FTS mirror rows are removed by the DELETE trigger on memories;
        # rebuild keeps the index physically compact.
        db.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
        # Commit the purge/rebuild FIRST: wal_checkpoint(TRUNCATE) fails with
        # SQLITE_LOCKED ("database table is locked") while this connection
        # still holds the write transaction opened by the DELETE/rebuild.
        db.commit()
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        print(
            f"nightly_maintenance: purged={purged} ttl-expired rows, "
            f"fts rebuilt, wal checkpointed in {time.time() - t0:.2f}s"
        )
        if candidates:
            print(f"archive sweep: {len(candidates)} candidate(s) below effective importance {ARCHIVE_EFF_THRESHOLD} "
                  f"(advisory -- archive via tombstone, never hard delete):")
            for mid, ns, tier, imp, age_days, eff in candidates:
                print(f"  - {mid} ns={ns} tier={tier} imp={imp:.2f} age={age_days:.0f}d eff={eff:.3f}")
        else:
            print("archive sweep: no candidates")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())