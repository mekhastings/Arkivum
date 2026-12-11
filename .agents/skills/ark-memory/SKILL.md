---
name: ark-memory
description: "Shared agentic memory (WAL+FTS5+BFS) for any agent - remember/recall via MCP or hook, all clients share one memory server"
disable-model-invocation: false
---

# Ark Memory - Shared Memory for Any Agent

All agents (`opencode`, `codex`, `claude`, `muse`, local) share **one** WAL on the memory server at `http://127.0.0.1:8765` (default; the DB lives in the server data dir, `$ARK_DATA_DIR/memory.db`). Point clients at a remote server with `ARK_MEMORY_URL`. REST + MCP + hook all hit the same DB.

## Install (one-liner, works on any agent framework)

**Universal (30s, any OS, any agent - opencode/codex/claude/muse) — hook+MCP+skill:**
```bash
# cross-platform (PowerShell/cmd/bash/zsh — only python 3.11+ needed)
python -c "import urllib.request; exec(urllib.request.urlopen('http://127.0.0.1:8765/install.py').read().decode())"
# fallback if the memory server is not yet deployed:
python -c "import urllib.request; exec(urllib.request.urlopen('https://raw.githubusercontent.com/mekhastings/Arkivum/main/scripts/install.py').read().decode())"

# OS-specific shorthands (same installer):
curl -fsSL http://127.0.0.1:8765/install.sh | bash   # Linux/Mac/WSL
irm http://127.0.0.1:8765/install.ps1 | iex          # Windows PowerShell
```
This installs `hook` + `MCP` (`ark-memory-local` + `ark-memory-remote`) + `skill` to **all** detected frameworks at once, so any agent on that machine shares `http://127.0.0.1:8765` `scripts/install.py:1`.

**Option A - pip (manual):**
```bash
pip install git+https://github.com/mekhastings/Arkivum.git
export ARK_MEMORY_URL=http://127.0.0.1:8765   # default; change to your memory server's URL if remote
# optional: export ARK_PROJECT=my-slug  # for project:slug namespace
python -m ark_memory.hook --boot --namespace world --limit 10  # test 10ms
python -m ark_memory.hook --prompt "how to deploy FastAPI"
```

**Option B - single file (no pip, stdlib only):**
```bash
curl -fsSL http://127.0.0.1:8765/hook.py -o ark_hook.py  # or copy ark_memory/hook.py
export ARK_MEMORY_URL=http://127.0.0.1:8765
python ark_hook.py --prompt "hello"
```
`hook.py` is stdlib only (`urllib`), so **any machine** replicates.

## MCP - any agent

The repo ships `ark_memory/mcp.py` with 6 tools: `remember`, `recall` (targeted `AND`), `graph_ego`, `reflect`, `status`, `boot`. Mixture: direct DB on the memory server, HTTP proxy elsewhere.

**For opencode** (`opencode.jsonc`; V2 nests servers under `mcp.servers`):
```json
"mcp": {
  "servers": {
    "ark-memory-local": {
      "type": "local",
      "command": ["python","-m","ark_memory.mcp"],
      "environment": {"ARK_MEMORY_URL":"http://127.0.0.1:8765","PYTHONPATH":"/path/to/Arkivum"}
    },
    "ark-memory-remote": {
      "type": "remote",
      "url": "http://127.0.0.1:8765/mcp"
    }
  }
}
```
Then prompt: `use ark-memory-local to recall q="SQLite WAL" namespace="coding"` or let hook inject.

**For codex / claude** (same hook, no opencode):
```bash
pip install git+https://github.com/mekhastings/Arkivum.git
export ARK_MEMORY_URL=http://127.0.0.1:8765
# add to your agent's pre-prompt hook:
python -m ark_memory.hook --prompt "$USER_PROMPT"
```

