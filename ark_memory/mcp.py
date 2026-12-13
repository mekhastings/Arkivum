"""Ark Memory MCP Server - usable by any agent (mixture of REST + MCP).

Supports:
- stdio: `python -m ark_memory.mcp --stdio` (or `uvx ark-memory` style) - talks to ARK_MEMORY_URL (default http://127.0.0.1:8765) via HTTP, so agents share the memory server DB without opening the file
- http: `python -m ark_memory.mcp --http --port 8766` - Streamable HTTP at /mcp
- embedded: mounted in FastAPI at /mcp via app.py lifespan (direct DB, no hop)

Tools (mixture of REST + graph):
- remember/retain, recall, feedback, merge, graph_ego, reflect, status, boot

All tools work via HTTP proxy if ARK_MEMORY_URL is set, else direct aiosqlite (on the server host).
"""
from __future__ import annotations

import json
import os
import re
import sys
from typing import Annotated, Optional

import aiosqlite
import httpx

# reuse DB pragmas/schema - avoid circular import with app.py
from .db import HDD_PRAGMAS, SCHEMA, new_id, now_ts
# Phase 3: shared namespace resolution (.ark-project upward walk > ARK_PROJECT > world)
from .util import content_hash, resolve_namespace
from .redaction import scrim_content

_SHARED_MEM_URI = "file:arkmem_shared?mode=memory&cache=shared"
def _sanitize_fts_query(q: str) -> str:
    _san = re.compile(r"[^a-zA-Z0-9_\-]+")
    parts = [f'"{_san.sub("", t)}"' for t in q.strip().split() if _san.sub("", t)]
    return " AND ".join(parts)
# use local wrapper to allow override in tests
def sanitize_fts_query(q: str) -> str:
    return _sanitize_fts_query(q)
def _resolve_db_file() -> str | None:
    """Local DB file for direct mode: ARK_DB when set to a real path, else
    ARK_DATA_DIR/memory.db (ARK_DATA_DIR defaults to ./data) when that file
    exists. None -> no local DB file (proxy or ephemeral in-memory mode)."""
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

# MCP server (mcp>=2)
try:
    from mcp.server.mcpserver import MCPServer
except ImportError:
    MCPServer = None  # type: ignore

def _use_http_proxy() -> str | None:
    url = os.getenv("ARK_MEMORY_URL") or os.getenv("ARK_MEM_URL")
    if url:
        return url.rstrip("/")
    # Role detection (generic, no hardcoded server paths): direct DB mode when
    # ARK_DIRECT=1 is set, or when a local DB file exists (ARK_DB, or
    # ARK_DATA_DIR/memory.db -- ARK_DATA_DIR defaults to ./data). On the
    # server host that is the fast no-hop path; everywhere else, proxy.
    if (os.getenv("ARK_DIRECT") or "").strip().lower() in ("1", "true", "yes"):
        return None
    if _resolve_db_file() is not None:
        return None
    # Default: proxy to the memory server (localhost default; override with
    # ARK_MEMORY_URL / ARK_MEM_URL) so remote agents auto-proxy.
    return "http://127.0.0.1:8765"

async def _http_get(path: str, params: dict | None = None):
    base = _use_http_proxy()
    assert base
    url = f"{base}{path}"
    async with httpx.AsyncClient(timeout=10.0) as c:
        r = await c.get(url, params=params, headers=_http_headers())
        r.raise_for_status()
        return r.json()

async def _http_post(path: str, json_data: dict | None = None, params: dict | None = None):
    base = _use_http_proxy()
    assert base
    url = f"{base}{path}"
    async with httpx.AsyncClient(timeout=10.0) as c:
        r = await c.post(url, json=json_data, params=params, headers=_http_headers())
        r.raise_for_status()
        return r.json()

def _http_headers():
    h = {}
    k = os.getenv("ARK_API_KEY")
    if k:
        h["X-API-Key"] = k
    return h

