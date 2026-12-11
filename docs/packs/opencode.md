<!-- pack: opencode | template_version: 1 | pack_version: 1 | generated: 2026-12-07 -->
# Arkivum shared memory — opencode pack

## What this is

This pack wires opencode into the shared Arkivum memory: one SQLite WAL on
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

The installer writes the hook config for opencode. Wire it as a `pre` hook or
an `AGENTS.md` rule so the model never has to decide to call recall:

```md
On start, call boot world. Before answering, the hook already injected
Relevant memories - use them.
```

The hook runs `python -m ark_memory.hook --prompt "{prompt}"` in ~15ms and
injects `Relevant memories:` as system context. Manual equivalents (adapt
paths):

```bash
python -m ark_memory.hook --boot --namespace world --limit 10   # once per session
python -m ark_memory.hook --prompt "how to deploy FastAPI on the memory server"
```

Then in prompt just say `recall`/`remember`/`boot`, or let the hook inject.

## MCP server config

Verified against the live `~/.config/opencode/opencode.jsonc` (key redacted; V2 nests servers under the `servers` wrapper):

```json
"mcp": {
  "servers": {
    "ark-memory-local": {
      "type": "local",
      "command": ["python", "-m", "ark_memory.mcp"],
      "environment": {
        "ARK_MEMORY_URL": "http://127.0.0.1:8765",
        "ARK_API_KEY": "<shared-server-key>",
        "PYTHONPATH": "<REPO_PATH>"
      },
      "enabled": true
    }
  }
}
```

The live config's `"enabled": true` is a legacy leftover V2 ignores — `disabled: true` is the only per-server toggle (omit it to stay enabled).

`opencode mcp list` should show `ark-memory-local ✓ connected`.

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
