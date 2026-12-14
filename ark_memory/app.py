from __future__ import annotations

import json
import math
import os
import re
import time
import uuid
from pathlib import Path
import logging

from typing import Optional

import asyncio
import aiosqlite
from contextlib import AsyncExitStack, asynccontextmanager
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .db import HDD_PRAGMAS, SCHEMA, init_db, new_id, now_ts
from .models import (
    DigestRequest,
    FeedbackRequest,
    MergeRequest,
    RetainBatchRequest,
    RetainRequest,
    Tier,
)
from .schema_migration import apply_schema_migration, repair_legacy_fts_triggers
from .util import content_hash
from .redaction import scrim_content
from ark_memory.tiering import identify_content_type, get_tier_transition
from ark_memory import embed_local  # WP-B1: safe at module level — embed_local lazy-loads fastembed inside _get_model
from ark_memory import merge_ops  # remediation Phase 1: merge validation shared with the cron auto-merge worker
from ark_memory import llm_client  # Phase 4: LLM choke point; attribute call keeps it monkeypatchable

# --- sanitization for FTS5 ---
_FTS_SANITIZE = re.compile(r"[^a-zA-Z0-9_\-]+")

def sanitize_fts_query(q: str) -> str:
    # FTS5 query: use implicit AND (all tokens) to avoid "extra stuff" on multi-token queries.
    # Single-token queries should not over-return either; OR was too broad.
    # Porter handles lowercasing; we prevent injection by stripping '"', ':' etc.
    q = q.strip()
    if not q:
        return ""
    parts = []
    for tok in q.split():
        clean = _FTS_SANITIZE.sub("", tok)
        if clean:
            parts.append(f'"{clean}"')
    # FTS5 default is OR-like if we use OR, but we want targeted AND for v1.
    # Use AND so "SQLite WAL" only returns memories containing BOTH terms.
    return " AND ".join(parts) if parts else ""


_SHARED_MEM_URI = "file:arkmem_shared?mode=memory&cache=shared"
_keepalive = None  # type: ignore

def _resolve_db_file() -> str | None:
    """Local DB file: ARK_DB when set to a real path, else ARK_DATA_DIR/memory.db
    (ARK_DATA_DIR defaults to ./data) when that file exists. None -> ephemeral."""
    raw = os.getenv("ARK_DB")
    if raw and raw != ":memory:":
        return raw
    local = os.path.join(os.getenv("ARK_DATA_DIR", "data"), "memory.db")
    return local if os.path.exists(local) else None


def get_db_path() -> str:
    db_file = _resolve_db_file()
    if db_file:
        return db_file
    return _SHARED_MEM_URI


# --- Phase 1: embedding client, swap-tolerant breaker, sqlite-vec ANN, hybrid recall ---

_EMBED_URL = os.getenv("ARK_EMBEDDING_URL", "http://127.0.0.1:8080")
_EMBED_MODEL = os.getenv("ARK_EMBED_MODEL", "embeddinggemma-300m-Q4_0")
_EMBED_TIMEOUT = 30.0       # seconds per attempt; llama-swap cold model loads
                            # measured ~21s (2026-12-07), so 10s guaranteed
                            # first-call failures. Embeds only run on the
                            # maintenance path (never the write path), so a
                            # longer timeout cannot slow retains.
_BREAKER_THRESHOLD = 5      # consecutive failures before the breaker opens
_BREAKER_COOLDOWN = 60.0    # half-open probe interval
_EMBED_DIM = int(os.getenv("ARK_EMBED_DIM", "768"))
_ANN_TOP_K = 200            # candidate narrowing width
_BACKFILL_CHUNK = int(os.environ.get("ARK_BACKFILL_CHUNK", "500"))  # rows per embed chunk (pacing under CPU quota); env override WP-B3
BACKFILL_SLEEP_S = float(os.environ.get("ARK_BACKFILL_SLEEP_S", "0.2"))  # inter-chunk pacing sleep; env override WP-B3
_MAINT_INTERVAL = 900.0     # drain + vec resync + dedup scan every 15 min

# WP-B1: local-first embedding routing (in-process fastembed, nomic-1.5-Q).
# ARK_EMBED_MODE: auto = local try then remote fallback; local = local only
# (fail -> None, remote never touched); remote = skip local entirely (legacy
# behavior). Remediation Phase 2: default flipped "remote" -> "local" so the
# ANN leg is live in the default serving path (hybrid eval passed:
# recall@5 0.983 vs 0.183 BM25-only). A local load failure still degrades to
# BM25-only via the existing warning path -- never a hard failure.
MODE = os.getenv("ARK_EMBED_MODE", "local")
LOCAL_TIMEOUT_S = float(os.environ.get("ARK_LOCAL_TIMEOUT_S", "10.0"))
_LOCAL_SEM = asyncio.Semaphore(1)  # serialize ONNX inference (Arc/CPU-safe)

# Phase 4: async dedup. Exact dup = sync hash lookup at retain (instant 200).
# Near dup = async ANN scan; cosine above threshold + same namespace persists an
# advisory merge_suggestions row. Suggestions are applied by exactly two
# writers: an explicit merge(old_id, new_id) call, and the cron auto-merge
# worker (ark_memory.merge_apply) for kind='dup' rows at sim >= 0.92
# (tombstone-with-reason + weekly merged-away audit; contradictions never
# auto-apply).
_MERGE_SIM_THRESHOLD = 0.97   # validated on the 200-row sample corpus (plan Phase 4)
_MERGE_SCAN_K = 4             # ANN neighbors examined per row (self + 3)

# Remediation Phase 2: write-time near-dupe probe in _retain_one. Values come
# from heuristics_config.json (dedup_near_threshold / dedup_link_threshold)
# via the guarded loader below; shipped defaults 0.92 / 0.85.
_NEAR_DUP_K = 10              # ANN candidates examined per retain (plan-pinned)

# Phase 4: contradiction detection extends the near-dup scan with an inverted
# band: same namespace, cosine HIGH (>= floor but below the dup threshold)
# yet lexical overlap LOW (FTS5/BM25 finds no token of one side in the other).
# Advisory rows only -- same human-in-the-loop invariant as merge suggestions.
_MERGE_SIM_FLOOR = 0.85       # contradiction band lower bound (pinned in plan Phase 4)
_CONTRA_MIN_CONTENT = 40      # chars; below this the lexical test is meaningless (pinned)
# Fixture-tuned: English function words carry no topic signal, so two
# contradictory memories that merely share "the"/"on"/"and" are NOT
# lexically overlapping. Numeric tokens are kept (ports, dates, versions
# are exactly where contradictions show).
_STOPWORDS = frozenset(
    """a an the and or but if then else for of to in on at by with from as is
    are was were be been being it its this that these those there here which
    who whom what when where why how all any both each few more most other
    some such no nor not only own same so than too very can will just should
    now do does did done into over under about after before between during
    per via once up down out off again further once""".split()
)


def _load_decay_rate() -> float:
    """Phase 4: wires the previously-dead decay_rate from
    heuristics_config.json into boot ranking. Any missing/unreadable/
    out-of-range value falls back to 0.95 (the shipped default)."""
    try:
        cfg = json.loads(Path(__file__).with_name("heuristics_config.json").read_text(encoding="utf-8"))
        rate = float(cfg.get("decay_rate", 0.95))
        return rate if 0.0 < rate <= 1.0 else 0.95
    except Exception:
        return 0.95


_DECAY_RATE = _load_decay_rate()


def _load_tier_multipliers() -> dict:
    """WP-G: per-tier recall fusion multipliers from
    heuristics_config.json. Any missing/unreadable/malformed value falls back
    to the shipped defaults so ranking never depends on config hygiene
    (same guarded-load pattern as _load_decay_rate)."""
    defaults = {"core": 1.5, "procedural": 1.5, "learned": 1.25,
                "episodic": 1.0, "working": 0.8}
    try:
        cfg = json.loads(Path(__file__).with_name("heuristics_config.json").read_text(encoding="utf-8"))
        raw = cfg.get("recall_tier_multipliers")
        if not isinstance(raw, dict):
            return defaults
        out = {}
        for k, v in raw.items():
            if not isinstance(v, (int, float)):
                continue
            v = float(v)
            # range guard (mirrors _load_decay_rate): reject non-positive or
            # non-finite multipliers, keeping the shipped default for that key
            if v > 0 and math.isfinite(v):
                out[k] = v
        return {**defaults, **out}
    except Exception:
        return defaults


_TIER_MULTIPLIERS = _load_tier_multipliers()


def _load_dedup_thresholds() -> tuple:
    """Remediation Phase 2: write-time near-dupe thresholds from
    heuristics_config.json. Returns (near_threshold, link_threshold);
    any missing/unreadable/malformed/out-of-order value falls back to the
    shipped defaults (0.92, 0.85) so retain never depends on config hygiene
    (same guarded-load pattern as _load_decay_rate)."""
    defaults = (0.92, 0.85)
    try:
        cfg = json.loads(Path(__file__).with_name("heuristics_config.json").read_text(encoding="utf-8"))
        near = float(cfg.get("dedup_near_threshold", defaults[0]))
        link = float(cfg.get("dedup_link_threshold", defaults[1]))
        if 0.0 < link <= near <= 1.0 and math.isfinite(near) and math.isfinite(link):
            return (near, link)
        return defaults
    except Exception:
        return defaults


_DEDUP_NEAR, _DEDUP_LINK = _load_dedup_thresholds()

_embed_state = {"failures": 0, "open_until": 0.0}
_embed_client = None
_feedback_seen: dict = {}  # (client_ip, memory_id, hour_bucket) -> hour; dedups re-votes
# v4.2: sqlite-vec replaced annoy. The vec0 virtual table lives in the same DB
# as the memories.vec ground truth -- no separate index file, no rebuild drift,
# no cross-thread lock. _vec_state is process-global: "unknown" (not tried
# yet), "ok" (extension loaded at least once), "unavailable" (import/load
# failed; warn once, stay BM25-only for the process lifetime).
_VEC_TABLE = "memory_vec_idx"  # not "memory_vec": the v3 migration dropped that legacy name
_vec_state = "unknown"
# WP-C: embedding-space version gate. False => ANN disabled (BM25-only) until
# an operator runs scripts/reindex_vectors.py; never auto-drops anything.
_EMBED_GATE_OK = True
_maintenance_task: Optional[asyncio.Task] = None
_vacuum_task: Optional[asyncio.Task] = None
# Set by retain after a committed write; wakes the maintenance loop early so
# embedding + dedup scanning land well inside the 60s suggestion budget
# without ever blocking the write path.
_maintenance_wake: Optional[asyncio.Event] = None
# created_at watermark for the near-dup scan: everything with created_at above
# it has already been scanned (rows inserted at equal timestamps may be
# rescanned -- harmless, merge_suggestions UNIQUE(old_id,new_id) dedups).
_dedup_watermark: float = 0.0


async def embed_texts(texts: list, leg: str = "query") -> Optional[list]:
    """Embed via ARK_EMBEDDING_URL using the OpenAI-compatible
    POST /v1/embeddings (llama-swap/llama-server native; the model field
    names the swapsycl alias, e.g. ARK_EMBED_MODEL).

    Returns list of float vectors in input order, or None when the service is
    unavailable and recall must fall back to BM25-only. Breaker: 30s timeout
    per attempt, opens after _BREAKER_THRESHOLD consecutive failures,
    half-open probe every _BREAKER_COOLDOWN seconds (no fast-fail on the
    first cold call).

    leg: "query" (recall path, search_query: prefix) or "passage"
    (ingest/backfill, search_document: prefix); prefixes+L2 norm owned by
    embed_local.
    """
    global _embed_client
    if not texts:
        return []
    now = time.monotonic()
    if _embed_state["failures"] >= _BREAKER_THRESHOLD and now < _embed_state["open_until"]:
        return None  # breaker open
    # WP-B1: local-first leg. Timeout-guarded + serialized; on any failure
    # fall through to the remote path. WP-B2: the local fail counts exactly
    # ONE toward the breaker (all modes); local success heals to zero.
    if MODE in ("auto", "local"):
        try:
            async with _LOCAL_SEM:
                # WP-D1: leg split — embed_local owns prefixes + L2 norm.
                embed_fn = embed_local.embed_passages if leg == "passage" else embed_local.embed_queries
                vecs = await asyncio.wait_for(
                    asyncio.to_thread(embed_fn, texts),
                    LOCAL_TIMEOUT_S,
                )
            # WP-B2 row 1: local success heals the breaker (parity with the
            # remote success reset below).
            _embed_state["failures"] = 0
            _embed_state["open_until"] = 0.0
            return vecs
        except Exception as exc:
            logging.warning("embed local fail mode=%s err=%s", MODE, exc)
            # WP-B2 row 2: a local fail counts exactly ONE toward the breaker
            # in ALL modes -- the fail is real even when no remote is tried.
            _embed_state["failures"] += 1
            if _embed_state["failures"] >= _BREAKER_THRESHOLD:
                _embed_state["open_until"] = time.monotonic() + _BREAKER_COOLDOWN
            if MODE == "local":
                return None  # local-only mode: never touch remote
    try:
        import httpx
    except ImportError:
        return None
    if _embed_client is None:
        _embed_client = httpx.AsyncClient(timeout=_EMBED_TIMEOUT)
    try:
        # One call shape for single and batch: OpenAI embeddings input list.
        # Sort by the response index so order matches the input even if a
        # proxy reorders data items.
        r = await _embed_client.post(
            f"{_EMBED_URL}/v1/embeddings",
            json={"model": _EMBED_MODEL, "input": texts},
        )
        r.raise_for_status()
        data = sorted(r.json()["data"], key=lambda d: d.get("index", 0))
        vecs = [d["embedding"] for d in data]
        _embed_state["failures"] = 0
        _embed_state["open_until"] = 0.0
        return vecs
    except Exception as exc:
        _embed_state["failures"] += 1
        if _embed_state["failures"] >= _BREAKER_THRESHOLD:
            _embed_state["open_until"] = time.monotonic() + _BREAKER_COOLDOWN
        logging.warning("embedder unavailable (%s); BM25-only fallback", exc)
        return None


