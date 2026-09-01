# Ark Memory Widget - Build Spec (v1) - Path 2 Lightweight 3-Layer

**Status:** Draft for approval - no install on `memory-server` until approved  
**Target Host:** `memory-server` `Apple Inc. memory-server` `Ubuntu 24.04.4 LTS` `4 CPUs 7.6GiB` `HDD 93.9GB free` `wlan0 wifi` + `actions.runner 1.55GB idle` `memory-server:8765` exposed  
**Constraint:** `MemoryMax=600M CPUQuota=35% IOWeight=10` `Disk I/O` is bottleneck (12:27 AM spikes) not RAM. No `Docker/Postgres/Qdrant` on critical path.  
**Project Scope:** Memory widget only (standalone `GET /ui` + embeddable `<ark-memory-browser>` Web Component for future Agent OS). OS is separate project.

## 1. Goals

Provide network-reachable, 3-layer agentic memory (Working/Episodic/Semantic+Procedural) for multiple genres `coding/music/art/visual-media/planning` + `projects/{slug}` + `world`, with Hindsight-like `retain/recall/reflect` cognition and node graph windowing for `>1000` nodes, in `<150MB` idle on spinning HDD.

## 2. Architecture

```
Clients (MacBook Air, opencode, codex, future OS) --MCP+REST(ApiKey)--> memory-server:8765
                                                                          |
                                                                          v
                                          FastAPI (uvicorn) + aiosqlite --WAL--> /opt/ark-memory/memory.db
                                                                               + /opt/ark-memory/scratch (tmpfs 512M)
                                                                               + /srv/assets/{hash} (visual-media binaries reference only)
                                                                          |
                                                                          v
                                                                   Static /ui dist/ (HTMX + force-graph canvas ~150KB)
```

- **Source of truth:** Single `memory.db` `SQLite WAL` on `memory-server` HDD only. Clients never open file directly - HTTP/MCP over `wlan0`. No git sync in hot path; nightly `git` snapshot is read-only export for backup.
- **Network:** `0.0.0.0:8765` `API_KEY` header. LAN via `192.168.x`. Internet optional via `Tailscale` (preferred) or `Caddy` TLS - do not expose bare `wlan0`.
- **Process:** `systemd ark-memory.service` single writer, many readers.

## 3. Data Model (SQLite)

**HDD pragmas on open:** `journal_mode=WAL; synchronous=NORMAL; temp_store=MEMORY; cache_size=-8192; foreign_keys=ON; journal_size_limit=32MB`

```sql
-- tiers map to 3 layers: working -> Working, episodic/learned -> Episodic, core/procedural -> Semantic
CREATE TABLE memories (
  id TEXT PRIMARY KEY,
  tier TEXT CHECK(tier IN ('working','episodic','learned','core','procedural')) NOT NULL,
  namespace TEXT NOT NULL, -- 'world'|'coding'|'music'|'art'|'visual-media'|'planning'|'project:slug'
  agent TEXT,               -- opencode, codex, custom
  kind TEXT,                -- fact, event, preference, decision
  content TEXT NOT NULL,
  metadata JSON,            -- {genre, project, repo, prompt_model, seed, asset_hash}
  importance REAL DEFAULT 0.5,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  ttl_seconds INTEGER       -- working TTL, NULL = durable
);
CREATE VIRTUAL TABLE memories_fts USING fts5(content, namespace, tier, tokenize='porter unicode61');
CREATE TRIGGER memories_ai AFTER INSERT ON memories BEGIN INSERT INTO memories_fts(rowid,content,namespace,tier) VALUES (new.rowid,new.content,new.namespace,new.tier); END;
-- vector (Phase 2 gated, nullable):
CREATE TABLE memory_vec (id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE, embedding BLOB);
-- entity graph for windowing:
CREATE TABLE entities (id TEXT PRIMARY KEY, label TEXT NOT NULL, type TEXT, namespace TEXT, memory_id TEXT REFERENCES memories(id));
CREATE TABLE links (src TEXT NOT NULL REFERENCES entities(id), dst TEXT NOT NULL REFERENCES entities(id), label TEXT, weight REAL DEFAULT 1.0, PRIMARY KEY(src,dst));
CREATE INDEX idx_mem_ns_tier ON memories(namespace,tier,created_at);
CREATE INDEX idx_links_src ON links(src); CREATE INDEX idx_links_dst ON links(dst);
```