def _proxy_error_json(exc: Exception, **extra) -> str:
    """WP2: structured JSON for proxy-call failures instead of letting
    raise_for_status propagate (FastMCP masks it as "Error executing tool").
    Extracts FastAPI {"detail": ...} from the response body; falls back to
    str(exc). Carries http_status when the failure is an HTTPStatusError."""
    out: dict = {"error": str(exc)}
    if isinstance(exc, httpx.HTTPStatusError):
        out["http_status"] = exc.response.status_code
        try:
            body = exc.response.json()
            if isinstance(body, dict) and body.get("detail"):
                out["error"] = body["detail"]
        except Exception:
            pass
    out.update(extra)
    return json.dumps(out, ensure_ascii=False)

# direct DB helpers (server host / direct mode)
def _recall_low_confidence(results: list) -> bool:
    """WP-P parity with the proxy recall (app.py:1281, low_confidence formula): true iff results are
    non-empty and EVERY row is ANN-only (source=="vector"). Mixed or BM25-only
    (source "fts"/"fts+vector") results are authoritative -> False."""
    return bool(results) and all(r.get("source") == "vector" for r in results)

async def _db_execute(sql, params=()):
    db_path = get_db_path()
    db = await aiosqlite.connect(db_path, uri=True) if db_path.startswith("file:") else await aiosqlite.connect(db_path)
    db.row_factory = aiosqlite.Row
    for pragma in HDD_PRAGMAS:
        try:
            await db.execute(pragma)
        except Exception:
            pass
    await db.executescript(SCHEMA)
    return db

