"""Nightly cron maintenance (plan Phase 3 item 2).

Run from cron on the memory server, e.g. (INSTALL_DIR = deploy dir, e.g. /opt/ark-memory):
    15 3 * * * /usr/bin/python3 /opt/ark-memory/scripts/nightly_maintenance.py

Tasks:
  1. DELETE expired working-tier rows (TTL purge).
  2. Tombstone low-value rows (Remediation Phase 4; never a hard delete).
  3. Rebuild memories_fts (keeps the FTS5 index compact).
  4. PRAGMA wal_checkpoint(TRUNCATE) so the WAL file does not grow unbounded.
  5. Report archival sweep candidates (advisory; effective-importance decay signal).
  6. Probe distributed hook.py/skill.md against repo versions (drift check; advisory log lines).

The 6h incremental_vacuum pacing lives in the server's asyncio loop
(ark_memory/app.py); this script covers the nightly items only.

Env vars (ARK_DB, ARK_MEMORY_URL) are read at process start -- cron runs a
fresh process each night, so this is always correct there.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import time
import urllib.request

# ARK_DB must point at the real DB (default assumes INSTALL_DIR=/opt/ark-memory).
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

# Phase 4 low-value purge (remediation plan :137): give the store a metabolism
# by tombstoning (NEVER hard-deleting) live episodic/working rows older than
# the configured age that carry no recall/frequency signal. Predicate evidence
# (verified against the writers, not assumed):
#   * schema default: `frequency INTEGER DEFAULT 0` (ark_memory/db.py:45);
#   * every production INSERT omits the column, so fresh rows store 0:
#     app.py:1387-1388 (/api/retain) and mcp.py:191-197 (direct mode). The
#     consolidate summary writer stores frequency=1 (consolidate.py:222-229)
#     but those rows carry a metadata "provenance" key and are exempt anyway;
#     tests pin the stored baseline at 0 (tests/test_hit_counters.py:349,364).
#     NB app.py:1344's "fresh row starts at 1" comment describes the local
#     classification variable, not the stored column value.
#   * only two writers ever increment frequency: the write-time near-dupe fold
#     (app.py:1434-1438) and co-recall (app.py:384-387). Hence
#     "never frequency-incremented" <=> frequency IS NULL OR frequency <= 0.
# Column history (ark_memory/schema_migration.py): superseded_by v3, deleted_at
# v4, recall_hits v6, deleted_reason v7, consolidated_at v8.
LOW_VALUE_PURGE_TIERS = ("episodic", "working")
LOW_VALUE_PURGE_REASON = "low-value purge"
LOW_VALUE_PURGE_DEFAULT_DAYS = 90

# Phase 5 harness drift check: the server serves the distributed copies of
# hook.py / SKILL.md at its root; they must stay byte-identical to the repo
# sources. Base URL is bound at import from env (same pattern as DB_PATH;
# cron runs fresh processes, so env is always current there).
HARNESS_BASE_URL = os.getenv("ARK_MEMORY_URL", "http://127.0.0.1:8765")
# (served) file -> repo source it must match
HARNESS_FILES = {
    "hook.py": os.path.join(REPO_ROOT, "ark_memory", "hook.py"),
    "skill.md": os.path.join(REPO_ROOT, ".agents", "skills", "ark-memory", "SKILL.md"),
}


def _decay_rate() -> float:
    """decay_rate from heuristics_config.json; any failure falls back to 0.95."""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            rate = float(json.load(f).get("decay_rate", 0.95))
        return rate if 0.0 < rate <= 1.0 else 0.95
    except Exception:  # noqa: BLE001 -- any config/parse failure falls back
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


def _low_value_purge_days() -> int:
    """low_value_purge.days from heuristics_config.json; any failure falls
    back to 90. A parallel Phase 4 worker adds the "low_value_purge" key;
    this behaves identically before or after that lands (.get chain)."""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
        days = int(
            cfg.get("low_value_purge", {}).get("days", LOW_VALUE_PURGE_DEFAULT_DAYS)
        )
    except Exception:  # noqa: BLE001 -- any config/parse failure falls back
        return LOW_VALUE_PURGE_DEFAULT_DAYS
    return days if days > 0 else LOW_VALUE_PURGE_DEFAULT_DAYS


def low_value_purge(db, now: float) -> str:
    """Tombstone live low-value rows; returns a status string for the summary
    line ("purged=N" or "skipped: <why>"). Degrade-open: missing-column
    situations are returned as statuses, never raised; main() additionally
    wraps the call so even a genuine SQL error cannot kill the nightly run.

    Tombstone convention follows ark_memory/merge_ops.py TOMBSTONE_SQL
    (deleted_at + deleted_reason stamp; never DELETE FROM memories).
    """
    cols = {row[1] for row in db.execute("PRAGMA table_info(memories)").fetchall()}
    # Pre-v3/v4: without deleted_at there is no tombstone to write, and
    # without superseded_by the "never re-purge superseded rows" exemption
    # cannot be honored. Production DBs carry both (migrations v3/v4).
    if "deleted_at" not in cols or "superseded_by" not in cols:
        return "skipped: pre-v3/v4 DB (deleted_at/superseded_by absent)"
    # Pre-v7: a tombstone without the audit reason the plan requires would
    # break the deleted_reason convention; merge_apply.py:138-143 sets the
    # precedent (tombstone skipped when the column is absent).
    if "deleted_reason" not in cols:
        return "skipped: pre-v7 DB (deleted_reason absent)"
    # Pre-v6: without recall_hits, "never recalled" cannot be proven -- rows
    # recalled before the counter existed were never counted, so an
    # age+tier-only purge could tombstone actively-recalled rows. Chosen
    # degrade: SKIP the step entirely (not "treat all as never-recalled").
    if "recall_hits" not in cols:
        return "skipped: pre-v6 DB (no recall_hits column)"
    days = _low_value_purge_days()
    where = [
        "deleted_at IS NULL",
        "superseded_by IS NULL",
        f"tier IN ({','.join('?' for _ in LOW_VALUE_PURGE_TIERS)})",
        "created_at <= ?",
        "(recall_hits IS NULL OR recall_hits = 0)",
        "(frequency IS NULL OR frequency <= 0)",
        # consolidation summaries are exempt via their "provenance" key
        # (consolidate.py _commit_summary).
        "COALESCE(metadata_json,'') NOT LIKE '%\"provenance\"%'",
    ]
    params = [*LOW_VALUE_PURGE_TIERS, now - days * 86400.0]
    # Pre-v8: consolidated_at absent means consolidation could not have run
    # (consolidate.py stamps the column in the summary's own transaction),
    # so no consolidated rows can exist and the exemption guard is omitted;
    # when the column is present, rows already folded into a summary survive.
    if "consolidated_at" in cols:
        where.append("consolidated_at IS NULL")
    cur = db.execute(
        "UPDATE memories SET deleted_at = ?, deleted_reason = ? WHERE "
        + " AND ".join(where),
        [now, LOW_VALUE_PURGE_REASON, *params],
    )
    return f"purged={cur.rowcount}"


def harness_drift_report(base_url: str, timeout: float = 5.0) -> list:
    """Probe each served harness file over HTTP and sha256-compare it against
    the repo source it must match. Returns a list of human-readable mismatch
    strings (empty list = all match). Every failure mode is captured INSIDE
    the function and returned as a report string -- this must never raise,
    so an unreachable server or a missing local file cannot kill the nightly
    run."""
    report = []
    for name, repo_path in HARNESS_FILES.items():
        try:
            with urllib.request.urlopen(
                base_url + "/" + name, timeout=timeout
            ) as resp:
                served = resp.read()
        except Exception as exc:  # noqa: BLE001 -- probe failure is a report
            report.append(f"probe failed for {name}: {exc}")
            continue
        if not os.path.exists(repo_path):
            report.append(f"{name}: repo source missing at {repo_path}")
            continue
        try:
            with open(repo_path, "rb") as f:
                repo = f.read()
        except Exception as exc:  # noqa: BLE001 -- e.g. permissions/TOCTOU: report, never raise
            report.append(f"probe failed for {name}: repo read error: {exc}")
            continue
        served_sha = hashlib.sha256(served).hexdigest()
        repo_sha = hashlib.sha256(repo).hexdigest()
        if served_sha != repo_sha:
            report.append(
                f"{name}: served sha256 {served_sha} != repo {repo_sha} "
                f"({len(served)} vs {len(repo)} bytes)"
            )
    return report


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
        # Phase 4 low-value purge (plan :137): tombstone live episodic/working
        # rows older than low_value_purge.days with no recall/frequency signal
        # (never a hard delete). Runs AFTER the advisory sweep above so the
        # sweep still reports the pre-purge live set, and BEFORE the FTS
        # rebuild + commit below: tombstones ride the same transaction as the
        # TTL purge, preserving the commit-before-checkpoint invariant.
        # Degrade-open: a failed step logs and never kills the run.
        try:
            low_value = low_value_purge(db, time.time())
        except Exception as exc:  # noqa: BLE001 -- degrade-open per plan
            low_value = f"error: {exc}"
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
            f"low-value purge {low_value}, fts rebuilt, "
            f"wal checkpointed in {time.time() - t0:.2f}s"
        )
        # Remediation Phase 1: apply merge suggestions at/above
        # auto_merge_min_sim (tombstone-with-reason + weekly merged-away
        # audit under $ARK_BACKUP_DIR). merge_apply opens its own
        # busy_timeout-guarded connection (our write txn is committed above).
        # Same defensiveness as the harness-drift probe: never kills the run.
        try:
            from ark_memory import merge_apply

            summary = merge_apply.run(db_path=DB_PATH)
            print(
                f"auto-merge: applied={summary['applied']} skipped={summary['skipped']} "
                f"pending={summary['pending_total']} audit={summary.get('audit_path') or 'none'}"
            )
        except Exception as exc:  # noqa: BLE001 -- same defensiveness as the
            # harness-drift probe below: a broken auto-merge step must never
            # kill the nightly run.
            print(f"auto-merge: error: {exc}")
        if candidates:
            print(f"archive sweep: {len(candidates)} candidate(s) below effective importance {ARCHIVE_EFF_THRESHOLD} "
                  f"(advisory -- archive via tombstone, never hard delete):")
            for mid, ns, tier, imp, age_days, eff in candidates:
                print(f"  - {mid} ns={ns} tier={tier} imp={imp:.2f} age={age_days:.0f}d eff={eff:.3f}")
        else:
            print("archive sweep: no candidates")
        try:
            drift = harness_drift_report(HARNESS_BASE_URL)
            if not drift:
                print("harness drift: ok (hook.py, skill.md match repo)")
            else:
                print(f"harness drift: {len(drift)} issue(s):")
                for line in drift:
                    print(f"  - {line}")
        except Exception as exc:  # noqa: BLE001 -- belt-and-braces: probe must never kill the run
            print(f"harness drift: probe error: {exc}")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())