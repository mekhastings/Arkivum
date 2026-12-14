"""Phase 3 consolidation worker: cluster episodic claims, LLM-synthesize
summary claims back INTO memories (plan docs/remediation-plan-phases-1-5.md).

Nightly cron entry point (``python -m ark_memory.consolidate <db-path>``,
or ARK_DB), following the ark_memory.merge_apply / tombstone_gc module
pattern: stdlib + local modules only (NEVER app/fastapi; fastembed stays
behind the lazy ``_embed_texts`` seam so the cron path imports without it),
busy_timeout guarded, short transactions, and importable functions so tests
drive the same code the cron runs (injectable ``now``).

Responsibilities per namespace:
1. Safe merges: ``merge_apply.run`` as a no-op safety net -- any failure is
   logged and never fatal (consolidation proceeds regardless);
2. Cluster: live episodic rows (deleted_at NULL, superseded_by NULL) not
   yet consolidated (memories.consolidated_at IS NULL, migration v8),
   embedded via ``_embed_texts`` (degrade-open: an embed failure skips that
   namespace), greedily clustered by cosine similarity >= cluster_min_sim;
3. Synthesize: clusters >= cluster_min_size get a numbered digest prompt
   (contents + timestamps) through ``llm_client.complete`` (never raises;
   None = deferred). On None the cluster is recorded in the deferral state
   file and NOTHING is written to memories. On success exactly one summary
   row is inserted (metadata_json.provenance = member ids) and every member
   gets ``consolidated_at`` in the SAME transaction. Members are never
   superseded or tombstoned (risk-E mitigation: synthesis outranks nothing);
4. Deferral state: a JSON file (ARK_CONSOLIDATE_STATE or
   ``<db_dir>/consolidate_state.json`` -- no new tables, plan 3.6) keyed by
   sorted member ids; a cluster whose last_try is within
   defer_backoff_nights*86400 seconds is skipped (no LLM call) until the
   window passes. Corrupt/unwritable state degrades open (treated as
   empty), never crashes.

Exit code 0 on success INCLUDING all-deferred and all-failure runs
(degraded mode is the tested default). ARK_CONSOLIDATE_ENABLED=false
disables the worker without a code revert (plan 3.6 rollback).
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import sys
import time
import uuid
from datetime import UTC, datetime
from typing import Any

# Plan 3.3 defaults (heuristics_config.json "consolidate" section). The
# loader below is guarded per key, so it works with the keys present OR
# absent (a concurrent worker lands them; defaults keep us correct either
# way).
DEFAULT_CLUSTER_MIN_SIM = 0.80
DEFAULT_CLUSTER_MIN_SIZE = 3
DEFAULT_DEFER_BACKOFF_NIGHTS = 7
_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "heuristics_config.json")

_DAY_S = 86400.0
_SYNTH_MAX_TOKENS = 1024
_SYNTH_SYSTEM_PROMPT = (
    "You are the memory consolidation worker. Synthesize the given related "
    "episodic memories into ONE concise summary claim. Preserve the key "
    "facts, names and numbers; never invent details that are not present."
)


def load_consolidate_config(config_path: str | None = None) -> dict[str, Any]:
    """``consolidate`` section of heuristics_config.json; any failure -> defaults.

    Guarded like merge_apply.load_min_sim: missing file, bad JSON or a
    non-dict section fall back to the plan defaults. Each key is validated
    independently and falls back on its own, so a partial or corrupt section
    still yields usable thresholds (sanity: sim in (0, 1], size >= 1,
    nights >= 0 -- anything outside is corrupt config, not intent).
    """
    cfg = {
        "cluster_min_sim": DEFAULT_CLUSTER_MIN_SIM,
        "cluster_min_size": DEFAULT_CLUSTER_MIN_SIZE,
        "defer_backoff_nights": DEFAULT_DEFER_BACKOFF_NIGHTS,
    }
    try:
        with open(config_path or _CONFIG_PATH, encoding="utf-8") as f:
            raw = json.load(f).get("consolidate")
    except (OSError, ValueError, TypeError, AttributeError):
        # missing file / bad JSON / non-dict config -> defaults
        return cfg
    if not isinstance(raw, dict):
        return cfg
    try:
        sim = float(raw.get("cluster_min_sim", DEFAULT_CLUSTER_MIN_SIM))
        if 0.0 < sim <= 1.0:
            cfg["cluster_min_sim"] = sim
    except (TypeError, ValueError):
        pass
    try:
        size = int(raw.get("cluster_min_size", DEFAULT_CLUSTER_MIN_SIZE))
        if size >= 1:
            cfg["cluster_min_size"] = size
    except (TypeError, ValueError):
        pass
    try:
        nights = float(raw.get("defer_backoff_nights", DEFAULT_DEFER_BACKOFF_NIGHTS))
        if nights >= 0.0:
            cfg["defer_backoff_nights"] = nights
    except (TypeError, ValueError):
        pass
    return cfg


def _state_path(db_path: str) -> str:
    """ARK_CONSOLIDATE_STATE override, else <db_dir>/consolidate_state.json."""
    env = os.getenv("ARK_CONSOLIDATE_STATE")
    if env:
        return env
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), "consolidate_state.json")


def _load_state(path: str) -> dict[str, Any]:
    """Read the deferral state file; corrupt/unreadable -> {} (degrade-open)."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        print(f"consolidate: WARNING state file unreadable/corrupt ({path}) -- treating as empty",
              file=sys.stderr)
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(path: str, state: dict[str, Any]) -> None:
    """Best-effort state write; an unwritable file is logged, never fatal."""
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(state, f, sort_keys=True)
    except OSError as exc:
        print(f"consolidate: WARNING state file write failed ({path}): {exc}", file=sys.stderr)


