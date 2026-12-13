<p align="center">
  <img src="assets/logo.svg" alt="Arkivum" width="700"/>
</p>

<p align="center">
  <a href="https://github.com/mekhastings/Arkivum/actions/workflows/ci.yml"><img src="https://github.com/mekhastings/Arkivum/actions/workflows/ci.yml/badge.svg" alt="CI"/></a>
  <a href="https://github.com/mekhastings/Arkivum/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/mekhastings/Arkivum/ci.yml?label=deploy" alt="deploy"/></a>
  <img src="https://img.shields.io/badge/coverage-89%25-brightgreen" alt="coverage"/>
  <img src="https://img.shields.io/badge/tests-261%20passed%20%2B%201%20xfail-success" alt="tests"/>
  <img src="https://img.shields.io/badge/version-0.1.115-blue" alt="version"/>
  <img src="https://img.shields.io/badge/status-active%20development-brightgreen" alt="status"/>
  <img src="https://img.shields.io/badge/python-3.11%2B-blue" alt="python"/>
  <img src="https://img.shields.io/badge/mypy-strict-blue" alt="mypy"/>
  <img src="https://img.shields.io/badge/ruff-checked-8A2BE2" alt="ruff"/>
  <img src="https://img.shields.io/badge/license-MIT-green" alt="license"/>
  <img src="https://img.shields.io/badge/WAL-FTS5%20BM25%20AND-orange" alt="fts"/>
  <img src="https://img.shields.io/badge/memory-600M%20%7C%2035%25%20CPU-lightgrey" alt="guardrails"/>
</p>

<p align="center">
  <b>One WAL. Many agents. No extra stuff.</b><br/>
  <sub>Lightweight 3-layer memory for coding, fiction, photo/video, Blender & planning — SQLite WAL on spinning HDD, <code>FTS5 BM25 AND</code> recall, BFS windowed graph, MCP + hook.</sub>
</p>