**Frontmatter symlinks (optional):** `projects/{slug}/memory.md` symlinked into git repo for opencode discovery - generated via `GET /export?namespace=project:slug&format=md`.

## 4. API (FastAPI + MCP adapter)

**REST:**
```
POST /api/retain  {tier, namespace, content, kind, agent, ttl_seconds, metadata} -> {id}
GET  /api/recall?q=&namespace=&tier=&limit=20  -> BM25 (FTS5) fused with optional vector RRF (gated ?semantic=1)
POST /api/reflect {namespace, goal} -> LLM synthesis via Codex/Ollama (cron only, not per-turn; 02:00 ionice -c3 when runner idle)
GET  /api/search  alias of recall, for UI
GET  /api/graph/ego?center=entity_id&hops=1-3&limit=80&namespace= -> BFS window (WITH RECURSIVE bfs(hops) WHERE hops <= :hops ORDER BY weight DESC LIMIT :limit) -> {nodes:[],edges:[]}
GET  /api/memories/{id}
DELETE /api/memories/{id}  (soft decay by default)
POST /api/scratch {agent, task_id, content} -> tmpfs
GET  /export?namespace=&format=md|json -> snapshot
GET  /healthz
```

**MCP (stdio + HTTP/SSE):** 16 tools mirroring REST: `remember, recall, recall_path, boot, forget, reflect, status, ingest, reindex, surface, link, archive` - compatible with `opencode` `mcpServers` config.

## 5. UI - Standalone + Embeddable

**Build:** `ui/src` (Preact ~12KB + force-graph ~150KB) -> `ui/dist/` static. Served at `GET /ui` (standalone) and as npm `ark-memory-ui`.

- **Standalone:** `http://memory-server:8765/ui` search + list + detail + entities + graph views, `BM25` toggle, `namespace/tier` filters, `importance` slider, `TTL` badge.
- **Embeddable:** `<ark-memory-browser namespace="visual-media" project="shoots-2026-09" view="list|graph" hops="2" limit="80"></ark-memory-browser>` or `<iframe src="http://memory-server:8765/ui?embed=1&namespace=art">`. Shared `fetch` client to `/api`.
- **Graph Windowing (>1000):** Client keeps 80-150 nodes live. Center node controls BFS window: click node -> `center=newId -> GET /api/graph/ego -> diff -> remove hops>2, add newcomers`. Controls: `hops 1/2/3`, `limit 50-200`, `minWeight`. Full `33k` never serialized; HDD only serves one `BFS LIMIT 80` per pan (~5-15ms WAL).

## 6. Resource Guardrails

**systemd `ark-memory.service`:**
```
[Service]
ExecStart=/opt/ark-memory/venv/bin/uvicorn ark_memory.app:app --host 0.0.0.0 --port 8765 --workers 1
MemoryMax=600M
CPUQuota=35%
IOWeight=10
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=7
ExecStartPre=/bin/mkdir -p /opt/ark-memory/scratch
ExecStartPre=/bin/mount -o size=512M -t tmpfs tmpfs /opt/ark-memory/scratch || true
Environment=ARK_DB=/opt/ark-memory/memory.db
Environment=ARK_SCRATCH=/opt/ark-memory/scratch
```
- Index/reflect cron `02:00` with `ConditionPathExists=!/run/ark-memory/build.lock` + `ionice -c3 nice -n19` + `pgrep -f Runner.Listener || run`.
- Nightly snapshot: `sqlite3 memory.db .dump | gzip > /var/backups/ark-memory/ark-memory-$(date).sql.gz` + `GET /export` md bundle.

## 7. HDD Tuning Rationale

`WAL + synchronous=NORMAL + temp_store=MEMORY + cache_size=-8192` avoids `fsync` per write which would contend with ` yellow Disk I/O` builds (12:27 AM). `journal_size_limit 32MB` caps WAL. `tmpfs` scratch avoids small-file churn on spinning disk.

## 8. TDD & Testing Strategy - Efficient, Close to the Question

