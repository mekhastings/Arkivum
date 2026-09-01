---
name: ark-memory
description: "Shared agentic memory (WAL+FTS5+BFS) for any agent - remember/recall via MCP or hook, all clients share homepuff2"
disable-model-invocation: false
---

# Ark Memory - Shared Memory for Any Agent

All agents (`opencode`, `codex`, `claude`, `muse`, local) share **one** WAL on `homepuff2` at `http://192.168.68.75:8765` (`/srv/ark-memory/memory.db`). REST + MCP + hook all hit the same DB.

## Install (one file, works everywhere)

**Option A - pip (recommended, auto-installs MCP):**
```bash
pip install git+https://github.com/mekhastings/Arkivum.git
export ARK_MEMORY_URL=http://192.168.68.75:8765
# optional: export ARK_PROJECT=my-slug  # for project:slug namespace
python -m ark_memory.hook --boot --namespace world --limit 10  # test 10ms
python -m ark_memory.hook --prompt "how to deploy FastAPI"
```

**Option B - single file (no pip, stdlib only):**
```bash
curl -fsSL http://192.168.68.75:8765/hook.py -o ark_hook.py  # or copy ark_memory/hook.py
export ARK_MEMORY_URL=http://192.168.68.75:8765
python ark_hook.py --prompt "hello"
```
`hook.py` is stdlib only (`urllib`), so **any machine** replicates.

## MCP - any agent

The repo ships `ark_memory/mcp.py` with 6 tools: `remember`, `recall` (targeted `AND`), `graph_ego`, `reflect`, `status`, `boot`. Mixture: direct DB on `homepuff2`, HTTP proxy elsewhere.

**For opencode** (`opencode.jsonc`):
```json
"mcp": {
  "ark-memory-local": {
    "type": "local",
    "command": ["python","-m","ark_memory.mcp"],
    "environment": {"ARK_MEMORY_URL":"http://192.168.68.75:8765","PYTHONPATH":"/path/to/Arkivum"},
    "enabled": true
  },
  "ark-memory-remote": {
    "type": "remote",
    "url": "http://192.168.68.75:8765/mcp",
    "enabled": true
  }
}
```
Then prompt: `use ark-memory-local to recall q="SQLite WAL" namespace="coding"` or let hook inject.

**For codex / claude** (same hook, no opencode):
```bash
pip install git+https://github.com/mekhastings/Arkivum.git
export ARK_MEMORY_URL=http://192.168.68.75:8765
# add to your agent's pre-prompt hook:
python -m ark_memory.hook --prompt "$USER_PROMPT"
```

**For any agent via REST (no MCP):**
```bash
curl -X POST http://192.168.68.75:8765/api/retain -H 'Content-Type: application/json' -d '{"namespace":"world","content":"..."}'
curl "http://192.168.68.75:8765/api/recall?q=hello&namespace=world&limit=5"
```

## Automatic hook (efficient, no prompting)

Don't make the LLM decide to call `recall` each turn. Wire `hook.py` as pre-prompt:

- **opencode:** add a `pre` hook or `AGENTS.md` rule:
  ```md
  On start, call boot world. Before answering, the hook already injected Relevant memories - use them.
  ```
  Hook runs `python -m ark_memory.hook --prompt "{prompt}"` in ~15ms and injects `Relevant memories:` as system context.

- **codex/claude:** set `prePromptCommand: "python -m ark_memory.hook --prompt"`

All share same memory, limit `5` per namespace, `AND` semantics so no extra stuff.

## Tools

- REST: `http://192.168.68.75:8765/api/recall`, `/api/retain`, `/api/graph/ego?center=...&hops=2&limit=80`, `/healthz`, `/mcp`
- MCP: `remember`, `recall`, `graph_ego`, `reflect`, `status`, `boot` (see `ark_memory/mcp.py`)
- UI: `http://192.168.68.75:8765/ui` (graph windowing, `force-graph`)

## Verify

```bash
opencode mcp list  # should show ark-memory-local ✓ connected
python -m ark_memory.hook --prompt "test" --namespace world
curl http://192.168.68.75:8765/healthz
```

## Why shared?

- Single writer `systemd ark-memory.service` on `homepuff2` HDD, many readers via `WAL` `synchronous=NORMAL`.
- All clients `GET /api/recall` via `192.168.68.75:8765`, never open file directly.
- `hook.py` is stdlib only, so **any machine** replicates with one env var.
