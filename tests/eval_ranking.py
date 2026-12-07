"""Phase 4 (plan step 2): fixed eval query set -- BEFORE vs AFTER ranking.

Standalone script, NOT pytest-collected (no test_ prefix). Builds a
deterministic in-memory fixture corpus (pure Python, no server, no DB) and
ranks it under both formulas:

  BEFORE: imp * exp(-age_days / 30)            -- the old hardcoded curve
  AFTER:  imp * _DECAY_RATE ** (age_days / 30) -- config-driven effective
          importance; _DECAY_RATE is imported from ark_memory.app and mirrors
          the boot recall _score there (app.py: imp * _DECAY_RATE ** (age/30))

Reports per-query hit@5 (expected memory in the top-5 by score) for both
formulas, tie-broken deterministically by (score desc, created_at desc, id).

VERDICT: PASS when AFTER hit-rate >= BEFORE hit-rate, else REGRESSION.
Exit code 0 on PASS, 1 on REGRESSION.

Run from the repo root (PYTHONPATH set, or via the sys.path bootstrap below):
    python tests/eval_ranking.py
"""
import math
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Mirrors boot's recall _score in ark_memory/app.py (Phase 4: effective
# importance = importance * _DECAY_RATE ** (age_days / 30)).
from ark_memory.app import _DECAY_RATE

NOW = int(time.time())
DAY = 86400

# ---------------------------------------------------------------------------
# Fixture corpus: 16 memories, varied ages (1-240 days) and importances
# (0.3-1.0). Mix: recent high-importance decisions/anchors (a*), old
# high-importance decisions that sank under the old exp curve (b*), recent
# low-importance operational notes (c*, f*), evergreen facts (d*), and
# superseded-ish duplicate notes of b1 (e*).
# (id, age_days, importance, content)
# ---------------------------------------------------------------------------
CORPUS = [
    ("a1-postgres16-pin", 4, 0.95,
     "Decision: pin Postgres 16 across all environments until the extension audit completes"),
    ("a2-wal-sync-normal", 9, 0.90,
     "Fact: WAL mode with synchronous NORMAL is the production setting on the memory service"),
    ("a3-failover-runbook", 3, 0.88,
     "Runbook: failover procedure for the storage array is the seven-step checklist in the wiki"),
    ("a4-embed-dim-768", 21, 0.90,
     "Fact: embedding dimension is 768 for all ark-memory vectors and the vec0 index"),
    ("a5-archive-tier-30d", 28, 0.85,
     "Decision: archive cold-tier memories after 30 days of zero recall hits"),
    ("b1-backup-cron-0315", 240, 1.00,
     "Decision: nightly backup snapshot cron fires at 03:15 UTC on the storage array"),
    ("b2-drill-quarterly", 200, 0.98,
     "Decision: disaster-recovery drill runs quarterly on the second Sunday of each month"),
    ("b3-tls-rotate-90d", 110, 0.99,
     "Decision: rotate TLS certificates on the llama-swap endpoint every 90 days"),
    ("c1-disk-usage-80", 55, 0.40,
     "Operational note: disk usage crossed 80 percent on the archive volume this week"),
    ("c2-lag-alert-weekend", 70, 0.30,
     "Operational note: replication lag alert fired twice during the weekend maintenance"),
    ("c3-backup-window-move", 40, 0.35,
     "Operational note: backup window moved to the 02:00-04:00 UTC slot on Tuesdays"),
    ("d1-porter-tokenizer", 100, 0.70,
     "Fact: memories_fts uses the porter unicode61 tokenizer for stemmed full-text search"),
    ("d2-namespace-isolation", 90, 0.65,
     "Fact: namespaces isolate recall results; world is the default namespace"),
    ("e1-provisional-backup-note", 35, 0.50,
     "Note: provisional backup window note later superseded by the 03:15 UTC decision"),
    ("e2-draft-backup-schedule", 30, 0.45,
     "Note: earlier draft of the backup schedule note, kept for audit trail only"),
    ("f1-disk-nearly-full", 1, 0.30,
     "Operational note: disk nearly full on the archive volume, cleanup scheduled"),
]