<p align="center">
  <code>REST @ :8765/api/*</code> • <code>MCP @ :8765/mcp</code> • <code>hook @ :8765/hook.py</code> • <code>UI @ :8765/ui</code> • <code>hook stdlib only</code>
</p>

<p align="center">
  <b>▶ <a href="docs/arkivum-tour.html">Animated architecture tour</a></b> — <i>"One memory's day"</i>: 12 scenario-driven slides, beat-by-beat animation, playback controls (prev / pause / next · space), reading-aware pacing, high-contrast locked viewport — self-contained, works offline (no CDN) · <a href="docs/arkivum-tour-embed.md">embed guide</a>
</p>

---

### The problem it fixes

> You did work from a different agent (technically) yet you know nothing.

The memory server is the single writer `systemd ark-memory.service` on spinning HDD. Every client (`opencode`, `codex`, `claude`, `WSL`, `Windows`) does `GET /api/recall` via `http://127.0.0.1:8765` (set `ARK_MEMORY_URL` for remote) — never opens the file directly. One `memory.db` `WAL` `synchronous=NORMAL`, many readers.

---

### How it works

```mermaid
graph LR
  A[agent machine<br/>opencode] -- MCP stdio<br/>python -m ark_memory.mcp --> C
  B[WSL / Windows<br/>muse] -- REST<br/>POST /api/retain --> C
  C[memory server :8765<br/>FastAPI + aiosqlite<br/>WAL] --> D[(memory.db<br/>+ memories_fts<br/>+ entities/links)]
  D --> E[tmpfs 512M scratch]
  C --> F[/mcp<br/>Streamable HTTP]
  C --> G[/ui<br/>force-graph 150KB]
  C -.-> H[hook.py<br/>urllib only]
  H -.-> A & B
```

**3 layers → 5 tiers:**

| Layer | Tier | TTL | Namespace examples |
|-------|------|-----|-------------------|
| Working | `working` | `ttl_seconds` | `world`, `coding`, `planning` |
| Episodic | `episodic`, `learned` | durable | `coding`, `fiction` |
| Semantic | `core`, `procedural` | durable | `world`, `3d`, `visual-media` |

`namespace` = `world|coding|fiction|visual-media|3d|planning|music|art|project:slug`

**Recall is targeted:** `sanitize_fts_query` `ark_memory/app.py:31` does `"token1" AND "token2"` (not `OR`), plus `AND m.namespace = ?` + `AND m.tier = ?` + TTL expiry. Multi-token `SQLite WAL` returns **1** doc with both, not 3 with one. `rank` is FTS5 BM25.

**Graph is windowed:** `GET /api/graph/ego?center=coding:fastapi&hops=2&limit=80` runs `WITH RECURSIVE bfs (...)` `ark_memory/app.py:1799` and returns only 80-150 nodes/edges. Click a node -> new center -> next window. Never serializes 1000+.

**HDD tuning for spinning disk:**
`journal_mode=WAL; synchronous=NORMAL; temp_store=MEMORY; cache_size=-8192; journal_size_limit=32MB` `ark_memory/db.py:9` + `systemd MemoryMax=600M CPUQuota=35% IOWeight=10 Nice=10` `deploy/ark-memory.service:17` + `cron-nightly.sh` `ionice -c3` when `Runner.Listener` idle.

---

### Flash demo

```bash
# any machine that can reach the memory server (default: localhost)
# kind=core gates the stored tier; a client-set tier core/procedural is ignored (D5)
curl -X POST http://127.0.0.1:8765/api/retain -H 'Content-Type: application/json' \
  -d '{"namespace":"world","content":"I prefer dark mode, 2-space, no emoji","kind":"core"}'

curl "http://127.0.0.1:8765/api/recall?q=dark%20mode&namespace=world&limit=5" | jq
# -> {"results":[{"tier":"core","namespace":"world","content":"I prefer...","score":-0.8}]}

# graph
curl -X POST http://127.0.0.1:8765/api/retain -d '{"namespace":"coding","content":"@FastAPI uses @SQLite @WAL"}'
curl "http://127.0.0.1:8765/api/graph/ego?center=coding:fastapi&hops=2&limit=80" | jq .nodes
```

**Hook (auto, 15ms, stdlib only, no per-agent code):**

```bash
export ARK_MEMORY_URL=http://127.0.0.1:8765
python -m ark_memory.hook --boot --namespace world --limit 10
python -m ark_memory.hook --prompt "how to deploy FastAPI on the memory server"
# Relevant memories:
# - [episodic] coding: deploy FastAPI with SQLite WAL ...
```

**Since the original write-up (P1-P4 shipped):**

- **Hit counters (v6):** `/api/recall` and `/api/boot` bump `recall_hits` / `last_recalled_at` on returned rows -- internal counters, not in response shapes (visible via `/export`; `docs/record_schema.md:46-47,59-62`).
- **Task-completion digests:** `python -m ark_memory.hook --digest "2-4 sentence distillation"` -> kind `digest`, tier `working`, TTL 7d (`ARK_DIGEST_TTL` overrides), spools offline (`ark_memory/hook.py:421`).
- **Nightly digest promotion:** `scripts/nightly_promotion.py` promotes digests with `recall_hits>=1` (in TTL window) `working`->`episodic`; cron `25 3 * * *`, operator-installed (`SETUP.md:163`).
- **opencode plugin spike (optional, NOT wired by default):** `plugins/ark-recall-hook/` injects advisory recalls at `execute.before` (advisory-late, never blocks); own Node suite `node --test plugins/ark-recall-hook/tests.mjs` (20 tests, Node 22+).
- **Batch retain:** `POST /api/retain_batch` -- 1-100 items through the same pipeline, ONE commit (hook spool flush).
- **Usage stats:** `/api/stats` tier/namespace/agent counts + `/api/stats/timeline` per-day retains (last 30 days).
- **Curation:** `POST /api/merge` (explicit supersede, sole `superseded_by` writer) + `POST /api/feedback` (thumbs importance nudge).

**MCP (any agent):**

```bash
python -m ark_memory.mcp --stdio          # stdio, proxies to ARK_MEMORY_URL
python -m ark_memory.mcp --http --port 8766  # http://localhost:8766/mcp
# opencode: see .agents/skills/ark-memory/SKILL.md
```

**Configuration (env):**

| Env var | Default | Purpose |
|---|---|---|
| `ARK_MEMORY_URL` | `http://127.0.0.1:8765` | Memory server base URL for hook/MCP/REST clients; set to the server's URL when remote. |
| `ARK_EMBEDDING_URL` | unset (BM25-only fallback) | OpenAI-protocol `/v1/embeddings` endpoint for vector recall (server-side). |
| `ARK_DB` | `./memory.db` | Direct SQLite path (same-box/tests only; skips the HTTP hop). |
| `ARK_DATA_DIR` | server deployment dir | Server data directory holding `memory.db`, scratch, venv. |
| `ARK_API_KEY` | empty (open mode) | `X-API-Key` / `Authorization: Bearer` secret; required when the server enforces keys. |
| `ARK_EMBED_MODE` | `remote` | Server-side embedding mode: `remote` / `auto` / `local` — see "Optional: local hybrid embedding" below. |

---

### Optional: local hybrid embedding (opt-in)

The server can embed with a **local in-process model** for the ANN leg of recall — **opt-in**; the code default stays `ARK_EMBED_MODE=remote` (legacy HTTP embedder).

| Env var | Default | Purpose |
|---|---|---|
| `ARK_EMBED_MODE` | `remote` | `remote` = legacy HTTP embedder; `auto` = local fastembed first, remote fallback on failure/timeout; `local` = local only. |
| `ARK_EMBED_LOCAL_MODEL` | `nomic-ai/nomic-embed-text-v1.5-Q` | Model pin (768-dim, int8 quantized, CPU onnxruntime). |
| `ARK_LOCAL_TIMEOUT_S` | `10.0` | Per-call local embed timeout. |
| `ARK_BACKFILL_CHUNK` / `ARK_BACKFILL_SLEEP_S` | `500` / `0.2` | Backfill pacing (rows per chunk / inter-chunk sleep). |
| `ARK_REINDEX_WALL_S` | `3600` | Wall budget for `scripts/reindex_vectors.py`. |

Deps pinned in `pyproject.toml`: `fastembed==0.9.1` + CPU `onnxruntime` (the `<1.33` ceiling is a cp314 deviation — PyPI publishes no cp314 onnxruntime `<1.24`).

**Measured** — `docs/ranking-eval-phase7-local.log` (phase 7, seed 42, N=60, `python scripts/eval_recall.py --k 5 --n 60 --seed 42`): hybrid recall@5 **0.983** vs BM25-only **0.183** (delta +0.80), peak RSS **417MB**, offline re-run proven; one known hard-case miss is documented in the log.

**Version gate + recovery:** the active embedding identity lives in the `embed_meta` table; a model/dim mismatch at boot disables ANN (BM25-only serving, warning `embed model/dim mismatch — ANN disabled until reindex`) and **never auto-drops**. Recovery: stop the service, run `python scripts/reindex_vectors.py --dry-run` then `--yes` (exit 0 ok / 2 usage refusal / 1 wall-budget abort; a re-run converges, not resumes; pending `merge_suggestions` are dismissed). Details: `docs/record_schema.md`, "Embed model pin" section.

**Caveats:** the local leg is serialized (semaphore 1; OMP/ORT threads capped at 2) — plan QPS before enabling on shared boxes; the timeout does not cancel the underlying thread (bounded drain is a known limitation); same-dim model swaps still require an operator reindex (the resync check is count-only); do not enable `auto` on the memory server without checking `MemoryMax` headroom (current 600M cap vs 417MB measured peak is tight — a unit `MemoryMax` review is a separate open gate). Default-on promotion remains gated on open promotion blockers (ROC retune, bounded drain, OOM policy, QPS/SLO validation) even though the eval passed — hybrid stays opt-in in this release.

---

### Migration

To seed the database with sample data across multiple namespaces and tiers, run the following script:

```bash
python -m ark_memory.seed_data
```

This will populate `user_prefs`, `session_context`, and `global_facts` namespaces with memories in `working`, `episodic`, `learned`, `core`, and `procedural` tiers.

#### A. Same box as agents (agents + memory on one machine, e.g. `localhost`)

Ideal for single dev box or CI.

```bash
git clone https://github.com/mekhastings/Arkivum.git && cd Arkivum
python -m venv .venv && . .venv/bin/activate
pip install -e .  # fastapi uvicorn aiosqlite mcp httpx anyio sqlite-vec

# run
ARK_DB=./memory.db ARK_API_KEY= uvicorn ark_memory.app:app --host 0.0.0.0 --port 8765 --workers 1
# or systemd: sudo cp deploy/ark-memory.service /etc/systemd/system/ && sudo systemctl enable --now ark-memory.service
curl http://127.0.0.1:8765/healthz  # {"status":"ok"}
python -m ark_memory.hook --prompt "hello"  # uses 127.0.0.1 via ARK_MEMORY_URL default or ARK_DB direct
```

`agents` on same box set `ARK_MEMORY_URL=http://127.0.0.1:8765` or just `ARK_DB=./memory.db` (direct, no HTTP hop for tests).

#### B. Remote to agents (memory on a memory server, agents anywhere) - recommended

The memory server is the single writer, agents are many readers. All share same WAL.

**On the memory server (one-time):**

```bash
ssh <user>@<memory-server>
sudo apt update && sudo apt install -y python3.12-venv rsync
export ARK_DATA_DIR=<server data dir>
sudo mkdir -p "$ARK_DATA_DIR" <backup dir> && sudo chown -R <user>:<user> "$ARK_DATA_DIR" <backup dir>
# allow CI to deploy without password (see SETUP.md)
sudo visudo  # add: <user> ALL=(ALL) NOPASSWD: /usr/bin/apt-get,/bin/systemctl,/usr/bin/systemctl,/usr/bin/rsync,/bin/cp,/usr/bin/apt,/bin/mkdir,/bin/mount

# deploy is automatic via GitHub Actions self-hosted runner on push to main
# or manual:
git clone https://github.com/mekhastings/Arkivum.git "$ARK_DATA_DIR"
python3 -m venv "$ARK_DATA_DIR/.venv" && "$ARK_DATA_DIR/.venv/bin/pip" install -e "$ARK_DATA_DIR"  # deps from pyproject.toml
sudo systemctl enable --now ark-memory.service
curl http://127.0.0.1:8765/healthz
```

**On any agent machine (any OS, 30s) — one line, hook+MCP+skill:**

```bash
# cross-platform (PowerShell/cmd/bash/zsh — only python 3.11+ needed, wires hook+MCP+skill)
python -c "import urllib.request; exec(urllib.request.urlopen('http://127.0.0.1:8765/install.py').read().decode())"
# fallback if the memory server is not yet deployed:
python -c "import urllib.request; exec(urllib.request.urlopen('https://raw.githubusercontent.com/mekhastings/Arkivum/main/scripts/install.py').read().decode())"

# OS-specific shorthands (same installer):
curl -fsSL http://127.0.0.1:8765/install.sh | bash   # Linux/Mac/WSL
irm http://127.0.0.1:8765/install.ps1 | iex          # Windows PowerShell

# pip only (hook+MCP, no skill/opencode patch):
pip install git+https://github.com/mekhastings/Arkivum.git
export ARK_MEMORY_URL=http://127.0.0.1:8765
# optional: export ARK_PROJECT=my-slug  # -> project:my-slug namespace

# verify - all share same memory-server DB
python -m ark_memory.hook --prompt "SQLite WAL" --namespace coding --limit 3
curl http://127.0.0.1:8765/healthz
curl http://127.0.0.1:8765/skill.md  # SKILL.md
curl http://127.0.0.1:8765/hook.py -o hook.py  # single file copy
```

**For `opencode` (any machine that can reach the memory server):**

Add to `~/.config/opencode/opencode.jsonc` (V2 nests servers under `mcp.servers`):
```json
"mcp": {
  "servers": {
    "ark-memory-local": {
      "type": "local",
      "command": ["python","-m","ark_memory.mcp"],
      "environment": {"ARK_MEMORY_URL":"http://127.0.0.1:8765","PYTHONPATH":"<REPO_PATH>"}
    },
    "ark-memory-remote": {
      "type": "remote",
      "url": "http://127.0.0.1:8765/mcp"
    }
  }
}
```
`opencode mcp list` -> `ark-memory-local ✓ connected` (stdio) + `ark-memory-remote` (http). Then prompt `use ark-memory-local to recall q="..."` or let hook inject.

Same hook works for `codex`/`claude` - just `python -m ark_memory.hook --prompt "$USER_PROMPT"` in pre-prompt.

---

### Replicable hook (the point)

`ark_memory/hook.py:1` is **stdlib only** (`urllib`). Copy one file to any client, set `ARK_MEMORY_URL`, call before LLM:

```bash
python -m ark_memory.hook --prompt "user question"
# prints Relevant memories: - [tier] namespace: content
# vector-only rows (ANN-leg match) carry a " [vec]" suffix
```

No per-agent code. `AGENTS.md:1` documents it. Skill at `.agents/skills/ark-memory/SKILL.md:1` is installable on any framework via `python /install.py` (cross-platform) or `pip` or `curl /install.sh`.

---

### API

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/api/retain` | `{tier,namespace,content,kind,agent,ttl_seconds,metadata,importance,harness}` -> `{id,duplicate,tier,redacted}`. Tier policy (D5): explicit `working`/`episodic` honored; `core`/`procedural` via `kind` only; `learned` promotion-only. Secrets are scrirmed to `[REDACTED:<TYPE>]` before storage; `metadata.never_persist=true` -> 422, nothing stored. `harness` is an optional client-declared provenance label, recorded verbatim. |
| `POST` | `/api/retain_batch` | `{"items":[RetainRequest,...]}` (1-100 items) -> `{"results":[{index,status,id?,duplicate?,tier?,redacted?,detail?|error?},...]}`. Same pipeline as `/api/retain` per item (scrim, tier policy, dedup incl. within-batch, entities, embedding queue); ONE commit for the whole batch; `never_persist`/failed items are reported per-item (`rejected`/`error`) and never fail the rest. Serves hook spool flush as one request (Phase 3, gate PASS -> Branch A). |
| `DELETE` | `/api/memories/{memory_id}` | Soft delete (tombstone): hidden from recall/boot/graph-ego/export, restorable within 90 days; nightly GC hard-deletes expired tombstones. |
| `POST` | `/api/restore/{id}` | Clear the tombstone inside the 90-day window; unknown/live/expired -> 404. |
| `POST` | `/api/feedback` | `{memory_id,score}` thumbs up/down: `importance += 0.05*score` clamped to [0,1] (atomic UPDATE); dedup per (IP, id, hour), in-memory. |
| `POST` | `/api/merge` | `{old_id,new_id}` explicit merge: supersede old with new -- sole path that sets `superseded_by`; refuses cross-namespace and re-merge; drops old vec entry. |
| `GET` | `/api/recall?q=&namespace=&tier=&limit=20` | BM25 `AND` + `rank` |
| `GET` | `/api/search` | alias of `recall` |
| `GET` | `/api/boot?namespace=&tier=&limit=10` | session-start bundle (what `hook --boot` pulls): top memories by importance x recency decay, pure SQL (no FTS/ANN), tombstoned/superseded excluded; bumps hit counters. |
| `GET` | `/api/graph/ego?center=&hops=1..3&limit=80&namespace=&min_weight=` | BFS window |
| `GET` | `/api/stats` | tier+namespace counts + agent usage |
| `GET` | `/api/stats/timeline` | per-day retain counts, last 30 days |
| `POST` | `/api/admin/reindex` | on-demand ANN maintenance: drain pending embeds, backfill missing vectors, resync sqlite-vec on drift, near-dup merge-suggestion scan |
| `POST` | `/api/reflect?namespace=&goal=` | queue `pending` (02:00 `ionice -c3` worker) |
| `GET` | `/api/reflect` `/api/reflect/{rid}` | list/status |
| `GET` | `/export?namespace=&format=json\|md` | snapshot (requires API key) |
| `POST` | `/mcp` | MCP Streamable HTTP (tools) |
| `GET` | `/hook.py` `/skill.md` `/install.py` `/install.sh` `/install.ps1` | replicable files (`install.py` is cross-platform hook+MCP+skill) |
| `GET` | `/healthz` `/ui` | health + `force-graph` UI |

MCP tools mirror REST: `remember`, `recall`, `graph_ego`, `reflect`, `status`, `boot` (`ark_memory/mcp.py`).

### /api/stats Endpoint

#### `/api/stats` (GET)

Returns real-time memory usage statistics broken down by tier, namespace, and agent.

- **Auth**: Required (`Authorization: Bearer <key>` or `X-API-Key: <key>`)
- **Response**: Flat JSON object with two keys:
  - `tier_counts`: list of `{ "tier": str, "ns": str, "count": int }`
  - `agent_usage`: list of `{ "a": str, "count": int }`

**Example request:**
```bash
curl http://localhost/api/stats -H "Authorization: Bearer mysecret"
```

**Example response (200):**
```json
{
  "tier_counts": [
    { "tier": "working",   "ns": "coding",  "count": 142 },
    { "tier": "episodic",  "ns": "world",   "count": 87  },
    { "tier": "learned",   "ns": "coding",  "count": 34  }
  ],
  "agent_usage": [
    { "a": "opencode", "count": 198 },
    { "a": "codex",    "count": 65  },
    { "a": "Unknown",  "count": 0   }
  ]
}
```

**Example response when empty (200):**
```json
{ "tier_counts": [], "agent_usage": [] }
```

**Error responses:**
- `401` — Missing or invalid API key
- `500` — Internal error (returns same structure with empty lists)

---

### Testing & transparency

```bash
pip install -e ".[dev]"
pytest -q --override-ini="pythonpath=." --cov=ark_memory --cov-report=term-missing
# 261 passed, 1 xfailed (~17s) -- plugin spike has its own Node suite:
# node --test plugins/ark-recall-hook/tests.mjs  (20 tests, Node 22+)
pytest -m integration  # real WAL file on tmpfs

ruff check ark_memory
mypy --strict ark_memory
```

`pyproject.toml:37` (pytest config), `:45` (ruff), `:49` (mypy `--strict`); CI runs `pytest -q --cov=ark_memory --cov-report=term-missing` (`ci.yml:21`). Badges above are live from `actions/workflows/ci.yml`.

---

### Auto-remember categories

LLM auto-calls `remember` when it sees (no asking). Always SEND the tier name
from the criteria table: the server ignores client-set `core`/`procedural`/
`learned` and gates the stored tier via `kind` (`kind=core`/`procedural`
stores that tier; `learned` is promotion-only and stores as `episodic`).

- **world** `core` `procedural`: identity, preferences, setups (memory server), workflows
- **coding** `learned`: fixes `203/EXEC`, decisions `v1 FTS5 only`
- **fiction** `episodic`: character/world/plot/style/draft
- **visual-media** `learned`: prompt/preset/workflow (`Comfy`, `Resolve`)
- **3d/blender** `procedural`: model/rig/material/workflow `Blender 4.x`
- **planning** `episodic`: plan/decision/reflection
- task finished -> `--digest` (kind `digest`, tier `working`, TTL 7d)

See `.agents/skills/ark-memory/SKILL.md:111-130` for the criteria table.

---

### Stack at a glance (v0.1.115 — active development, not beta)

`Python 3.11+ · FastAPI 0.141 · uvicorn 0.52 · aiosqlite 0.22 · SQLite WAL + FTS5 (porter) + sqlite-vec 0.1.9 · pydantic 2.13 · MCP 2.1 (stdio + Streamable HTTP) · hook (stdlib urllib only) · force-graph 1.52 + chart.js 4.4 UI (vite 7.3 / vitest 3.2, Node 22) · systemd · GitHub Actions (self-hosted runner) · pytest + ruff + mypy --strict`

| Layer | Pinned (verified 2026-12-13) | Floor in `pyproject.toml` |
|---|---|---|
| `fastapi` | `0.141.1` | `>=0.110` |
| `uvicorn[standard]` | `0.52.4` | `>=0.29` |
| `aiosqlite` | `0.22.1` | `>=0.20` |
| `pydantic` | `2.13.5` | `>=2.6` |
| `python-multipart` | `0.0.32` | `>=0.0.9` |
| `httpx` | `0.28.1` | `>=0.27` |
| `anyio` | `4.14.2` | `>=4.3` |
| `mcp` | `2.1.1` | `>=2.1` |
| `sqlite-vec` | `0.1.9` | `>=0.1.9` |
| `fastembed` (opt-in local ANN) | `0.9.1` (pinned `==`) + `onnxruntime 1.27.0` CPU | `onnxruntime>=1.17,<1.33` |
| UI `vite` / `vitest` / `happy-dom` | `7.3.8` / `3.2.7` / `21.0.4` | `^7.0.0` / `^3.0.0` / `^21.0.4` |
| UI `force-graph` / `chart.js` | `1.52.0` / `4.4.0` | `^1.44.0` / `^4.4.0` |
| `node` (CI) | `22` | engines `>=20.19 <21 or >=22.12` |

---
### License

MIT `LICENSE:1` - built for a small Linux memory server on spinning HDD.

> One file to replicate, one WAL to share, one hook to remember.
