from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
import logging

from typing import Optional

import asyncio
import aiosqlite
from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .db import HDD_PRAGMAS, SCHEMA, init_db, new_id, now_ts
from .models import FeedbackRequest, MergeRequest, RetainRequest, Tier
from .schema_migration import apply_schema_migration
from .util import content_hash
from ark_memory.tiering import identify_content_type, get_tier_transition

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

def get_db_path() -> str:
    raw = os.getenv("ARK_DB")
    if not raw or raw == ":memory:":
        return _SHARED_MEM_URI
    return raw


# --- Phase 1: embedding client, swap-tolerant breaker, ANN index, hybrid recall ---

_EMBED_URL = os.getenv("ARK_EMBEDDING_URL", "http://192.168.68.60:8080")
_EMBED_TIMEOUT = 10.0       # seconds per attempt; llama-swap cold loads can take seconds
_BREAKER_THRESHOLD = 5      # consecutive failures before the breaker opens
_BREAKER_COOLDOWN = 60.0    # half-open probe interval
_EMBED_DIM = int(os.getenv("ARK_EMBED_DIM", "768"))
_ANN_TOP_K = 200            # candidate narrowing width
_BACKFILL_CHUNK = 500       # rows per embed chunk (pacing under CPU quota)
_ANN_TREES = 10
_ANN_REBUILD_INTERVAL = 900.0  # drain + rebuild check every 15 min

# Phase 4: async dedup. Exact dup = sync hash lookup at retain (instant 200).
# Near dup = async ANN scan; cosine above threshold + same namespace persists an
# advisory merge_suggestions row. Suggestions are never auto-applied -- only an
# explicit merge(old_id, new_id) call sets superseded_by.
_MERGE_SIM_THRESHOLD = 0.97   # validated on the 200-row sample corpus (plan Phase 4)
_MERGE_SCAN_K = 4             # ANN neighbors examined per row (self + 3)

_embed_state = {"failures": 0, "open_until": 0.0}
_embed_client = None
_feedback_seen: dict = {}  # (client_ip, memory_id, hour_bucket) -> hour; dedups re-votes
_ann_state = (None, [])  # (annoy.AnnoyIndex | None, [memory_id per position]) - swapped atomically
# Serializes ANN rebuilds: /api/merge, /api/admin/reindex and the maintenance
# loop can all trigger one concurrently, and annoy writes are not thread-safe.
_ANN_BUILD_LOCK = threading.Lock()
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


async def embed_texts(texts: list) -> Optional[list]:
    """Embed via ARK_EMBEDDING_URL (POST /embed single, /embed/batch for many).

    Returns list of float vectors, or None when the service is unavailable and
    recall must fall back to BM25-only. Breaker: 10s timeout per attempt,
    opens after _BREAKER_THRESHOLD consecutive failures, half-open probe every
    _BREAKER_COOLDOWN seconds (no fast-fail on the first cold call).
    """
    global _embed_client
    if not texts:
        return []
    now = time.monotonic()
    if _embed_state["failures"] >= _BREAKER_THRESHOLD and now < _embed_state["open_until"]:
        return None  # breaker open
    try:
        import httpx
    except ImportError:
        return None
    if _embed_client is None:
        _embed_client = httpx.AsyncClient(timeout=_EMBED_TIMEOUT)
    try:
        if len(texts) == 1:
            r = await _embed_client.post(f"{_EMBED_URL}/embed", json={"text": texts[0]})
            r.raise_for_status()
            vecs = [r.json()["vector"]]
        else:
            r = await _embed_client.post(f"{_EMBED_URL}/embed/batch", json={"texts": texts})
            r.raise_for_status()
            vecs = r.json()["vectors"]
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


def _ann_path() -> Optional[str]:
    p = os.getenv("ARK_ANN_PATH")
    if p:
        return p
    dbp = get_db_path()
    if dbp.startswith("file:"):
        return None  # ephemeral shared-memory DB: in-memory index only
    return os.path.join(os.path.dirname(os.path.abspath(dbp)), "memory.ann")