def _vec_to_blob(vec) -> bytes:
    import struct

    return struct.pack(f"<{len(vec)}f", *vec)


def _blob_to_vec(blob) -> list:
    import struct

    n = len(blob) // 4
    return list(struct.unpack(f"<{n}f", blob[: n * 4]))


def _normalize(vec) -> list:
    import math

    mag = math.sqrt(sum(x * x for x in vec))
    if mag == 0:
        return list(vec)
    return [x / mag for x in vec]


def _cosine(a, b) -> float:
    import math

    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    if na == 0 or nb == 0:
        return 0.0
    return sum(x * y for x, y in zip(a, b)) / (na * nb)


def _recall_result(r, score, source: Optional[str] = None) -> dict:
    meta = json.loads(r["metadata_json"]) if r["metadata_json"] else None
    out = {
        "id": r["id"],
        "tier": r["tier"],
        "namespace": r["namespace"],
        "agent": r["agent"],
        "kind": r["kind"],
        "content": r["content"],
        "metadata": meta,
        "importance": r["importance"],
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
        "score": score,
    }
    # Finding 2 (recall honesty): provenance emitted ONLY when known --
    # "fts" (BM25 row only), "fts+vector" (both legs), "vector" (ANN-only).
    # Callers that pass nothing (/api/boot) keep the legacy shape.
    if source is not None:
        out["source"] = source
    return out


async def _log_recall_hits(db, results, mem_cols):
    """DG1 hit counters: one batched UPDATE per response; best-effort inline
    UPDATE -- exceptions swallowed (hit counters must never fail a read).
    Two effects, both inside the same try/except:
      1. recall_hits + 1 / last_recalled_at stamp for EVERY returned row;
      2. Phase 3 co-recall frequency (plan :100/:115): frequency + 1 for the
         rows co-returned in the same response BEYOND the first (results[1:])
         -- joint relevance signal; the top-ranked row never self-reinforces.
    Pre-v6 DBs (no recall_hits column) skip silently; never fails the request.

    Invariant (N4): recall/boot are write-quiescent on the request connection
    by the time this helper runs, so its explicit commit cannot prematurely
    persist someone else's pending writes. Future mutate-then-read endpoints
    must NOT reuse this helper as-is."""
    if not results or "recall_hits" not in mem_cols:
        return
    try:
        ids = [r["id"] for r in results]
        ph = ",".join("?" for _ in ids)
        # N3 (accepted): deliberately no deleted_at/superseded_by guard -- a
        # row tombstoned between the SELECT and this UPDATE may still get
        # bumped. Impact is analytics-only (hit counters), accepted.
        await db.execute(
            f"UPDATE memories SET recall_hits = recall_hits + 1,"
            f" last_recalled_at = ? WHERE id IN ({ph})",
            [now_ts(), *ids],
        )
        # Phase 3: co-recall frequency for results[1:] (single-result recalls
        # carry no co-relevance signal -- no bump). Same best-effort contract
        # and N3 guard posture as the bump above.
        if len(results) > 1:
            co_ids = ids[1:]
            co_ph = ",".join("?" for _ in co_ids)
            await db.execute(
                f"UPDATE memories SET frequency = frequency + 1 WHERE id IN ({co_ph})",
                co_ids,
            )
        # get_db closes the connection per request: without an explicit
        # commit the counter bump would roll back with it.
        await db.commit()
    except Exception as exc:
        # N2: swallow stays, but leave a trace (module logging convention).
        logging.warning("recall-hit logging skipped (best-effort): %s", exc)


async def _vec_ext_load(db) -> bool:
    """Load the sqlite-vec extension on this connection. Every aiosqlite
    connection that touches the vec0 table needs its own load_extension call
    (both are coroutines in aiosqlite -- they run on the worker thread); the
    module-level tri-state only suppresses repeated warnings after a definitive
    failure.

    Per-connection marker: a connection that already loaded successfully is
    NEVER reloaded. Re-loading vec0 on the same connection failed in testing
    (2026-12-14: batch retain item 2 died with "error during initialization"
    after item 1's successful load + vtable create + embed; a fresh
    connection loaded fine mid-failure, so the failure is bound to the
    already-loaded conn). Reload serves no purpose -- the module registration
    is per connection -- so the marker is strictly better even where a reload
    happened to work."""
    global _vec_state
    if getattr(db, "_ark_vec_loaded", False):
        return True
    if _vec_state == "unavailable":
        return False
    try:
        import sqlite_vec

        await db.enable_load_extension(True)
        await db.load_extension(sqlite_vec.loadable_path())
        _vec_state = "ok"
        db._ark_vec_loaded = True  # aiosqlite.Connection is a plain py object
        return True
    except Exception as exc:
        _vec_state = "unavailable"
        logging.warning("sqlite-vec unavailable (%s); ANN recall disabled (BM25-only)", exc)
        return False


def _active_embed_identity() -> tuple:
    """WP-C: (model_id, dim, prefix_scheme, normalize) of the ACTIVE embed
    backend. Deviation from plan v4's pinned tuple (embed_local.model_id(),...):
    with hybrid default OFF (MODE=remote) the live vector space is the remote
    model's, so the gate identity must reflect the active backend or
    default-remote deployments would silently mix nomic queries against
    remote vectors (never-mix-vector-spaces guardrail)."""
    if MODE in ("auto", "local"):
        return (embed_local.model_id(), embed_local.DIM, "search_document:+search_query:", "l2")
    return (f"remote:{_EMBED_MODEL}", _EMBED_DIM, "none", "l2-app")


def _read_embed_meta(db_path: str):
    """Sync read of the single embed_meta row -> tuple or None (missing table/empty)."""
    import sqlite3
    try:
        con = sqlite3.connect(db_path)
        try:
            cur = con.execute("SELECT model_id, dim, prefix_scheme, normalize FROM embed_meta")
            row = cur.fetchone()
        finally:
            con.close()
    except Exception:
        return None
    return tuple(row) if row else None


def _seed_embed_meta(db_path: str, ident: tuple) -> None:
    """WP-C: upsert one embed_meta row (unix ts) with the active identity."""
    import sqlite3
    from ark_memory.db import now_ts
    con = sqlite3.connect(db_path)
    try:
        con.execute(
            "INSERT INTO embed_meta(model_id, dim, prefix_scheme, normalize, updated_at)"
            " VALUES (?,?,?,?,?) ON CONFLICT(model_id) DO UPDATE SET"
            " dim=excluded.dim, prefix_scheme=excluded.prefix_scheme,"
            " normalize=excluded.normalize, updated_at=excluded.updated_at",
            (*ident, now_ts()),
        )
        con.commit()
    finally:
        con.close()


async def _embed_gate_check(db_path: str) -> None:
    """WP-C: embedding-space version gate -- mismatch disables ANN (BM25-only
    serving) until an operator reindexes; NEVER auto-drops. First boot on
    a DB with no embed_meta row seeds the current identity (logged). Factored
    out of lifespan so tests can drive it directly."""
    global _EMBED_GATE_OK
    cur_id = _active_embed_identity()
    stored_id = await asyncio.to_thread(_read_embed_meta, db_path)
    if stored_id is None:
        await asyncio.to_thread(_seed_embed_meta, db_path, cur_id)
        logging.info("embed_meta seeded with active embed identity: %s", cur_id[0])
    elif stored_id != cur_id:
        _EMBED_GATE_OK = False
        logging.warning("embed model/dim mismatch — ANN disabled until reindex")


async def _ensure_vec_table(db) -> bool:
    """Create the vec0 virtual table if missing. Extension-dependent, so it
    is never part of SCHEMA or the migration -- lifespan and lazy callers
    create it. Returns False when the extension cannot load or the existing
    table's dimension does not match ARK_EMBED_DIM (degraded BM25-only)."""
    if not _EMBED_GATE_OK:
        return False  # WP-C: space mismatch — ANN disabled until operator reindex
    if not await _vec_ext_load(db):
        return False
    cur = await db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (_VEC_TABLE,)
    )
    row = await cur.fetchone()
    if row is None:
        await db.execute(
            f"CREATE VIRTUAL TABLE IF NOT EXISTS {_VEC_TABLE} "
            f"USING vec0(memory_rowid INTEGER PRIMARY KEY, embedding FLOAT[{_EMBED_DIM}])"
        )
        return True
    if f"FLOAT[{_EMBED_DIM}]" not in (row[0] or ""):
        logging.error(
            "%s dimension mismatch (existing table vs ARK_EMBED_DIM=%d); "
            "ANN disabled until an operator recreates it",
            _VEC_TABLE,
            _EMBED_DIM,
        )
        return False
    return True


async def _sync_vec_table(db) -> int:
    """Full resync of the vec0 table from memories.vec ground truth (v4.2
    replacement for the annoy rebuild): normalized float32 LE blobs, superseded
    and wrong-dimension rows excluded. DELETE + INSERT + commit in one
    transaction; a mid-sync failure rolls back and leaves the previous contents
    intact. Returns rows synced."""
    if not await _ensure_vec_table(db):
        return 0
    cur = await db.execute("PRAGMA table_info(memories)")
    cols = [r[1] for r in await cur.fetchall()]
    if "vec" not in cols:
        return 0
    cur = await db.execute(
        "SELECT rowid, vec FROM memories WHERE vec IS NOT NULL"
        + (" AND superseded_by IS NULL" if "superseded_by" in cols else "")
        # Phase 2: tombstoned rows leave the ANN index on every resync (the
        # restore endpoint re-adds them from the memories.vec ground truth).
        + (" AND deleted_at IS NULL" if "deleted_at" in cols else "")
    )
    rows = await cur.fetchall()
    await db.execute(f"DELETE FROM {_VEC_TABLE}")
    batch = []
    # Positional access: the maintenance loop and lifespan call this on
    # connections WITHOUT row_factory, so r["vec"] raises "tuple indices must
    # be integers or slices, not str" (caught live 2026-12-07: every cycle
    # with rows to sync died here, leaving the vec0 index empty).
    for r in rows:
        vec = _blob_to_vec(r[1])
        if len(vec) != _EMBED_DIM:
            continue
        batch.append((r[0], _vec_to_blob(_normalize(vec))))
    if batch:
        await db.executemany(
            f"INSERT INTO {_VEC_TABLE}(memory_rowid, embedding) VALUES (?, ?)", batch
        )
    await db.commit()
    return len(batch)


async def _vec_needs_resync(db) -> bool:
    """True when the vec0 table diverges from memories.vec ground truth
    (missing table, or a row-count mismatch under the same filters
    _sync_vec_table applies). Two COUNTs -- cheap enough for every
    maintenance cycle. Callers resync on drift so out-of-band writes that
    never touched the sync path (the restart-safe backfill, manual DB fixes)
    heal without waiting for a fresh retain."""
    if not await _ensure_vec_table(db):
        return False  # degraded: no vec layer, nothing to resync
    cur = await db.execute("PRAGMA table_info(memories)")
    cols = [r[1] for r in await cur.fetchall()]
    sup = " AND superseded_by IS NULL" if "superseded_by" in cols else ""
    # Phase 2: must mirror _sync_vec_table's exclusions exactly (superseded +
    # tombstoned), or the counts never match and every cycle reports drift.
    deleted = " AND deleted_at IS NULL" if "deleted_at" in cols else ""
    # Dimension filter keeps the comparison exact: _sync_vec_table skips
    # wrong-size blobs, so counting them as source rows would report drift
    # forever and resync every cycle.
    cur = await db.execute(
        f"SELECT COUNT(*) FROM memories WHERE vec IS NOT NULL AND length(vec) = ?{sup}{deleted}",
        (_EMBED_DIM * 4,),
    )
    src = (await cur.fetchone())[0]
    cur = await db.execute(f"SELECT COUNT(*) FROM {_VEC_TABLE}")
    idx = (await cur.fetchone())[0]
    return idx != src


async def _ann_search(db, qvec: list, k: int) -> list:
    """ANN candidate narrowing via sqlite-vec KNN: top-k memory ids for the
    query vector. L2 distance on normalized vectors orders identically to
    cosine (||a-b||^2 = 2 - 2*cos), so the default metric is exact here; the
    final ranking still reranks by exact cosine from the SQLite BLOBs. Any
    failure (extension, dimension, empty table) degrades to [] == BM25-only,
    the same contract the missing-annoy path had."""
    if not await _ensure_vec_table(db):
        return []
    try:
        cur = await db.execute(
            f"SELECT memory_rowid FROM {_VEC_TABLE} "
            f"WHERE embedding MATCH ? ORDER BY distance LIMIT ?",
            (_vec_to_blob(_normalize(qvec)), k),
        )
        rowids = [r[0] for r in await cur.fetchall()]
    except Exception as exc:
        logging.warning("vec0 KNN query failed (%s); BM25-only for this call", exc)
        return []
    if not rowids:
        return []
    ph = ",".join("?" for _ in rowids)
    cur = await db.execute(
        f"SELECT rowid, id FROM memories WHERE rowid IN ({ph})", rowids
    )
    by_rowid = {r[0]: r[1] for r in await cur.fetchall()}
    return [by_rowid[rid] for rid in rowids if rid in by_rowid]


