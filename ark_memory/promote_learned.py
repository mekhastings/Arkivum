"""Nightly episodic->learned promotion worker.

Cron entry point (``python -m ark_memory.promote_learned <db-path>``, or
ARK_DB), following the ark_memory.merge_apply / tombstone_gc module pattern:
stdlib-only (json, os, sqlite3, sys), busy_timeout-guarded, one short
transaction, and importable functions so tests drive the same code the cron
runs. The kill switch (``ARK_PROMOTE_ENABLED``) lives in the cron line
(``deploy/cron-nightly.sh``), not here -- same split as consolidate.

Safety invariants (enforced by the single UPDATE in promote()):
- never touches tombstoned rows (``deleted_at IS NOT NULL`` is excluded --
  they are hidden on every recall surface; promoting them would be noise and
  could resurrect stale tier signals);
- never touches non-episodic tiers (working/core/procedural/learned are
  outside the WHERE clause);
- never deletes: a tier change is the only mutation (the FTS UPDATE trigger
  on memories fires automatically, db.py);
- idempotent: re-runs only promote newly-qualifying rows, since promoted
  rows leave tier='episodic' and can never match again;
- thresholds come from heuristics_config.json
  ``promotion_thresholds.episodic_to_learned`` (frequency, default 3) and
  ``promotion_thresholds.episodic_to_learned_importance`` (importance,
  default 0.8); ANY read/parse error degrades to (3, 0.8), never raises;
- pre-init DBs (no memories table) are a no-op returning 0;
- exit 0 always -- even on sqlite errors (caught, printed to stderr), so
  ``|| true``-safe cron chaining can never be hurt by a bad run.
"""
import json
import os
import sqlite3
import sys

DEFAULT_FREQUENCY = 3
DEFAULT_IMPORTANCE = 0.8
_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "heuristics_config.json"
)


def load_thresholds(config_path: str | None = None) -> tuple[int, float]:
    """(frequency, importance) promotion thresholds; any failure -> (3, 0.8).

    Reads ``promotion_thresholds.episodic_to_learned`` (frequency) and
    ``promotion_thresholds.episodic_to_learned_importance`` (importance, new
    key; defaults to 0.8 when absent) from heuristics_config.json. Missing
    file, bad JSON, non-numeric or non-dict config all fall back to the
    defaults -- guarded like merge_apply.load_min_sim, never raises.
    """
    try:
        with open(config_path or _CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f).get("promotion_thresholds", {})
        freq = int(cfg.get("episodic_to_learned", DEFAULT_FREQUENCY))
        imp = float(cfg.get("episodic_to_learned_importance", DEFAULT_IMPORTANCE))
        return freq, imp
    except (OSError, ValueError, TypeError, AttributeError):
        # missing file / bad JSON / non-numeric or non-dict config -> fallback
        return DEFAULT_FREQUENCY, DEFAULT_IMPORTANCE


def promote(db_path: str, config_path: str | None = None) -> int:
    """Promote qualifying live episodic rows to learned; return rowcount.

    Single UPDATE in one transaction: ``tier='episodic' AND deleted_at IS
    NULL AND importance >= ? AND frequency >= ?``. Pre-init DBs (no memories
    table) return 0 without touching anything.
    """
    frequency, importance = load_thresholds(config_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        exists = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='memories'"
        ).fetchone()
        if exists is None:
            return 0
        cur = conn.execute(
            "UPDATE memories SET tier='learned' "
            "WHERE tier='episodic' AND deleted_at IS NULL "
            "AND importance >= ? AND frequency >= ?",
            (importance, frequency),
        )
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    args = (argv if argv is not None else sys.argv)[1:]
    db_path = args[0] if args else os.getenv("ARK_DB")
    if not db_path:
        print(
            "usage: python -m ark_memory.promote_learned <db-path>  (or set ARK_DB)",
            file=sys.stderr,
        )
        return 0
    if not os.path.exists(db_path):
        print(f"promote_learned: db not found: {db_path}")
        return 0
    try:
        n = promote(db_path)
    except sqlite3.Error as exc:
        print(f"promote_learned: WARNING sqlite error: {exc}", file=sys.stderr)
        return 0
    print(f"ark: promoted {n} episodic->learned")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
