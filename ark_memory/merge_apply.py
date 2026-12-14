"""Phase 1 auto-merge worker: apply high-similarity near-dup suggestions.

Cron entry point (``python -m ark_memory.merge_apply <db-path>``, or ARK_DB),
following the ark_memory.tombstone_gc module pattern: stdlib-only,
busy_timeout-guarded, one short transaction per suggestion, and importable
functions so tests drive the same code the cron runs (injectable ``now``).

Safety invariants (enforced by pending() + apply_one()):
- never merge across namespaces (both rows AND the suggestion must share one
  namespace);
- never auto-apply when either row is tombstoned or the old row is
  superseded -- re-validated on FRESH row fetches inside the transaction,
  not just at collection time (merge_ops.check_mergeable);
- never auto-apply kind='contradiction' suggestions (contradictions stay
  advisory; only near-dup 'dup' rows auto-merge. Pre-v5 DBs without the kind
  column predate the feature: every existing row is 'dup' by the v5 column
  default, so no kind filter is factually correct there);
- never hard-delete: auto-merges tombstone the old row only (deleted_at +
  deleted_reason='auto-merged sim=<s> into=<id>'), the 90-day GC owns purges;
- one transaction per suggestion (commit on success, rollback on any error);
- idempotent: applied suggestions (status='merged' / applied_at set) are
  skipped, so re-runs never double-apply.
"""
import json
import os
import sqlite3
import sys
import time
from datetime import UTC, datetime
from typing import Any

from ark_memory.merge_ops import (
    MARK_APPLIED_SQL,
    MERGE_SUPERSEDE_SQL,
    TOMBSTONE_SQL,
    auto_merge_reason,
    check_mergeable,
)

DEFAULT_MIN_SIM = 0.92
_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "heuristics_config.json")


def load_min_sim(config_path: str | None = None) -> float:
    """auto_merge_min_sim from heuristics_config.json; any failure -> 0.92.

    Guarded like scripts/nightly_maintenance._decay_rate: missing file, bad
    JSON or a non-numeric value all fall back to DEFAULT_MIN_SIM, and the
    value is sanity-clamped to (0.5, 1.0] -- anything outside that range is
    treated as corrupt config, not an intentional threshold.
    """
    try:
        with open(config_path or _CONFIG_PATH, encoding="utf-8") as f:
            val = float(json.load(f).get("auto_merge_min_sim", DEFAULT_MIN_SIM))
        return val if 0.5 < val <= 1.0 else DEFAULT_MIN_SIM
    except (OSError, ValueError, TypeError, AttributeError):
        # missing file / bad JSON / non-numeric or non-dict config -> fallback
        return DEFAULT_MIN_SIM


def pending(conn: sqlite3.Connection, min_sim: float) -> list[dict[str, Any]]:
    """Collect mergeable pending near-dup suggestions. Returns list of dicts.

    Filters: status='pending', similarity >= min_sim, AND (if the column
    exists) applied_at IS NULL; kind='dup' only when the column exists
    (contradictions stay advisory; pre-v5 rows are all 'dup' by the v5
    default). The join requires BOTH rows to share the suggestion's
    namespace, the old row live (deleted_at IS NULL where the column
    exists) and unsuperseded, and the new row live. Pre-v3 DBs (no
    memories.superseded_by) have no merge machinery to apply against: [].
    """
    cur = conn.cursor()
    mem_cols = {r[1] for r in cur.execute("PRAGMA table_info(memories)")}
    sugg_cols = {r[1] for r in cur.execute("PRAGMA table_info(merge_suggestions)")}
    if "superseded_by" not in mem_cols or not sugg_cols:
        return []
    where = ["s.status = 'pending'", "s.similarity >= ?"]
    params = [min_sim]
    if "applied_at" in sugg_cols:
        where.append("s.applied_at IS NULL")
    if "kind" in sugg_cols:
        where.append("s.kind = 'dup'")
    if "deleted_at" in mem_cols:
        where.append("o.deleted_at IS NULL")
        where.append("n.deleted_at IS NULL")
    where.append("o.superseded_by IS NULL")
    where.append("o.namespace = s.namespace")
    where.append("n.namespace = s.namespace")
    sql = (
        "SELECT s.id, s.old_id, s.new_id, s.namespace, s.similarity, o.content"
        " FROM merge_suggestions s"
        " JOIN memories o ON o.id = s.old_id"
        " JOIN memories n ON n.id = s.new_id"
        f" WHERE {' AND '.join(where)}"
        " ORDER BY s.id"
    )
    return [
        {
            "sugg_id": r[0],
            "old_id": r[1],
            "new_id": r[2],
            "namespace": r[3],
            "similarity": r[4],
            "old_content": r[5],
        }
        for r in cur.execute(sql, params).fetchall()
    ]


