"""Nightly digest promotion (plan WP-J2, rule DG4).

Run from cron on the memory server, 10 minutes after nightly_maintenance, e.g.
(INSTALL_DIR = deploy dir, e.g. /opt/ark-memory):
    25 3 * * * cd /opt/ark-memory && .venv/bin/python scripts/nightly_promotion.py >> /tmp/ark-promote.log 2>&1

Rule: a digest row is promoted out of the working tier when
    tier='working' AND kind='digest' AND recall_hits >= 1
    AND the last recall falls inside the row's own ttl window
    (last_recalled_at + ttl_seconds >= now).
Promotion sets tier='episodic' and ttl_seconds=NULL: the digest has proven
itself and is no longer ephemeral. Because tier leaves 'working', the WHERE
clause makes a second run the same night a no-op (idempotent by construction).

ttl-NULL adjudication (deliberate choice): digests are created WITH a ttl by
the digest generator, but a proven hit is proof of value even when the ttl is
missing -- a digest with recall_hits >= 1 and ttl_seconds IS NULL (or a NULL
last_recalled_at, so the window cannot be evaluated) is STILL promoted, and
the skipped ttl-window check is logged.

Zero-hit digests are untouched: expiry is the TTL purge's job
(nightly_maintenance.py) -- this script never deletes anything. Non-digest
rows are never touched. Tombstoned/superseded digests are skipped when those
columns exist (defensive guard, same style as nightly_maintenance) -- the
guards are enforced in BOTH the candidate SELECT and the promotion UPDATE's
WHERE (TOCTOU re-check: a row tombstoned between selection and update is
left untouched and excluded from the promotion log).

Never raises to cron: pre-v6 DBs (missing recall_hits/last_recalled_at
columns) log and exit 0; any unexpected error is caught, logged, and exits 0.
Env var ARK_DB is read at process start (cron runs fresh processes nightly).
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time

# ARK_DB must point at the real DB (default assumes INSTALL_DIR=/opt/ark-memory).
DB_PATH = os.getenv("ARK_DB", "/opt/ark-memory/memory.db")

# v6 columns the promotion rule depends on; absent -> pre-v6 DB, exit cleanly.
HIT_COLUMNS = ("recall_hits", "last_recalled_at")


def digest_candidates(db, now: float):
    """Working-tier digests with >= 1 hit inside their own ttl window.

    Returns None for pre-v6 DBs (hit-counter columns absent); otherwise a
    list of (id, namespace, kind, hits, ttl_seconds, last_recalled_at).
    Read-only. `namespace` is base-schema (db.py, NOT NULL), so it is
    selected unconditionally; the v6 guard below covers only the hit
    counters."""
    cols = {row[1] for row in db.execute("PRAGMA table_info(memories)").fetchall()}
    if not set(HIT_COLUMNS) <= cols:
        return None
    where = ["tier = 'working'", "kind = 'digest'", "recall_hits >= 1"]
    params = []
    if "deleted_at" in cols:
        where.append("deleted_at IS NULL")
    if "superseded_by" in cols:
        where.append("superseded_by IS NULL")
    # ttl-window guard: a NULL ttl_seconds or last_recalled_at skips the
    # window check (adjudicated in the module docstring -- still promotable).
    where.append(
        "(ttl_seconds IS NULL OR last_recalled_at IS NULL "
        "OR last_recalled_at + ttl_seconds >= ?)"
    )
    params.append(now)
    sql = (
        "SELECT id, namespace, kind, recall_hits, ttl_seconds, last_recalled_at "
        "FROM memories WHERE " + " AND ".join(where)
    )
    return db.execute(sql, params).fetchall()


def apply_promotions(db, candidates, now: float) -> list:
    """Promote each candidate (tier -> episodic, ttl -> NULL) and return one
    advisory log line per row. Caller commits. Log lines carry `ns=` (EGM
    NIT-4, matching nightly_maintenance.py:176 archive-sweep style).

    The UPDATE re-checks the tombstone/superseded guards in its WHERE, using
    the same column-presence probing as digest_candidates' SELECT (EGM
    R2-3): a row tombstoned or superseded between candidate selection and
    update is left untouched and excluded from the returned log lines."""
    cols = {row[1] for row in db.execute("PRAGMA table_info(memories)").fetchall()}
    guards = []
    if "deleted_at" in cols:
        guards.append("deleted_at IS NULL")
    if "superseded_by" in cols:
        guards.append("superseded_by IS NULL")
    guard_sql = (" AND " + " AND ".join(guards)) if guards else ""
    lines = []
    for mid, ns, kind, hits, ttl, last in candidates:
        cur = db.execute(
            "UPDATE memories SET tier='episodic', ttl_seconds=NULL, updated_at=? "
            "WHERE id=?" + guard_sql,
            (int(now), mid),
        )
        if cur.rowcount == 0:
            continue  # tombstoned/superseded since selection (or row gone): skip
        if ttl is None or last is None:
            lines.append(
                f"promoted {mid} ns={ns} kind={kind} hits={hits} "
                "(ttl-window check skipped: ttl/last_recalled_at NULL)"
            )
        else:
            lines.append(f"promoted {mid} ns={ns} kind={kind} hits={hits}")
    return lines


def main() -> int:
    if not os.path.exists(DB_PATH):
        print(f"nightly_promotion: DB not found at {DB_PATH}", file=sys.stderr)
        return 1
    db = sqlite3.connect(DB_PATH, timeout=10.0)
    db.execute("PRAGMA busy_timeout = 5000")
    try:
        try:
            now = time.time()
            candidates = digest_candidates(db, now)
            if candidates is None:
                print("nightly_promotion: hit-counter columns absent "
                      "(pre-v6 DB) -- nothing to promote")
                return 0
            lines = apply_promotions(db, candidates, now)
            db.commit()  # explicit commit, repo write convention
            print(f"nightly_promotion: promoted={len(lines)} digest(s)")
            for line in lines:
                print(f"  - {line}")
        except Exception as exc:  # belt-and-braces: never raise to cron
            print(f"nightly_promotion: unexpected error: {exc}", file=sys.stderr)
            return 0
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