**Principle:** Favor tests close to the answer, not E2E. Pyramid `70% unit, 20% integration (real SQLite temp file), 10% contract/E2E via API harness`. No heavy Docker/LLM in test hot path. All tests must run on `MacBook Air` without `memory-server` and finish `<10s` for unit suite.

**Stack:** `pytest + pytest-asyncio + httpx AsyncClient(app)` (in-process FastAPI, no network), `aiosqlite` against `tempfile.NamedTemporaryFile` with same pragmas, `factory_boy`/`faker` for memories, `hypothesis` for ranking invariants.

**What we test, by layer:**

1. **Unit (fast, in-memory, no I/O):**
   - FTS5 tokenization & BM25 ranking fusion, `RRF` math, `importance` weighting, `recency_boost` decay formula.
   - BFS hop windowing logic (mocked graph edges) - hops invariant, limit enforcement, weight ordering, cycle handling.
   - `tier`/`namespace` routing, `TTL` expiry predicate, `metadata` schema validation.
   - `recall` query builder (FTS5 query sanitization, `porter` stemming).

2. **Integration (real SQLite WAL file on tmpfs, single writer assertion):**
   - `retain -> FTS trigger -> recall` round-trip with `FTS5` on `WAL` with `synchronous=NORMAL` (verify matches).
   - Concurrent readers vs one writer (2 `asyncio` tasks) - verifies `WAL` no corruption.
   - `graph/ego` recursive CTE on 500-node synthetic graph, assert `hops <=2` and `limit 80` windowed, measure `<20ms`.
   - `tmpfs` scratch lifecycle `POST -> GET -> TTL expiry -> GC`.
   - `export` markdown snapshot idempotency.

3. **Contract/API (in-process httpx):**
   - OpenAPI schema, `API_KEY` auth, `MCP` tool registration parity with REST.
   - UI Web Component props contract `namespace/project/view/hops/limit` -> correct `/api/*` calls (mock fetch, no browser).
   - `healthz` + `MemoryMax` guard (optional cgroup check).

4. **Performance/Thresholds (not E2E):**
   - Micro-benchmarks: `recall` 10k memories `<50ms p95`, `graph/ego hops=2 limit 80` `<20ms p95` on tmpfs (assert HDD budget).
   - `fts` index size growth `~` linear, not `O(n^2)`.

**Explicitly not doing:** Full browser E2E (`Playwright`) for v1 - one optional smoke `GET /ui` 200 check only. No LLM-in-the-loop tests; `reflect` mocked via stub `Codex/Ollama` endpoint.

**TDD Workflow (Red-Green-Refactor):**
1. Write failing `pytest` for next smallest behavior (e.g., `test_recall_returns_bm25_ranked_for_namespace`) against in-process `app`.
2. Implement minimal `app` + `sql` to pass.
3. Add integration test with real `temp WAL` if behavior touches I/O/concurrency.
4. `pytest --cov=ark_memory --cov-fail-under=80` gates per-PR, but `unit` must stay `<10s`; split `integration` with `pytest -m integration`.
5. `pre-commit` `ruff + mypy --strict + pytest -q -m "not integration"` on every commit; nightly `pytest -m integration` on `memory-server`.

## 9. Phases

- **v1 (this spec):** `FTS5 BM25` only, `sqlite-vec` installed but disabled, hash fallback only, `reflect` stub, full UI + windowed graph, `tmpfs` scratch, `systemd` clamps.
- **v1.1 (only if BM25 insufficient for art/music):** Enable `sqlite-vec + model2vec 12MB` or API embeddings behind `?semantic=1`, still `ionice -c3` nightly.
- **v2 (later):** LLM extraction for richer `entities/links` (Luna/Terra equiv), `knowledge pages` polish.

## 10. Open Questions Resolved

- Network reachable: yes via `REST+MCP` no `git` in hot path.
- Genres as `namespaces` with tiered 3-layer.
- Graph >1000: `ego` BFS windowing (center+hops+limit) with client diff.
- TDD with efficient unit-close tests, not E2E heavy.

Next Steps: Approve spec -> scaffold `ark_memory/` package + `ui/` + `tests/` per TDD Phase 1 -> implement `retain/recall` with failing tests first.