def apply_one(conn: sqlite3.Connection, sugg: dict[str, Any], now: float | None = None) -> bool:
    """Apply one suggestion in a single transaction; True if applied.

    Re-validates against FRESH row fetches inside the transaction via
    merge_ops.check_mergeable (a row may have been tombstoned or superseded
    between collection and application). Any failure rolls back and returns
    False (skip -- never raise). Pre-v7 guards: tombstone is skipped when
    memories.deleted_reason is absent (supersede still happens); the
    suggestion mark falls back to status-only when applied_at is absent.
    """
    ts = now if now is not None else time.time()
    try:
        mem_cols = {r[1] for r in conn.execute("PRAGMA table_info(memories)")}
        sugg_cols = {r[1] for r in conn.execute("PRAGMA table_info(merge_suggestions)")}
        names = ["id", "namespace", "superseded_by"]
        if "deleted_at" in mem_cols:
            names.append("deleted_at")
        sel = ", ".join(names)
        old = conn.execute(
            f"SELECT {sel} FROM memories WHERE id = ?", (sugg["old_id"],)
        ).fetchone()
        new = conn.execute(
            f"SELECT {sel} FROM memories WHERE id = ?", (sugg["new_id"],)
        ).fetchone()
        if old is None or new is None:
            return False
        check_mergeable(dict(zip(names, old)), dict(zip(names, new)))
        conn.execute(MERGE_SUPERSEDE_SQL, (sugg["new_id"], ts, sugg["old_id"]))
        if "deleted_reason" in mem_cols:
            reason = auto_merge_reason(sugg["similarity"], sugg["new_id"])
            conn.execute(TOMBSTONE_SQL, (ts, reason, sugg["old_id"]))
        # Pre-v7 (no deleted_reason): tombstone SQL would fail -- skip the
        # tombstone but STILL supersede (done above); recall excludes
        # superseded rows, and the nightly GC handles the rest.
        if "applied_at" in sugg_cols:
            conn.execute(MARK_APPLIED_SQL, (ts, sugg["sugg_id"]))
        else:
            conn.execute(
                "UPDATE merge_suggestions SET status = 'merged' WHERE id = ?",
                (sugg["sugg_id"],),
            )
        conn.commit()
        return True
    except Exception:  # noqa: BLE001 -- one bad suggestion must never raise;
        # any failure (MergeError refusal, sqlite3 error) skips it, rolls back,
        # and the run continues with the next suggestion.
        conn.rollback()
        return False


def weekly_audit(entries: list[dict[str, Any]], backup_dir: str | None = None) -> str | None:
    """Append applied entries to $ARK_BACKUP_DIR/merged-away-<YYYY>-W<ww>.md.

    The week heading is written once per file (append mode: an existing
    non-empty file is never re-headed). Raises on write failure -- the caller
    in run() catches OSError so an audit hiccup never loses the already
    committed merges. Returns the file path (None when entries is empty).
    """
    if not entries:
        return None
    # UTC on purpose: cron audit labels must not depend on the worker's TZ.
    first_ts = entries[0].get("ts") or time.time()
    iso = datetime.fromtimestamp(first_ts, tz=UTC).isocalendar()
    label = f"{iso.year}-W{iso.week:02d}"
    out_dir: str = backup_dir or os.getenv("ARK_BACKUP_DIR") or "/var/backups/ark-memory"
    path = os.path.join(out_dir, f"merged-away-{label}.md")
    os.makedirs(out_dir, exist_ok=True)
    needs_heading = not (os.path.exists(path) and os.path.getsize(path) > 0)
    with open(path, "a", encoding="utf-8") as f:
        if needs_heading:
            f.write(f"# Auto-merges week {label}\n")
        for e in entries:
            when = datetime.fromtimestamp(
                e.get("ts") or time.time(), tz=UTC
            ).isoformat()
            snippet = (e.get("old_content") or "").replace("\r", " ").replace("\n", " ")[:120]
            f.write(
                f"- {when} old={e.get('old_id')} new={e.get('new_id')}"
                f" sim={e.get('similarity')} ns={e.get('namespace')}"
                f' content="{snippet}"\n'
            )
    return path


def run(db_path: str, min_sim: float | None = None, now: float | None = None,
        backup_dir: str | None = None) -> dict[str, Any]:
    """Collect and apply pending high-similarity dup suggestions.

    Returns {"applied", "skipped", "pending_total", "audit_path", "entries"}.
    An audit-write failure (OSError) is caught: the merges are already
    committed, so a warning is printed and audit_path set to None rather
    than losing them.
    """
    if min_sim is None:
        min_sim = load_min_sim()
    ts = now if now is not None else time.time()
    conn = sqlite3.connect(db_path)
    applied = skipped = 0
    pending_total = 0
    entries = []
    audit_path = None
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        # FK hygiene, same rationale as tombstone_gc: cascade rules only
        # fire when foreign_keys is ON (SQLite defaults it OFF per conn).
        conn.execute("PRAGMA foreign_keys=ON")
        suggs = pending(conn, min_sim)
        pending_total = len(suggs)
        for sugg in suggs:
            if apply_one(conn, sugg, now=ts):
                applied += 1
                entry = dict(sugg)
                entry["ts"] = ts
                entries.append(entry)
            else:
                skipped += 1
        if entries:
            try:
                audit_path = weekly_audit(entries, backup_dir=backup_dir)
            except OSError as exc:
                print(f"merge_apply: WARNING weekly audit write failed: {exc}",
                      file=sys.stderr)
                audit_path = None
    finally:
        conn.close()
    return {
        "applied": applied,
        "skipped": skipped,
        "pending_total": pending_total,
        "audit_path": audit_path,
        "entries": entries,
    }


def main(argv: list[str]) -> int:
    db_path = argv[1] if len(argv) > 1 else os.getenv("ARK_DB")
    if not db_path:
        print(
            "usage: python -m ark_memory.merge_apply <db-path>  (or set ARK_DB)",
            file=sys.stderr,
        )
        return 2
    result = run(db_path)
    audit = result["audit_path"] or "none"
    print(
        f"merge_apply: applied={result['applied']} skipped={result['skipped']}"
        f" pending={result['pending_total']} audit={audit}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
