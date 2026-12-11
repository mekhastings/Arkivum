"""Phase 7 (WP-F): local-embed recall gate -- BM25-only vs hybrid recall@k.

Standalone script, NOT pytest-collected (no test_ prefix); conventions mirror
tests/eval_ranking.py. Builds a deterministic synthetic corpus (seed-governed,
namespace "eval", ~120 tech-support-style records across 10 sessions) in a
FRESH TEMP DB (ark_memory.db.init_db + apply_schema_migration -- the real DB
path is never touched), seeds it, backfills vectors through the REAL ingest
path (app.embed_texts leg="passage", chunked like the maintenance worker),
then runs BOTH recall baselines against scripts/eval/data/recall_qa.jsonl:

  BM25-only : app.MODE="local" + embed_local.embed_queries/embed_passages
              stubbed to raise -> app.embed_texts returns None -> recall
              degrades to the FTS-only path (degraded=true responses).
  hybrid    : app.MODE=--mode (default "auto") with the REAL local embed
              (fastembed / nomic-embed-text-v1.5-Q) -> fused fts+vector
              ranking via the full recall endpoint function.

The recall endpoint function (ark_memory.app.recall) is called DIRECTLY with
our own temp-DB connection -- no HTTP, no get_db, zero chance of touching
ARK_DB.

Dataset semantics (see scripts/eval/data/recall_qa.jsonl):
  paraphrase    40 q -> 1 record, reworded question
  contradiction 10 q -> NEWER record of a conflicting pair; the older record
                carries superseded_by (the codebase's supersede semantics --
                hidden from every read path), expected_ids = [newer]
  multisession  10 q -> 2 records from DIFFERENT created_at sessions;
                expected_ids = [older, newer], judge counts either hit

PASS gate: hybrid_recall@k >= bm25_recall@k - 0.02.
Exit 0 PASS / 1 FAIL / 3 BLOCKED (embedder unavailable or any degraded
hybrid response -- no real hybrid measurement, no promotion verdict).

Corpus timestamps anchor to run time (sessions span the previous 27 days) so
recency decay stays fair across runs; ids, content and pairing are fully
deterministic under --seed 42. Per-query lines plus one summary line are
APPENDED (never overwritten) to the JSONL log.

RSS: peak working set of this process via psapi GetProcessMemoryInfo
(PeakWorkingSetSize) -- reported honestly against the <500MB promotion bar.

Run from the repo root:
    python scripts/eval_recall.py --k 5 --n 60 --seed 42
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import random
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Backfill chunk kept small: embed_texts guards the local leg with
# LOCAL_TIMEOUT_S (default 10s) per call; 16 passages incl. first-call model
# load fit comfortably. ARK_LOCAL_TIMEOUT_S is the app's own sanctioned env
# seam (app.py LOCAL_TIMEOUT_S); we only raise the default, never the logic.
os.environ.setdefault("ARK_LOCAL_TIMEOUT_S", "120.0")

from ark_memory import app  # noqa: E402  (after sys.path + env bootstrap)
from ark_memory.db import init_db  # noqa: E402
from ark_memory.schema_migration import apply_schema_migration  # noqa: E402

_REPO = Path(__file__).resolve().parent.parent
DEFAULT_DATASET = _REPO / "scripts" / "eval" / "data" / "recall_qa.jsonl"
DEFAULT_LOG = _REPO / "docs" / "ranking-eval-phase7-local.log"

ALLOWED_TYPES = ("paraphrase", "contradiction", "multisession")
TYPE_COUNTS = {"paraphrase": 40, "contradiction": 10, "multisession": 10}
DATASET_N = 60

# ---------------------------------------------------------------------------
# Deterministic synthetic corpus (seed-governed). 12 systems x 10 records.
# Systems 0-9 carry the structured pairs (contradiction j=8/9, multisession
# j=0/5); systems 10-11 are distractor-only. All rows namespace="eval",
# tier="episodic" (tier multiplier 1.0 -- isolates the embed leg), ttl NULL.
# ---------------------------------------------------------------------------
SYSTEMS = [
    "gateway", "vault", "relay", "cache", "queue", "broker",
    "shard", "proxy", "ledger", "beacon", "atlas", "nova",
]
N_SESS = 10
SESSION_SPAN_S = 3 * 86400  # sessions 3 days apart; span ~27 days

# Generic operational facts; j indexes the template for non-pair records.
STD_TEMPLATES = [
    "Set {sys} keepalive interval to {keep} seconds on {region} after ticket {ticket}.",
    "Raised the {sys} worker pool to {workers} threads on {region} after load testing.",
    "{sys} health checks now probe port {port} every {probe} seconds on {region}.",
    "Enabled TLS 1.3 on the {sys} endpoint in {region}; closed ticket {ticket}.",
    "{sys} log retention reduced to {days} days on {region} to reclaim disk.",
    "Pinned the {sys} client library to {ver} on {region} after a dependency audit.",
]

# Multisession pairs: (session-0 initial note, session-5 change note).
EVOLUTION_TOPICS = [
    ("Relay cache eviction policy is LRU with a 10000-entry cap.",
     "Relay cache eviction switched from LRU to TTL-based expiry after the load test."),
    ("Queue retry policy uses a fixed 5-second backoff between attempts.",
     "Queue retry policy moved to exponential backoff capped at 5 minutes."),
    ("Vault backup window runs at 02:00 UTC nightly.",
     "Vault backup window moved to 04:30 UTC after the replica lag incident."),
    ("Ledger index rebuilds fully every Sunday night.",
     "Ledger index rebuild switched to incremental nightly after the first audit."),
    ("Beacon alerts route to the on-call pager only.",
     "Beacon alerts now also post to the infra channel with severity tags."),
    ("Proxy session timeout is fixed at 30 minutes.",
     "Proxy session timeout became idle-based at 15 minutes idle."),
    ("Shard rebalancing is manual and runs once a quarter.",
     "Shard rebalancing became automatic weekly with a dry-run mode."),
    ("Gateway DNS TTL is 300 seconds.",
     "Gateway DNS TTL lowered to 60 seconds for faster failover."),
    ("Broker logs ship to the archive hourly in batches.",
     "Broker logs now stream to the archive in near real time."),
    ("Atlas client pinning uses a single root CA.",
     "Atlas client pinning expanded to two root CAs for rotation headroom."),
]

# Contradiction pairs: (older superseded note, newer authoritative note).
CONFLICT_TOPICS = [
    ("Vault audit log retention is set to 90 days.",
     "Vault audit log retention changed to 180 days, superseding the 90-day setting."),
    ("Gateway upstream timeout is 30 seconds.",
     "Gateway upstream timeout raised to 45 seconds after the EU incident."),
    ("Queue depth quota is 10000 messages per tenant.",
     "Queue depth quota raised to 25000 messages per tenant."),
    ("Shard replication factor is 2.",
     "Shard replication factor raised to 3 for the read replicas."),
    ("Service account passwords rotate every 90 days.",
     "Service account passwords rotate every 30 days under the new policy."),
    ("Ledger connection pool caps at 50 connections.",
     "Ledger connection pool cap increased to 120 connections."),
    ("Beacon snapshots are taken every 6 hours.",
     "Beacon snapshots are taken every hour after the recovery drill."),
    ("Proxy response compression uses gzip level 6.",
     "Proxy response compression switched to zstd level 3."),
    ("Admin console requires MFA via TOTP only.",
     "Admin console MFA now accepts hardware keys alongside TOTP."),
    ("Nova indexing batch size is 500 documents.",
     "Nova indexing batch size increased to 2000 documents."),
]


def build_corpus(seed: int = 42) -> list[dict]:
    """Deterministic 120-record corpus. Ids are stable (ev-<s*10+j>); content
    and pairing follow from the seed; created_at anchors to run time so the
    recency-decay leg stays fair across runs (ids/pairing do not move)."""
    rng = random.Random(seed)
    anchor = int(time.time())
    sess_start = [anchor - (N_SESS - 1 - i) * SESSION_SPAN_S for i in range(N_SESS)]
    regions = ["EU-WEST-2", "US-EAST-1", "AP-SOUTH-1"]
    records: list[dict] = []
    for s, sysname in enumerate(SYSTEMS):
        for j in range(10):
            rid = f"ev-{s * 10 + j:04d}"
            ses = (s + j) % N_SESS
            superseded_by = None
            if s < 10:
                # Structured pairs get fixed sessions so older/newer ordering
                # holds: multisession 0 -> 5, contradiction 2 -> 7.
                if j == 0:
                    ses = 0
                elif j == 5:
                    ses = 5
                elif j == 8:
                    ses = 2
                elif j == 9:
                    ses = 7
                if j == 8:
                    # Supersede semantics: the older conflicting note points
                    # at the newer authoritative one (hidden from all reads).
                    superseded_by = f"ev-{s * 10 + 9:04d}"
            ts = sess_start[ses] + j * 1500 + rng.randint(0, 1200)
            if s < 10 and j == 0:
                content = EVOLUTION_TOPICS[s][0]
            elif s < 10 and j == 5:
                content = EVOLUTION_TOPICS[s][1]
            elif s < 10 and j == 8:
                content = CONFLICT_TOPICS[s][0]
            elif s < 10 and j == 9:
                content = CONFLICT_TOPICS[s][1]
            else:
                content = STD_TEMPLATES[j % len(STD_TEMPLATES)].format(
                    sys=sysname,
                    region=rng.choice(regions),
                    ticket=f"TS-{rng.randint(1000, 9999)}",
                    keep=rng.choice([30, 45, 60]),
                    workers=rng.choice([8, 16, 32]),
                    port=rng.choice([8080, 8443, 9090]),
                    probe=rng.choice([5, 10, 15]),
                    days=rng.choice([14, 30, 90]),
                    ver=f"v{rng.randint(1, 3)}.{rng.randint(0, 9)}.{rng.randint(0, 9)}",
                )
            records.append({
                "id": rid,
                "tier": "episodic",
                "namespace": "eval",
                "agent": "wpf-eval",
                "kind": "note",
                "content": content,
                "metadata_json": None,  # filled below (keeps rng order simple)
                "importance": round(0.55 + rng.random() * 0.4, 3),
                "created_at": ts,
                "updated_at": ts,
                "ttl_seconds": None,
                "deleted_at": None,
                "superseded_by": superseded_by,
                "session": ses,
            })
    for r in records:
        r["metadata_json"] = json.dumps({"session": r.pop("session")})
    return records


# ---------------------------------------------------------------------------
# Dataset + judging
# ---------------------------------------------------------------------------

def load_dataset(path: Path) -> list[dict]:
    """Parse + lint the QA dataset; raise ValueError on any violation."""
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    out: list[dict] = []
    for i, ln in enumerate(lines, 1):
        obj = json.loads(ln)  # JSONDecodeError propagates (dataset is corrupt)
        for key in ("q", "expected_ids", "type", "notes"):
            if key not in obj:
                raise ValueError(f"line {i}: missing key {key!r}")
        if not isinstance(obj["q"], str) or not obj["q"].strip():
            raise ValueError(f"line {i}: q must be a non-empty string")
        if obj["type"] not in ALLOWED_TYPES:
            raise ValueError(f"line {i}: type {obj['type']!r} not in {ALLOWED_TYPES}")
        exp = obj["expected_ids"]
        if not isinstance(exp, list) or not exp or not all(isinstance(e, str) and e for e in exp):
            raise ValueError(f"line {i}: expected_ids must be a non-empty list of str")
        if not isinstance(obj["notes"], str):
            raise ValueError(f"line {i}: notes must be a string")
        out.append(obj)
    counts: dict[str, int] = {}
    for obj in out:
        counts[obj["type"]] = counts.get(obj["type"], 0) + 1
    for t, want in TYPE_COUNTS.items():
        if counts.get(t, 0) != want:
            raise ValueError(f"type counts {counts} != required {TYPE_COUNTS}")
    if len(out) != DATASET_N:
        raise ValueError(f"dataset has {len(out)} lines, expected {DATASET_N}")
    return out


def judge(got: list, expected: list) -> int:
    """1 if any retrieved id is in expected_ids, else 0 (spec: any-hit)."""
    return 1 if any(g in expected for g in got) else 0


# ---------------------------------------------------------------------------
# DB setup / seeding / backfill (real path)
# ---------------------------------------------------------------------------

_INSERT_SQL = (
    "INSERT INTO memories(id, tier, namespace, agent, kind, content, metadata_json,"
    " importance, created_at, updated_at, ttl_seconds, deleted_at, superseded_by)"
    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
)


async def seed_db(db, records: list[dict]) -> None:
    for r in records:
        await db.execute(_INSERT_SQL, (
            r["id"], r["tier"], r["namespace"], r["agent"], r["kind"], r["content"],
            r["metadata_json"], r["importance"], r["created_at"], r["updated_at"],
            r["ttl_seconds"], r["deleted_at"], r["superseded_by"],
        ))
    await db.commit()


_EVAL_EMBED_CHUNK = 16  # see module docstring re LOCAL_TIMEOUT_S


async def backfill_vectors(db, records: list[dict]) -> tuple[bool, int]:
    """Embed all records through app.embed_texts(leg='passage') -- the real
    ingest path -- store blobs, then sync vec0 via the app's own resync.
    Returns (ok, vec0_rows). ok=False when the embedder is unavailable."""
    ok_any = True
    for start in range(0, len(records), _EVAL_EMBED_CHUNK):
        chunk = records[start:start + _EVAL_EMBED_CHUNK]
        vecs = await app.embed_texts([r["content"] for r in chunk], leg="passage")
        if vecs is None:
            ok_any = False
            break
        for r, v in zip(chunk, vecs):
            await db.execute(
                "UPDATE memories SET vec = ? WHERE id = ?",
                (app._vec_to_blob(v), r["id"]),
            )
        await db.commit()
    if not ok_any:
        return False, 0
    synced = await app._sync_vec_table(db)
    return synced > 0, synced


# ---------------------------------------------------------------------------
# Recall phases (direct endpoint-function calls on our own connection)
# ---------------------------------------------------------------------------

async def run_recall_phase(db, qa: list[dict], k: int) -> list[dict]:
    """One recall per QA line; returns per-query records (ids, ms, source)."""
    out = []
    for line in qa:
        t0 = time.perf_counter()
        res = await app.recall(
            q=line["q"], namespace="eval", limit=k, alpha=0.5, min_sim=0.3, db=db,
        )
        ms = (time.perf_counter() - t0) * 1000.0
        results = res["results"]
        got = [r["id"] for r in results][:k]
        top_source = results[0].get("source") if results else None
        out.append({
            "q": line["q"],
            "type": line["type"],
            "expected": list(line["expected_ids"]),
            "got": got,
            "judge": judge(got, line["expected_ids"]),
            "ms": round(ms, 2),
            "source": top_source,
            "degraded": bool(res.get("degraded")),
            "low_confidence": bool(res.get("low_confidence")),
        })
    return out


def peak_rss_mb():
    """Peak working set of THIS process (psapi). None off-Windows/failure."""
    try:
        import ctypes
        from ctypes import wintypes

        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        # argtypes are REQUIRED: without GetCurrentProcess.restype=HANDLE the
        # -1 pseudo-handle truncates to 32 bits and the call silently fails.
        kernel32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.GetCurrentProcess.argtypes = []
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(PROCESS_MEMORY_COUNTERS),
            wintypes.DWORD,
        ]
        pmc = PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(pmc)
        ok = psapi.GetProcessMemoryInfo(
            kernel32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb
        )
        if ok:
            return round(pmc.PeakWorkingSetSize / (1024 * 1024), 1)
        raise RuntimeError(f"GetProcessMemoryInfo failed (winerr={ctypes.GetLastError()})")
    except Exception as exc:
        print(f"WARNING: RSS measurement unavailable: {exc}", file=sys.stderr)
        return None


def append_log(log_path: Path, summary: dict, per_query: list[dict]) -> None:
    """APPEND (never overwrite) one summary line + per-query lines."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(summary, ensure_ascii=False) + "\n")
        for row in per_query:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