async def _near_dup_match(db, qvec: list, namespace: str) -> Optional[tuple]:
    """Remediation Phase 2: write-time near-dupe probe for _retain_one.

    Narrows via sqlite-vec KNN (top-_NEAR_DUP_K), then filters to the same
    namespace and to LIVE rows (not superseded, not tombstoned) and reranks
    by exact cosine from the memories.vec BLOBs -- same contract as
    _ann_search/_dedup_scan. KNN is namespace-blind (vec0 carries no
    metadata), so heavy foreign-namespace density can shrink the candidate
    set; that degrades to "no near-dupe found", never to a wrong merge.

    Returns (id, tier, sim) of the best candidate at or above the LINK
    threshold, or None when nothing qualifies OR the ANN leg is unavailable
    (gate closed, extension failed, no candidates) -- callers degrade open.
    """
    if not _EMBED_GATE_OK:
        return None
    if not await _ensure_vec_table(db):
        return None
    try:
        cur = await db.execute(
            f"SELECT memory_rowid FROM {_VEC_TABLE} "
            f"WHERE embedding MATCH ? ORDER BY distance LIMIT ?",
            (_vec_to_blob(_normalize(qvec)), _NEAR_DUP_K),
        )
        rowids = [r[0] for r in await cur.fetchall()]
    except Exception as exc:
        logging.warning("near-dupe KNN failed (%s); skipping probe", exc)
        return None
    if not rowids:
        return None
    cur_cols = await db.execute("PRAGMA table_info(memories)")
    mem_cols = [r[1] for r in await cur_cols.fetchall()]
    del_col = " AND deleted_at IS NULL" if "deleted_at" in mem_cols else ""
    best = None  # (sim, id, tier)
    ph = ",".join("?" for _ in rowids)
    cur = await db.execute(
        f"SELECT rowid, id, tier, vec, namespace, superseded_by FROM memories "
        f"WHERE rowid IN ({ph}){del_col}",
        rowids,
    )
    for r in await cur.fetchall():
        # r is positional here: the caller's connection may lack row_factory
        # (same lesson as _sync_vec_table). Cols: rowid, id, tier, vec,
        # namespace, superseded_by.
        if r[4] != namespace or r[5] is not None or r[3] is None:
            continue
        vec = _blob_to_vec(r[3])
        if len(vec) != _EMBED_DIM:
            continue
        sim = _cosine(_normalize(qvec), vec)
        if sim >= _DEDUP_LINK and (best is None or sim > best[0]):
            best = (sim, r[1], r[2])
    if best is None:
        return None
    return (best[1], best[2], best[0])


async def _backfill_sleep(s: float):
    """WP-B3 test seam: single owner of the inter-chunk pacing sleep."""
    await asyncio.sleep(s)


async def _drain_and_backfill() -> bool:
    """Embed rows lacking vectors: drain ann_index_pending (retain enqueues
    here; write path never embeds), then a restart-safe vec IS NULL scan in
    chunks with sleep pacing. Returns True if any vector was written."""
    db_path = get_db_path()
    if db_path.startswith("file:"):
        return False  # shared-memory DBs are ephemeral per process; skip
    db = await aiosqlite.connect(db_path)
    try:
        db.row_factory = aiosqlite.Row
        for pragma in HDD_PRAGMAS:
            try:
                await db.execute(pragma)
            except Exception:
                pass
        cur = await db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='ann_index_pending'"
        )
        if not await cur.fetchone():
            return False
        cur = await db.execute("PRAGMA table_info(memories)")
        cols = [r[1] for r in await cur.fetchall()]
        if "vec" not in cols:
            return False
        wrote = False
        # 1) drain the explicit pending queue -- tombstoned rows are skipped
        # (embedding them burns budget for rows no read path can surface) and
        # their queue entries are pruned so ann_index_pending stays bounded;
        # a later restore re-adds them via the backfill scan below.
        del_join = ""
        if "deleted_at" in cols:
            await db.execute(
                "DELETE FROM ann_index_pending WHERE id IN "
                "(SELECT p.id FROM ann_index_pending p JOIN memories m ON m.id = p.id "
                "WHERE m.deleted_at IS NOT NULL)"
            )
            await db.commit()
            del_join = " AND m.deleted_at IS NULL"
        cur = await db.execute(
            "SELECT m.id, m.content FROM ann_index_pending p "
            f"JOIN memories m ON m.id = p.id{del_join} ORDER BY p.created_at"
        )
        pending = await cur.fetchall()
        for start in range(0, len(pending), _BACKFILL_CHUNK):
            chunk = pending[start : start + _BACKFILL_CHUNK]
            vecs = await embed_texts([r["content"] for r in chunk], leg="passage")
            if vecs is None:
                break  # breaker open; retry next cycle
            for r, vec in zip(chunk, vecs):
                await db.execute(
                    "UPDATE memories SET vec = ? WHERE id = ? AND vec IS NULL",
                    (_vec_to_blob(vec), r["id"]),
                )
            ids = [r["id"] for r in chunk]
            ph = ",".join("?" for _ in ids)
            await db.execute(f"DELETE FROM ann_index_pending WHERE id IN ({ph})", ids)
            await db.commit()
            wrote = True
            await _backfill_sleep(BACKFILL_SLEEP_S)
        # 2) restart-safe backfill: anything still missing a vector
        # (superseded AND tombstoned rows are skipped -- embedding them burns
        # the embedder budget for rows no read path can surface).
        sup_col = " AND superseded_by IS NULL" if "superseded_by" in cols else ""
        del_col = " AND deleted_at IS NULL" if "deleted_at" in cols else ""
        while True:
            cur = await db.execute(
                f"SELECT id, content FROM memories WHERE vec IS NULL{sup_col}{del_col} "
                "ORDER BY created_at LIMIT ?",
                (_BACKFILL_CHUNK,),
            )
            rows = await cur.fetchall()
            if not rows:
                break
            vecs = await embed_texts([r["content"] for r in rows], leg="passage")
            if vecs is None:
                break
            for r, vec in zip(rows, vecs):
                await db.execute("UPDATE memories SET vec = ? WHERE id = ?", (_vec_to_blob(vec), r["id"]))
            await db.commit()
            wrote = True
            await _backfill_sleep(BACKFILL_SLEEP_S)
        return wrote
    finally:
        await db.close()


_VACUUM_INTERVAL = 6 * 3600  # Phase 3: 6h vacuum cycle


async def _table_exists(db, name: str) -> bool:
    cur = await db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,))
    return await cur.fetchone() is not None


async def _fts_pair_overlap(db, content: str, target_rowid: int) -> "bool | None":
    """Lexical-overlap test for the contradiction band: True when FTS5/BM25
    finds ANY sanitized token of `content` in the FTS mirror row of
    target_rowid (memories_fts rowids mirror memories rowids via triggers).
    OR semantics on purpose: AND over a full content string would report
    'no overlap' for nearly every pair. Stopwords are filtered first --
    shared function words are not topic overlap (fixture-tuned).
    Tri-state: True = overlap found (do not flag); False = genuinely no
    shared token (flag candidate); None = no evidence (FTS table absent or
    query failed) -- callers MUST suppress on None, so an FTS outage can
    never manufacture suggestions. MATCH spans the FTS mirror's
    content+namespace+tier columns, so a token hitting namespace/tier counts
    as overlap -- suppresses contradictions (safe direction)."""
    if not await _table_exists(db, "memories_fts"):
        return None
    toks = [
        t for t in re.findall(r"[A-Za-z0-9_\-]+", (content or "").lower())
        if t not in _STOPWORDS
    ]
    if not toks:
        # Nothing but stopwords: no topic tokens to overlap on at all.
        return False
    # Cap bounds query size; a shared token past the cap is invisible
    # (biases toward flagging on very long contents; memories are short
    # in practice).
    q = " OR ".join(f'"{t}"' for t in toks[:64])
    try:
        cur = await db.execute(
            "SELECT 1 FROM memories_fts WHERE memories_fts MATCH ? AND rowid = ? LIMIT 1",
            (q, target_rowid),
        )
        return (await cur.fetchone()) is not None
    except Exception:
        return None


async def _dedup_scan(chunk_size: int = 64) -> int:
    """Phase 4 near-dup scan. For each indexed row (newest first), vec0 KNN
    top-k narrows candidates; exact cosine from SQLite BLOBs decides (the KNN
    metric is only for narrowing). Same-namespace + not-superseded pairs at
    or above _MERGE_SIM_THRESHOLD persist an advisory merge_suggestions row
    (INSERT OR IGNORE; old/new canonicalized by created_at). Phase 4 adds the
    contradiction band: pairs with cosine in [_MERGE_SIM_FLOOR, _MERGE_SIM_THRESHOLD)
    and zero FTS lexical overlap persist kind='contradiction' suggestions.
    Suggestions are applied by an explicit merge call or by the cron
    auto-merge worker (ark_memory.merge_apply, kind='dup' rows >= 0.92 only;
    contradictions always stay advisory). Paced chunks with sleeps keep
    recall p95 flat. Returns rows inserted."""
    db_path = get_db_path()
    global _dedup_watermark
    watermark = int(_dedup_watermark)
    db = await aiosqlite.connect(db_path)
    inserted = 0
    try:
        db.row_factory = aiosqlite.Row
        if not await _table_exists(db, "merge_suggestions"):
            return 0
        if not await _ensure_vec_table(db):
            return 0
        cols_cur = await db.execute("PRAGMA table_info(memories)")
        mem_cols = [r[1] for r in await cols_cur.fetchall()]
        sugg_cur = await db.execute("PRAGMA table_info(merge_suggestions)")
        sugg_cols = [r[1] for r in await sugg_cur.fetchall()]
        has_kind = "kind" in sugg_cols
        # Phase 2: tombstoned rows are never merge-scan candidates or targets
        # (guarded: deleted_at arrives with user_version=4, one generation
        # after merge_suggestions/vec0).
        del_col = " AND deleted_at IS NULL" if "deleted_at" in mem_cols else ""
        del_sel = ",deleted_at" if "deleted_at" in mem_cols else ""
        # newest-first: fresh retains are scanned in the first chunk, so a new
        # near-dup is suggested within one cycle even on a big corpus.
        # The boundary is INCLUSIVE (>=): rows sharing the watermark's
        # created_at second are rescanned each cycle -- harmless via
        # INSERT OR IGNORE -- whereas the old strict > comparison pinned the
        # watermark to a shared second and starved the scan forever when a
        # whole burst of retains landed in the same second. Within one call,
        # pagination is by (created_at, rowid) DESC: rowid is unique and
        # monotonic, so the cursor strictly decreases and the loop terminates
        # even with many tied timestamps (>= with a min-advance cursor would
        # re-fetch the oldest chunk forever instead).
        cursor: Optional[tuple] = None
        min_ca = watermark
        while True:
            if cursor is None:
                cur = await db.execute(
                    "SELECT rowid, id, vec, namespace, created_at, content FROM memories "
                    "WHERE vec IS NOT NULL AND superseded_by IS NULL "
                    f"AND created_at >= ?{del_col} "
                    "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                    (watermark, chunk_size),
                )
            else:
                cur = await db.execute(
                    "SELECT rowid, id, vec, namespace, created_at, content FROM memories "
                    "WHERE vec IS NOT NULL AND superseded_by IS NULL "
                    f"AND (created_at < ? OR (created_at = ? AND rowid < ?)){del_col} "
                    "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                    (cursor[0], cursor[0], cursor[1], chunk_size),
                )
            rows = await cur.fetchall()
            if not rows:
                break
            for r in rows:
                vec = _blob_to_vec(r["vec"])
                if len(vec) != _EMBED_DIM:
                    continue
                neighbors = await _ann_search(db, _normalize(vec), _MERGE_SCAN_K)
                for nid in neighbors:
                    if nid == r["id"]:
                        continue
                    cur_n = await db.execute(
                        f"SELECT rowid, vec, namespace, superseded_by, content, created_at{del_sel} FROM memories WHERE id = ?",
                        (nid,),
                    )
                    n = await cur_n.fetchone()
                    if n is None or n["vec"] is None or n["superseded_by"] is not None:
                        continue
                    if del_sel and n["deleted_at"] is not None:
                        continue
                    if n["namespace"] != r["namespace"]:
                        continue
                    sim = _cosine(vec, _blob_to_vec(n["vec"]))
                    if sim < _MERGE_SIM_FLOOR:
                        continue
                    kind = "dup"
                    if sim < _MERGE_SIM_THRESHOLD:
                        # Phase 4 inverted band: high cosine + zero lexical
                        # overlap between the pair is a suspect contradiction;
                        # anything lexical keeps it a plain near-dup non-issue
                        # (below the dup threshold it is not suggested at all).
                        if (
                            len(r["content"] or "") < _CONTRA_MIN_CONTENT
                            or len(n["content"] or "") < _CONTRA_MIN_CONTENT
                        ):
                            continue
                        overlap = await _fts_pair_overlap(db, r["content"], n["rowid"])
                        if overlap is not False:  # True (overlap) or None (no evidence): never flag
                            continue
                        kind = "contradiction"
                    # canonicalize old/new by (created_at, rowid): rowid breaks
                    # same-second ties deterministically (lower rowid = inserted
                    # first = old), independent of scan iteration order.
                    r_key = (r["created_at"], r["rowid"])
                    n_key = (n["created_at"], n["rowid"])
                    old_id, new_id = (r["id"], nid) if r_key <= n_key else (nid, r["id"])
                    if has_kind:
                        cur_i = await db.execute(
                            "INSERT OR IGNORE INTO merge_suggestions(old_id, new_id, namespace, similarity, kind, created_at) "
                            "VALUES (?,?,?,?,?,?)",
                            (old_id, new_id, r["namespace"], sim, kind, now_ts()),
                        )
                    else:
                        cur_i = await db.execute(
                            "INSERT OR IGNORE INTO merge_suggestions(old_id, new_id, namespace, similarity, created_at) "
                            "VALUES (?,?,?,?,?)",
                            (old_id, new_id, r["namespace"], sim, now_ts()),
                        )
                    inserted += cur_i.rowcount or 0
            # commit per chunk: sqlite3 implicit transactions roll back on
            # close without commit, and pacing means a mid-loop failure must
            # not discard the suggestions already found.
            await db.commit()
            # rows are DESC by (created_at, rowid): the chunk's last row is its
            # oldest; the persistent watermark never advances past it, so the
            # next call rescans the boundary second (and anything newer).
            cursor = (rows[-1]["created_at"], rows[-1]["rowid"])
            min_ca = min(min_ca, rows[-1]["created_at"])
            await asyncio.sleep(0.05)
        _dedup_watermark = min_ca
        return inserted
    finally:
        await db.close()


