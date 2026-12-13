<p align="center">
  <img src="assets/logo.svg" alt="Arkivum" width="700"/>
</p>

<p align="center">
  <a href="https://github.com/mekhastings/Arkivum/actions/workflows/ci.yml"><img src="https://github.com/mekhastings/Arkivum/actions/workflows/ci.yml/badge.svg" alt="CI"/></a>
  <img src="https://img.shields.io/badge/coverage-89%25-brightgreen" alt="coverage"/>
  <img src="https://img.shields.io/badge/tests-261%20passed%20%2B%201%20xfail-success" alt="tests"/>
  <img src="https://img.shields.io/badge/version-0.1.115-blue" alt="version"/>
  <img src="https://img.shields.io/badge/status-active%20development-brightgreen" alt="status"/>
  <img src="https://img.shields.io/badge/python-3.11%2B-blue" alt="python"/>
  <img src="https://img.shields.io/badge/license-MIT-green" alt="license"/>
</p>

<p align="center">
  <b>One shared memory for every agent you run.</b><br/>
  <sub>Arkivum is a small self-hosted server that remembers across sessions, machines, and models — so your next agent starts where the last one left off.</sub>
</p>

<p align="center">
  <code>REST @ :8765/api/*</code> •
  <code>MCP @ :8765/mcp</code> •
  <code>hook @ :8765/hook.py</code> •
  <code>UI @ :8765/ui</code>
</p>

---

## Why Arkivum

Every agent session starts knowing nothing. Decisions, fixes, preferences, and half-finished plans evaporate when the chat closes — and the next agent, on another machine or another model, rediscovers them from scratch.

Arkivum fixes that with one shared memory file. A single lightweight server owns the database; every agent reads and writes through HTTP or MCP instead of touching the file. What agent A learns on Monday, agent B recalls on Friday, without either knowing the other exists.

It is built for a small always-on box (even a spinning-HDD mini server), needs no cloud account, and talks to any agent through a dependency-free hook.

---

## Quickstart

Five minutes, same machine:

```bash
git clone https://github.com/mekhastings/Arkivum.git && cd Arkivum
python -m venv .venv && . .venv/bin/activate
pip install -e .

ARK_DB=./memory.db ARK_API_KEY= uvicorn ark_memory.app:app --host 0.0.0.0 --port 8765 --workers 1
```

Then teach it something and ask it back:

```bash
curl -X POST http://127.0.0.1:8765/api/retain -H 'Content-Type: application/json' \
  -d '{"namespace":"world","content":"I prefer dark mode, 2-space indent","kind":"core"}'

curl "http://127.0.0.1:8765/api/recall?q=dark%20mode&namespace=world&limit=5" | jq
```

To seed a demo database instead: `python -m ark_memory.seed_data`.

---

## How it works

```mermaid
flowchart LR
    subgraph Agents["Your agents, anywhere"]
        A[opencode / codex / claude]
    end
    subgraph Server["Memory server :8765"]
        API[FastAPI service<br/>single writer]
        DB[(memory.db<br/>SQLite WAL)]
    end
    A <-->|remember · recall<br/>REST or MCP| API
    API <--> DB
    H[hook.py<br/>stdlib only] -.->|injects context<br/>before each prompt| A
```

**Memories have structure.** Everything is stored in a tier and a namespace. Working memories expire automatically; episodic and learned hold events, fixes, and decisions; core and procedural hold identity, preferences, and durable how-to. Namespaces (`world`, `coding`, `fiction`, `visual-media`, `3d`, `planning`, …) keep domains apart, and `project:<slug>` scopes memory to one project.

**Recall is precise, not vibey.** Multi-word queries compile to full-text `AND` ranked by BM25, filtered by namespace, tier, and expiry — asking about "SQLite WAL" returns the one note containing both words, not three containing one. An entity graph is explored one small window at a time, so even huge graphs stay fast.

**Agents stay in the loop for free.** A single dependency-free hook script injects relevant memories before each prompt and captures session digests afterward. No SDK, no per-agent plugin code.

---

## Features

- **One writer, many readers** — a single FastAPI service owns the SQLite WAL; agents never touch the file, so there are no lock fights or split-brain copies.
- **Tiered memory with TTL** — scratch notes expire on their own; durable tiers keep what matters.
- **Targeted recall** — full-text `AND` + BM25 with namespace/tier filters, plus an opt-in local vector leg for hybrid search.
- **Windowed knowledge graph** — `@mentions` become entities and links, explored one neighborhood at a time through the UI or API.
- **Works with any agent** — REST, MCP (stdio + HTTP), and a stdlib-only hook; one-line installer wires hook, MCP, and skill together.
- **Curation built in** — merge duplicates, nudge importance with feedback, soft-delete with 90-day restore, nightly promotion of useful digests.
- **Private by default** — self-hosted, API-key support, secrets scrubbed before storage, `never_persist` for anything that must not be kept.

---

## Setup

**A. Same box as your agents** (quickest — see Quickstart above).

**B. Dedicated memory box** (recommended for fleets) — one-time on the server:

```bash
ssh <user>@<memory-server>
sudo apt update && sudo apt install -y python3.12-venv rsync
git clone https://github.com/mekhastings/Arkivum.git /srv/ark-memory
python3 -m venv /srv/ark-memory/.venv && /srv/ark-memory/.venv/bin/pip install -e /srv/ark-memory
sudo cp deploy/ark-memory.service /etc/systemd/system/ && sudo systemctl enable --now ark-memory.service
curl http://127.0.0.1:8765/healthz
```

Pushes to `main` deploy automatically via the self-hosted runner; `development` goes to the `:8766` dev instance. Full server notes: [`SETUP.md`](SETUP.md).

**Wire up any agent machine** (any OS, ~30 seconds, only needs Python 3.11+):

```bash
python -c "import urllib.request; exec(urllib.request.urlopen('http://192.168.68.75:8765/install.py').read().decode())"
export ARK_MEMORY_URL=http://192.168.68.75:8765
```

Or `pip install git+https://github.com/mekhastings/Arkivum.git` for hook + MCP only. For `opencode`, add the local/remote servers from the skill (`mcp.servers` in `opencode.jsonc`); for `codex`/`claude`, call the hook in a pre-prompt step:

```bash
python -m ark_memory.hook --boot --namespace world --limit 10
python -m ark_memory.hook --prompt "$USER_PROMPT"
```

---

## Docs

| Page | What's inside |
|------|---------------|
| [`docs/architecture.md`](docs/architecture.md) | components, schema, recall ranking, graph windows, HDD tuning |
| [`docs/api.md`](docs/api.md) | every REST endpoint and MCP tool, with examples |
| [`docs/development.md`](docs/development.md) | local setup, env vars, layout, testing, lint, debugging |
| [`docs/contributing.md`](docs/contributing.md) | branch flow, PR checklist, code style |
| [`AGENTS.md`](AGENTS.md) | agent wiring cheat-sheet |
| [`SETUP.md`](SETUP.md) | memory-server deploy, SSH, sudoers, runner |

---

## Development

```bash
pip install -e ".[dev]"
pytest -q --override-ini="pythonpath=." --cov=ark_memory --cov-report=term-missing
ruff check ark_memory
mypy --strict ark_memory
```

---

## License

MIT — see [`LICENSE`](LICENSE).