async def amain(args) -> int:
    dataset_path = Path(args.dataset)
    log_path = Path(args.log)
    if not dataset_path.exists():
        print(f"BLOCKED: dataset not found: {dataset_path}")
        return 3
    try:
        qa = load_dataset(dataset_path)
    except Exception as exc:
        print(f"BLOCKED: dataset failed lint: {exc}")
        return 3
    if args.n > len(qa):
        print(f"BLOCKED: --n {args.n} exceeds dataset size {len(qa)}")
        return 3
    qa = qa[: args.n]

    records = build_corpus(args.seed)
    corpus_by_id = {r["id"]: r for r in records}
    missing = {e for line in qa for e in line["expected_ids"] if e not in corpus_by_id}
    if missing:
        print(f"BLOCKED: expected_ids not in seeded corpus: {sorted(missing)}")
        return 3

    fe_ok = importlib.util.find_spec("fastembed") is not None
    offline = os.environ.get("HF_HUB_OFFLINE") == "1"

    with tempfile.TemporaryDirectory(prefix="ark_eval_recall_") as td:
        db_path = os.path.join(td, "eval_recall.db")
        db = await init_db(db_path)
        try:
            await asyncio.to_thread(apply_schema_migration, db_path)
            await seed_db(db, records)

            # ---- hybrid capability + backfill via the REAL embed path ----
            app.MODE = args.mode
            backfill_ok, vec0_rows = await backfill_vectors(db, records)
            rss_after_model = peak_rss_mb()
            blocked_reason = None
            if not fe_ok:
                blocked_reason = "fastembed not installed; local embed leg impossible"
            elif not backfill_ok:
                # Probe the embedder directly once to capture the exact error
                # for the report (embed_texts swallows exceptions to None).
                probe_err = "unknown"
                try:
                    from ark_memory import embed_local
                    embed_local.embed_passages(["probe"])
                except Exception as exc:
                    probe_err = f"{type(exc).__name__}: {exc}"
                blocked_reason = (
                    f"app.embed_texts(leg='passage') returned None; direct probe: {probe_err}"
                )

            # ---- hybrid phase (only meaningful with vectors + embedder) ----
            hybrid_rows = None
            if blocked_reason is None:
                hybrid_rows = await run_recall_phase(db, qa, args.k)
                degraded_n = sum(1 for r in hybrid_rows if r["degraded"])
                if degraded_n:
                    blocked_reason = (
                        f"{degraded_n}/{len(hybrid_rows)} hybrid responses degraded "
                        "(embedder unreachable mid-run)"
                    )

            # ---- BM25-only baseline: local mode + raising embed stub ----
            from ark_memory import embed_local

            real_q, real_p = embed_local.embed_queries, embed_local.embed_passages

            def _raise_stub(*_a, **_kw):
                raise RuntimeError("eval: local embed disabled for BM25 baseline")

            embed_local.embed_queries = _raise_stub
            embed_local.embed_passages = _raise_stub
            saved_mode = app.MODE
            app.MODE = "local"
            try:
                bm25_rows = await run_recall_phase(db, qa, args.k)
            finally:
                embed_local.embed_queries = real_q
                embed_local.embed_passages = real_p
                app.MODE = saved_mode
            bm25_degraded_n = sum(1 for r in bm25_rows if r["degraded"])
        finally:
            await db.close()

    # ---- scoring + gate ----
    n = len(qa)
    bm25_r5 = sum(r["judge"] for r in bm25_rows) / n
    hybrid_r5 = None if hybrid_rows is None else sum(r["judge"] for r in hybrid_rows) / n
    delta = None if hybrid_r5 is None else round(hybrid_r5 - bm25_r5, 4)
    gate = None if hybrid_r5 is None else hybrid_r5 >= bm25_r5 - 0.02

    rss_peak = peak_rss_mb()
    verdict = "BLOCKED" if blocked_reason else ("PASS" if gate else "FAIL")
    exit_code = 3 if blocked_reason else (0 if gate else 1)

    summary = {
        "phase": "7-local",
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "mode": args.mode,
        "model": app.embed_local.model_id(),
        "n": n,
        "k": args.k,
        "seed": args.seed,
        "bm25_r5": round(bm25_r5, 4),
        "hybrid_r5": None if hybrid_r5 is None else round(hybrid_r5, 4),
        "delta": delta,
        "pass": bool(gate) if gate is not None else False,
        "rss_peak_mb": rss_peak,
        # extras (append-only JSONL; required keys above stay exact)
        "blocked": blocked_reason is not None,
        "blocked_reason": blocked_reason,
        "offline": offline,
        "fastembed_installed": fe_ok,
        "vec0_rows": vec0_rows,
        "bm25_degraded_responses": bm25_degraded_n,
        "rss_after_model_mb": rss_after_model,
        "python": sys.version.split()[0],
        "dataset": str(dataset_path),
        "gate": "hybrid_r5 >= bm25_r5 - 0.02",
    }

    per_query = []
    for i, (b, h) in enumerate(zip(bm25_rows, hybrid_rows or [None] * n)):
        row = {
            "phase": "7-local",
            "ts": summary["ts"],
            "i": i,
            "q": b["q"],
            "type": b["type"],
            "expected": b["expected"],
            "got_bm25": b["got"],
            "judge_bm25": b["judge"],
            "ms_bm25": b["ms"],
            "degraded_bm25": b["degraded"],
        }
        if h is not None:
            row.update({
                "got_hybrid": h["got"],
                "judge_hybrid": h["judge"],
                "ms_hybrid": h["ms"],
                "source_hybrid": h["source"],
                "degraded_hybrid": h["degraded"],
            })
        per_query.append(row)

    append_log(log_path, summary, per_query)

    # ---- stdout report ----
    print(f"Phase 7 local-embed recall gate (k={args.k}, n={n}, seed={args.seed}, mode={args.mode})")
    print(f"corpus: {len(records)} records, {N_SESS} sessions, namespace=eval; vec0 rows synced: {vec0_rows}")
    print(f"BM25-only recall@{args.k}: {sum(r['judge'] for r in bm25_rows)}/{n} = {bm25_r5:.3f} "
          f"(degraded responses: {bm25_degraded_n}/{n})")
    if hybrid_rows is not None:
        print(f"hybrid    recall@{args.k}: {sum(r['judge'] for r in hybrid_rows)}/{n} = {hybrid_r5:.3f}")
        print(f"delta: {delta:+.4f}   gate: hybrid >= bm25 - 0.02 -> {'PASS' if gate else 'FAIL'}")
    else:
        print("hybrid    recall@k: NOT MEASURED")
    print(f"RSS peak: {rss_peak} MB (bar < 500 MB; after model load: {rss_after_model} MB)")
    if blocked_reason:
        print(f"BLOCKED: {blocked_reason}")
    else:
        print(verdict)
    print(f"log: {log_path}")
    return exit_code


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Phase 7 local-embed recall gate: BM25-only vs hybrid recall@k "
                    "on a deterministic synthetic corpus (fresh temp DB only)."
    )
    ap.add_argument("--k", type=int, default=5, help="recall cutoff k (default 5)")
    ap.add_argument("--n", type=int, default=DATASET_N, help="QA lines to run (default 60)")
    ap.add_argument("--seed", type=int, default=42, help="corpus generation seed (default 42)")
    ap.add_argument("--mode", choices=["auto", "remote"], default="auto",
                    help="hybrid-phase ARK_EMBED_MODE (default auto: local-first)")
    ap.add_argument("--log", default=str(DEFAULT_LOG), help="JSONL log to APPEND to")
    ap.add_argument("--dataset", default=str(DEFAULT_DATASET), help="recall_qa.jsonl path")
    args = ap.parse_args()
    if not (1 <= args.k <= 100):
        ap.error("--k must be 1..100")
    if args.n < 1:
        ap.error("--n must be >= 1")
    return asyncio.run(amain(args))


if __name__ == "__main__":
    sys.exit(main())