def _recall_result(r, score) -> dict:
    meta = json.loads(r["metadata_json"]) if r["metadata_json"] else None
    return {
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


async def _rebuild_ann_index(db) -> None:
    """Rebuild the annoy index from memories.vec ground truth (all rows with a
    vector, superseded excluded). annoy is not async-safe for concurrent
    writes; build in a worker thread, then swap the (index, ids) tuple
    atomically so readers never see mismatched halves."""
    global _ann_state
    cur = await db.execute("PRAGMA table_info(memories)")
    cols = [r[1] for r in await cur.fetchall()]
    if "vec" not in cols:
        return
    cur = await db.execute(
        "SELECT id, vec FROM memories WHERE vec IS NOT NULL"
        + (" AND superseded_by IS NULL" if "superseded_by" in cols else "")
    )
    rows = await cur.fetchall()
    if not rows:
        _ann_state = (None, [])
        return

    def _build():
        from annoy import AnnoyIndex

        idx = AnnoyIndex(_EMBED_DIM, "angular")  # angular == cosine on normalized vectors
        ids: list = []
        for mid, blob in rows:
            vec = _blob_to_vec(blob)
            if len(vec) != _EMBED_DIM:
                continue
            idx.add_item(len(ids), _normalize(vec))
            ids.append(mid)
        if idx.get_n_items():
            idx.build(_ANN_TREES)
        return idx, ids

    try:
        with _ANN_BUILD_LOCK:
            idx, ids = await asyncio.to_thread(_build)
            # Swap BEFORE persisting: on Windows annoy keeps the saved file
            # handle open until the index object is destroyed (annoy #388),
            # so the outgoing index's hold on the .ann file must be released
            # before the file can be rewritten. Readers still see a consistent
            # (index, ids) pair throughout.
            _ann_state = (idx, ids)
            path = _ann_path()
            if path:
                _persist_ann(idx, path)
    except ImportError:
        logging.warning("annoy not installed; ANN recall disabled (BM25-only)")
        return


def _persist_ann(idx, path: str) -> None:
    """Write the persisted .ann file, working around the Windows handle hold:
    annoy refuses to save over a path whose previous file is still open, so
    the old file is removed first (with retries while an in-flight reader may
    briefly hold the outgoing index). Persistence is a cache -- on failure the
    fresh in-memory index stays active and the file is simply rebuilt later.
    Must be called with _ANN_BUILD_LOCK held."""
    for attempt in range(5):
        try:
            if os.path.exists(path):
                os.remove(path)
            idx.save(path)
            return
        except PermissionError:
            # WinError 32: outgoing index not yet collected (in-flight recall).
            time.sleep(0.2 * (attempt + 1))
        except OSError as exc:
            logging.warning("ANN index persist failed (in-memory index active): %s", exc)
            return
    logging.warning("ANN index persist skipped: %s still locked", path)


async def _ann_search(qvec: list, k: int) -> list:
    """ANN candidate narrowing: top-k memory ids for the query vector."""
    ann, ids = _ann_state
    if ann is None or not ids:
        return []

    def _do():
        return ann.get_nns_by_vector(qvec, k, include_distances=False)

    positions = await asyncio.to_thread(_do)
    return [ids[p] for p in positions if p < len(ids)]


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
        # 1) drain the explicit pending queue
        cur = await db.execute(
            "SELECT m.id, m.content FROM ann_index_pending p "
            "JOIN memories m ON m.id = p.id ORDER BY p.created_at"
        )
        pending = await cur.fetchall()
        for start in range(0, len(pending), _BACKFILL_CHUNK):
            chunk = pending[start : start + _BACKFILL_CHUNK]
            vecs = await embed_texts([r["content"] for r in chunk])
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
            await asyncio.sleep(0.2)
        # 2) restart-safe backfill: anything still missing a vector
        sup_col = " AND superseded_by IS NULL" if "superseded_by" in cols else ""
        while True:
            cur = await db.execute(
                f"SELECT id, content FROM memories WHERE vec IS NULL{sup_col} "
                "ORDER BY created_at LIMIT ?",
                (_BACKFILL_CHUNK,),
            )
            rows = await cur.fetchall()
            if not rows:
                break
            vecs = await embed_texts([r["content"] for r in rows])
            if vecs is None:
                break
            for r, vec in zip(rows, vecs):
                await db.execute("UPDATE memories SET vec = ? WHERE id = ?", (_vec_to_blob(vec), r["id"]))
            await db.commit()
            wrote = True
            await asyncio.sleep(0.2)
        return wrote
    finally:
        await db.close()


_VACUUM_INTERVAL = 6 * 3600  # Phase 3: 6h vacuum cycle


async def _table_exists(db, name: str) -> bool:
    cur = await db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,))
    return await cur.fetchone() is not None