async def _merge_annotation(db, results: list) -> list:
    """Attach at most one pending merge suggestion involving any recalled id
    to a hybrid recall response (first result only). Table-existence guarded;
    only ever called on the hybrid path, so the legacy response shape stays
    clean."""
    if not results:
        return results
    if not await _table_exists(db, "merge_suggestions"):
        return results
    sugg_cur = await db.execute("PRAGMA table_info(merge_suggestions)")
    sugg_cols = [r[1] for r in await sugg_cur.fetchall()]
    kind_sel = ",kind" if "kind" in sugg_cols else ""
    ids = [r["id"] for r in results]
    ph = ",".join("?" for _ in ids)
    cur = await db.execute(
        f"SELECT id, old_id, new_id, namespace, similarity{kind_sel} FROM merge_suggestions "
        f"WHERE status = 'pending' AND (old_id IN ({ph}) OR new_id IN ({ph})) "
        f"ORDER BY similarity DESC LIMIT 1",
        ids + ids,
    )
    s = await cur.fetchone()
    if s is None:
        return results
    results[0] = dict(
        results[0],
        merge_suggestion={
            "suggestion_id": s["id"],
            "old_id": s["old_id"],
            "new_id": s["new_id"],
            "namespace": s["namespace"],
            "similarity": s["similarity"],
            **({"kind": s["kind"]} if kind_sel else {}),
        },
    )
    return results


async def _vacuum_maintenance_loop(interval: float = _VACUUM_INTERVAL) -> None:
    """Phase 3: paced incremental_vacuum(1000) every 6h under CPU quota.

    20 chunks x 50ms sleeps keeps each cycle ~1s of work, so p95 recall
    latency stays flat even while the cycle runs. No-op on auto_vacuum=FULL
    or OFF databases (SQLite ignores the pragma there).
    """
    while True:
        await asyncio.sleep(interval)
        try:
            db = await aiosqlite.connect(get_db_path())
            try:
                for _ in range(20):
                    await db.execute("PRAGMA incremental_vacuum(1000)")
                    await asyncio.sleep(0.05)
            finally:
                await db.close()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logging.warning("vacuum maintenance cycle failed: %s", exc)


async def _ann_maintenance_loop(interval: float = _MAINT_INTERVAL) -> None:
    while True:
        # consume any wake signal before processing so a retain landing
        # mid-cycle triggers an immediate follow-up cycle instead of being
        # swallowed by a clear-after-process race.
        if _maintenance_wake is not None:
            _maintenance_wake.clear()
        try:
            wrote = await _drain_and_backfill()
            db = await aiosqlite.connect(get_db_path())
            try:
                # Resync when fresh vectors were written OR when the index
                # drifted from memories.vec (backfill-only updates, manual
                # fixes). Before the drift check existed, a resync failure
                # left the index empty forever: no new retain -> no wrote ->
                # no resync (caught live 2026-12-07).
                if wrote or await _vec_needs_resync(db):
                    await _sync_vec_table(db)
                if wrote:
                    # Phase 4: scan freshly embedded rows for near-dups right
                    # after the index refresh (advisory suggestions only).
                    await _dedup_scan()
            finally:
                await db.close()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logging.warning("ANN maintenance cycle failed: %s", exc)
        try:
            if _maintenance_wake is not None:
                # wake early on fresh retains; fall back to the interval
                try:
                    await asyncio.wait_for(_maintenance_wake.wait(), timeout=interval)
                except asyncio.TimeoutError:
                    pass
            else:
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            raise


async def get_db():
    db_path = get_db_path()
    global _keepalive
    # ensure shared-mem DB has a keeper connection so it persists across per-request closes
    if db_path == _SHARED_MEM_URI and _keepalive is None:
        _keepalive = await aiosqlite.connect(db_path, uri=True)
        _keepalive.row_factory = aiosqlite.Row
        for pragma in HDD_PRAGMAS:
            try:
                await _keepalive.execute(pragma)
            except Exception:
                pass
        await _keepalive.executescript(SCHEMA)
        await _keepalive.commit()
    db = await aiosqlite.connect(db_path, uri=True) if db_path.startswith("file:") else await aiosqlite.connect(db_path)
    db.row_factory = aiosqlite.Row
    for pragma in HDD_PRAGMAS:
        try:
            await db.execute(pragma)
        except Exception:
            pass
    # SCHEMA is IF NOT EXISTS, safe to run per-request but keep it for :memory: persistence
    await db.executescript(SCHEMA)
    try:
        yield db
    finally:
        await db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):  # type: ignore
    global _keepalive, _maintenance_task, _vacuum_task, _embed_client, _maintenance_wake, _dedup_watermark, _EMBED_GATE_OK
    db_path = get_db_path()
    if not db_path.startswith("file:"):
        # Fresh file DBs need SCHEMA before migrations run (guarded ALTERs
        # require the target table); init_db also lets a truly-empty DB opt
        # into auto_vacuum=FULL (order-safe: pragma before WAL). Shared-memory
        # URIs are ephemeral per process; SCHEMA is applied per-request by
        # get_db, so skip migrations there (plain sqlite3 can't open the URI).
        db = await init_db(db_path)
        await db.close()
        await asyncio.to_thread(apply_schema_migration, db_path)
        # Legacy 'delete'-command FTS triggers (pre-8af95fb) raise "SQL logic
        # error" on every UPDATE/DELETE; IF NOT EXISTS never replaces them, so
        # repair unconditionally on every startup (idempotent, no-op when
        # correct). Caught live 2026-12-07: vec backfill + delete API failed
        # on the server while fresh DBs tested clean.
        repaired = await asyncio.to_thread(repair_legacy_fts_triggers, db_path)
        if repaired:
            logging.warning("repaired legacy FTS triggers: %s", ", ".join(repaired))
        # WP-C: embedding-space version gate -- on mismatch this disables ANN
        # (BM25-only serving) until an operator reindexes; NEVER auto-drops.
        # The gate check itself lives in _embed_gate_check (seeds embed_meta
        # on first boot, flips _EMBED_GATE_OK off on mismatch).
        await _embed_gate_check(db_path)
        # Phase 1 (v4.2): create + resync the sqlite-vec table from existing
        # vectors, then keep it fresh (drain ann_index_pending + backfill every
        # 15 min; resync on drift).
        try:
            db = await aiosqlite.connect(db_path)
            try:
                await _sync_vec_table(db)
            finally:
                await db.close()
        except Exception as exc:
            logging.warning("sqlite-vec bootstrap failed: %s", exc)
        _maintenance_wake = asyncio.Event()
        _dedup_watermark = 0.0
        _maintenance_task = asyncio.create_task(_ann_maintenance_loop())
        _vacuum_task = asyncio.create_task(_vacuum_maintenance_loop())
    # mcp 2.x: streamable_http_app() starts its session-manager task group
    # inside the mounted Starlette app's OWN lifespan; FastAPI app.mount()
    # never runs mounted-app lifespans, so every POST /mcp/ would 500 with
    # "Task group is not initialized. Make sure to use run()." Enter those
    # lifespans here explicitly (found live 2026-12-11: /mcp 500 on server).
    _mcp_stack = AsyncExitStack()
    for _mcp_app in (globals().get("_mcp_http"), globals().get("_mcp_sse2")):
        if _mcp_app is None:
            continue
        try:
            await _mcp_stack.enter_async_context(_mcp_app.router.lifespan_context(_mcp_app))
        except Exception as exc:
            logging.warning("mcp app lifespan entry failed: %s", exc)
    try:
        yield
    finally:
        await _mcp_stack.aclose()
    for task_attr in ("_maintenance_task", "_vacuum_task"):
        task = globals()[task_attr]
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            globals()[task_attr] = None
    _maintenance_wake = None
    if _embed_client is not None:
        try:
            await _embed_client.aclose()
        except Exception:
            pass
        _embed_client = None
    if _keepalive is not None:
        try:
            await _keepalive.close()
        except Exception:
            pass
        _keepalive = None


def require_api_key(authorization: Optional[str] = Header(default=None), x_api_key: Optional[str] = Header(default=None)):
    expected = os.getenv("ARK_API_KEY")
    if not expected:
        return  # open in dev
    provided = x_api_key or (authorization.removeprefix("Bearer ").strip() if authorization else None)
    if provided != expected:
        raise HTTPException(status_code=401, detail="invalid api key")


app = FastAPI(title="Ark Memory Widget", version="0.1.115", lifespan=lifespan)

# mount UI static if built
_DIST = Path(__file__).parent.parent / "ui" / "dist"
if _DIST.exists():
    app.mount("/ui", StaticFiles(directory=str(_DIST), html=True), name="ui")

