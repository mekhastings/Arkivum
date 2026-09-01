"""Ark Memory MCP Server - usable by any agent (mixture of REST + MCP).

Supports:
- stdio: `python -m ark_memory.mcp --stdio` (or `uvx ark-memory` style) - talks to ARK_MEMORY_URL (default http://127.0.0.1:8765) via HTTP, so local agents share memory-server DB without opening file
- http: `python -m ark_memory.mcp --http --port 8766` - Streamable HTTP at /mcp
- embedded: mounted in FastAPI at /mcp via app.py lifespan (direct DB, no hop)

Tools (mixture of REST + graph):
- remember/retain, recall, graph_ego, reflect, status, boot

All tools work via HTTP proxy if ARK_MEMORY_URL is set, else direct aiosqlite (for memory-server).
"""
from __future__ import annotations

import json
import os
import re
import sys
from typing import Annotated, Optional

import aiosqlite

# reuse DB pragmas/schema - avoid circular import with app.py
from .db import HDD_PRAGMAS, SCHEMA, new_id, now_ts

_SHARED_MEM_URI = "file:arkmem_shared?mode=memory&cache=shared"
def _sanitize_fts_query(q: str) -> str:
    _san = re.compile(r"[^a-zA-Z0-9_\-]+")
    parts = [f'"{_san.sub("", t)}"' for t in q.strip().split() if _san.sub("", t)]
    return " AND ".join(parts)
# use local wrapper to allow override in tests
def sanitize_fts_query(q: str) -> str:
    return _sanitize_fts_query(q)
def get_db_path() -> str:
    raw = os.getenv("ARK_DB")
    if not raw or raw == ":memory:":
        return _SHARED_MEM_URI
    return raw

# MCP server (mcp>=2)
try:
    from mcp.server.mcpserver import MCPServer
except ImportError:
    MCPServer = None  # type: ignore

