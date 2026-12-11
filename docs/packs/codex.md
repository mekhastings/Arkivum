<!-- pack: codex | template_version: 1 | pack_version: 1 | generated: 2026-12-07 -->
# Arkivum shared memory — codex pack

## What this is

This pack wires codex into the shared Arkivum memory: one SQLite WAL on
the memory server (`ARK_MEMORY_URL`, default `http://127.0.0.1:8765`), shared by every agent via REST, MCP,
and a stdlib-only hook. Canonical record schema: [../record_schema.md](../record_schema.md)
— not restated here.

## Install

One-line installer (any OS, hook + MCP + skill for all detected frameworks):

```bash
# The URL below is the on-server default (ARK_MEMORY_URL); replace it with
# your memory server's URL when installing from another machine.
python -c "import urllib.request; exec(urllib.request.urlopen('http://127.0.0.1:8765/install.py').read().decode())"
# fallback if the memory server is not reachable:
python -c "import urllib.request; exec(urllib.request.urlopen('https://raw.githubusercontent.com/mekhastings/Arkivum/main/scripts/install.py').read().decode())"
```

> Note: the server-served `hook.py` can drift from the repo version; re-run the installer after any server deploy (the nightly drift check logs mismatches).

## Pre-prompt hook wiring

`hook.py` is stdlib only — copy it (or pip-install the repo) and invoke it per
prompt before the LLM call (exact commands from AGENTS.md; adapt paths):

```bash
pip install git+https://github.com/mekhastings/Arkivum.git
export ARK_MEMORY_URL=http://127.0.0.1:8765   # pwsh: $env:ARK_MEMORY_URL='...'
python -m ark_memory.hook --boot --namespace world --limit 10  # once per session
python -m ark_memory.hook --prompt "$USER_PROMPT"               # per prompt, ~15ms
```

The hook prints `Relevant memories:` lines for injection as pre-prompt context. codex's
`~/.codex/config.toml` supports `[[hooks.SessionStart]]` / `[[hooks.SubagentStart]]` command tables
(verified on this machine); per-prompt wiring event names: **verify against your codex version** —
the hook itself is version-independent.

## MCP server config

TOML block for `~/.codex/config.toml`, shaped like the real
`[mcp_servers.<name>]` tables already present there (verify against your codex
version):

```toml
[mcp_servers.ark-memory]
command = "python"
args = ["-m", "ark_memory.mcp"]
env_vars = ["ARK_MEMORY_URL", "ARK_API_KEY", "PYTHONPATH"]
```

`env_vars` inherits those names from the codex process environment, so export
them before launching codex (adapt paths):

```bash
export ARK_MEMORY_URL=http://127.0.0.1:8765
export ARK_API_KEY=<shared-server-key>
export PYTHONPATH=/path/to/Arkivum
```

## Daily commands

```bash
export ARK_MEMORY_URL=http://127.0.0.1:8765   # pwsh: $env:ARK_MEMORY_URL='...'
# optional: export ARK_PROJECT=my-slug   # scopes to project:slug namespace

# boot (once per session, ~10ms)
python -m ark_memory.hook --boot --namespace world --limit 10

# recall (BM25 AND, ~15ms)
python -m ark_memory.hook --prompt "how to deploy FastAPI on the memory server"
curl "http://127.0.0.1:8765/api/recall?q=hello&namespace=world&limit=5"

# remember (single)
curl -X POST http://127.0.0.1:8765/api/retain -H 'Content-Type: application/json' -d '{"namespace":"world","content":"..."}'
```

Batch flush (spool / bulk writes), one contract: `POST /api/retain_batch`
takes `{"items":[RetainRequest,...]}` (1-100), runs one pipeline per item with
a single commit, and reports per-item `created`/`duplicate`/`rejected`/`error`
— drop only `rejected` (`never_persist`), re-send `error` items next flush;
full contract in [../../ark_memory/admin_guide.md](../../ark_memory/admin_guide.md).

## Troubleshooting

- **Recall latency:** the hook is hard-capped at 0.5s (`_TIMEOUT`, `hook.py`) and prints `ark: degraded (...)` lines on failure — it never blocks the agent >500ms.
- **Auth:** set `ARK_API_KEY` in the environment; hook/MCP clients send it as `X-API-Key`. Server runs open mode while no key is set.
- **BM25-only degraded mode:** embedder down (breaker open) or ANN layer dark → recall still works lexically with `{"degraded": true}`; expected degradation, not an outage.