def create_mcp_server() -> "MCPServer":
    if MCPServer is None:
        raise RuntimeError("mcp package not installed: pip install mcp")
    server = MCPServer(name="ark-memory", title="Ark Memory", description="Shared 3-layer agent memory (WAL+FTS5+BFS)", version="0.1.115")

    @server.tool(description="Save memory - tier working/episodic honored; core/procedural server-gated via kind; learned promotion-only (see tier_transition_logic.md). Response carries requested_tier/tier_adjusted. namespace world|coding|music|art|visual-media|planning|project:slug")
    async def remember(
        content: Annotated[str, "memory text, 1..10000 chars"],
        namespace: Annotated[Optional[str], "defaults: .ark-project > ARK_PROJECT env > world"] = None,
        tier: Annotated[str, "working|episodic honored; core/procedural gated via kind; learned promotion-only"] = "episodic",
        kind: Annotated[str, "fact|event|preference|decision"] = "fact",
        agent: Annotated[Optional[str], "opencode|codex|custom"] = None,
        ttl_seconds: Annotated[Optional[int], "TTL for working tier, null durable"] = None,
        importance: Annotated[float, "0.0-1.0"] = 0.5,
        metadata: Annotated[Optional[dict], "extra json"] = None,
    ) -> str:
        namespace = resolve_namespace(namespace)
        if _use_http_proxy():
            try:
                out = await _http_post("/api/retain", json_data={
                    "content": content, "namespace": namespace, "tier": tier, "kind": kind,
                    "agent": agent, "ttl_seconds": ttl_seconds, "importance": importance, "metadata": metadata
                })
            except httpx.HTTPStatusError as e:
                return _proxy_error_json(e)
            return json.dumps(out)
        # direct DB
        # Phase 1 parity: never_persist refusal + secret scrim BEFORE the
        # dedup hash, mirroring /api/retain (this path runs on the writer
        # host and in embedded /mcp mode -- it must not store cleartext).
        if isinstance(metadata, dict) and metadata.get("never_persist") is True:
            return json.dumps({"error": "never_persist=true: memory refused; nothing stored. Client must drop it locally."})
        content, redacted_types = scrim_content(content)
        db = await _db_execute("")
        try:
            mid = new_id()
            ts = now_ts()
            meta = json.dumps(metadata) if metadata else None
            # Mirror server /api/retain invariants so direct-mode rows (server host)
            # participate in exact-dedup and hybrid recall. Column/table guards
            # keep pre-migration DBs and raw-SCHEMA tests working.
            cur_cols = await db.execute("PRAGMA table_info(memories)")
            mem_cols = [r[1] for r in await cur_cols.fetchall()]
            h = content_hash(content)
            if "hash_sha256" in mem_cols:
                sup_col = " AND superseded_by IS NULL" if "superseded_by" in mem_cols else ""
                # Phase 2 parity: tombstoned rows do not block a re-retain.
                del_col = " AND deleted_at IS NULL" if "deleted_at" in mem_cols else ""
                cur_d = await db.execute(
                    f"SELECT id FROM memories WHERE hash_sha256 = ? AND namespace = ?{sup_col}{del_col} LIMIT 1",
                    (h, namespace),
                )
                dup = await cur_d.fetchone()
                if dup is not None:
                    return json.dumps({"id": dup["id"], "duplicate": True, "redacted": bool(redacted_types)})
            cols = "id,tier,namespace,agent,kind,content,metadata_json,importance,created_at,updated_at,ttl_seconds"
            vals: list = [mid, tier, namespace, agent, kind, content, meta, importance, ts, ts, ttl_seconds]
            if "hash_sha256" in mem_cols:
                cols += ",hash_sha256"
                vals.append(h)
            placeholders = ",".join("?" for _ in vals)
            await db.execute(f"INSERT INTO memories({cols}) VALUES ({placeholders})", vals)
            import re as _re
            for m in _re.findall(r"@(\w+)", content):
                eid = f"{namespace}:{m.lower()}"
                await db.execute("INSERT OR IGNORE INTO entities(id,label,type,namespace,memory_id) VALUES (?,?,?,?,?)", (eid, m, "mention", namespace, mid))
            cur_t = await db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='ann_index_pending'")
            if await cur_t.fetchone():
                await db.execute("INSERT OR IGNORE INTO ann_index_pending(id, created_at) VALUES (?,?)", (mid, ts))
            await db.commit()
            return json.dumps({"id": mid, "duplicate": False, "redacted": bool(redacted_types)})
        finally:
            await db.close()

    @server.tool(description="Targeted BM25 recall - AND semantics, use namespace to avoid extra stuff. Returns {results:[{id,tier,namespace,content,score,source}],low_confidence}. Rows carry source in {fts, fts+vector, vector}; top-level low_confidence when all rows are vector-only.")
    async def recall(
        q: Annotated[str, "query, 1..500 chars, multi-token uses AND"],
        namespace: Annotated[Optional[str], "filter by namespace"] = None,
        tier: Annotated[Optional[str], "filter by tier"] = None,
        limit: Annotated[int, "1..100, default 20"] = 20,
    ) -> str:
        namespace = resolve_namespace(namespace)
        if _use_http_proxy():
            params = {"q": q, "limit": str(limit)}
            if namespace: params["namespace"] = namespace
            if tier: params["tier"] = tier
            try:
                out = await _http_get("/api/recall", params=params)
            except httpx.HTTPStatusError as e:
                return _proxy_error_json(e)
            return json.dumps(out, ensure_ascii=False)
        # direct DB
        db = await _db_execute("")
        try:
            fts_q = sanitize_fts_query(q)
            if not fts_q:
                # Parity with proxy sanitize-empty shape (app.py:1138, /api/recall empty-query return).
                return json.dumps({"results": [], "low_confidence": False})
            sql = """SELECT m.id, m.tier, m.namespace, m.agent, m.kind, m.content, m.metadata_json, m.importance, m.created_at, m.updated_at, rank
                     FROM memories_fts JOIN memories m ON m.rowid = memories_fts.rowid WHERE memories_fts MATCH ?"""
            params = [fts_q]
            if namespace:
                sql += " AND m.namespace = ?"
                params.append(namespace)
            if tier:
                sql += " AND m.tier = ?"
                params.append(tier)
            sql += " AND (m.ttl_seconds IS NULL OR m.created_at + m.ttl_seconds > ?)"
            params.append(now_ts())
            # Phase 2: tombstoned rows never surface on the direct path either
            # (guarded: raw-SCHEMA/pre-v4 DBs lack the column). M2: superseded
            # (merged-away) rows are excluded too -- same guarded pattern as
            # the proxy (app.py:1158-1159, /api/recall superseded_by check).
            cur_c = await db.execute("PRAGMA table_info(memories)")
            _cols = [r[1] for r in await cur_c.fetchall()]
            if "deleted_at" in _cols:
                sql += " AND m.deleted_at IS NULL"
            if "superseded_by" in _cols:
                sql += " AND m.superseded_by IS NULL"
            # M2: mirror the proxy pre-sort (app.py:1172, /api/recall ORDER BY)
            # so both entry points order identically.
            sql += " ORDER BY rank * (1 + 2 * COALESCE(m.importance, 0.5)) LIMIT ?"
            params.append(limit)
            cur = await db.execute(sql, params)
            rows = await cur.fetchall()
            results = []
            for r in rows:
                meta = json.loads(r["metadata_json"]) if r["metadata_json"] else None
                # WP-P parity: the direct path is BM25-only, so every row is a
                # BM25 hit -> source "fts" (membership derivation app.py:1266-1271).
                # merge_suggestion / degraded annotations stay proxy-only by design.
                results.append({"id": r["id"], "tier": r["tier"], "namespace": r["namespace"], "agent": r["agent"], "kind": r["kind"], "content": r["content"], "metadata": meta, "importance": r["importance"], "created_at": r["created_at"], "updated_at": r["updated_at"], "score": r["rank"], "source": "fts"})
            # Same top-level flag as the proxy (app.py:1281-1282, low_confidence
            # formula); False while any fts row is present, always true here.
            return json.dumps({"results": results, "low_confidence": _recall_low_confidence(results)}, ensure_ascii=False)
        finally:
            await db.close()

    @server.tool(description="Feedback on a memory - thumbs up/down adjusts importance (clamp(importance + 0.05*score, 0, 1)). Server dedups one vote per (client IP, memory, hour).")
    async def feedback(
        memory_id: Annotated[str, "memory id from recall/boot"],
        score: Annotated[float, "thumbs: +1 up, -1 down; any value in [-1, 1]"] = 1.0,
    ) -> str:
        score = max(-1.0, min(1.0, float(score)))
        if _use_http_proxy():
            try:
                out = await _http_post("/api/feedback", json_data={"memory_id": memory_id, "score": score})
            except httpx.HTTPStatusError as e:
                # parity with the direct path's error shape (carries memory_id)
                return _proxy_error_json(e, memory_id=memory_id)
            return json.dumps(out)
        # direct DB: busy_timeout-guarded single UPDATE, same clamp as server
        db = await _db_execute("")
        try:
            cur_c = await db.execute("PRAGMA table_info(memories)")
            _del = (" AND deleted_at IS NULL"
                    if "deleted_at" in [r[1] for r in await cur_c.fetchall()] else "")
            cur = await db.execute(
                f"SELECT importance FROM memories WHERE id = ?{_del}", (memory_id,)
            )
            row = await cur.fetchone()
            if row is None:
                # tombstoned rows behave as absent (REST parity: 404).
                return json.dumps({"error": "memory not found", "memory_id": memory_id})
            imp = row["importance"] if row["importance"] is not None else 0.5
            new_imp = max(0.0, min(1.0, imp + 0.05 * score))
            await db.execute(
                "UPDATE memories SET importance = ?, updated_at = ? WHERE id = ?",
                (new_imp, now_ts(), memory_id),
            )
            await db.commit()
            return json.dumps({"status": "ok", "memory_id": memory_id, "importance": new_imp})
        finally:
            await db.close()

    @server.tool(description="Explicitly merge two memories: supersede old with new (the only path that sets superseded_by; dedup scans only suggest). Same namespace required.")
    async def merge(
        old_id: Annotated[str, "memory id to supersede"],
        new_id: Annotated[str, "canonical memory id to keep"],
    ) -> str:
        if _use_http_proxy():
            try:
                out = await _http_post("/api/merge", json_data={"old_id": old_id, "new_id": new_id})
            except httpx.HTTPStatusError as e:
                return _proxy_error_json(e)
            return json.dumps(out)
        # direct DB: same guards as POST /api/merge
        db = await _db_execute("")
        try:
            cur_cols = await db.execute("PRAGMA table_info(memories)")
            cols = [r[1] for r in await cur_cols.fetchall()]
            if "superseded_by" not in cols:
                return json.dumps({"error": "merge requires schema v3 migration"})
            if old_id == new_id:
                # self-merge would set superseded_by = own id, hiding the
                # memory from recall; same guard as POST /api/merge.
                return json.dumps({"error": "old_id and new_id must differ"})
            del_col = ", deleted_at" if "deleted_at" in cols else ""
            cur = await db.execute(
                f"SELECT id, namespace, superseded_by{del_col} FROM memories WHERE id IN (?, ?)",
                (old_id, new_id),
            )
            rows = {r["id"]: r for r in await cur.fetchall()}
            if old_id not in rows or new_id not in rows:
                return json.dumps({"error": "memory not found"})
            if del_col and (rows[old_id]["deleted_at"] is not None
                            or rows[new_id]["deleted_at"] is not None):
                # Phase 2: tombstoned ids behave as absent. Merging with a
                # tombstoned canonical would hide the old row from every read
                # path with no undo (recall excludes superseded rows).
                return json.dumps({"error": "memory not found"})
            if rows[old_id]["namespace"] != rows[new_id]["namespace"]:
                return json.dumps({"error": "cross-namespace merge refused"})
            if rows[old_id]["superseded_by"] is not None:
                return json.dumps({"error": "old memory already superseded"})
            await db.execute(
                "UPDATE memories SET superseded_by = ?, updated_at = ? WHERE id = ?",
                (new_id, now_ts(), old_id),
            )
            cur_t = await db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='merge_suggestions'")
            if await cur_t.fetchone():
                await db.execute(
                    "UPDATE merge_suggestions SET status = 'merged' WHERE old_id = ? AND new_id = ? AND status = 'pending'",
                    (old_id, new_id),
                )
            await db.commit()
            return json.dumps({"status": "merged", "old_id": old_id, "new_id": new_id})
        finally:
            await db.close()

    @server.tool(description="Windowed graph BFS from center entity id {namespace}:{mention} - entities are extracted from @mentions only and v1 has no edge writer, so the ego window is typically the center node alone. hops=1..3 limit 1..200, avoids >1000 node dump")
    async def graph_ego(
        center: Annotated[str, "entity id, e.g. coding:foo"],
        hops: Annotated[int, "1..3"] = 2,
        limit: Annotated[int, "1..200"] = 80,
        namespace: Annotated[Optional[str], "filter"] = None,
        min_weight: Annotated[float, "0.0+"] = 0.0,
    ) -> str:
        if _use_http_proxy():
            params = {"center": center, "hops": str(hops), "limit": str(limit), "min_weight": str(min_weight)}
            if namespace: params["namespace"] = namespace
            try:
                out = await _http_get("/api/graph/ego", params=params)
            except httpx.HTTPStatusError as e:
                return _proxy_error_json(e, center=center)
            return json.dumps(out, ensure_ascii=False)
        db = await _db_execute("")
        try:
            # Phase 2 parity with REST /api/graph/ego: tombstoned memories are
            # absent -- so is an entity whose source memory is tombstoned
            # (center check below + the node filter in the window query).
            cur_c = await db.execute("PRAGMA table_info(memories)")
            _has_del = "deleted_at" in [r[1] for r in await cur_c.fetchall()]
            center_sql = "SELECT 1 FROM entities WHERE id = ?"
            if _has_del:
                center_sql += (
                    " AND (memory_id IS NULL OR NOT EXISTS "
                    "(SELECT 1 FROM memories m WHERE m.id = entities.memory_id "
                    "AND m.deleted_at IS NOT NULL))"
                )
            cur = await db.execute(center_sql, (center,))
            if not await cur.fetchone():
                return json.dumps({"error": "center not found", "center": center})
            ns_filter = " AND e.namespace = ? " if namespace else ""
            tomb_filter = (
                " AND (e.memory_id IS NULL OR NOT EXISTS "
                "(SELECT 1 FROM memories m WHERE m.id = e.memory_id "
                "AND m.deleted_at IS NOT NULL))"
                if _has_del else ""
            )
            sql = f"""
            WITH RECURSIVE bfs(node, depth, best_weight) AS (
              SELECT ?, 0, 9999.0 UNION
              SELECT l.dst, bfs.depth+1, MIN(bfs.best_weight, l.weight) FROM bfs JOIN links l ON l.src = bfs.node WHERE bfs.depth < ? AND l.weight >= ?
              UNION SELECT l.src, bfs.depth+1, MIN(bfs.best_weight, l.weight) FROM bfs JOIN links l ON l.dst = bfs.node WHERE bfs.depth < ? AND l.weight >= ?
            ), distinct_nodes AS (SELECT node AS id, MIN(depth) as depth, MAX(best_weight) as best_weight FROM bfs GROUP BY node)
            SELECT e.id, e.label, e.type, e.namespace, dn.depth, dn.best_weight FROM distinct_nodes dn JOIN entities e ON e.id = dn.id WHERE 1=1 {ns_filter}{tomb_filter} ORDER BY dn.depth ASC, dn.best_weight DESC LIMIT ?
            """
            params = [center, hops, min_weight, hops, min_weight]
            if namespace: params.append(namespace)
            params.append(limit)
            cur = await db.execute(sql, params)
            nodes = await cur.fetchall()
            node_ids = [r["id"] for r in nodes]
            if not node_ids:
                return json.dumps({"nodes": [], "edges": [], "center": center, "hops": hops})
            placeholders = ",".join("?" for _ in node_ids)
            edge_sql = f"SELECT src, dst, label, weight FROM links WHERE src IN ({placeholders}) AND dst IN ({placeholders}) AND weight >= ?"
            edge_params = node_ids + node_ids + [min_weight]
            cur = await db.execute(edge_sql, edge_params)
            edges = await cur.fetchall()
            return json.dumps({"center": center, "hops": hops, "nodes": [{"id": r["id"], "label": r["label"], "type": r["type"], "namespace": r["namespace"], "depth": r["depth"]} for r in nodes], "edges": [{"src": r["src"], "dst": r["dst"], "label": r["label"], "weight": r["weight"]} for r in edges]}, ensure_ascii=False)
        finally:
            await db.close()

    @server.tool(description="Queue reflect synthesis (v1 pending, worker calls LLM when healthy)")
    async def reflect(
        namespace: Annotated[str, "world|coding|..."] = "world",
        goal: Annotated[Optional[str], "synthesis goal"] = None,
    ) -> str:
        if _use_http_proxy():
            try:
                out = await _http_post("/api/reflect", params={"namespace": namespace, "goal": goal} if goal else {"namespace": namespace})
            except httpx.HTTPStatusError as e:
                return _proxy_error_json(e)
            return json.dumps(out, ensure_ascii=False)
        db = await _db_execute("")
        try:
            rid = new_id(); ts = now_ts()
            await db.execute("INSERT INTO reflect_queue(id, namespace, goal, status, created_at, updated_at) VALUES (?,?,?,?,?,?)", (rid, namespace, goal, "pending", ts, ts))
            await db.commit()
            return json.dumps({"id": rid, "status": "pending", "namespace": namespace})
        finally:
            await db.close()

    @server.tool(description="Health + counts for boot")
    async def status() -> str:
        if _use_http_proxy():
            try:
                out = await _http_get("/healthz")
                return json.dumps(out, ensure_ascii=False)
            except httpx.HTTPStatusError as e:
                return _proxy_error_json(e, status="proxy_error")
            except Exception as e:
                return json.dumps({"status": "proxy_error", "error": str(e)})
        db = await _db_execute("")
        try:
            cur_c = await db.execute("PRAGMA table_info(memories)")
            _w = (" WHERE deleted_at IS NULL"
                  if "deleted_at" in [r[1] for r in await cur_c.fetchall()] else "")
            cur = await db.execute(f"SELECT COUNT(*) as c FROM memories{_w}")
            c = (await cur.fetchone())["c"]
            return json.dumps({"status": "ok", "version": "0.1.115", "memories": c, "mode": "direct"})
        finally:
            await db.close()

    @server.tool(description="Boot - recent memories for namespace, for agent startup context injection")
    async def boot(
        namespace: Annotated[Optional[str], "defaults: .ark-project > ARK_PROJECT env > world"] = None,
        limit: Annotated[int, "1..100"] = 20,
    ) -> str:
        namespace = resolve_namespace(namespace)
        if _use_http_proxy():
            # use export as boot source
            try:
                base = _use_http_proxy()
                url = f"{base}/export"
                params = {}
                if namespace: params["namespace"] = namespace
                params["format"] = "json"
                async with httpx.AsyncClient(timeout=10.0) as c:
                    r = await c.get(url, params=params, headers=_http_headers())
                    r.raise_for_status()
                    data = r.json()
                    # data is list[mem]
                    data = sorted(data, key=lambda x: x.get("created_at", 0), reverse=True)[:limit]
                    return json.dumps({"memories": data}, ensure_ascii=False)
            except Exception as e:
                return json.dumps({"error": str(e)})
        db = await _db_execute("")
        try:
            # Phase 2: dump LIVE rows only (mirrors /export's tombstone filter)
            # with an explicit column list -- SELECT * would drag the vec BLOB
            # into json.dumps (bytes are not serializable; same class as the
            # /export P1 fix).
            cur_c = await db.execute("PRAGMA table_info(memories)")
            _mem_cols = [r[1] for r in await cur_c.fetchall()]
            where = []
            if "deleted_at" in _mem_cols:
                where.append("deleted_at IS NULL")
            if namespace:
                where.append("namespace = ?")
            sql = "SELECT " + ", ".join(c for c in _mem_cols if c != "vec") + " FROM memories"
            if where:
                sql += " WHERE " + " AND ".join(where)
            params = []
            if namespace:
                params.append(namespace)
            sql += " ORDER BY created_at DESC LIMIT ?"
            params.append(limit)
            cur = await db.execute(sql, params)
            rows = await cur.fetchall()
            return json.dumps({"memories": [dict(r) for r in rows]}, ensure_ascii=False)
        finally:
            await db.close()

    return server

# singleton for FastAPI mount
_mcp_server = None
def get_mcp_server():
    global _mcp_server
    if _mcp_server is None:
        _mcp_server = create_mcp_server()
    return _mcp_server

# CLI entrypoints - v2 MCPServer uses sync run(transport=...)
if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Ark Memory MCP Server - mixture: stdio for local, http for network")
    parser.add_argument("--stdio", action="store_true", help="stdio transport (default)")
    parser.add_argument("--http", action="store_true", help="Streamable HTTP transport")
    parser.add_argument("--port", type=int, default=8766, help="HTTP port for --http")
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()

    server = create_mcp_server()
    if args.http:
        print(f"Ark MCP HTTP at http://{args.host}:{args.port}/mcp (proxy={'ON' if _use_http_proxy() else 'direct'})", file=sys.stderr)
        server.run(transport="streamable-http", host=args.host, port=args.port)
    else:
        # stdio is default for any agent (opencode, Claude, etc.)
        print(f"Ark MCP stdio (proxy={_use_http_proxy() or 'direct'})", file=sys.stderr)
        server.run(transport="stdio")
