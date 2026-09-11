# API reference

Base URL: `http://127.0.0.1:8765` (prod) · dev mirrors on `:8766`. Auth: `X-API-Key` header if `ARK_API_KEY` is set (hook sends it automatically).

## REST

| Method | Path | What it does |
|--------|------|--------------|
| `POST` | `/api/retain` | store a memory → `{id}` |
| `GET` | `/api/recall?q=&namespace=&tier=&limit=20` | targeted BM25 `AND` recall + `rank` |
| `GET` | `/api/search` | alias of `/api/recall` |
| `GET` | `/api/graph/ego?center=&hops=1..3&limit=80&namespace=&min_weight=` | windowed BFS ego graph |
| `POST` | `/api/reflect?namespace=&goal=` | enqueue consolidation job (`pending`) |
| `GET` | `/api/reflect` · `/api/reflect/{id}` | list / status of reflect jobs |
| `GET` | `/export?namespace=&format=json\|md` | snapshot (hook `--boot` uses this) |
| `POST` | `/mcp` | MCP Streamable HTTP endpoint |
| `GET` | `/hook.py` `/skill.md` `/install.py` `/install.sh` `/install.ps1` | replicable client files |
| `GET` | `/healthz` `/ui` | health JSON · graph explorer UI |

### retain

```bash
curl -X POST http://127.0.0.1:8765/api/retain -H 'Content-Type: application/json' \
  -d '{"namespace":"world","tier":"core","content":"I prefer dark mode, 2-space, no emoji","kind":"preference"}'
# -> {"id":"..."}
```

Fields: `tier, namespace, content, kind, agent, ttl_seconds, metadata, importance`. Omit `tier` → auto-classified. `@Mentions` in `content` create graph entities/links.

### recall

```bash
curl "http://127.0.0.1:8765/api/recall?q=dark%20mode&namespace=world&limit=5" | jq
# -> {"results":[{"tier":"core","namespace":"world","content":"I prefer...","score":-0.8}]}
```

Multi-token `q` compiles to FTS5 `AND`; add `namespace` / `tier` to scope. `score` is BM25 `rank` (more negative = better).

### graph_ego

```bash
curl -X POST http://127.0.0.1:8765/api/retain -H 'Content-Type: application/json' \
  -d '{"namespace":"coding","content":"@FastAPI uses @SQLite @WAL"}'
curl "http://127.0.0.1:8765/api/graph/ego?center=coding:fastapi&hops=2&limit=80" | jq .nodes
```

Returns `{nodes, edges}` for one window only (80–150 items). Re-center with a node's id for the next window.

### reflect + export

```bash
curl -X POST "http://127.0.0.1:8765/api/reflect?namespace=coding&goal=distill+fixes" | jq
curl http://127.0.0.1:8765/api/reflect | jq
curl "http://127.0.0.1:8765/export?namespace=world&format=md"
```

## MCP tools (`ark_memory/mcp.py`)

Mirror the REST surface: `remember · recall · graph_ego · reflect · status · boot`.

```bash
python -m ark_memory.mcp --stdio            # stdio (opencode local MCP)
python -m ark_memory.mcp --http --port 8766 # http://localhost:8766/mcp
```

`boot(namespace, limit)` returns the latest N memories for session start — same call the hook's `--boot` makes over REST.