async def _dedup_scan(chunk_size: int = 64) -> int:
    """Phase 4 near-dup scan. For each indexed row (newest first), ANN top-k
    narrows candidates; exact cosine from SQLite BLOBs decides (annoy angular
    distance is only for narrowing). Same-namespace + not-superseded pairs at
    or above _MERGE_SIM_THRESHOLD persist an advisory merge_suggestions row
    (INSERT OR IGNORE; old/new canonicalized by created_at). Suggestions are
    never auto-applied -- only an explicit merge call sets superseded_by.
    Paced chunks with sleeps keep recall p95 flat. Returns rows inserted."""
    db_path = get_db_path()
    ann, ids = _ann_state
    if ann is None or not ids:
        return 0
    global _dedup_watermark
    watermark = int(_dedup_watermark)
    db = await aiosqlite.connect(db_path)
    inserted = 0
    try:
        db.row_factory = aiosqlite.Row
        if not await _table_exists(db, "merge_suggestions"):
            return 0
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
                    "SELECT rowid, id, vec, namespace, created_at FROM memories "
                    "WHERE vec IS NOT NULL AND superseded_by IS NULL AND created_at >= ? "
                    "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                    (watermark, chunk_size),
                )
            else:
                cur = await db.execute(
                    "SELECT rowid, id, vec, namespace, created_at FROM memories "
                    "WHERE vec IS NOT NULL AND superseded_by IS NULL "
                    "AND (created_at < ? OR (created_at = ? AND rowid < ?)) "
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
                neighbors = await _ann_search(_normalize(vec), _MERGE_SCAN_K)
                for nid in neighbors:
                    if nid == r["id"]:
                        continue
                    cur_n = await db.execute(
                        "SELECT rowid, vec, namespace, superseded_by, created_at FROM memories WHERE id = ?",
                        (nid,),
                    )
                    n = await cur_n.fetchone()
                    if n is None or n["vec"] is None or n["superseded_by"] is not None:
                        continue
                    if n["namespace"] != r["namespace"]:
                        continue
                    sim = _cosine(vec, _blob_to_vec(n["vec"]))
                    if sim < _MERGE_SIM_THRESHOLD:
                        continue
                    # canonicalize old/new by (created_at, rowid): rowid breaks
                    # same-second ties deterministically (lower rowid = inserted
                    # first = old), independent of scan iteration order.
                    r_key = (r["created_at"], r["rowid"])
                    n_key = (n["created_at"], n["rowid"])
                    old_id, new_id = (r["id"], nid) if r_key <= n_key else (nid, r["id"])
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
    ids = [r["id"] for r in results]
    ph = ",".join("?" for _ in ids)
    cur = await db.execute(
        f"SELECT id, old_id, new_id, namespace, similarity FROM merge_suggestions "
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


async def _ann_maintenance_loop(interval: float = _ANN_REBUILD_INTERVAL) -> None:
    while True:
        # consume any wake signal before processing so a retain landing
        # mid-cycle triggers an immediate follow-up cycle instead of being
        # swallowed by a clear-after-process race.
        if _maintenance_wake is not None:
            _maintenance_wake.clear()
        try:
            if await _drain_and_backfill():
                db = await aiosqlite.connect(get_db_path())
                try:
                    await _rebuild_ann_index(db)
                finally:
                    await db.close()
                # Phase 4: scan freshly embedded rows for near-dups right
                # after the index refresh (advisory suggestions only).
                await _dedup_scan()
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
    global _keepalive, _maintenance_task, _vacuum_task, _embed_client, _maintenance_wake, _dedup_watermark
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
        # Phase 1: build ANN index from existing vectors, then keep it fresh
        # (drain ann_index_pending + backfill every 15 min; rebuild on drift).
        try:
            db = await aiosqlite.connect(db_path)
            try:
                await _rebuild_ann_index(db)
            finally:
                await db.close()
        except Exception as exc:
            logging.warning("ANN index bootstrap failed: %s", exc)
        _maintenance_wake = asyncio.Event()
        _dedup_watermark = 0.0
        _maintenance_task = asyncio.create_task(_ann_maintenance_loop())
        _vacuum_task = asyncio.create_task(_vacuum_maintenance_loop())
    yield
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


app = FastAPI(title="Ark Memory Widget", version="0.1.0", lifespan=lifespan)

# mount UI static if built
_DIST = Path(__file__).parent.parent / "ui" / "dist"
if _DIST.exists():
    app.mount("/ui", StaticFiles(directory=str(_DIST), html=True), name="ui")

# mount MCP Streamable HTTP + SSE at /mcp for any agent (mixture: REST at /api + MCP at /mcp share same DB)
# Use / as internal path when mounted at /mcp so POST http://host/mcp hits the MCP server
try:
    from .mcp import get_mcp_server

    _mcp_server = get_mcp_server()
    # Streamable HTTP is the new standard; SSE is legacy but opencode still tries SSE first
    try:
        _mcp_http = _mcp_server.streamable_http_app(streamable_http_path="/")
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
    return {"status": "ok", "version": "0.1.0"}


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


@app.post("/api/retain", dependencies=[Depends(require_api_key)])
async def retain(req: RetainRequest, db: aiosqlite.Connection = Depends(get_db)):  # type: ignore
    # Logic to determine tier based on content and importance
    importance = req.importance
    kind = req.kind
    content = req.content

    # Calculate frequency (simplified for now, would ideally query DB)
    frequency = 1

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
    h = content_hash(req.content)
    cols = "id,tier,namespace,agent,kind,content,metadata_json,importance,created_at,updated_at,ttl_seconds"
    vals: list = [mid, target_tier, req.namespace, req.agent, req.kind, req.content, meta, req.importance, ts, ts, req.ttl_seconds]
    cur_cols = await db.execute("PRAGMA table_info(memories)")
    mem_cols = [r[1] for r in await cur_cols.fetchall()]
    if "hash_sha256" in mem_cols:
        cols += ",hash_sha256"
        vals.append(h)
        sup_col = " AND superseded_by IS NULL" if "superseded_by" in mem_cols else ""
        cur_d = await db.execute(
            f"SELECT id FROM memories WHERE hash_sha256 = ? AND namespace = ?{sup_col} LIMIT 1",
            (h, req.namespace),
        )
        dup = await cur_d.fetchone()
        if dup is not None:
            return JSONResponse(status_code=200, content={"id": dup["id"], "duplicate": True})
    placeholders = ",".join("?" for _ in vals)
    await db.execute(f"INSERT INTO memories({cols}) VALUES ({placeholders})", vals)
    # naive entity extraction for v1: hashtags and @mentions
    entities = []
    for m in re.findall(r"@(\w+)", req.content):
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
    await db.commit()
    # Phase 4: wake the maintenance loop so the new row gets embedded and the
    # dedup scan runs well inside the 60s suggestion budget (never blocks the
    # write path -- fire-and-forget event set).
    if _maintenance_wake is not None:
        _maintenance_wake.set()
    return JSONResponse(status_code=201, content={"id": mid, "duplicate": False})


@app.get("/api/recall", dependencies=[Depends(require_api_key)])
async def recall(
    q: str = Query(min_length=1, max_length=500),
    namespace: Optional[str] = None,
    tier: Optional[Tier] = None,
    limit: int = Query(default=20, ge=1, le=100),
    alpha: float = Query(default=0.5, ge=0.0, le=1.0),
    min_sim: float = Query(default=0.0, ge=0.0, le=1.0),
    db: aiosqlite.Connection = Depends(get_db),  # type: ignore
):
    fts_q = sanitize_fts_query(q)
    if not fts_q:
        return {"results": []}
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
    results = [_recall_result(r, r["rank"]) for r in rows]
    if not hybrid_ready:
        # Pre-migration DB (tests, raw SCHEMA): exact legacy BM25 shape.
        return {"results": results}
    # Phase 1 hybrid: needs at least one embedded row; otherwise BM25-only
    # until the backfill worker catches up (not a degraded condition).
    cur = await db.execute("SELECT 1 FROM memories WHERE vec IS NOT NULL LIMIT 1")
    if not await cur.fetchone():
        return {"results": results}
    vecs = await embed_texts([q])
    if vecs is None:
        # Embedder down / breaker open: BM25-only with explicit degraded flag.
        return {"results": results, "degraded": True}
    qvec = _normalize(vecs[0])
    # Candidate narrowing: ANN top-200, then exact rerank from SQLite BLOBs.
    cand_ids = await _ann_search(qvec, _ANN_TOP_K)
    merged: dict = {}
    for r in rows:
        merged[r["id"]] = {"row": r, "bm25": r["rank"], "sim": None}
    if cand_ids:
        ph = ",".join("?" for _ in cand_ids)
        cur = await db.execute(
            f"SELECT m.id, m.tier, m.namespace, m.agent, m.kind, m.content, m.metadata_json, "
            f"m.importance, m.created_at, m.updated_at, m.vec, m.ttl_seconds "
            f"FROM memories m WHERE m.id IN ({ph})",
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
    # Min-max normalization over the merged candidate set, then weighted
    # fusion with importance boost: (alpha*vec + (1-alpha)*bm25) * (1 + 2*imp).
    bm25_vals = [-e["bm25"] for e in merged.values() if e["bm25"] is not None]
    bmin, bmax = (min(bm25_vals), max(bm25_vals)) if bm25_vals else (0.0, 0.0)
    sim_vals = [e["sim"] for e in merged.values() if e["sim"] is not None]
    smin, smax = (min(sim_vals), max(sim_vals)) if sim_vals else (0.0, 0.0)

    def _norm01(x, lo, hi):
        if hi <= lo:
            return 1.0
        return (x - lo) / (hi - lo)

    fused = []
    for e in merged.values():
        b = _norm01(-e["bm25"], bmin, bmax) if e["bm25"] is not None else 0.0
        v = _norm01(e["sim"], smin, smax) if e["sim"] is not None else 0.0
        imp = e["row"]["importance"] or 0.0
        score = (alpha * v + (1 - alpha) * b) * (1 + 2 * imp)
        fused.append((score, e["row"]))
    fused.sort(key=lambda t: t[0], reverse=True)
    results = [_recall_result(r, score) for score, r in fused[:limit]]
    # Phase 4: annotate at most one pending merge suggestion (hybrid path only;
    # the legacy raw-SCHEMA response shape stays clean).
    return {"results": await _merge_annotation(db, results)}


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
    import math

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
    cur = await db.execute(sql, params)
    rows = await cur.fetchall()

    def _score(r) -> float:
        imp = r["importance"] if r["importance"] is not None else 0.5
        age_days = max(0.0, (now - r["created_at"]) / 86400.0)
        return imp * math.exp(-age_days / 30.0)

    rows = sorted(rows, key=_score, reverse=True)[:limit]
    return {"results": [_recall_result(r, _score(r)) for r in rows]}


@app.post("/api/feedback", dependencies=[Depends(require_api_key)])
async def feedback(
    req: FeedbackRequest,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),  # type: ignore
):
    """Thumbs up/down: importance = clamp(importance + 0.05*score, 0, 1).

    Dedup key = (client IP, memory_id, hour bucket): a shared API key gives
    no client identity, so IP is the practical key. Direct busy_timeout-guarded
    write (local mode); no writer-queue hop needed for a single UPDATE.
    """
    ip = request.client.host if request.client else "unknown"
    hour = now_ts() // 3600
    key = (ip, req.memory_id, hour)
    if key in _feedback_seen:
        return {"status": "duplicate", "memory_id": req.memory_id}
    cur = await db.execute("SELECT importance FROM memories WHERE id = ?", (req.memory_id,))
    row = await cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="memory not found")
    _feedback_seen[key] = hour  # record only after a successful lookup
    # bound memory: drop buckets older than 24h once the table grows
    if len(_feedback_seen) > 10000:
        cutoff = hour - 24
        for k in [k for k, h in _feedback_seen.items() if h < cutoff]:
            _feedback_seen.pop(k, None)
    imp = row["importance"] if row["importance"] is not None else 0.5
    new_imp = max(0.0, min(1.0, imp + 0.05 * req.score))
    await db.execute(
        "UPDATE memories SET importance = ?, updated_at = ? WHERE id = ?",
        (new_imp, now_ts(), req.memory_id),
    )
    await db.commit()
    return {"status": "ok", "memory_id": req.memory_id, "importance": new_imp}


@app.post("/api/merge", dependencies=[Depends(require_api_key)])
async def merge_memories(req: MergeRequest, db: aiosqlite.Connection = Depends(get_db)):  # type: ignore
    """Explicit merge: supersede old with new. Dedup scans only ever write
    advisory suggestions; this is the sole path that sets superseded_by.
    Refuses cross-namespace merges and re-merges of already-superseded rows."""
    cols_cur = await db.execute("PRAGMA table_info(memories)")
    cols = [r[1] for r in await cols_cur.fetchall()]
    if "superseded_by" not in cols:
        raise HTTPException(status_code=409, detail="merge requires schema v3 migration")
    if req.old_id == req.new_id:
        # self-merge would set superseded_by = own id, silently hiding the
        # memory from recall (excluded by superseded_by IS NULL).
        raise HTTPException(status_code=400, detail="old_id and new_id must differ")
    cur = await db.execute(
        "SELECT id, namespace, superseded_by FROM memories WHERE id IN (?, ?)",
        (req.old_id, req.new_id),
    )
    rows = {r["id"]: r for r in await cur.fetchall()}
    if req.old_id not in rows or req.new_id not in rows:
        raise HTTPException(status_code=404, detail="memory not found")
    if rows[req.old_id]["namespace"] != rows[req.new_id]["namespace"]:
        raise HTTPException(status_code=409, detail="cross-namespace merge refused")
    if rows[req.old_id]["superseded_by"] is not None:
        raise HTTPException(status_code=409, detail="old memory already superseded")
    await db.execute(
        "UPDATE memories SET superseded_by = ?, updated_at = ? WHERE id = ?",
        (req.new_id, now_ts(), req.old_id),
    )
    if await _table_exists(db, "merge_suggestions"):
        await db.execute(
            "UPDATE merge_suggestions SET status = 'merged' "
            "WHERE old_id = ? AND new_id = ? AND status = 'pending'",
            (req.old_id, req.new_id),
        )
    await db.commit()
    # rebuild so the superseded row leaves the ANN index immediately
    await _rebuild_ann_index(db)
    return {"status": "merged", "old_id": req.old_id, "new_id": req.new_id}


@app.get("/api/search", dependencies=[Depends(require_api_key)])
async def search_alias(q: str, namespace: Optional[str] = None, tier: Optional[Tier] = None, limit: int = 20, alpha: float = 0.5, min_sim: float = 0.0, db=Depends(get_db)):  # type: ignore
    return await recall(q=q, namespace=namespace, tier=tier, limit=limit, alpha=alpha, min_sim=min_sim, db=db)


@app.post("/api/admin/reindex", dependencies=[Depends(require_api_key)])
async def admin_reindex(db: aiosqlite.Connection = Depends(get_db)):  # type: ignore
    """On-demand ANN maintenance: drain pending embeds, backfill missing
    vectors, rebuild the annoy index only if rows were written (drift), then
    scan freshly embedded rows for near-dup merge suggestions (Phase 4)."""
    wrote = await _drain_and_backfill()
    rebuilt = False
    suggestions = 0
    if wrote:
        await _rebuild_ann_index(db)
        rebuilt = True
        suggestions = await _dedup_scan()
    ann, ids = _ann_state
    return {
        "drained_and_backfilled": wrote,
        "rebuilt": rebuilt,
        "ann_indexed": len(ids) if ann is not None else 0,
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
    # verify center exists
    cur = await db.execute("SELECT id FROM entities WHERE id = ?", (center,))
    if not await cur.fetchone():
        raise HTTPException(status_code=404, detail="center not found")
    # BFS windowed via recursive CTE on graph hops
    # weight filter in edge traversal
    # order final nodes by max edge weight along path desc to keep limit deterministic
    ns_filter_nodes = " AND e.namespace = ? " if namespace else ""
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
    WHERE 1=1 {ns_filter_nodes}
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

        query_tier_ns = """
            SELECT m.tier, COALESCE(m.namespace, 'unknown') as ns, COUNT(*) count
            FROM memories AS m GROUP BY m.tier, COALESCE(m.namespace, 'unknown');
        """
        cur = await db.execute(query_tier_ns)
        tier_data = await cur.fetchall()
        stats['tier_counts'] = [dict(row) for row in tier_data]

        query_agents = """
            SELECT COALESCE(agent,'Unknown') as a, COUNT(*)
            FROM memories m GROUP BY agent;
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
    cur = await db.execute("""
        SELECT strftime('%Y-%m-%d', datetime(created_at, 'unixepoch')) as day, COUNT(*)
        FROM memories GROUP BY day ORDER BY day DESC LIMIT 30;
    """)
    return {"timeline": [dict(row) for row in await cur.fetchall()]}


@app.post("/api/reflect", dependencies=[Depends(require_api_key)])
async def reflect(namespace: str = Query(default="world"), goal: Optional[str] = None, db: aiosqlite.Connection = Depends(get_db)):  # type: ignore
    # v1: queue only, no LLM call - usable before windows llamacpp is ready
    rid = new_id()
    ts = now_ts()
    await db.execute("INSERT INTO reflect_queue(id, namespace, goal, status, created_at, updated_at) VALUES (?,?,?,?,?,?)", (rid, namespace, goal, "pending", ts, ts))
    await db.commit()
    return {"id": rid, "status": "pending", "namespace": namespace, "queued_at": ts, "note": "Waiting for processing"}


@app.get("/api/reflect/{rid}", dependencies=[Depends(require_api_key)])
async def reflect_status(rid: str, db: aiosqlite.Connection = Depends(get_db)):  # type: ignore
    cur = await db.execute("SELECT * FROM reflect_queue WHERE id=?", (rid,))
    row = await cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Job not found")

    d = dict(row)
    status = d['status']

    # Add status-specific fields while preserving all original columns (backward compatible).
    if status == 'pending':
        d['note'] = "Waiting for processing"
    elif status == 'processing':
        d['started_at'] = d['updated_at']
    elif status == 'done':
        result_preview = d['result'][:200] if d.get('result') else None
        d['result_preview'] = result_preview
        d['completed_at'] = d['updated_at']
    elif status == 'failed':
        d.setdefault('attempts', 0)
        d['last_attempt_at'] = d['updated_at']

    return d


@app.get("/api/reflect", dependencies=[Depends(require_api_key)])
async def reflect_list(namespace: Optional[str] = None, db=Depends(get_db)):  # type: ignore
    sql = "SELECT * FROM reflect_queue"
    params: list = []
    if namespace:
        sql += " WHERE namespace = ?"
        params.append(namespace)
    sql += " ORDER BY created_at DESC LIMIT 20"
    cur = await db.execute(sql, params)
    rows = await cur.fetchall()

    enriched = []
    for r in rows:
        d = dict(r)
        status = d['status']
        if status == 'done' and d.get('result'):
            d['result_preview'] = d['result'][:200]
            del d['result']  # Avoid sending full result in list view
        elif status == 'failed':
            d.setdefault('attempts', 0)
        enriched.append(d)

    return {"jobs": enriched}


@app.get("/export")
async def export_snapshot(namespace: Optional[str] = None, format: str = Query(default="json", pattern="^(json|md)$"), db=Depends(get_db)):  # type: ignore
    sql = "SELECT * FROM memories"
    params: list = []
    if namespace:
        sql += " WHERE namespace = ?"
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