def _mcp_transport_security():
    """mcp>=2.1 auto-enables DNS-rebinding protection when streamable_http_app()
    gets its default host=127.0.0.1, allowing ONLY localhost Host headers -- so
    real LAN clients (Host: <server-ip>:8765) got 421 "Invalid Host header"
    (caught live 2026-12-11 after the task-group fix deployed). Allow the
    machine's own addresses + localhost; extend via ARK_MCP_ALLOWED_HOSTS
    (comma-separated, e.g. a Caddy domain: memory.example.org:*)."""
    from mcp.server.transport_security import TransportSecuritySettings

    hosts: list[str] = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    try:
        import socket

        for info in socket.getaddrinfo(socket.gethostname(), None):
            ip = info[4][0]
            hosts.append(f"[{ip}]:*" if ":" in ip else f"{ip}:*")
        # Default-route source IP via UDP connect (sends no packet): covers
        # servers whose hostname maps to 127.0.1.1 in /etc/hosts, so the LAN
        # address never shows up in getaddrinfo (caught live 2026-12-11:
        # first Host-allow fix still 421'd on the server's real IP).
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            hosts.append(f"{s.getsockname()[0]}:*")
        finally:
            s.close()
    except OSError:
        pass
    hosts += [h.strip() for h in os.getenv("ARK_MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    origins: list[str] = []
    for h in hosts:
        base = h.rsplit(":", 1)[0]
        origins += [f"http://{base}:*", f"http://{base}"]
    seen: set[str] = set()
    hosts = [h for h in hosts if not (h in seen or seen.add(h))]
    origins = [o for o in origins if not (o in seen or seen.add(o))]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )


# mount MCP Streamable HTTP + SSE at /mcp for any agent (mixture: REST at /api + MCP at /mcp share same DB)
# Use / as internal path when mounted at /mcp so POST http://host/mcp hits the MCP server
try:
    from .mcp import get_mcp_server

    _mcp_server = get_mcp_server()
    # Streamable HTTP is the new standard; SSE is legacy but opencode still tries SSE first
    try:
        _mcp_http = _mcp_server.streamable_http_app(
            streamable_http_path="/",
            transport_security=_mcp_transport_security(),
        )
        app.mount("/mcp", _mcp_http)
    except Exception:
        # fallback to SSE app if streamable not available
        _mcp_sse = _mcp_server.sse_app()
        app.mount("/mcp", _mcp_sse)
    # also mount SSE explicitly for older clients that GET /mcp with SSE
    try:
        _mcp_sse2 = _mcp_server.sse_app()
        app.mount("/sse", _mcp_sse2)
    except Exception:
        pass
except Exception:
    pass  # MCP optional, REST still works (mcp not installed in minimal env)


@app.get("/healthz")
async def healthz():
    return {"status": "ok", "version": "0.1.115"}


@app.get("/hook.py")
async def get_hook():
    """Single-file replicable hook - stdlib only, any agent can curl this."""
    from fastapi.responses import FileResponse

    p = Path(__file__).parent / "hook.py"
    return FileResponse(str(p), media_type="text/x-python", filename="hook.py")


@app.get("/install.sh")
async def get_install_sh():
    from fastapi.responses import FileResponse

    p = Path(__file__).parent.parent / "scripts" / "install-skill.sh"
    if p.exists():
        return FileResponse(str(p), media_type="text/x-sh", filename="install.sh")
    # fallback to install-hook
    p2 = Path(__file__).parent.parent / "scripts" / "install-hook.sh"
    if p2.exists():
        return FileResponse(str(p2), media_type="text/x-sh", filename="install.sh")
    raise HTTPException(status_code=404, detail="install.sh not found")


@app.get("/install.ps1")
async def get_install_ps1():
    from fastapi.responses import FileResponse

    p = Path(__file__).parent.parent / "scripts" / "install-skill.ps1"
    if p.exists():
        return FileResponse(str(p), media_type="text/plain", filename="install.ps1")
    raise HTTPException(status_code=404, detail="install.ps1 not found")


@app.get("/install.py")
async def get_install_py():
    from fastapi.responses import FileResponse

    p = Path(__file__).parent.parent / "scripts" / "install.py"
    if p.exists():
        return FileResponse(str(p), media_type="text/x-python", filename="install.py")
    raise HTTPException(status_code=404, detail="install.py not found")


@app.get("/skill.md")
async def get_skill():
    """Installable skill for any agent framework."""
    from fastapi.responses import FileResponse

    # try repo .agents/skills first, else ark_memory
    for cand in [Path(__file__).parent.parent / ".agents" / "skills" / "ark-memory" / "SKILL.md", Path(__file__).parent.parent / "AGENTS.md"]:
        if cand.exists():
            return FileResponse(str(cand), media_type="text/markdown", filename="SKILL.md")
    raise HTTPException(status_code=404, detail="skill not found")


async def _retain_one(db: aiosqlite.Connection, req: RetainRequest) -> tuple:
    """Phase 3: retain pipeline core, shared by /api/retain and
    /api/retain_batch so batch items run the exact same scrim / tier-policy /
    dedup / entity / pending-queue logic as singles.

    Returns (status_code, result) and does NOT commit or wake maintenance --
    the caller owns both (single endpoint: commit + wake immediately; batch:
    ONE commit for the whole batch, wake once). Expected per-item outcomes:
    never_persist -> 422, exact duplicate -> 200, fresh insert -> 201.
    Unexpected DB errors propagate to the caller."""
    # Phase 1 step 3: never_persist marker. Client declares the memory is
    # ephemeral and must never hit durable storage. Server honors it with an
    # explicit 422. Shipped client contract (hook.py): a SINGLE retain's 422
    # is permanent -- never spooled, never retried ('rejected'); a BATCH-wide
    # 422 (FastAPI whole-body validation, not this per-item refusal) makes the
    # hook fall back to per-item singles, so per-item 422 -> drop is terminal
    # for the row by design on every path.
    # NOTE: client-side surfaces (~/.ark/spool.jsonl, harness session logs)
    # are outside server control and documented as such in the admin guide.
    if isinstance(req.metadata, dict) and req.metadata.get("never_persist") is True:
        return 422, {
            "status": "rejected",
            "detail": "never_persist=true: memory refused; nothing stored. "
                      "Client must drop it locally (it is not queued, spooled, or retried server-side).",
        }

    # Logic to determine tier based on content and importance
    importance = req.importance
    kind = req.kind

    # Phase 1 step 2+4: secret-scrim pass BEFORE the dedup hash, so dedup
    # operates on the stored (scrirmed) text. Rejection is banned (D3:
    # spool poison-loop); matches become greppable [REDACTED:<TYPE>] tokens.
    # Paths are deliberately NOT scrimmed at ingest (plan decision).
    content, redacted_types = scrim_content(req.content)
    redacted = bool(redacted_types)
    if redacted:
        logging.info("retain: scrimed secrets %s namespace=%s", ",".join(redacted_types), req.namespace)

    # Remediation Phase 2: frequency is LIVE. A fresh row starts at 1 (first
    # occurrence); the write-time near-dupe probe below increments an existing
    # row's frequency on every sim >= dedup_near_threshold re-retain, so
    # identify_content_type's learned branch (importance>0.8 AND frequency>=3)
    # is reachable in normal operation.
    frequency = 1

    # F3/D5 (Option C): hybrid tier policy.
    # - explicit client tier "working"/"episodic": honored (working tier is
    #   reachable again -- TTL scratch memories depend on it);
    # - client tier "core"/"procedural": server-gated via `kind` only
    #   (identify_content_type maps kind core/procedural through);
    # - client tier "learned": promotion-only, never settable at retain.
    # Ignored values are logged, and the actually-stored tier is returned in
    # the response (additive field; legacy shape preserved).
    client_tier = req.tier
    # WP1: capture what the client asked for BEFORE gating/adjustment, so the
    # responses can surface tier_visibility additively (requested_tier /
    # tier_adjusted) without changing storage or gating behavior.
    tier_requested = client_tier.value if client_tier is not None else None
    if client_tier is not None and client_tier.value in ("core", "procedural", "learned"):
        logging.info(
            "retain: ignoring client tier=%s (server-gated; use kind=core/procedural, "
            "learned is promotion-only) namespace=%s agent=%s",
            client_tier.value, req.namespace, req.agent,
        )
        client_tier = None
    if client_tier is not None:
        target_tier = client_tier.value
    else:
        target_tier = identify_content_type(importance, kind, frequency)
    
    mid = new_id()
    ts = now_ts()
    meta = json.dumps(req.metadata) if req.metadata else None

    # Phase 0 item 7 + Phase 4: server-side exact-dedup hash (NFC + casefold +
    # whitespace). An exact duplicate within the same namespace (not superseded)
    # returns 200 with the existing id without inserting; everything else
    # inserts and returns 201. The hash_sha256 column exists after the
    # user_version=3 migration (applied at server startup); guarded so
    # pre-migration DBs and tests on raw SCHEMA still accept writes.
    h = content_hash(content)
    cols = "id,tier,namespace,agent,kind,content,metadata_json,importance,created_at,updated_at,ttl_seconds"
    vals: list = [mid, target_tier, req.namespace, req.agent, kind, content, meta, importance, ts, ts, req.ttl_seconds]
    cur_cols = await db.execute("PRAGMA table_info(memories)")
    mem_cols = [r[1] for r in await cur_cols.fetchall()]
    if "hash_sha256" in mem_cols:
        cols += ",hash_sha256"
        vals.append(h)
        sup_col = " AND superseded_by IS NULL" if "superseded_by" in mem_cols else ""
        # Phase 2: tombstoned rows must not block a re-retain of the same
        # content -- restoring the old row and inserting a fresh one are both
        # legitimate, and the fresh insert wins by hash only among LIVE rows.
        del_col = " AND deleted_at IS NULL" if "deleted_at" in mem_cols else ""
        cur_d = await db.execute(
            f"SELECT id, tier FROM memories WHERE hash_sha256 = ? AND namespace = ?{sup_col}{del_col} LIMIT 1",
            (h, req.namespace),
        )
        dup = await cur_d.fetchone()
        if dup is not None:
            # additive "tier"/"redacted": stored tier of the existing row and
            # whether THIS request carried scrimmable secrets. WP1: also
            # additive requested_tier/tier_adjusted vs the existing row's tier.
            return 200, {
                "status": "duplicate", "id": dup["id"], "duplicate": True,
                "tier": dup["tier"], "redacted": redacted,
                "requested_tier": tier_requested,
                "tier_adjusted": bool(tier_requested and tier_requested != dup["tier"]),
            }
    # Remediation Phase 2: write-time near-dupe probe (exact sha256 dedup
    # above fires FIRST, so identical content keeps the legacy response with
    # no "near" key). Embeds the scrirmed content via the passage leg;
    # degrade-open on every failure -- embed error, breaker open, gate closed,
    # no vec table: the probe is skipped and the insert proceeds as before.
    # Never reject-on-embed-error.
    near_hit = None
    if _EMBED_GATE_OK and content:
        try:
            qvecs = await embed_texts([content], leg="passage")
        except Exception:
            qvecs = None
        if qvecs:
            near_hit = await _near_dup_match(db, qvecs[0], req.namespace)
    if near_hit is not None and near_hit[2] >= _DEDUP_NEAR:
        old_id, old_tier, sim = near_hit
        logging.info(
            "retain: near-dupe sim=%.4f -> folding into %s namespace=%s",
            sim, old_id, req.namespace,
        )
        await db.execute(
            "UPDATE memories SET frequency = frequency + 1, updated_at = ?, "
            "importance = MAX(importance, ?) WHERE id = ?",
            (now_ts(), importance, old_id),
        )
        return 200, {
            "status": "duplicate", "id": old_id, "duplicate": True, "near": True,
            "tier": old_tier, "redacted": redacted,
            "requested_tier": tier_requested,
            "tier_adjusted": bool(tier_requested and tier_requested != old_tier),
        }
    # Phase 2 provenance-lite: client-declared harness label, verbatim.
    if "harness" in mem_cols and req.harness is not None:
        cols += ",harness"
        vals.append(req.harness)
    placeholders = ",".join("?" for _ in vals)
    await db.execute(f"INSERT INTO memories({cols}) VALUES ({placeholders})", vals)
    # naive entity extraction for v1: hashtags and @mentions (scrirmed text)
    entities = []
    for m in re.findall(r"@(\w+)", content):
        eid = f"{req.namespace}:{m.lower()}"
        entities.append((eid, m, "mention", req.namespace, mid))
    # insert entities ignore
    for eid, label, typ, ns, mem_id in entities:
        await db.execute("INSERT OR IGNORE INTO entities(id,label,type,namespace,memory_id) VALUES (?,?,?,?,?)", (eid, label, typ, ns, mem_id))
    # Phase 1: queue the new row for async embedding; the write path never blocks
    # on the embedder. Drain happens in the ANN maintenance loop.
    cur_t = await db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='ann_index_pending'")
    if await cur_t.fetchone():
        await db.execute("INSERT OR IGNORE INTO ann_index_pending(id, created_at) VALUES (?,?)", (mid, ts))
    # Remediation Phase 2: advisory link band (dedup_link_threshold <= sim <
    # dedup_near_threshold). The fresh row inserted above stands; one advisory
    # merge_suggestion records the pair for the nightly auto-merge worker to
    # judge (merge_apply applies kind='dup' at >= auto_merge_min_sim only).
    # Guarded + degrade-open: a suggestion-write failure never fails the retain.
    if near_hit is not None and near_hit[2] < _DEDUP_NEAR:
        try:
            if await _table_exists(db, "merge_suggestions"):
                cur_s = await db.execute("PRAGMA table_info(merge_suggestions)")
                sugg_cols = [r[1] for r in await cur_s.fetchall()]
                if "kind" in sugg_cols:
                    await db.execute(
                        "INSERT OR IGNORE INTO merge_suggestions"
                        "(old_id, new_id, namespace, similarity, kind, created_at) "
                        "VALUES (?, ?, ?, ?, 'dup', ?)",
                        (near_hit[0], mid, req.namespace, near_hit[2], ts),
                    )
                else:
                    await db.execute(
                        "INSERT OR IGNORE INTO merge_suggestions"
                        "(old_id, new_id, namespace, similarity, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (near_hit[0], mid, req.namespace, near_hit[2], ts),
                    )
        except Exception:
            logging.warning("near-dupe suggestion write failed; fresh insert stands")
    # additive "tier"/"redacted": stored tier and whether secrets were scrirmed
    # (legacy {id, duplicate} shape preserved by the single endpoint below).
    # WP1: additive requested_tier/tier_adjusted -- lets a client tell whether
    # its requested tier was honored or server-adjusted (gate/policy/absent).
    return 201, {
        "status": "created", "id": mid, "duplicate": False,
        "tier": target_tier, "redacted": redacted,
        "requested_tier": tier_requested,
        "tier_adjusted": bool(tier_requested and tier_requested != target_tier),
    }


@app.post("/api/retain", dependencies=[Depends(require_api_key)])
async def retain(req: RetainRequest, db: aiosqlite.Connection = Depends(get_db)):  # type: ignore
    status, res = await _retain_one(db, req)
    await db.commit()
    # Phase 4: wake the maintenance loop so the new row gets embedded and the
    # dedup scan runs well inside the 60s suggestion budget (never blocks the
    # write path -- fire-and-forget event set).
    if _maintenance_wake is not None:
        _maintenance_wake.set()
    if status == 422:
        # legacy HTTPException shape: {"detail": ...}
        return JSONResponse(status_code=422, content={"detail": res["detail"]})
    # legacy {id, duplicate, tier, redacted} shape preserved exactly; the
    # batch-only "status" key is stripped here.
    return JSONResponse(status_code=status, content={k: v for k, v in res.items() if k != "status"})


@app.post("/api/retain_batch", dependencies=[Depends(require_api_key)])
async def retain_batch(req: RetainBatchRequest, db: aiosqlite.Connection = Depends(get_db)):  # type: ignore
    """Phase 3 (Branch A, gate PASS 2026-12-07): serves the hook spool flush
    as ONE request. Contract: every item runs the identical _retain_one
    pipeline as a single retain; the whole batch commits once (durable
    together, nothing partial survives a crash mid-batch); a poison item
    (never_persist or unexpected error) is reported per-item and never fails
    the rest of the batch. 201 means the batch committed -- the per-item
    "status" (created|duplicate|rejected|error) is the source of truth."""
    results = []
    for i, item in enumerate(req.items):
        try:
            _status, res = await _retain_one(db, item)
            results.append({"index": i, **res})
        except Exception as exc:
            logging.exception("retain_batch: item %d failed", i)
            results.append({"index": i, "status": "error", "error": str(exc)})
    await db.commit()
    if _maintenance_wake is not None:
        _maintenance_wake.set()
    return JSONResponse(status_code=201, content={"results": results})


# --- Phase 4: session-end digest auto-capture (plan 4.1/4.2) ---

# Transcript budget applied BEFORE prompting: keep the TAIL (most recent
# content is where decisions land). The models.py body cap (200k) keeps
# oversized client payloads a 422 instead.
TRANSCRIPT_BUDGET_CHARS = 24000
_DIGEST_MAX_TOKENS = 1024

# Plan 4.2 defaults. Guarded loader below mirrors the established convention
# (consolidate.load_consolidate_config / merge_apply.load_min_sim): missing
# file / bad JSON / corrupt value -> defaults, validated per key.
DEFAULT_DIGEST_MAX_CLAIMS = 5
DEFAULT_DIGEST_TTL_DAYS = 7
_HEURISTICS_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "heuristics_config.json"
)

