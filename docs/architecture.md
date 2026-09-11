# Architecture

How Arkivum fits together: one single-writer service, one WAL file, many agents.

## Topology

```mermaid
flowchart TB
    subgraph LAN["192.168.x"]
        MB["MacBook Air<br/>opencode + hook"]
        W["WSL / Windows<br/>codex · claude · hook"]
        HP["memory-server (small spare PC, e.g. 2014 Mac mini - Ubuntu 24.04)<br/>ark-memory.service :8765 (prod)<br/>ark-memory-dev.service :8766 (dev)"]
    end
    MB <-->|REST :8765 · MCP| HP
    W <-->|REST :8765 · MCP| HP
    HP --> DB[("memory.db + -wal + -shm<br/>/opt/ark-memory/")]
    HP --> BK["/var/backups/ark-memory<br/>nightly ionice -c3"]
```

- **Prod** `:8765` tracks `main`. **Dev** `:8766` tracks `development`. Same code, different DB + port.
- Agents never open the DB file. Every read/write is HTTP or MCP through the single writer. SQLite WAL gives lock-free concurrent readers on a spinning disk.

## Components

| Component | File | Role |
|-----------|------|------|
| API + recall + graph | `ark_memory/app.py` | FastAPI, `sanitize_fts_query`, retain/recall/graph/reflect/export, serves `/hook.py` `/skill.md` `/install.*`, `/ui` |
| Schema + pragmas | `ark_memory/db.py` | `HDD_PRAGMAS`, `SCHEMA`, `init_db` |
| Tiering | `ark_memory/tiering.py` | content-type → tier auto-classification; TTL rules |
| Hook | `ark_memory/hook.py` | stdlib-only (`urllib`) `--boot` / `--prompt` client; no deps |
| MCP | `ark_memory/mcp.py` | `remember · recall · graph_ego · reflect · status · boot` over stdio or Streamable HTTP, proxies to `ARK_MEMORY_URL` |
| Seed | `ark_memory/seed_data.py` | sample namespaces × tiers for demos/tests |
| UI | `/ui` (served) | `force-graph` (~150KB) ego-window explorer |
| Deploy | `deploy/` | `ark-memory.service`, `ark-memory-dev.service`, `cron-nightly.sh`, Caddy example |

## Request lifecycle

```mermaid
flowchart LR
    H["hook / MCP / REST"] --> V["validate (pydantic schemas.py)<br/>+ API key if set"]
    V --> R{"route"}
    R -->|retain| WR["INSERT memories<br/>+ FTS5 row + entities/links<br/>one transaction"]
    R -->|recall| RC["sanitize → FTS5 AND<br/>+ namespace/tier/TTL<br/>→ BM25 rank → top K"]
    R -->|graph_ego| G["WITH RECURSIVE bfs<br/>center + hops + limit<br/>→ 80-150 nodes/edges"]
    R -->|reflect| Q["enqueue pending<br/>02:00 ionice worker"]
```

## Storage — SQLite schema

`ark_memory/db.py:SCHEMA`. One file, five tables + one FTS index:

- `memories(id, tier, namespace, agent, kind, content, metadata_json, importance, frequency, created_at, updated_at, ttl_seconds)` — the WAL truth. `tier ∈ working|episodic|learned|core|procedural`.
- `memories_fts(content, namespace, tier)` — `FTS5(tokenize='porter unicode61')`, synced by triggers on insert/delete. (Update path is manual-sync during migrations — see `db.py` note.)
- `memory_vec(id, embedding)` — reserved for future vector recall; v1 ranks BM25 only.
- `entities(id, label, type, namespace, memory_id)` + `links(src, dst, label, weight)` — `@Mention` graph. BFS over `links`, windowed by `limit`.
- `reflect_queue(id, namespace, goal, status, created_at, updated_at)` — `pending → processing → done|failed` consolidation jobs.
- Indexes: `(namespace, tier, created_at)`, `links(src)`, `links(dst)`, `entities(namespace)`, `reflect(status, created_at)`.

## Recall — why targeted AND

`sanitize_fts_query` (`app.py`): strip everything outside `[A-Za-z0-9_-]`, wrap each token in `"…"`, join with `AND`.

- `"SQLite WAL"` → `"SQLite" AND "WAL"` — only docs containing **both** match. The old `OR` returned 3× noise.
- Then `AND m.namespace = ?` + `AND m.tier = ?` + TTL-expiry predicate narrow further; `rank` is FTS5 BM25.
- `limit` caps output (default 20, hook uses 3–10). Small, relevant context — no context-window flooding.

## Graph — windowed BFS

`GET /api/graph/ego?center=coding:fastapi&hops=1..3&limit=80&namespace=&min_weight=` runs `WITH RECURSIVE bfs (...)` (`app.py`) and returns only that window (typically 80–150 nodes/edges). The UI and MCP `graph_ego` re-center on click — exploration is a walk, never a dump. This is what keeps 10k-edge graphs usable from a 150KB `force-graph` page.

## Tiering

Explicit `tier` on retain is honored verbatim. When omitted, `tiering.py:identify_content_type` classifies (identity/prefs → `core`, how-to → `procedural`, fix/decision → `learned`, event/draft/plan → `episodic`, scratch → `working` + TTL). `get_tier_transition` governs promotion (e.g. frequently-recalled `episodic` → `learned`). Full taxonomy lives in `.agents/skills/ark-memory/SKILL.md`.

## HDD tuning (spinning disk, not SSD)

```mermaid
flowchart LR
    PR["PRAGMAs<br/>WAL · NORMAL<br/>MEMORY temp · -8192 cache<br/>32MB journal cap"] --> SYS["systemd<br/>MemoryMax=600M<br/>CPUQuota=35% · IOWeight=10 · Nice=10"]
    SYS --> CRON["cron-nightly.sh<br/>ionice -c3 vacuum<br/>when Runner idle"]
```

- `journal_mode=WAL; synchronous=NORMAL; temp_store=MEMORY; cache_size=-8192; journal_size_limit=32MB` (`db.py:HDD_PRAGMAS`) — WAL readers don't block the writer; tmpfs-friendly temp.
- `deploy/ark-memory.service` caps RAM/CPU/IO niceness so memory never starves the box.
- Nightly `cron-nightly.sh` runs checkpoint/vacuum at `ionice -c3` when the runner is idle.

## Security note

`ARK_API_KEY` unset = open LAN dev mode (current default). Set it and every client sends `X-API-Key` (hook reads `ARK_API_KEY` env). No auth on `/healthz`.
