# AGENTS - Arkivum Shared Memory

All agents (opencode, codex, muse, local) share **same** `memory-server` WAL at `http://127.0.0.1:8765` -> `/opt/ark-memory/memory.db`.

## Replicable Hook (single file, no per-agent code)

**One-line setup (any OS, hook+MCP+skill):**
```bash
python -c "import urllib.request; exec(urllib.request.urlopen('http://127.0.0.1:8765/install.py').read().decode())"
# fallback: https://raw.githubusercontent.com/mekhastings/Arkivum/main/scripts/install.py
```

Or copy **one file** `ark_memory/hook.py` (stdlib only) to any client, set env, and call before LLM:

```bash
export ARK_MEMORY_URL=http://127.0.0.1:8765
# optional: export ARK_PROJECT=my-slug  # for project:slug namespace

# boot (once per session, 10ms)
python -m ark_memory.hook --boot --namespace world --limit 10

# pre-prompt (auto-recall, 15ms, targeted AND, no extra stuff)
python -m ark_memory.hook --prompt "how to deploy FastAPI on memory-server"
# -> prints:
# Relevant memories:
# - [episodic] coding: deploy FastAPI with SQLite WAL ...

# save
python -m ark_memory.mcp  # or REST
# via MCP tool `remember` or via REST:
curl -X POST http://127.0.0.1:8765/api/retain -H 'Content-Type: application/json' -d '{"namespace":"world","content":"..."}'
```

**For opencode** add to `opencode.jsonc` (V2 nests servers under `mcp.servers`; already configured on dev-workstation `$env:USERPROFILE\.config\opencode\opencode.jsonc`):

```json
"mcp": {
  "servers": {
    "ark-memory-local": {
      "type": "local",
      "command": ["python","-m","ark_memory.mcp"],
      "environment": {"ARK_MEMORY_URL":"http://127.0.0.1:8765","PYTHONPATH":"D:\\dev-workstation\\Arkivum"}
    }
  }
}
```

Then in prompt just say `recall`/`remember`/`boot` or let hook inject before LLM.

**For codex/claude** (same hook, no opencode):
```bash
pip install git+https://github.com/mekhastings/Arkivum.git
export ARK_MEMORY_URL=http://127.0.0.1:8765
# add to your agent's pre-prompt hook:
python -m ark_memory.hook --prompt "$USER_PROMPT"
```

## Why shared?

- Single writer `systemd ark-memory.service` on `memory-server` HDD, many readers via `WAL` `synchronous=NORMAL`.
- All clients `GET /api/recall` via `127.0.0.1:8765`, never open file directly.
- `hook.py` is stdlib only, so **any machine** (MacBook Air, WSL, memory-server) replicates with one env var.

## Tools

- REST: `http://127.0.0.1:8765/api/recall?q=&namespace=&limit=20`, `/api/retain`, `/api/graph/ego`, `/healthz`, `/mcp`
- MCP: `remember`, `recall`, `graph_ego`, `reflect`, `status`, `boot` (see `ark_memory/mcp.py`)