_DIGEST_SYSTEM_PROMPT = (
    "You are the session-digest extractor for a memory store. From the "
    "transcript, extract ONLY salient claims of these types: decision, "
    "correction, preference, root-cause, path-url. Ignore chit-chat, "
    "pleasantries, and narration. Reply with ONLY a JSON array -- no prose, "
    'no markdown fences -- shaped [{"claim_type": "<type>", "text": "<claim>"}]. '
    "If nothing is salient, reply with []."
)


def _load_session_capture_config() -> dict:
    """``session_capture`` section of heuristics_config.json; any failure -> defaults.

    Guarded per key like consolidate.load_consolidate_config: a partial or
    corrupt section still yields usable values (max_claims >= 1, ttl_days >= 0;
    anything outside those ranges is corrupt config, not intent).
    """
    cfg = {"max_claims": DEFAULT_DIGEST_MAX_CLAIMS, "ttl_days": DEFAULT_DIGEST_TTL_DAYS}
    try:
        with open(_HEURISTICS_PATH, encoding="utf-8") as f:
            raw = json.load(f).get("session_capture")
    except (OSError, ValueError, TypeError, AttributeError):
        # missing file / bad JSON / non-dict config -> defaults
        return cfg
    if not isinstance(raw, dict):
        return cfg
    try:
        claims = int(raw.get("max_claims", DEFAULT_DIGEST_MAX_CLAIMS))
        if claims >= 1:
            cfg["max_claims"] = claims
    except (TypeError, ValueError):
        pass
    try:
        days = int(raw.get("ttl_days", DEFAULT_DIGEST_TTL_DAYS))
        if days >= 0:
            cfg["ttl_days"] = days
    except (TypeError, ValueError):
        pass
    return cfg


def _parse_digest_claims(raw: str) -> Optional[list]:
    """Parse the LLM digest reply into [{"claim_type", "text"}]; None on ANY failure.

    Unparseable JSON, a non-list top level, or any malformed entry -> None:
    unparseable output means capture NOTHING (plan line 134 -- never
    partial-guess). Code fences (```json ... ```) are stripped if present.
    """
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].lstrip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        data = json.loads(text)
    except ValueError:
        logging.warning("digest: LLM reply unparseable; capturing nothing")
        return None
    if not isinstance(data, list):
        logging.warning("digest: reply is %s, not a list; capturing nothing", type(data).__name__)
        return None
    claims = []
    for item in data:
        if not isinstance(item, dict):
            logging.warning("digest: non-object claim entry; capturing nothing")
            return None
        ctype, ctext = item.get("claim_type"), item.get("text")
        if (
            not isinstance(ctype, str)
            or not isinstance(ctext, str)
            or not ctype.strip()
            or not ctext.strip()
        ):
            logging.warning("digest: malformed claim entry; capturing nothing")
            return None
        claims.append({"claim_type": ctype.strip(), "text": ctext.strip()})
    return claims


@app.post("/api/digest", dependencies=[Depends(require_api_key)])
async def digest(req: DigestRequest, db: aiosqlite.Connection = Depends(get_db)):  # type: ignore
    """Phase 4 (plan 4.1): session-end digest auto-capture.

    Truncates the transcript to TRANSCRIPT_BUDGET_CHARS (keeping the TAIL),
    extracts salient claims through the Phase 3 LLM choke point
    (ark_memory.llm_client.complete), and retains up to session_capture
    max_claims of them as working-tier memories with a ttl_days TTL.
    Degraded mode is structural: LLM down -> capture NOTHING with
    {"captured": 0, "reason": "llm_unavailable"}; unparseable reply ->
    capture NOTHING. No regex salience fallback exists by design (locked
    decision, plan line 134: degraded capture means "no capture").
    """
    cfg = _load_session_capture_config()
    transcript = req.transcript
    if len(transcript) > TRANSCRIPT_BUDGET_CHARS:
        transcript = transcript[-TRANSCRIPT_BUDGET_CHARS:]

    messages = [
        {"role": "system", "content": _DIGEST_SYSTEM_PROMPT},
        {"role": "user", "content": transcript},
    ]
    try:
        raw = llm_client.complete(messages, max_tokens=_DIGEST_MAX_TOKENS)
    except Exception:
        # llm_client.complete never raises by contract; degrade-open anyway.
        logging.exception("digest: LLM call raised; treating as unavailable")
        raw = None
    if raw is None:
        return {"captured": 0, "reason": "llm_unavailable"}

    claims = _parse_digest_claims(raw)
    if not claims:
        # [] (nothing salient) or unparseable: retain nothing, no reason key.
        return {"captured": 0}

    digest_id = uuid.uuid4().hex
    max_claims = cfg["max_claims"]
    captured = 0
    for claim in claims[:max_claims]:
        try:
            status, _res = await _retain_one(
                db,
                RetainRequest(
                    tier=Tier.working,
                    namespace=req.namespace,
                    content=claim["text"],
                    kind="digest-claim",
                    agent=req.agent,
                    ttl_seconds=cfg["ttl_days"] * 86400,
                    harness=req.harness,
                    metadata={"claim_type": claim["claim_type"], "source_episode_id": digest_id},
                ),
            )
        except Exception:
            # degrade-open: a poison claim (e.g. over-length text) is skipped
            # and the rest still commit -- same philosophy as retain_batch.
            logging.exception("digest: claim retain failed; skipping")
            continue
        if status in (200, 201):
            # 201 = fresh insert; 200 = exact/near duplicate fold -- the row
            # exists either way, so both count as captured.
            captured += 1
    await db.commit()
    if _maintenance_wake is not None:
        _maintenance_wake.set()
    return {"captured": captured, "digest_id": digest_id}


@app.get("/api/recall", dependencies=[Depends(require_api_key)])
async def recall(
    q: str = Query(min_length=1, max_length=500),
    namespace: Optional[str] = None,
    tier: Optional[Tier] = None,
    limit: int = Query(default=20, ge=1, le=100),
    alpha: float = Query(default=0.5, ge=0.0, le=1.0),
    min_sim: float = Query(default=0.3, ge=0.0, le=1.0),
    db: aiosqlite.Connection = Depends(get_db),  # type: ignore
):
    fts_q = sanitize_fts_query(q)
    if not fts_q:
        return {"results": [], "low_confidence": False}
    cur_cols = await db.execute("PRAGMA table_info(memories)")
    mem_cols = [r[1] for r in await cur_cols.fetchall()]
    hybrid_ready = "vec" in mem_cols
    # BM25 ranking via FTS5 rank column
    # Use rowid join for performance
    sql = """
    SELECT m.id, m.tier, m.namespace, m.agent, m.kind, m.content, m.metadata_json, m.importance, m.created_at, m.updated_at, rank
    FROM memories_fts
    JOIN memories m ON m.rowid = memories_fts.rowid
    WHERE memories_fts MATCH ?
    """
    params: list = [fts_q]
    if namespace:
        sql += " AND m.namespace = ?"
        params.append(namespace)
    if tier:
        sql += " AND m.tier = ?"
        params.append(tier.value)
    # Phase 1: superseded rows never surface (column exists post-migration)
    if hybrid_ready and "superseded_by" in mem_cols:
        sql += " AND m.superseded_by IS NULL"
    # Phase 2: tombstoned rows never surface -- ALL read paths filter this
    # (recall BM25 + ANN candidates, boot, graph/ego, export). Column is
    # guarded: raw-SCHEMA test DBs predate user_version=4.
    if "deleted_at" in mem_cols:
        sql += " AND m.deleted_at IS NULL"
    # TTL expiry: hide expired working mems (created_at + ttl < now)
    sql += " AND (m.ttl_seconds IS NULL OR m.created_at + m.ttl_seconds > ?)"
    params.append(now_ts())
    if hybrid_ready:
        # Phase 2: importance feedback shifts rank on migrated DBs. FTS5 rank is
        # negative (more negative = better), so multiplying by a boost factor
        # strengthens high-importance matches. Legacy path keeps exact ordering.
        sql += " ORDER BY rank * (1 + 2 * COALESCE(m.importance, 0.5)) LIMIT ?"
    else:
        sql += " ORDER BY rank LIMIT ?"
    params.append(limit)
    cur = await db.execute(sql, params)
    rows = await cur.fetchall()
    # Pre-merge FTS-only list: every row here matched BM25, source="fts".
    results = [_recall_result(r, r["rank"], source="fts") for r in rows]
    if not hybrid_ready:
        # Pre-migration DB (tests, raw SCHEMA): exact legacy BM25 shape.
        await _log_recall_hits(db, results, mem_cols)
        return {"results": results, "low_confidence": False}
    # Phase 1 hybrid: needs at least one embedded row; otherwise BM25-only
    # until the backfill worker catches up (not a degraded condition).
    cur = await db.execute("SELECT 1 FROM memories WHERE vec IS NOT NULL LIMIT 1")
    if not await cur.fetchone():
        await _log_recall_hits(db, results, mem_cols)
        return {"results": results, "low_confidence": False}
    # Reviewer note (merge-with-fixes #2): cross-space protection is at
    # boot-gate granularity (embed_meta identity mismatch disables ANN DB-wide),
    # NOT per-record. A query vector is trusted to match stored vec blobs
    # whenever the gate is open; manual DB surgery or a partial migration
    # outside the gate flow could mix spaces. Remedy is the operator reindex
    # (scripts/reindex_vectors.py), not a runtime per-row check (deferred).
    vecs = await embed_texts([q])
    if vecs is None:
        # Embedder down / breaker open: BM25-only with explicit degraded flag.
        # Both flags coexist on purpose: degraded=true says the vector leg is
        # unreachable; low_confidence=false because the BM25 rows here remain
        # authoritative (Finding 2).
        await _log_recall_hits(db, results, mem_cols)
        return {"results": results, "low_confidence": False, "degraded": True}
    qvec = _normalize(vecs[0])
    # Candidate narrowing: sqlite-vec top-200, then exact rerank from SQLite BLOBs.
    cand_ids = await _ann_search(db, qvec, _ANN_TOP_K)
    merged: dict = {}
    for r in rows:
        merged[r["id"]] = {"row": r, "bm25": r["rank"], "sim": None}
    if cand_ids:
        ph = ",".join("?" for _ in cand_ids)
        # Belt-and-braces supersession + tombstone filter on the ANN candidate
        # path: the merge/delete endpoints also drop the row's vec entry
        # immediately, but a stale vec0 row must never surface a superseded
        # or tombstoned memory (plan Phase 2 step 3).
        sup_filter = " AND m.superseded_by IS NULL" if "superseded_by" in mem_cols else ""
        del_filter = " AND m.deleted_at IS NULL" if "deleted_at" in mem_cols else ""
        cur = await db.execute(
            f"SELECT m.id, m.tier, m.namespace, m.agent, m.kind, m.content, m.metadata_json, "
            f"m.importance, m.created_at, m.updated_at, m.vec, m.ttl_seconds "
            f"FROM memories m WHERE m.id IN ({ph}){sup_filter}{del_filter}",
            cand_ids,
        )
        now = now_ts()
        for r in await cur.fetchall():
            if r["vec"] is None:
                continue
            if namespace and r["namespace"] != namespace:
                continue
            if tier and r["tier"] != tier.value:
                continue
            if r["ttl_seconds"] is not None and r["created_at"] + r["ttl_seconds"] <= now:
                continue
            sim = _cosine(qvec, _blob_to_vec(r["vec"]))
            if sim < min_sim:
                continue
            entry = merged.get(r["id"])
            if entry is None:
                merged[r["id"]] = {"row": r, "bm25": None, "sim": sim}
            else:
                entry["sim"] = sim
    # D2 NOTE [UNVERIFIED]: alpha=0.5 / min_sim=0.3 + MERGE 0.97/0.85/SCAN_K4 fixture-tuned old space — re-derive on nomic before trusting merge_suggestions; NO code change v1.
    # Min-max normalization over the merged candidate set, then weighted
    # fusion with importance boost: (alpha*vec + (1-alpha)*bm25) * (1 + 2*imp),
    # then WP-G recency decay and tier multiplier (see fusion loop below).
    bm25_vals = [-e["bm25"] for e in merged.values() if e["bm25"] is not None]
    bmin, bmax = (min(bm25_vals), max(bm25_vals)) if bm25_vals else (0.0, 0.0)
    sim_vals = [e["sim"] for e in merged.values() if e["sim"] is not None]
    smin, smax = (min(sim_vals), max(sim_vals)) if sim_vals else (0.0, 0.0)

    def _norm01(x, lo, hi):
        if hi <= lo:
            return 1.0
        return (x - lo) / (hi - lo)

    now = now_ts()
    fused = []
    for e in merged.values():
        b = _norm01(-e["bm25"], bmin, bmax) if e["bm25"] is not None else 0.0
        v = _norm01(e["sim"], smin, smax) if e["sim"] is not None else 0.0
        imp = e["row"]["importance"] or 0.0
        score = (alpha * v + (1 - alpha) * b) * (1 + 2 * imp)
        # WP-G: recency decay -- same decay curve as boot's _score and
        # nightly_maintenance (scripts/nightly_maintenance.py:101); note the
        # importance NULL-fallback differs (0.0 here vs 0.5 in boot/nightly)
        # -- pre-existing divergence, unification pending separate ruling.
        # Hybrid fusion path only; the FTS-only early returns above keep
        # legacy behavior.
        age_days = max(0.0, (now - e["row"]["created_at"]) / 86400.0)
        score *= _DECAY_RATE ** (age_days / 30.0)
        # WP-G: tier prior -- durable knowledge (core/procedural) outranks
        # episodic at equal relevance; unknown tier falls back to 1.0.
        score *= _TIER_MULTIPLIERS.get(e["row"]["tier"], 1.0)
        # Finding 2 (recall honesty): membership legs live on the merged entry
        # ("bm25"/"sim"); derive per-row source provenance at triple-build time.
        if e["bm25"] is not None and e["sim"] is not None:
            source = "fts+vector"
        elif e["bm25"] is not None:
            source = "fts"
        else:
            source = "vector"
        fused.append((score, e["row"], source))
    fused.sort(key=lambda t: t[0], reverse=True)
    results = [_recall_result(r, score, source) for score, r, source in fused[:limit]]
    # Phase 4: annotate at most one pending merge suggestion (hybrid path only;
    # the legacy raw-SCHEMA response shape stays clean).
    results = await _merge_annotation(db, results)
    # Finding 2: honest low-confidence flag -- true iff every returned row came
    # from the ANN leg alone (no BM25 membership). Covers the FTS-matched-zero
    # case and the limit-truncation hole (only returned rows are judged).
    low_confidence = bool(results) and all(r.get("source") == "vector" for r in results)
    await _log_recall_hits(db, results, mem_cols)
    return {"results": results, "low_confidence": low_confidence}