# keep legacy export for tests
MCP_TOOLS = [
    {"name": "remember", "description": "retain memory", "inputSchema": {"type": "object", "properties": {"namespace": {"type": "string"}, "content": {"type": "string"}, "tier": {"type": "string"}, "ttl_seconds": {"type": ["integer","null"]}}, "required": ["content"]}},
    {"name": "recall", "description": "BM25 recall (AND, targeted)", "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}, "namespace": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["q"]}},
    {"name": "graph_ego", "description": "windowed graph BFS", "inputSchema": {"type": "object", "properties": {"center": {"type": "string"}, "hops": {"type": "integer"}, "limit": {"type": "integer"}}, "required": ["center"]}},
    {"name": "reflect", "description": "queue reflect synthesis (no LLM in v1, 202 pending)", "inputSchema": {"type": "object", "properties": {"namespace": {"type": "string"}, "goal": {"type": "string"}}, "required": []}},
    {"name": "status", "description": "health + counts", "inputSchema": {"type": "object", "properties": {}, "required": []}},
    {"name": "boot", "description": "bootstrap recent memories for agent start", "inputSchema": {"type": "object", "properties": {"namespace": {"type": "string"}, "limit": {"type": "integer"}}, "required": []}},
]

def _use_http_proxy() -> str | None:
    url = os.getenv("ARK_MEMORY_URL") or os.getenv("ARK_MEM_URL")
    if url:
        return url.rstrip("/")
    # if we are NOT on memory-server (no /opt/ark-memory) and ARK_DB not set, default to memory-server LAN
    # but on memory-server itself, use direct DB (faster, no hop)
    if os.path.exists("/opt/ark-memory/memory.db"):
        return None
    # default proxy to live memory-server if reachable (mixture: remote agents auto-proxy)
    return "http://127.0.0.1:8765"

async def _http_get(path: str, params: dict | None = None):
    import httpx
    base = _use_http_proxy()
    assert base
    url = f"{base}{path}"
    async with httpx.AsyncClient(timeout=10.0) as c:
        r = await c.get(url, params=params, headers=_http_headers())
        r.raise_for_status()
        return r.json()

async def _http_post(path: str, json_data: dict | None = None, params: dict | None = None):
    import httpx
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

# direct DB helpers (memory-server)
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
    server = MCPServer(name="ark-memory", title="Ark Memory", description="Shared 3-layer agent memory (WAL+FTS5+BFS)", version="0.1.0")

    @server.tool(description="Save memory - tier working/episodic/learned/core/procedural, namespace world|coding|music|art|visual-media|planning|project:slug")
    async def remember(
        content: Annotated[str, "memory text, 1..10000 chars"],
        namespace: Annotated[str, "world|coding|music|art|...|project:slug"] = "world",
        tier: Annotated[str, "working|episodic|learned|core|procedural"] = "episodic",
        kind: Annotated[str, "fact|event|preference|decision"] = "fact",
        agent: Annotated[Optional[str], "opencode|codex|custom"] = None,
        ttl_seconds: Annotated[Optional[int], "TTL for working tier, null durable"] = None,
        importance: Annotated[float, "0.0-1.0"] = 0.5,
        metadata: Annotated[Optional[dict], "extra json"] = None,
    ) -> str:
        if _use_http_proxy():
            out = await _http_post("/api/retain", json_data={
                "content": content, "namespace": namespace, "tier": tier, "kind": kind,
                "agent": agent, "ttl_seconds": ttl_seconds, "importance": importance, "metadata": metadata
            })
            return json.dumps(out)
        # direct DB
        db = await _db_execute("")
        try:
            mid = new_id()
            ts = now_ts()
            meta = json.dumps(metadata) if metadata else None
            await db.execute(
                "INSERT INTO memories(id,tier,namespace,agent,kind,content,metadata_json,importance,created_at,updated_at,ttl_seconds) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (mid, tier, namespace, agent, kind, content, meta, importance, ts, ts, ttl_seconds),
            )
            import re as _re
            for m in _re.findall(r"@(\w+)", content):
                eid = f"{namespace}:{m.lower()}"
                await db.execute("INSERT OR IGNORE INTO entities(id,label,type,namespace,memory_id) VALUES (?,?,?,?,?)", (eid, m, "mention", namespace, mid))
            await db.commit()
            return json.dumps({"id": mid})
        finally:
            await db.close()

    @server.tool(description="Targeted BM25 recall - AND semantics, use namespace to avoid extra stuff. Returns {results:[{id,tier,namespace,content,score}]}")
    async def recall(
        q: Annotated[str, "query, 1..500 chars, multi-token uses AND"],
        namespace: Annotated[Optional[str], "filter by namespace"] = None,
        tier: Annotated[Optional[str], "filter by tier"] = None,
        limit: Annotated[int, "1..100, default 20"] = 20,
    ) -> str:
        if _use_http_proxy():
            params = {"q": q, "limit": str(limit)}
            if namespace: params["namespace"] = namespace
            if tier: params["tier"] = tier
            out = await _http_get("/api/recall", params=params)
            return json.dumps(out, ensure_ascii=False)
        # direct DB
        db = await _db_execute("")
        try:
            fts_q = sanitize_fts_query(q)
            if not fts_q:
                return json.dumps({"results": []})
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
            sql += " ORDER BY rank LIMIT ?"
            params.append(limit)
            cur = await db.execute(sql, params)
            rows = await cur.fetchall()
            results = []
            for r in rows:
                meta = json.loads(r["metadata_json"]) if r["metadata_json"] else None
                results.append({"id": r["id"], "tier": r["tier"], "namespace": r["namespace"], "agent": r["agent"], "kind": r["kind"], "content": r["content"], "metadata": meta, "importance": r["importance"], "created_at": r["created_at"], "score": r["rank"]})
            return json.dumps({"results": results}, ensure_ascii=False)
        finally:
            await db.close()

    @server.tool(description="Windowed graph BFS - ego window hops=1..3 limit 1..200, avoids >1000 node dump")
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
            out = await _http_get("/api/graph/ego", params=params)
            return json.dumps(out, ensure_ascii=False)
        db = await _db_execute("")
        try:
            cur = await db.execute("SELECT id FROM entities WHERE id = ?", (center,))
            if not await cur.fetchone():
                return json.dumps({"error": "center not found", "center": center})
            ns_filter = " AND e.namespace = ? " if namespace else ""
            sql = f"""
            WITH RECURSIVE bfs(node, depth, best_weight) AS (
              SELECT ?, 0, 9999.0 UNION
              SELECT l.dst, bfs.depth+1, MIN(bfs.best_weight, l.weight) FROM bfs JOIN links l ON l.src = bfs.node WHERE bfs.depth < ? AND l.weight >= ?
              UNION SELECT l.src, bfs.depth+1, MIN(bfs.best_weight, l.weight) FROM bfs JOIN links l ON l.dst = bfs.node WHERE bfs.depth < ? AND l.weight >= ?
            ), distinct_nodes AS (SELECT node AS id, MIN(depth) as depth, MAX(best_weight) as best_weight FROM bfs GROUP BY node)
            SELECT e.id, e.label, e.type, e.namespace, dn.depth, dn.best_weight FROM distinct_nodes dn JOIN entities e ON e.id = dn.id WHERE 1=1 {ns_filter} ORDER BY dn.depth ASC, dn.best_weight DESC LIMIT ?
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
            out = await _http_post("/api/reflect", params={"namespace": namespace, "goal": goal} if goal else {"namespace": namespace})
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
            except Exception as e:
                return json.dumps({"status": "proxy_error", "error": str(e)})
        db = await _db_execute("")
        try:
            cur = await db.execute("SELECT COUNT(*) as c FROM memories")
            c = (await cur.fetchone())["c"]
            return json.dumps({"status": "ok", "version": "0.1.0", "memories": c, "mode": "direct"})
        finally:
            await db.close()

    @server.tool(description="Boot - recent memories for namespace, for agent startup context injection")
    async def boot(
        namespace: Annotated[Optional[str], "filter, e.g. world|coding|project:slug"] = None,
        limit: Annotated[int, "1..100"] = 20,
    ) -> str:
        if _use_http_proxy():
            # use export as boot source
            try:
                import httpx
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
            sql = "SELECT * FROM memories"
            params = []
            if namespace:
                sql += " WHERE namespace = ?"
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
