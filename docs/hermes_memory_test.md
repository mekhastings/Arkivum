# Hermes Memory Self-Test Runbook

Self-verification kit for the Arkivum shared-memory integration. An agent
(Hermes, or any other client) can be prompted with the block in section 4 to
verify its end-to-end memory path and report the results — no human
inspection required.

## 1. What this is

`scripts/memory_smoke_test.py` is a stdlib-only smoke test that probes a
client's path to an Arkivum shared-memory server:

1. **healthz** — server reachable and healthy
2. **retain** — write a unique marker memory into the test namespace
3. **exact-dedup** — re-retain the same content; the server must flag it
4. **recall** — the marker must come back from `GET /api/recall`
5. **near-dupe** (SOFT) — a rephrased marker; PASS if flagged, INFO if not
6. **digest** (degrade-open) — `POST /api/digest`; captured=0 is normal when
   the server's LLM endpoint is down
7. **mcp-stdio** — spawn `python -m ark_memory.mcp` and complete the MCP
   stdio handshake (initialize → tools/list)

Writes go **only** under the test namespace (`ARK_SMOKE_NS`, default
`test:hermes-smoke`). Rows are left behind by design — the server has no
delete endpoint — and the namespace is inert (nothing else reads it).

## 2. Prerequisites

- The Arkivum repo (for the script + the MCP package wiring):
  `D:\llamaccp\Arkivum`
- Python 3.11+ on PATH (the MCP check needs the `mcp` package installed;
  if it is missing, that check SKIPs with a diagnostic instead of failing)
- The memory server reachable from this machine.
- Env vars (all optional):

| Env var | Default | Purpose |
|---|---|---|
| `ARK_MEMORY_URL` | `http://127.0.0.1:8765` | Server base URL. **LAN clients should use `http://192.168.68.75:8765`.** |
| `ARK_API_KEY` | unset | Sent as `X-API-Key` when the server enforces keys. Never printed. |
| `ARK_SMOKE_NS` | `test:hermes-smoke` | Test namespace for all writes. |
| `ARK_SMOKE_TIMEOUT_S` | `10` | Per-request timeout seconds. |

## 3. Run + interpret

```pwsh
$env:ARK_MEMORY_URL = 'http://192.168.68.75:8765'   # pwsh; use your platform's equivalent
python D:\llamaccp\Arkivum\scripts\memory_smoke_test.py
```

One line per check, then a summary `N passed, M failed, K skipped, J info`.
Exit code is 0 iff there are zero FAIL lines.

| Status | Meaning | Action |
|---|---|---|
| PASS | Check succeeded | none |
| FAIL | Check failed | Diagnose from the printed detail (server down, wrong URL, key rejected, protocol error). Do not attempt to fix server code. |
| SKIP | Check not exercised (e.g. server unreachable after healthz, or MCP child could not spawn) | Note it; not a failure by itself |
| INFO | Informational | **`near-dupe` INFO (not flagged) and `digest` INFO (degrade-open) are NORMAL when the embed/LLM endpoints are down — not failures.** |

If healthz cannot reach the server, every subsequent check SKIPs and the run
exits 1 — that is the "server unreachable / wrong URL / key rejected" case.

## 4. THE PROMPT (paste-ready for Hermes)

```text
Verify the Arkivum shared-memory integration. Read
D:\llamaccp\Arkivum\docs\hermes_memory_test.md. Run:
$env:ARK_MEMORY_URL='http://192.168.68.75:8765'; python
D:\llamaccp\Arkivum\scripts\memory_smoke_test.py (pwsh; use the equivalent
env syntax on your platform; supply ARK_API_KEY if the runbook says the
server enforces keys). Report every check line verbatim. INFO lines about
near-dupe or digest degrade-open are expected when the embed/LLM endpoints
are down — do not treat them as failures. If any check FAILs, diagnose from
the printed detail (server down, wrong URL, key rejected, MCP handshake) and
report the diagnosis; do not attempt to fix server code.
```

## 5. Cleanup

There is nothing to clean up: the server has no delete endpoint, and rows
written under the test namespace are inert (no client recalls them by
default). Re-running the test is safe — the marker is unique per run
(uuid4), so exact-dedup only ever fires within a single run.

## 6. opencode equivalence

The opencode integration exercises the same endpoints automatically: the
ark-recall-hook plugin recalls via `GET /api/recall` before each prompt and
retains via `POST /api/retain` / `POST /api/digest` at session end. The smoke
test verifies the identical HTTP surface, so a green run implies the
opencode plugin's transport path is healthy too.