@app.get("/api/boot", dependencies=[Depends(require_api_key)])
async def boot(
    namespace: Optional[str] = None,
    tier: Optional[Tier] = None,
    limit: int = Query(default=10, ge=1, le=100),
    db: aiosqlite.Connection = Depends(get_db),  # type: ignore
):
    """Session-start bootstrap: top memories by importance * recency decay.

    No embedding, no FTS - pure SQL + in-process sort, sub-100ms on an empty
    DB. Namespace-scoped, tier/TTL filtered, superseded rows excluded.
    """
    cols_cur = await db.execute("PRAGMA table_info(memories)")
    cols = [r[1] for r in await cols_cur.fetchall()]
    now = now_ts()
    sql = (
        "SELECT m.id, m.tier, m.namespace, m.agent, m.kind, m.content, m.metadata_json, "
        "m.importance, m.created_at, m.updated_at FROM memories m WHERE 1=1"
    )
    params: list = []
    if namespace:
        sql += " AND m.namespace = ?"
        params.append(namespace)
    if tier:
        sql += " AND m.tier = ?"
        params.append(tier.value)
    sql += " AND (m.ttl_seconds IS NULL OR m.created_at + m.ttl_seconds > ?)"
    params.append(now)
    if "superseded_by" in cols:
        sql += " AND m.superseded_by IS NULL"
    # Phase 2: tombstoned rows are excluded from session bootstrap.
    if "deleted_at" in cols:
        sql += " AND m.deleted_at IS NULL"
    cur = await db.execute(sql, params)
    rows = await cur.fetchall()

    def _score(r) -> float:
        imp = r["importance"] if r["importance"] is not None else 0.5
        age_days = max(0.0, (now - r["created_at"]) / 86400.0)
        # Phase 4: effective_importance = importance * decay_rate^(age_days/30)
        # (decay_rate wired from heuristics_config.json; same 30-day horizon
        # as the old exp(-age/30) curve, config-driven instead of hardcoded).
        return imp * _DECAY_RATE ** (age_days / 30.0)

    rows = sorted(rows, key=_score, reverse=True)[:limit]
    await _log_recall_hits(db, rows, cols)
    return {"results": [_recall_result(r, _score(r)) for r in rows]}


@app.post("/api/feedback", dependencies=[Depends(require_api_key)])
async def feedback(
    req: FeedbackRequest,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),  # type: ignore
):
    """Thumbs up/down: importance = clamp(importance + 0.05*score, 0, 1).

    F5: the increment is a single atomic UPDATE -- MIN/MAX clamps in the
    statement itself, so two concurrent votes on the same row both land
    (the old read-then-write-absolute lost updates under a race). rowcount
    gives the 404 without a pre-SELECT. The read-back below runs inside the
    still-open write transaction (we hold the write lock until commit), so
    it cannot observe another writer's value.

    Dedup key = (client IP, memory_id, hour bucket): a shared API key gives
    no client identity, so IP is the practical key. NOTE: this dedup is
    in-memory only -- it resets on restart and is per-worker (F6; revisit
    with per-client keys). Direct busy_timeout-guarded write (local mode);
    no writer-queue hop needed for a single UPDATE.

    Phase 4 (plan 4.1): when score < 0 and a `correction` text is attached,
    the correction is ALSO retained as a high-importance episodic claim
    (claim_type=correction). Additive: the nudge, 404 and dedup behavior are
    unchanged; the response gains one bool (`correction_captured`).
    """
    ip = request.client.host if request.client else "unknown"
    hour = now_ts() // 3600
    key = (ip, req.memory_id, hour)
    if key in _feedback_seen:
        return {"status": "duplicate", "memory_id": req.memory_id}
    cols_cur = await db.execute("PRAGMA table_info(memories)")
    _mem_cols = [r[1] for r in await cols_cur.fetchall()]
    del_guard = " AND deleted_at IS NULL" if "deleted_at" in _mem_cols else ""
    cur = await db.execute(
        "UPDATE memories SET importance = MIN(1.0, MAX(0.0, COALESCE(importance, 0.5) + ?)), "
        f"updated_at = ? WHERE id = ?{del_guard}",
        (0.05 * req.score, now_ts(), req.memory_id),
    )
    if cur.rowcount == 0:
        # tombstoned rows behave as absent (same 404 as unknown ids -- no
        # id-existence oracle on deleted rows).
        raise HTTPException(status_code=404, detail="memory not found")
    _feedback_seen[key] = hour  # record only after the update landed
    # bound memory: drop buckets older than 24h once the table grows
    if len(_feedback_seen) > 10000:
        cutoff = hour - 24
        for k in [k for k, h in _feedback_seen.items() if h < cutoff]:
            _feedback_seen.pop(k, None)
    # Phase 4 (plan 4.1): a thumbs-down may carry the correction text --
    # capture it as a high-importance episodic claim. Scope choice: the
    # correction rides the SAME event as the vote, so a re-vote suppressed by
    # dedup (returned early above) skips the correction too; only a vote that
    # actually landed here captures one. Commits together with the nudge.
    correction_captured = False
    if req.score < 0 and req.correction is not None and req.correction.strip():
        try:
            ns_cur = await db.execute(
                "SELECT namespace FROM memories WHERE id = ?", (req.memory_id,)
            )
            ns_row = await ns_cur.fetchone()
            cstatus, _cres = await _retain_one(
                db,
                RetainRequest(
                    tier=Tier.episodic,
                    namespace=ns_row["namespace"] if ns_row is not None else "world",
                    content=req.correction.strip(),
                    kind="correction",
                    importance=0.85,
                    metadata={"claim_type": "correction", "feedback_for": req.memory_id},
                ),
            )
            correction_captured = cstatus in (200, 201)
        except Exception:
            # degrade-open: capture failure never fails the vote itself.
            logging.exception("feedback: correction capture failed; nudge stands")
    await db.commit()
    cur = await db.execute("SELECT importance FROM memories WHERE id = ?", (req.memory_id,))
    new_imp = (await cur.fetchone())["importance"]
    return {
        "status": "ok",
        "memory_id": req.memory_id,
        "importance": new_imp,
        "correction_captured": correction_captured,
    }


# merge_ops.MergeError code -> (HTTP status, detail) for POST /api/merge.
# Preserves the endpoint's exact historical wire behavior; the cron auto-merge
# worker (ark_memory.merge_apply) consumes the same check_mergeable.
_MERGE_ERROR_HTTP = {
    "tombstoned": (404, "memory not found"),
    "cross_namespace": (409, "cross-namespace merge refused"),
    "already_superseded": (409, "old memory already superseded"),
}


@app.post("/api/merge", dependencies=[Depends(require_api_key)])
async def merge_memories(req: MergeRequest, db: aiosqlite.Connection = Depends(get_db)):  # type: ignore
    """Explicit merge: supersede old with new. Dedup scans only ever write
    advisory suggestions; the writers of superseded_by are this endpoint and
    the cron auto-merge worker (ark_memory.merge_apply, kind='dup' >= 0.92).
    Refuses cross-namespace merges and re-merges of already-superseded rows."""
    cols_cur = await db.execute("PRAGMA table_info(memories)")
    cols = [r[1] for r in await cols_cur.fetchall()]
    if "superseded_by" not in cols:
        raise HTTPException(status_code=409, detail="merge requires schema v3 migration")
    if req.old_id == req.new_id:
        # self-merge would set superseded_by = own id, silently hiding the
        # memory from recall (excluded by superseded_by IS NULL).
        raise HTTPException(status_code=400, detail="old_id and new_id must differ")
    del_col = ", deleted_at" if "deleted_at" in cols else ""
    cur = await db.execute(
        f"SELECT id, namespace, superseded_by{del_col} FROM memories WHERE id IN (?, ?)",
        (req.old_id, req.new_id),
    )
    # Plain dicts (not aiosqlite.Row): merge_ops.check_mergeable reads keys via
    # .get, so a pre-v4 DB without deleted_at simply reads as None (= live).
    rows = {}
    for r in await cur.fetchall():
        d = {"namespace": r["namespace"], "superseded_by": r["superseded_by"]}
        if del_col:
            d["deleted_at"] = r["deleted_at"]
        rows[r["id"]] = d
    if req.old_id not in rows or req.new_id not in rows:
        raise HTTPException(status_code=404, detail="memory not found")
    # Shared validation with the cron auto-merge worker (remediation Phase 1):
    # tombstoned ids behave as absent (a tombstoned canonical would hide the
    # old row from every read path with no undo), then cross-namespace, then
    # already-superseded -- same order and same wire codes as before.
    try:
        merge_ops.check_mergeable(rows[req.old_id], rows[req.new_id])
    except merge_ops.MergeError as exc:
        status, detail = _MERGE_ERROR_HTTP[exc.code]
        raise HTTPException(status_code=status, detail=detail)
    await db.execute(
        merge_ops.MERGE_SUPERSEDE_SQL,
        (req.new_id, now_ts(), req.old_id),
    )
    if await _table_exists(db, "merge_suggestions"):
        await db.execute(
            "UPDATE merge_suggestions SET status = 'merged' "
            "WHERE old_id = ? AND new_id = ? AND status = 'pending'",
            (req.old_id, req.new_id),
        )
    await db.commit()
    # Drop the superseded row's vector immediately so it leaves ANN candidate
    # narrowing without waiting for the next maintenance resync (the recall
    # candidate query also filters superseded_by as belt-and-braces).
    if await _ensure_vec_table(db):
        cur = await db.execute("SELECT rowid FROM memories WHERE id = ?", (req.old_id,))
        row = await cur.fetchone()
        if row is not None:
            await db.execute(
                f"DELETE FROM {_VEC_TABLE} WHERE memory_rowid = ?", (row[0],)
            )
            await db.commit()
    return {"status": "merged", "old_id": req.old_id, "new_id": req.new_id}


@app.get("/api/search", dependencies=[Depends(require_api_key)])
# DG2: the min_sim floor applies to all public recall entry points -- /api/search
# is an alias of /api/recall, so it carries the same 0.3 default and range
# constraints; opt out with ?min_sim=0.
async def search_alias(q: str, namespace: Optional[str] = None, tier: Optional[Tier] = None, limit: int = 20, alpha: float = 0.5, min_sim: float = Query(default=0.3, ge=0.0, le=1.0), db=Depends(get_db)):  # type: ignore
    return await recall(q=q, namespace=namespace, tier=tier, limit=limit, alpha=alpha, min_sim=min_sim, db=db)


@app.delete("/api/memories/{memory_id}", dependencies=[Depends(require_api_key)])
async def delete_memory(memory_id: str, db: aiosqlite.Connection = Depends(get_db)):  # type: ignore
    """Soft delete (Phase 2 tombstone): stamps deleted_at and purges nothing.

    Response shape is unchanged ({"status": "deleted", "id"}). The row is
    hidden from EVERY read path (recall BM25 + ANN candidates, boot,
    graph/ego, export) and restorable via POST /api/restore/{id} inside the
    90-day window; after that the nightly GC hard-deletes it
    (ark_memory.tombstone_gc). The row (and its FTS entry) survives, so FTS
    stays consistent by construction -- visibility is the read filters' job.

    The vec0 entry is dropped right away, keyed by the rowid (belt-and-braces
    ANN tombstone exclusion also lives in the recall candidate filter).
    Entities and merge_suggestions survive the tombstone for provenance;
    graph/ego filters entities of tombstoned memories at read time.

    A pre-migration DB without the deleted_at column falls back to the legacy
    hard-delete purge (row, entities, merge_suggestions) so old deployments
    keep their behavior."""
    cols_cur = await db.execute("PRAGMA table_info(memories)")
    mem_cols = [r[1] for r in await cols_cur.fetchall()]
    if "deleted_at" not in mem_cols:
        # Legacy hard-delete fallback (pre-user_version=4 DB).
        cur = await db.execute("SELECT rowid FROM memories WHERE id = ?", (memory_id,))
        row = await cur.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="memory not found")
        memory_rowid = row[0]
        await db.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
        await db.execute("UPDATE entities SET memory_id = NULL WHERE memory_id = ?", (memory_id,))
        if await _table_exists(db, "merge_suggestions"):
            await db.execute(
                "DELETE FROM merge_suggestions WHERE old_id = ? OR new_id = ?",
                (memory_id, memory_id),
            )
        await db.commit()
    else:
        # Tombstone path. Double-delete: the row is no longer live => 404
        # (unchanged contract). Exact-dedup ignores tombstoned hashes, so a
        # re-retain of the same content inserts a fresh row.
        cur = await db.execute(
            "SELECT rowid FROM memories WHERE id = ? AND deleted_at IS NULL",
            (memory_id,),
        )
        row = await cur.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="memory not found")
        memory_rowid = row[0]
        ts = now_ts()
        await db.execute(
            "UPDATE memories SET deleted_at = ?, updated_at = ? "
            "WHERE id = ? AND deleted_at IS NULL",
            (ts, ts, memory_id),
        )
        await db.commit()
    # Best-effort vec0 cleanup keyed by the pre-delete rowid. The row is
    # already committed gone -- a cleanup failure must NOT turn the response
    # into a 500 for a delete that succeeded (live 2026-12-07: returned 500
    # after committing, because _table_exists sees the table in sqlite_master
    # but the DELETE still needs the extension loaded on THIS connection:
    # "no such module: vec0"). The next _sync_vec_table resync drops any
    # orphan row anyway. merge_memory already uses _ensure_vec_table here.
    try:
        if await _ensure_vec_table(db):
            await db.execute(
                f"DELETE FROM {_VEC_TABLE} WHERE memory_rowid = ?", (memory_rowid,)
            )
            await db.commit()
    except Exception as exc:
        logging.warning(
            "vec0 cleanup after delete %s failed (%s); resync will heal", memory_id, exc
        )
    return {"status": "deleted", "id": memory_id}