**For any agent via REST (no MCP):**
```bash
curl -X POST http://127.0.0.1:8765/api/retain -H 'Content-Type: application/json' -d '{"namespace":"world","content":"..."}'
curl "http://127.0.0.1:8765/api/recall?q=hello&namespace=world&limit=5"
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

## Auto-remember categories (call `remember` when you see these - no asking)

The LLM should auto-call `ark-memory-local:remember` when it detects these, using `namespace`/`tier`/`kind`/`importance`:

**`world` (`core` `procedural`, 0.9):** who you are, preferences (terse, 2-space, no emoji, dark mode), setups (`memory server URL + Tailscale`, `Tailscale` vs `Caddy`, `pnpm`), workflows (`WAL synchronous=NORMAL`, `ionice -c3`)

**`coding` (`learned` `episodic`):** fixes (`203/EXEC venv symlink -> --copies + python -m uvicorn`), decisions (`v1 FTS5 only`), patterns (`FastAPI aiosqlite WAL`, `MemoryMax=600M`), project `project:ark-memory` slug

**`fiction` (`episodic` `core`):** character (name/voice/arc), world (lore/map/rules), plot (beats/outline/open threads), style (POV/tense/themes), draft (scene summary + plan change)

**`visual-media` (photo/video gen+edit `learned` `procedural`):** prompt (`model + seed + hash assets/{hash}`), preset (color grade/LUT/export), workflow (`Comfy/SD`, `Resolve` preset, `tmpfs` scratch), edit

**`3d` / `blender` (`procedural` `learned`):** model/rig (mesh/modifier/rig), material (shader/HDRI), workflow (`Blender 4.x`, `Geometry Nodes`, `Cycles samples 128`, `IOWeight=10`), asset `project:blender-shorts-2026`

**`planning` (`episodic`):** plan (`v1 widget only, v1.1 sqlite-vec`), decision (`genre as namespace`), reflection (`reflect queue pending`)

Example: user says "I prefer dark mode and we changed plan to use Tailscale" -> auto-call `remember` twice (`world` `preference` + `planning` `decision`) without `remember this`.

## What to write (criteria)

The `tier` column is the tier name to SEND at retain. Always SEND the tier
name from the table below: the server ignores client-set `core`/`procedural`/
`learned` (D5, `app.py` retain) and gates the stored tier via `kind`
(`tiering.py`), so sending the gated name is correct on REST, MCP-proxy,
MCP-direct, and hook paths alike (a `kind`-gated `learned` stores as
`episodic` -- promotion-only, by design). Omission is NOT an option: the MCP
tool and hook default to `episodic`, which the server honors -- omitting
would silently misfile core/procedural writes as episodic. Sending a
namespace like `world` as a tier is a validation error and the write is
dropped.

| kind | tier to send | default namespace | write when |
|---|---|---|---|
| `core` | `core` | `world` | identity, topology, standing decisions |
| `learned` | `learned` | `coding` | decisions + rationale |
| `procedural` | `procedural` | `world`/`coding` | repeatable procedures |
| `episodic` | `episodic` | any | events, with TTL |
| `digest` | `working` | resolved (default `world`) | task-completion summaries (auto-expire) |

NEVER write: secrets, git-readable facts, transient state.

## Digest at task completion

When a task finishes, distill it (2-4 sentences) and store as a `digest`:

```bash
python -m ark_memory.hook --digest "<2-4 sentence distillation>"
```

Kind `digest`, tier `working`, TTL 7 days (`ARK_DIGEST_TTL` overrides); spools offline like `--remember`.

When asserting infrastructure facts in output or docs, cite the memory id recalled.

## Server-side: local hybrid embedding (opt-in)

The memory server can embed with a **local in-process model** for the ANN leg of recall. It is **opt-in** — the code default stays `ARK_EMBED_MODE=remote` (legacy HTTP embedder). Server env: `ARK_EMBED_MODE` (`remote` | `auto` = local-first with remote fallback | `local`), `ARK_EMBED_LOCAL_MODEL` (pin `nomic-ai/nomic-embed-text-v1.5-Q`, 768-dim int8 CPU onnxruntime), `ARK_LOCAL_TIMEOUT_S` (10.0), `ARK_BACKFILL_CHUNK` (500), `ARK_BACKFILL_SLEEP_S` (0.2), `ARK_REINDEX_WALL_S` (3600). Measured: hybrid recall@5 0.983 vs BM25-only 0.183 (phase 7, seed 42, N=60 — `docs/ranking-eval-phase7-local.log`).

On a model/dim mismatch the server serves BM25-only until an operator reindexes (the `embed_meta` gate never auto-drops). Reindex one-liner: stop the service, `python scripts/reindex_vectors.py --dry-run` then `--yes`. Caveats: serialized local leg (plan QPS), the timeout does not cancel the worker thread, check `MemoryMax=600M` headroom before enabling `auto`; default-on promotion remains gated on open blockers.

## Tools

- REST: `http://127.0.0.1:8765/api/recall`, `/api/retain`, `/api/graph/ego?center=...&hops=2&limit=80`, `/healthz`, `/mcp`
- MCP: `remember`, `recall`, `graph_ego`, `reflect`, `status`, `boot` (see `ark_memory/mcp.py`)
- UI: `http://127.0.0.1:8765/ui` (graph windowing, `force-graph`)

## Verify

```bash
opencode mcp list  # should show ark-memory-local ✓ connected
python -m ark_memory.hook --prompt "test" --namespace world
curl http://127.0.0.1:8765/healthz
```

## Why shared?

- Single writer `systemd ark-memory.service` on the memory server, many readers via `WAL` `synchronous=NORMAL`.
- All clients `GET /api/recall` via `ARK_MEMORY_URL` (default `http://127.0.0.1:8765`), never open file directly.
- `hook.py` is stdlib only, so **any machine** replicates with one env var.