def _cosine(a: list[float], b: list[float]) -> float:
    """Local cosine similarity (stdlib only; deliberately NOT imported from
    app.py -- the cron path must stay independent of the server module)."""
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _embed_texts(texts: list[str]) -> list[list[float]]:
    """Embedding seam: tests monkeypatch this module attribute.

    Default implementation lazily imports embed_local.embed_passages so
    fastembed is never pulled in at module import time (the cron path must
    work in a mid-repair venv, same rationale as tombstone_gc).
    """
    from ark_memory.embed_local import embed_passages

    return embed_passages(texts)


def _cluster_key(member_ids: list[str]) -> str:
    """State-file key: sorted member ids joined (stable across runs)."""
    return ",".join(sorted(member_ids))


def _greedy_clusters(rows: list[dict[str, Any]], vecs: list[list[float]],
                     min_sim: float) -> list[list[dict[str, Any]]]:
    """Greedy clustering: seed with the first unclustered row, absorb any
    later row whose cosine similarity to the SEED is >= min_sim."""
    clusters: list[list[dict[str, Any]]] = []
    used = [False] * len(rows)
    for i, row in enumerate(rows):
        if used[i]:
            continue
        cluster = [row]
        used[i] = True
        for j in range(i + 1, len(rows)):
            if not used[j] and _cosine(vecs[i], vecs[j]) >= min_sim:
                cluster.append(rows[j])
                used[j] = True
        clusters.append(cluster)
    return clusters


def _digest_prompt(cluster: list[dict[str, Any]], now: float) -> str:
    """Numbered contents + timestamps for the synthesis request."""
    lines = []
    for i, row in enumerate(cluster, 1):
        when = datetime.fromtimestamp(row["created_at"] or now, tz=UTC).isoformat()
        lines.append(f"{i}. [{when}] {row['content']}")
    return (
        "Synthesize the following related episodic memories into ONE summary "
        "claim:\n\n" + "\n".join(lines)
    )


def _synthesize(cluster: list[dict[str, Any]], now: float) -> str | None:
    """LLM synthesis via llm_client.complete (None on any failure -- that
    module never raises). The import is function-scoped so a missing/pending
    llm_client module degrades to deferral instead of breaking import."""
    from ark_memory import llm_client

    messages = [
        {"role": "system", "content": _SYNTH_SYSTEM_PROMPT},
        {"role": "user", "content": _digest_prompt(cluster, now)},
    ]
    return llm_client.complete(messages, max_tokens=_SYNTH_MAX_TOKENS)


def _commit_summary(conn: sqlite3.Connection, namespace: str,
                    cluster: list[dict[str, Any]], text: str, now: float) -> str:
    """Insert the summary row AND stamp consolidated_at on every member in
    ONE transaction. Never supersedes or tombstones members; the summary
    marks ITSELF consolidated so a later pass never re-clusters it. Returns
    the new summary id."""
    members = [row["id"] for row in cluster]
    # Mirrors ark_memory.db.new_id (uuid4 hex[:12]); inlined to keep this
    # module stdlib-only for the cron path.
    new_id = uuid.uuid4().hex[:12]
    conn.execute(
        "INSERT INTO memories(id, tier, namespace, agent, kind, content,"
        " metadata_json, importance, frequency, created_at, updated_at,"
        " consolidated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (new_id, "episodic", namespace, "consolidate", "note", text,
         json.dumps({"provenance": members, "synthesis": True}),
         0.5, 1, int(now), int(now), now),
    )
    for member_id in members:
        conn.execute(
            "UPDATE memories SET consolidated_at = ? WHERE id = ?", (now, member_id)
        )
    conn.commit()
    return new_id