# 12 canonical questions, each mapping to exactly one expected memory.
EVAL_SET = [
    ("Which Postgres major version are we pinned to?", "a1-postgres16-pin"),
    ("What synchronous setting does production WAL use?", "a2-wal-sync-normal"),
    ("How do we fail over the storage array?", "a3-failover-runbook"),
    ("What embedding dimension does the vec0 index use?", "a4-embed-dim-768"),
    ("When do cold-tier memories get archived?", "a5-archive-tier-30d"),
    ("When does the nightly backup snapshot cron fire?", "b1-backup-cron-0315"),
    ("How often do we rotate TLS certificates?", "b3-tls-rotate-90d"),
    ("Which Postgres version was decided on for all environments?", "a1-postgres16-pin"),
    ("What is the production synchronous mode for WAL?", "a2-wal-sync-normal"),
    ("What are the failover steps for the array?", "a3-failover-runbook"),
    ("At what dimension are ark-memory embeddings stored?", "a4-embed-dim-768"),
    ("How often are TLS certs rotated on the llama-swap endpoint?", "b3-tls-rotate-90d"),
]

TOP_N = 5


def score_before(importance: float, age_days: float) -> float:
    """The pre-Phase-4 hardcoded recency curve."""
    return importance * math.exp(-age_days / 30.0)


def score_after(importance: float, age_days: float) -> float:
    """Phase 4: config-driven decay (mirrors boot's _score)."""
    return importance * _DECAY_RATE ** (age_days / 30.0)


def rankings(score_fn) -> dict:
    """id -> 1-based rank under score_fn, tie-broken by (score desc,
    created_at desc, id) for determinism."""
    scored = sorted(
        CORPUS,
        key=lambda m: (
            -score_fn(m[2], m[1]),          # score desc
            -(NOW - m[1] * DAY),            # created_at desc (fresher first)
            m[0],                           # id asc
        ),
    )
    return {m[0]: i + 1 for i, m in enumerate(scored)}


def main() -> int:
    print("Phase 4 ranking eval -- BEFORE vs AFTER")
    print(f"NOW = {NOW} (fixed at module load)")
    print(f"_DECAY_RATE = {_DECAY_RATE} (ark_memory.app, from heuristics_config.json)")
    print(f"BEFORE: imp * exp(-age_days/30)")
    print(f"AFTER:  imp * {_DECAY_RATE} ** (age_days/30)")
    print(f"corpus: {len(CORPUS)} memories, {len(EVAL_SET)} eval queries, hit@{TOP_N}")
    print()

    before = rankings(score_before)
    after = rankings(score_after)

    header = (
        f"{'#':>2}  {'expected id':<24} {'B-rank':>6} {'B-hit':>5} "
        f"{'A-rank':>6} {'A-hit':>5}  query"
    )
    print(header)
    print("-" * len(header))
    b_hits = a_hits = 0
    for i, (query, expected) in enumerate(EVAL_SET, 1):
        br, ar = before[expected], after[expected]
        bh = br <= TOP_N
        ah = ar <= TOP_N
        b_hits += bh
        a_hits += ah
        print(
            f"{i:>2}  {expected:<24} {br:>6} {'hit' if bh else 'MISS':>5} "
            f"{ar:>6} {'hit' if ah else 'MISS':>5}  {query}"
        )

    n = len(EVAL_SET)
    print()
    print(f"BEFORE hit@{TOP_N}: {b_hits}/{n} ({b_hits / n:.3f})")
    print(f"AFTER  hit@{TOP_N}: {a_hits}/{n} ({a_hits / n:.3f})")

    if a_hits >= b_hits:
        print(f"VERDICT: PASS (AFTER {a_hits}/{n} >= BEFORE {b_hits}/{n})")
        return 0
    print(f"VERDICT: REGRESSION (AFTER {a_hits}/{n} < BEFORE {b_hits}/{n})")
    return 1


if __name__ == "__main__":
    sys.exit(main())
