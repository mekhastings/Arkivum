<p align="center">
  <img src="assets/logo.svg" alt="Arkivum" width="700"/>
</p>

<p align="center">
  <a href="https://github.com/mekhastings/Arkivum/actions/workflows/ci.yml"><img src="https://github.com/mekhastings/Arkivum/actions/workflows/ci.yml/badge.svg" alt="CI"/></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-blue" alt="python"/>
  <img src="https://img.shields.io/badge/FastAPI-0.110%2B-009688" alt="fastapi"/>
  <img src="https://img.shields.io/badge/SQLite-WAL%20%7C%20FTS5%20BM25-orange" alt="sqlite"/>
  <img src="https://img.shields.io/badge/MCP-stdio%20%2B%20HTTP-7B61FF" alt="mcp"/>
  <img src="https://img.shields.io/badge/hook-stdlib%20only-lightgrey" alt="hook"/>
  <img src="https://img.shields.io/badge/mypy-strict-blue" alt="mypy"/>
  <img src="https://img.shields.io/badge/ruff-checked-8A2BE2" alt="ruff"/>
  <img src="https://img.shields.io/badge/license-MIT-green" alt="license"/>
</p>

<p align="center">
  <b>One WAL. Many agents. No extra stuff.</b><br/>
  <sub>Shared memory for coding agents, fiction, photo/video, Blender & planning — one SQLite WAL on spinning HDD, targeted FTS5 recall, windowed knowledge graph, MCP + zero-dependency hook.</sub>
</p>

