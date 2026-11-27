from __future__ import annotations

import json
import os
import re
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
from .models import RetainRequest, Tier
from .schema_migration import apply_schema_migration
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
    db_path = get_db_path()
    await asyncio.to_thread(apply_schema_migration, db_path)
    yield
    global _keepalive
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
    
    await db.execute(
        "INSERT INTO memories(id,tier,namespace,agent,kind,content,metadata_json,importance,created_at,updated_at,ttl_seconds) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (mid, target_tier, req.namespace, req.agent, req.kind, req.content, meta, req.importance, ts, ts, req.ttl_seconds),
    )
    # naive entity extraction for v1: hashtags and @mentions
    entities = []
    for m in re.findall(r"@(\w+)", req.content):
        eid = f"{req.namespace}:{m.lower()}"
        entities.append((eid, m, "mention", req.namespace, mid))
    # insert entities ignore
    for eid, label, typ, ns, mem_id in entities:
        await db.execute("INSERT OR IGNORE INTO entities(id,label,type,namespace,memory_id) VALUES (?,?,?,?,?)", (eid, label, typ, ns, mem_id))
    await db.commit()
    return {"id": mid}


@app.get("/api/recall", dependencies=[Depends(require_api_key)])
async def recall(
    q: str = Query(min_length=1, max_length=500),
    namespace: Optional[str] = None,
    tier: Optional[Tier] = None,
    limit: int = Query(default=20, ge=1, le=100),
    db: aiosqlite.Connection = Depends(get_db),  # type: ignore
):
    fts_q = sanitize_fts_query(q)
    if not fts_q:
        return {"results": []}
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
    # TTL expiry: hide expired working mems (created_at + ttl < now)
    sql += " AND (m.ttl_seconds IS NULL OR m.created_at + m.ttl_seconds > ?)"
    params.append(now_ts())
    sql += " ORDER BY rank LIMIT ?"
    params.append(limit)
    cur = await db.execute(sql, params)
    rows = await cur.fetchall()
    results = []
    for r in rows:
        meta = json.loads(r["metadata_json"]) if r["metadata_json"] else None
        results.append({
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
            "score": r["rank"],
        })
    return {"results": results}


@app.get("/api/search", dependencies=[Depends(require_api_key)])
async def search_alias(q: str, namespace: Optional[str] = None, tier: Optional[Tier] = None, limit: int = 20, db=Depends(get_db)):  # type: ignore
    return await recall(q=q, namespace=namespace, tier=tier, limit=limit, db=db)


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