# Phase 2: 90-day restore window -- single source of truth shared with the
# nightly GC (tombstone_gc is stdlib-only, so this mid-file import is
# cycle-free and keeps cron/module/server aligned on one number).
from ark_memory.tombstone_gc import TOMBSTONE_MAX_AGE_S as _TOMBSTONE_RESTORE_WINDOW_S  # noqa: E402


@app.post("/api/restore/{memory_id}", dependencies=[Depends(require_api_key)])
async def restore_memory(memory_id: str, db: aiosqlite.Connection = Depends(get_db)):  # type: ignore
    """Clear a tombstone inside the 90-day window; outside it, 404.

    The row keeps its content, FTS entry, entities, and memories.vec BLOB
    (soft delete never touched them), so restore is one UPDATE. The vec0
    index entry was dropped at delete time; the maintenance wake below makes
    the next resync re-add it from the memories.vec ground truth. Unknown id,
    live (never deleted) id, and expired tombstone all 404 -- same shape as
    the delete endpoint's not-found."""
    cols_cur = await db.execute("PRAGMA table_info(memories)")
    mem_cols = [r[1] for r in await cols_cur.fetchall()]
    if "deleted_at" not in mem_cols:
        raise HTTPException(status_code=404, detail="memory not found")
    cutoff = now_ts() - _TOMBSTONE_RESTORE_WINDOW_S
    cur = await db.execute(
        "UPDATE memories SET deleted_at = NULL, updated_at = ? "
        "WHERE id = ? AND deleted_at IS NOT NULL AND deleted_at >= ?",
        (now_ts(), memory_id, cutoff),
    )
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="memory not found or tombstone expired")
    await db.commit()
    global _maintenance_wake
    if _maintenance_wake is not None:
        _maintenance_wake.set()  # re-add the vec entry on the next resync
    return {"status": "restored", "id": memory_id}


@app.post("/api/admin/reindex", dependencies=[Depends(require_api_key)])
async def admin_reindex(db: aiosqlite.Connection = Depends(get_db)):  # type: ignore
    """On-demand ANN maintenance: drain pending embeds, backfill missing
    vectors, resync the sqlite-vec table only if rows were written (drift),
    then scan freshly embedded rows for near-dup merge suggestions (Phase 4)."""
    wrote = await _drain_and_backfill()
    rebuilt = False
    suggestions = 0
    # Same drift check as the maintenance loop: reindex must heal a stale
    # index even when it wrote nothing new (live 2026-12-07 state: vectors
    # backfilled, vec0 empty, reindex reported rebuilt:false and changed
    # nothing).
    if wrote or await _vec_needs_resync(db):
        await _sync_vec_table(db)
        rebuilt = True
    if wrote:
        suggestions = await _dedup_scan()
    indexed = 0
    if await _ensure_vec_table(db):
        cur = await db.execute(f"SELECT COUNT(*) FROM {_VEC_TABLE}")
        indexed = (await cur.fetchone())[0]
    return {
        "drained_and_backfilled": wrote,
        "rebuilt": rebuilt,
        "ann_indexed": indexed,
        "merge_suggestions_created": suggestions,
    }


@app.get("/api/graph/ego", dependencies=[Depends(require_api_key)])
async def graph_ego(
    center: str = Query(description="entity id"),
    hops: int = Query(default=2, ge=1, le=3),
    limit: int = Query(default=80, ge=1, le=200),
    namespace: Optional[str] = None,
    min_weight: float = Query(default=0.0, ge=0.0),
    db: aiosqlite.Connection = Depends(get_db),  # type: ignore
):
    # Phase 2: entities derived from tombstoned memories never appear in the
    # graph window, and a center whose source memory is tombstoned is treated
    # as not-found -- tombstoned rows are absent everywhere. Entity rows
    # survive soft-delete (provenance + FK hygiene), so this read-path filter
    # is the leak guard for graph/ego.
    cols_cur = await db.execute("PRAGMA table_info(memories)")
    _mem_cols = [r[1] for r in await cols_cur.fetchall()]
    _has_del = "deleted_at" in _mem_cols
    center_sql = "SELECT 1 FROM entities WHERE id = ?"
    if _has_del:
        center_sql += (
            " AND (memory_id IS NULL OR NOT EXISTS "
            "(SELECT 1 FROM memories m WHERE m.id = entities.memory_id "
            "AND m.deleted_at IS NOT NULL))"
        )
    cur = await db.execute(center_sql, (center,))
    if not await cur.fetchone():
        raise HTTPException(status_code=404, detail="center not found")
    # BFS windowed via recursive CTE on graph hops
    # weight filter in edge traversal
    # order final nodes by max edge weight along path desc to keep limit deterministic
    ns_filter_nodes = " AND e.namespace = ? " if namespace else ""
    tomb_filter = (
        " AND (e.memory_id IS NULL OR NOT EXISTS "
        "(SELECT 1 FROM memories m WHERE m.id = e.memory_id AND m.deleted_at IS NOT NULL))"
        if _has_del else ""
    )
    # Build hop expansion: start at center, UNION traverse links both directions (undirected for UI)
    # Keep directed src->dst for now; expand both directions via UNION
    sql = f"""
    WITH RECURSIVE
      bfs(node, depth, best_weight) AS (
        SELECT ?, 0, 9999.0
        UNION
        SELECT l.dst, bfs.depth+1, MIN(bfs.best_weight, l.weight)
        FROM bfs
        JOIN links l ON l.src = bfs.node
        WHERE bfs.depth < ? AND l.weight >= ?
        UNION
        SELECT l.src, bfs.depth+1, MIN(bfs.best_weight, l.weight)
        FROM bfs
        JOIN links l ON l.dst = bfs.node
        WHERE bfs.depth < ? AND l.weight >= ?
      ),
      distinct_nodes AS (
        SELECT node AS id, MIN(depth) as depth, MAX(best_weight) as best_weight FROM bfs GROUP BY node
      )
    SELECT e.id, e.label, e.type, e.namespace, dn.depth, dn.best_weight
    FROM distinct_nodes dn
    JOIN entities e ON e.id = dn.id
    WHERE 1=1 {ns_filter_nodes}{tomb_filter}
    ORDER BY dn.depth ASC, dn.best_weight DESC
    LIMIT ?
    """
    params: list = [center, hops, min_weight, hops, min_weight]
    if namespace:
        params.append(namespace)
    params.append(limit)
    cur = await db.execute(sql, params)
    nodes = await cur.fetchall()
    node_ids = [r["id"] for r in nodes]
    if not node_ids:
        return {"nodes": [], "edges": [], "center": center, "hops": hops}
    # fetch edges among windowed nodes only
    placeholders = ",".join("?" for _ in node_ids)
    edge_sql = f"SELECT src, dst, label, weight FROM links WHERE src IN ({placeholders}) AND dst IN ({placeholders}) AND weight >= ?"
    edge_params = node_ids + node_ids + [min_weight]
    cur = await db.execute(edge_sql, edge_params)
    edges = await cur.fetchall()
    return {
        "center": center,
        "hops": hops,
        "nodes": [{"id": r["id"], "label": r["label"], "type": r["type"], "namespace": r["namespace"], "depth": r["depth"]} for r in nodes],
        "edges": [{"src": r["src"], "dst": r["dst"], "label": r["label"], "weight": r["weight"]} for r in edges],
    }


@app.get("/api/stats", dependencies=[Depends(require_api_key)])
async def get_stats(db=Depends(get_db)):
    try:
        stats = {}

        # Phase 2: stats count LIVE rows only -- tombstones are invisible on
        # every content surface, so counting them here would be confusing.
        cols_cur = await db.execute("PRAGMA table_info(memories)")
        _del = (" WHERE m.deleted_at IS NULL"
                if "deleted_at" in [r[1] for r in await cols_cur.fetchall()] else "")
        query_tier_ns = f"""
            SELECT m.tier, COALESCE(m.namespace, 'unknown') as ns, COUNT(*) count
            FROM memories AS m{_del} GROUP BY m.tier, COALESCE(m.namespace, 'unknown');
        """
        cur = await db.execute(query_tier_ns)
        tier_data = await cur.fetchall()
        stats['tier_counts'] = [dict(row) for row in tier_data]

        query_agents = f"""
            SELECT COALESCE(agent,'Unknown') as a, COUNT(*)
            FROM memories m{_del} GROUP BY agent;
        """
        cur2 = await db.execute(query_agents)
        agent_data = await cur2.fetchall()
        stats['agent_usage'] = [dict(r) for r in agent_data]

        return stats  # Flat JSON matching API conventions
    except Exception as e:
        logging.error(f"Stats endpoint failed: {e}")
        return {"tier_counts": [], "agent_usage": []}  # Graceful fallback


@app.get("/api/stats/timeline", dependencies=[Depends(require_api_key)])
async def get_timeline(db=Depends(get_db)):
    cols_cur = await db.execute("PRAGMA table_info(memories)")
    _del = (" WHERE deleted_at IS NULL"
            if "deleted_at" in [r[1] for r in await cols_cur.fetchall()] else "")
    cur = await db.execute(f"""
        SELECT strftime('%Y-%m-%d', datetime(created_at, 'unixepoch')) as day, COUNT(*)
        FROM memories{_del} GROUP BY day ORDER BY day DESC LIMIT 30;
    """)
    return {"timeline": [dict(row) for row in await cur.fetchall()]}


# Remediation Phase 3 (plan :104): the reflect pipeline is DEPRECATED.
# reflect_worker.py was excised (nightly consolidation in ark_memory.consolidate
# replaces it) and the reflect_queue table is retained-but-deprecated
# (tombstone-by-never-write: safer than dropping a table others may query).
# All three endpoints stay at 200 so existing clients don't break, but no
# endpoint reads or writes the queue anymore.


@app.post("/api/reflect", dependencies=[Depends(require_api_key)])
async def reflect(namespace: str = Query(default="world"), goal: Optional[str] = None):
    """DEPRECATED (Phase 3): no longer enqueues into reflect_queue -- the
    worker that consumed the queue was excised. Kept at 200 for clients."""
    return {
        "status": "deprecated",
        "message": "reflect pipeline removed in remediation Phase 3; "
        "nightly consolidation (ark_memory.consolidate) replaced it",
    }


@app.get("/api/reflect/{rid}", dependencies=[Depends(require_api_key)])
async def reflect_status(rid: str):
    """DEPRECATED (Phase 3): the queue is never written anymore, so every id
    resolves to the same 200 deprecation shape (no 404 -- clients polling
    historical ids must not break)."""
    return {"id": rid, "status": "deprecated", "deprecated": True}


@app.get("/api/reflect", dependencies=[Depends(require_api_key)])
async def reflect_list(namespace: Optional[str] = None):
    """DEPRECATED (Phase 3): always empty -- the queue is never written
    anymore (worker excised; consolidation replaced it)."""
    return {"results": [], "jobs": [], "deprecated": True}


@app.get("/export", dependencies=[Depends(require_api_key)])  # F1: full snapshot is not public data
async def export_snapshot(namespace: Optional[str] = None, format: str = Query(default="json", pattern="^(json|md)$"), db=Depends(get_db)):  # type: ignore
    # Phase 2: export snapshots LIVE memories only -- tombstones are not
    # content (the 90-day restore window + pre-delete snapshots are the
    # recovery story). The explicit column list picks up deleted_at/harness
    # additively and excludes the vec BLOB (bytes are not JSON-serializable).
    cols_cur = await db.execute("PRAGMA table_info(memories)")
    mem_cols = [r[1] for r in await cols_cur.fetchall()]
    where: list = []
    if "deleted_at" in mem_cols:
        where.append("deleted_at IS NULL")
    if namespace:
        where.append("namespace = ?")
    # P1 fix (confirmed live 2026-12-07): SELECT * on a migrated DB drags the
    # vec BLOB into json.dumps -> TypeError -> 500 once any row has a vector.
    # vec is index state, not content: snapshots don't need it, and the
    # backfill/resync rebuilds it.
    export_cols = [c for c in mem_cols if c != "vec"]
    sql = f"SELECT {', '.join(export_cols)} FROM memories"
    if where:
        sql += " WHERE " + " AND ".join(where)
    params: list = []
    if namespace:
        params.append(namespace)
    sql += " ORDER BY created_at ASC"
    cur = await db.execute(sql, params)
    rows = await cur.fetchall()
    if format == "json":
        return JSONResponse([dict(r) for r in rows])
    md = []
    for r in rows:
        md.append(f"## {r['id']} [{r['tier']}] {r['namespace']}\n\n{r['content']}\n")
    return JSONResponse({"markdown": "\n".join(md)})