<p align="center">
  <code>REST @ :8765/api/*</code> •
  <code>MCP @ :8765/mcp</code> •
  <code>hook @ :8765/hook.py</code> •
  <code>UI @ :8765/ui</code>
</p>

<p align="center">
  <a href="#-what-is-arkivum">What it is</a> •
  <a href="#-how-memories-work">How memories work</a> •
  <a href="#-how-to-install-server">Install server</a> •
  <a href="#-how-to-install-agent-side">Install agent-side</a> •
  <a href="docs/architecture.md">Architecture</a> •
  <a href="docs/api.md">API</a> •
  <a href="docs/development.md">Development</a> •
  <a href="docs/contributing.md">Contributing</a>
</p>

---

## 🧠 What is Arkivum?

Every agent starts each session knowing nothing. Arkivum fixes that with **one shared memory file** every agent reads and writes.

- **One writer, many readers.** A single FastAPI service (`systemd ark-memory.service`) owns `memory.db` in WAL mode. Agents never open the file — they talk HTTP/MCP. No lock fights, no split-brain copies.
- **3 layers → 5 tiers.** `working` (TTL'd scratch) → `episodic` + `learned` (what happened, what worked) → `core` + `procedural` (identity, preferences, durable how-to). Namespaced per domain: `world · coding · fiction · visual-media · 3d · planning · music · art · project:<slug>`.
- **Recall is targeted, not vibey.** Multi-token queries compile to FTS5 `AND` (`"sqlite" AND "wal"`), plus `namespace` + `tier` + TTL filters, ranked by BM25. Asking about "SQLite WAL" returns the 1 doc with both terms — not 3 docs with one.
- **Graph is windowed, never dumped.** The entity graph is explored one BFS ego-window at a time (`?center=…&hops=2&limit=80` → 80–150 nodes). Click a node, it becomes the next center. 10k-node graphs never serialize.
- **Replicates with one file.** The pre-prompt hook is stdlib-only `urllib`. Copy `hook.py` anywhere, set `ARK_MEMORY_URL`, done. No SDK, no per-agent plugin code.

Built for a small spare PC like a 2014 Mac mini home server on spinning HDD (`HDD` + `wifi`), so every default — `WAL + NORMAL + MEMORY temp + 8MB cache`, `MemoryMax=600M`, nightly `ionice -c3` vacuum — is tuned for cheap disks.

> **In one sentence:** Arkivum is the shared hippocampus for your agent fleet — every `recall` and `remember` hits the same WAL.

---

## 🔄 How memories work

Two flows. Both hit the same DB. Any number of agents can use both at once.

### The 10-second version

```mermaid
flowchart LR
    subgraph Agents["Any agents, any machines"]
        A["opencode<br/>(MacBook)"]
        B["codex / claude<br/>(WSL · Windows)"]
        C["local scripts<br/>(memory-server)"]
    end
    subgraph Server["memory-server :8765 — single writer"]
        API["FastAPI + aiosqlite<br/>WAL · synchronous=NORMAL"]
        DB[("memory.db<br/>memories + memories_fts<br/>entities + links")]
    end
    A <-->|MCP stdio / HTTP<br/>remember · recall| API
    B <-->|REST<br/>/api/retain · /api/recall| API
    C <-->|hook stdlib urllib<br/>--prompt / --boot| API
    API <--> DB
```

### ✍️ Write path — utterance → tier → WAL → graph

```mermaid
flowchart TD
    U["Agent utterance / tool call<br/>remember(content, namespace)"] --> T{"Auto-classify tier<br/>tiering.py"}
    T -->|identity, prefs, setup| CORE["core · durable"]
    T -->|how-to, workflow| PROC["procedural · durable"]
    T -->|fix, decision, lesson| LEARN["learned · durable"]
    T -->|event, draft, plan| EPI["episodic · durable"]
    T -->|scratch, TTL| WORK["working · ttl_seconds"]
    CORE & PROC & LEARN & EPI & WORK --> WAL["INSERT memories<br/>+ FTS5 index row<br/>single WAL write"]
    WAL --> ENT["@Entity extraction<br/>@FastAPI → entities + links"]
    ENT --> OK["{id} returned<br/>recallable in ms"]
```

1. Agent calls `remember` (MCP) or `POST /api/retain`. Explicit `tier` is honored; omitted tier is auto-classified (`ark_memory/tiering.py`).
2. One `INSERT` into `memories` + one FTS5 index row, in a single WAL transaction. Concurrent readers never block.
3. `@Mentions` in content become `entities`/`links` rows (`@FastAPI uses @SQLite @WAL` → 3 entities, 2 edges). This is what the graph window traverses later.
4. `working`-tier rows carry `ttl_seconds` and expire from recall automatically — scratch that cleans itself.

### 🔍 Read path — prompt → targeted recall → injected context

```mermaid
flowchart LR
    P["User prompt<br/>how to deploy FastAPI?"] --> H["hook.py --prompt<br/>stdlib urllib · ~15ms"]
    H -->|GET /api/recall| S["sanitize_fts_query<br/>deploy AND fastapi"]
    S --> F["Filters<br/>namespace · tier · TTL"]
    F --> R["BM25 rank<br/>top K"]
    R --> I["Printed context<br/>- [episodic] coding: ..."]
    I --> LLM["Agent LLM<br/>answers with memory"]
    LLM -.->|something worth keeping| W["remember / retain<br/>back into WAL"]
```

1. **Boot** (once per session): `hook --boot --namespace world` pulls the latest N memories — identity, prefs, active project.
2. **Pre-prompt** (every turn): `hook --prompt "<user text>"` fires a targeted `AND` recall scoped to namespace/tier and prints `Relevant memories:` lines the agent reads before answering.
3. **On demand**: agent calls `recall` / `graph_ego` / `boot` MCP tools mid-reasoning (e.g. "what did we decide about FTS5?" → `recall`, "what connects to FastAPI?" → `graph_ego`).
4. **Write-back**: anything durable the agent learns goes back through `remember` — the loop closes, and the *next* agent (or next session) recalls it.

### 🕸️ Multi-agent shared memory — the point

```mermaid
sequenceDiagram
    participant O as opencode (MacBook)
    participant X as codex (WSL)
    participant S as memory-server :8765
    participant DB as memory.db (WAL)
    O->>S: retain(coding, "FastAPI uses SQLite WAL")
    S->>DB: INSERT + FTS index
    Note over X: later, different machine, different agent
    X->>S: recall(q="SQLite WAL", namespace=coding)
    S->>DB: FTS5 "sqlite" AND "wal" + BM25
    DB-->>S: 1 targeted hit
    S-->>X: [learned] coding: FastAPI uses…
    X->>S: retain(coding, "fix 203/EXEC …")
    S->>DB: INSERT
    O->>S: graph_ego(center=coding:fastapi)
    S->>DB: BFS window, 80 nodes
    DB-->>S: ego window
    S-->>O: nodes + edges (click → new center)
```

Agent A writes on Monday from a MacBook. Agent B reads on Friday from WSL. Neither knows the other exists — they just share the WAL. That's the whole trick.

### 🗂️ Tiers & namespaces

| Layer    | Tier         | Durability | Holds                                                        |
|----------|--------------|------------|--------------------------------------------------------------|
| Working  | `working`    | TTL'd      | scratch, session notes, `ttl_seconds` expiry                 |
| Episodic | `episodic`   | durable    | events, drafts, plans, fiction chapters                      |
| Episodic | `learned`    | durable    | fixes (`203/EXEC`), decisions (`v1 FTS5 only`), lessons      |
| Semantic | `core`       | durable    | identity, preferences, setups (`memory-server`), `world` facts   |
| Semantic | `procedural` | durable    | durable how-to: workflows, rigs, `Blender 4.x`, deploy paths |

Namespaces: `world · coding · fiction · visual-media · 3d · planning · music · art · project:<slug>`. Set `ARK_PROJECT=my-slug` and the hook/skill scopes to `project:my-slug` automatically.

> Deep dive: [`docs/architecture.md`](docs/architecture.md) (components, schema, recall ranking, BFS windows, HDD tuning) · [`docs/api.md`](docs/api.md) (every endpoint + MCP tools with examples).

---

## 🖥️ How to install (server)

Pick **A** (same box — quickest) or **B** (dedicated memory box — recommended for fleets).

### A. Same box as agents — 2 minutes

```bash
git clone https://github.com/mekhastings/Arkivum.git && cd Arkivum
python -m venv .venv && . .venv/bin/activate
pip install -e .

ARK_DB=./memory.db ARK_API_KEY= uvicorn ark_memory.app:app --host 0.0.0.0 --port 8765 --workers 1
curl http://127.0.0.1:8765/healthz   # {"status":"ok"}
```

### B. Dedicated box (`memory-server`) + systemd — recommended

On `memory-server` (one-time):

```bash
ssh service-user@memory-server
sudo apt update && sudo apt install -y python3.12-venv rsync
sudo mkdir -p /opt/ark-memory /var/backups/ark-memory && sudo chown -R service-user:service-user /opt/ark-memory /var/backups/ark-memory

git clone https://github.com/mekhastings/Arkivum.git /opt/ark-memory
python3 -m venv /opt/ark-memory/.venv && /opt/ark-memory/.venv/bin/pip install fastapi "uvicorn[standard]" aiosqlite mcp httpx
sudo cp deploy/ark-memory.service /etc/systemd/system/ && sudo systemctl enable --now ark-memory.service
curl http://127.0.0.1:8765/healthz
```

Pushes to `main` auto-deploy prod `:8765` via the self-hosted runner; pushes to `development` deploy the dev instance `:8766`. Full deploy + SSH + sudoers notes: [`SETUP_memory-server.md`](SETUP_memory-server.md).

Seed with sample data (either option):

```bash
python -m ark_memory.seed_data
```

---

## 🤖 How to install (agent-side)

Any OS, ~30 seconds. Only needs Python 3.11+.

### One-liner (hook + MCP + skill)

```bash
# when the server is up (recommended — always matches server version):
python -c "import urllib.request; exec(urllib.request.urlopen('http://127.0.0.1:8765/install.py').read().decode())"

# fallback (server not up yet):
python -c "import urllib.request; exec(urllib.request.urlopen('https://raw.githubusercontent.com/mekhastings/Arkivum/main/scripts/install.py').read().decode())"
```

OS shorthands (same installer):

```bash
curl -fsSL http://127.0.0.1:8765/install.sh | bash   # Linux / Mac / WSL
irm http://127.0.0.1:8765/install.ps1 | iex          # Windows PowerShell
```

Pip-only (hook + MCP, no skill patch):

```bash
pip install git+https://github.com/mekhastings/Arkivum.git
export ARK_MEMORY_URL=http://127.0.0.1:8765
# optional: export ARK_PROJECT=my-slug   # -> project:my-slug namespace
```

### Wire into your agent

**opencode** (`opencode.jsonc`):

```json
"mcp": {
  "ark-memory-local": {
    "type": "local",
    "command": ["python", "-m", "ark_memory.mcp"],
    "environment": { "ARK_MEMORY_URL": "http://127.0.0.1:8765" },
    "enabled": true
  },
  "ark-memory-remote": {
    "type": "remote",
    "url": "http://127.0.0.1:8765/mcp",
    "enabled": true
  }
}
```

**codex / claude / anything with a pre-prompt hook** — same stdlib hook, no plugin:

```bash
export ARK_MEMORY_URL=http://127.0.0.1:8765
python -m ark_memory.hook --boot --namespace world --limit 10
python -m ark_memory.hook --prompt "$USER_PROMPT"
```

### Verify — all agents share the same DB

```bash
python -m ark_memory.hook --prompt "SQLite WAL" --namespace coding --limit 3
curl http://127.0.0.1:8765/healthz
curl http://127.0.0.1:8765/skill.md   # SKILL.md
curl http://127.0.0.1:8765/hook.py -o hook.py   # single-file copy
```

Flash demo (any machine on the LAN):

```bash
curl -X POST http://127.0.0.1:8765/api/retain -H 'Content-Type: application/json' \
  -d '{"namespace":"world","tier":"core","content":"I prefer dark mode, 2-space, no emoji","kind":"preference"}'

curl "http://127.0.0.1:8765/api/recall?q=dark%20mode&namespace=world&limit=5" | jq

curl -X POST http://127.0.0.1:8765/api/retain -H 'Content-Type: application/json' \
  -d '{"namespace":"coding","content":"@FastAPI uses @SQLite @WAL"}'
curl "http://127.0.0.1:8765/api/graph/ego?center=coding:fastapi&hops=2&limit=80" | jq .nodes
```

---

## 📚 Docs

| Page | What's inside |
|------|---------------|
| [`docs/architecture.md`](docs/architecture.md) | components, request lifecycle, SQLite schema, FTS5 `AND` recall, BFS graph windows, tiering, HDD tuning, topology |
| [`docs/api.md`](docs/api.md) | every REST endpoint + MCP tool, params, examples |
| [`docs/development.md`](docs/development.md) | local setup, env vars, project layout, testing, lint, typecheck, debugging |
| [`docs/contributing.md`](docs/contributing.md) | branch flow, PR checklist, code style, issue reports |
| [`AGENTS.md`](AGENTS.md) | agent wiring cheat-sheet (hook, MCP, namespaces) |
| [`SETUP_memory-server.md`](SETUP_memory-server.md) | home-server deploy, SSH, sudoers, runner |

---

## 🔧 Stack at a glance

`Python 3.11+ · FastAPI · uvicorn · aiosqlite · SQLite WAL + FTS5 (porter) · pydantic v2 · MCP (stdio + Streamable HTTP) · hook (stdlib urllib only) · force-graph UI · systemd · GitHub Actions (self-hosted runner) · pytest + ruff + mypy --strict`

---

## 📄 License

MIT — see [`LICENSE`](LICENSE).

> One file to replicate, one WAL to share, one hook to remember.