def run(db_path: str, now: float | None = None) -> dict[str, Any]:
    """One consolidation pass. Returns stats; never raises for degraded
    conditions (embed failure, LLM None, bad state file, merge_apply crash).

    Exit criterion: all-deferred and all-failure runs still return here
    normally -- main() maps that to exit code 0.
    """
    ts = now if now is not None else time.time()
    cfg = load_consolidate_config()
    stats: dict[str, Any] = {
        "merged": None,        # merge_apply applied count (None = net failed)
        "rows": 0,             # candidate rows collected
        "clusters": 0,         # clusters >= cluster_min_size considered
        "summaries": 0,        # summary rows written
        "deferred": 0,         # clusters deferred (LLM None / write failure)
        "skipped_namespaces": 0,
    }

    # (a) safe-merge safety net: a no-op in steady state, failure is logged
    # and never fatal (merge_apply has its own guards; we only need the call).
    try:
        from ark_memory import merge_apply

        result = merge_apply.run(db_path)
        stats["merged"] = result.get("applied")
    except Exception as exc:  # noqa: BLE001 -- safety net must never abort us
        print(f"consolidate: WARNING merge safety net failed (continuing): {exc}",
              file=sys.stderr)

    state_file = _state_path(db_path)
    state = _load_state(state_file)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        cols = {r[1] for r in conn.execute("PRAGMA table_info(memories)")}
        if "consolidated_at" not in cols:
            # Pre-v8 DB: nothing to track consolidation with. Degrade-open.
            print("consolidate: pre-v8 DB (memories.consolidated_at absent)"
                  " -- skipping consolidation for this DB", file=sys.stderr)
            return stats
        where = ["tier = 'episodic'", "consolidated_at IS NULL"]
        if "deleted_at" in cols:
            where.append("deleted_at IS NULL")
        if "superseded_by" in cols:
            where.append("superseded_by IS NULL")
        rows = [
            {"id": r[0], "namespace": r[1], "content": r[2], "created_at": r[3]}
            for r in conn.execute(
                "SELECT id, namespace, content, created_at FROM memories"
                f" WHERE {' AND '.join(where)} ORDER BY namespace, created_at, id"
            )
        ]
        stats["rows"] = len(rows)

        by_namespace: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            by_namespace.setdefault(row["namespace"], []).append(row)

        for namespace in sorted(by_namespace):
            ns_rows = by_namespace[namespace]
            try:
                vecs = _embed_texts([r["content"] for r in ns_rows])
            except Exception as exc:  # noqa: BLE001 -- degrade-open per namespace
                print(f"consolidate: WARNING embed failed for namespace"
                      f" {namespace!r} -- skipping (degrade-open): {exc}",
                      file=sys.stderr)
                stats["skipped_namespaces"] += 1
                continue
            for cluster in _greedy_clusters(ns_rows, vecs, cfg["cluster_min_sim"]):
                if len(cluster) < cfg["cluster_min_size"]:
                    continue
                stats["clusters"] += 1
                key = _cluster_key([r["id"] for r in cluster])
                entry = state.get(key)
                last_try = float(entry.get("last_try") or 0.0) if isinstance(entry, dict) else 0.0
                if last_try + cfg["defer_backoff_nights"] * _DAY_S > ts:
                    # Deferred: no LLM call (and no further processing) until
                    # the backoff window passes.
                    continue
                text = None
                try:
                    text = _synthesize(cluster, ts)
                except Exception as exc:  # noqa: BLE001 -- llm_client never
                    # raises by contract; belt-and-braces so a broken stub or
                    # future signature drift still degrades to deferral.
                    print(f"consolidate: WARNING synthesis failed: {exc}",
                          file=sys.stderr)
                if text is None:
                    attempts = int(entry.get("attempts") or 0) if isinstance(entry, dict) else 0
                    state[key] = {"attempts": attempts + 1, "last_try": ts}
                    stats["deferred"] += 1
                    continue
                try:
                    _commit_summary(conn, namespace, cluster, text, ts)
                except Exception as exc:  # noqa: BLE001 -- one bad cluster
                    conn.rollback()      # must never abort the whole run
                    print(f"consolidate: WARNING summary write failed"
                          f" (deferring cluster {key}): {exc}", file=sys.stderr)
                    attempts = int(entry.get("attempts") or 0) if isinstance(entry, dict) else 0
                    state[key] = {"attempts": attempts + 1, "last_try": ts}
                    stats["deferred"] += 1
                    continue
                state.pop(key, None)
                stats["summaries"] += 1
    finally:
        conn.close()
    _save_state(state_file, state)
    return stats


def main(argv: list[str]) -> int:
    """CLI: ``python -m ark_memory.consolidate [db]`` (db default: ARK_DB,
    same convention as merge_apply.main). Always 0 except usage errors --
    all-deferred and all-failure runs are SUCCESS (degraded mode is the
    tested default, plan criterion 2)."""
    enabled = os.getenv("ARK_CONSOLIDATE_ENABLED", "true").strip().lower()
    if enabled in ("false", "0", "no", "off"):
        print("consolidate: disabled via ARK_CONSOLIDATE_ENABLED -- nothing to do")
        return 0
    db_path = argv[1] if len(argv) > 1 else os.getenv("ARK_DB")
    if not db_path:
        print(
            "usage: python -m ark_memory.consolidate <db-path>  (or set ARK_DB)",
            file=sys.stderr,
        )
        return 2
    stats = run(db_path)
    merged = f" merged={stats['merged']}" if stats["merged"] is not None else ""
    print(
        f"consolidate: rows={stats['rows']} clusters={stats['clusters']}"
        f" summaries={stats['summaries']} deferred={stats['deferred']}"
        f" skipped_ns={stats['skipped_namespaces']}{merged}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))