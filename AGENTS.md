# AGENTS - Arkivum Shared Memory

All agents (opencode, codex, muse, local) share **same** memory-server WAL at `http://127.0.0.1:8765` (default) -> `$ARK_DATA_DIR/memory.db`. Point clients at a remote server by setting `ARK_MEMORY_URL` (see config table below).

## Replicable Hook (single file, no per-agent code)

**One-line setup (any OS, hook+MCP+skill):**
```bash
python -c "import urllib.request; exec(urllib.request.urlopen('http://127.0.0.1:8765/install.py').read().decode())"
# fallback: https://raw.githubusercontent.com/mekhastings/Arkivum/main/scripts/install.py
```

Or copy **one file** `ark_memory/hook.py` (stdlib only) to any client, set env, and call before LLM:

```bash
export ARK_MEMORY_URL=http://127.0.0.1:8765   # change to your memory server's URL if remote
# optional: export ARK_PROJECT=my-slug  # for project:slug namespace

# boot (once per session, 10ms)
python -m ark_memory.hook --boot --namespace world --limit 10

# pre-prompt (auto-recall, 15ms, targeted AND, no extra stuff)
python -m ark_memory.hook --prompt "how to deploy FastAPI on the memory server"
# -> prints:
# Relevant memories:
# - [episodic] coding: deploy FastAPI with SQLite WAL ...

# save
python -m ark_memory.mcp  # or REST
# via MCP tool `remember` or via REST:
curl -X POST http://127.0.0.1:8765/api/retain -H 'Content-Type: application/json' -d '{"namespace":"world","content":"..."}'
```

**For opencode** add to `~/.config/opencode/opencode.jsonc` (V2 nests servers under `mcp.servers`):

```json
"mcp": {
  "servers": {
    "ark-memory-local": {
      "type": "local",
      "command": ["python","-m","ark_memory.mcp"],
      "environment": {"ARK_MEMORY_URL":"http://127.0.0.1:8765","PYTHONPATH":"<REPO_PATH>"}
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

**Session-end capture (shipped):** `scripts/harness_session_end.py` is the harness-agnostic `SessionEnd` dispatcher for Claude Code and Codex CLI. It is detach + fail-open: Codex's `SessionEnd` hook caps at 3s (1s default, always synchronous, `async:true` ignored) and `/api/digest` may call an LLM, so capture always happens out-of-band — the dispatcher validates the hook payload, detach-spawns `python -m ark_memory.hook --session-end <transcript_path>`, and exits immediately.

Claude Code (v1.0.85+; `~/.claude/settings.json`, merge into existing `hooks`):

```json
{"hooks": {"SessionEnd": [{"matcher": "", "hooks": [{"type": "command", "command": "python <path-to-repo>/scripts/harness_session_end.py"}]}]}}
```

Codex CLI (`%USERPROFILE%\.codex\hooks.json` on Windows / `~/.codex/hooks.json` elsewhere):

```json
{"hooks": {"SessionEnd": [{"hooks": [{"type": "command", "command": "python <path-to-repo>/scripts/harness_session_end.py", "timeout": 3}]}]}}
```

Codex requires trusting the hook via `/hooks` on first use. Both harnesses pass the SAME stdin JSON (`{session_id, transcript_path, cwd, hook_event_name, reason}`) and the transcript file persists on disk after the hook runs.

Kill switch: `ARK_SESSION_CAPTURE=false` disables the dispatcher (`hook.py` itself does not check it). Coverage gap: crash-path sessions (interrupted/killed) do not fire `SessionEnd` on either harness — transcript capture is best-effort.

Manual/CLI fallback (ad-hoc capture, same digest path the opencode plugin uses via `plugins/ark-recall-hook`):

```bash
python -m ark_memory.hook --session-end <transcript-file>   # or: cat transcript | python -m ark_memory.hook --session-end
```

Transcript = last N turns (N from `--session-turns`, default 20). Fail-open: never raises, never blocks the harness. `ARK_SESSION_CAPTURE=false` also disables the opencode plugin's auto-capture.

## Why shared?

- Single writer `systemd ark-memory.service` on the memory server, many readers via `WAL` `synchronous=NORMAL`.
- All clients `GET /api/recall` via `ARK_MEMORY_URL` (default `http://127.0.0.1:8765`), never open file directly.
- `hook.py` is stdlib only, so **any machine** (laptop, WSL, the memory server itself) replicates with one env var.

## Configuration (env)

| Env var | Default | Purpose |
|---|---|---|
| `ARK_MEMORY_URL` | `http://127.0.0.1:8765` | Memory server base URL for hook/MCP/REST clients; set to the server's URL when remote. |
| `ARK_EMBEDDING_URL` | server-side default (BM25-only if unset) | OpenAI-protocol `/v1/embeddings` endpoint for vector recall. |
| `ARK_EMBED_MODE` | `local` (flipped from `remote` in remediation Phase 2, `ark_memory/app.py:102`) | Server-side embedding mode: `remote` / `auto` / `local` — see "Local hybrid embedding" below. |
| `ARK_DB` | `./memory.db` | Direct SQLite path (server-side; same-box/tests only). |
| `ARK_DATA_DIR` | server deployment dir | Server data directory holding `memory.db`, scratch, venv. |
| `ARK_API_KEY` | empty (open mode) | `X-API-Key` / `Authorization: Bearer` secret; required when the server enforces keys. |
| `ARK_LLM_URL` | `http://127.0.0.1:8080` | Base URL of the OpenAI-protocol chat endpoint used by consolidation synthesis and digest extraction (`ark_memory/llm_client.py`; degrades open — never raises). |
| `ARK_LLM_MODEL` | `qwen4-35b-a3b` | Model name sent in LLM chat-completion payloads. |
| `ARK_LLM_TIMEOUT_S` | `30.0` | LLM request timeout seconds; invalid/non-positive values fall back to the default. |
| `ARK_CONSOLIDATE_ENABLED` | `true` | Kill switch for the nightly consolidation worker (`ark_memory/consolidate.py` + its `deploy/cron-nightly.sh` line): `false` = no-op, no code revert needed. |
| `ARK_CONSOLIDATE_STATE` | `<db_dir>/consolidate_state.json` | JSON deferral/backoff state file for consolidation; corrupt state degrades open. |
| `ARK_SPOOL_PATH` | `~/.ark/spool.jsonl` | Client-side spool (retry queue) file override (`ark_memory/hook.py`). |
| `ARK_DIGEST_TTL` | `604800` (7 days) | Client-side TTL seconds for `--digest` / `--session-end` retained claims (`ark_memory/hook.py`). |
| `ARK_SESSION_CAPTURE` | unset (capture enabled) | `false` disables the opencode plugin's automatic session-end capture (`plugins/ark-recall-hook`). |

> **MemoryMax note:** `deploy/ark-memory.service` sets `MemoryMax=1G` (line 45), raised from 600M because local hybrid embedding measured a 417MB peak RSS (`docs/ranking-eval-phase7-local.log`) and the server needs headroom on top; the documented escape hatch if the box gets tight is running embeddings as a separate supervised service rather than raising further.

```bash
# client example
export ARK_MEMORY_URL=http://127.0.0.1:8765
export ARK_API_KEY=<shared secret>   # only if the server enforces keys
# server example
export ARK_DATA_DIR=<server data dir>
export ARK_EMBEDDING_URL=http://127.0.0.1:8080/v1/embeddings
```

## Local hybrid embedding

The server embeds with a **local in-process model** for the ANN leg of recall. Remediation Phase 2 flipped the code default to `ARK_EMBED_MODE=local` (`ark_memory/app.py:102`); `remote` remains the legacy HTTP embedder and the rollback knob.

- `ARK_EMBED_MODE`: `local` (default; in-process fastembed only) | `auto` (local fastembed first, remote fallback on failure/timeout) | `remote` (legacy HTTP embedder).
- Model pin `nomic-ai/nomic-embed-text-v1.5-Q` (768-dim, int8 quantized, CPU onnxruntime); override `ARK_EMBED_LOCAL_MODEL`. Tunables: `ARK_LOCAL_TIMEOUT_S` (10.0), `ARK_BACKFILL_CHUNK` (500), `ARK_BACKFILL_SLEEP_S` (0.2), `ARK_REINDEX_WALL_S` (3600). Deps: `fastembed==0.9.1` + `onnxruntime` (pyproject pins; the `<1.33` ceiling is a cp314 deviation).
- Measured (`docs/ranking-eval-phase7-local.log`, phase 7, seed 42, N=60): hybrid recall@5 **0.983** vs BM25-only **0.183** (delta +0.80), peak RSS 417MB, offline re-run proven; one known hard-case miss documented in the log. Eval: `python scripts/eval_recall.py --k 5 --n 60 --seed 42`.

**Version gate:** the active embedding identity lives in the `embed_meta` table; a model/dim mismatch at boot disables ANN (BM25-only serving, warning `embed model/dim mismatch — ANN disabled until reindex`) and never auto-drops. Recovery: stop the service, `python scripts/reindex_vectors.py --dry-run` then `--yes` (exit 0/2/1; a re-run converges, not resumes; pending merge_suggestions are dismissed). Details: `docs/record_schema.md`, "Embed model pin" section.

**Caveats:** the local leg is serialized (semaphore 1; OMP/ORT threads capped at 2) — plan QPS before enabling on shared boxes; the timeout does NOT cancel the underlying thread (bounded drain is a known limitation); same-dim model swaps still require an operator reindex (the resync check is count-only); do not enable `auto` on the memory server without checking `MemoryMax` headroom (the unit sets `MemoryMax=1G` vs the 417MB measured local-embed peak — `deploy/ark-memory.service:42-45`). Default-on promotion remains gated on open promotion blockers (ROC retune, bounded drain, OOM policy, QPS/SLO validation) even though the eval passed — hybrid stays opt-in in this release.

## Tools

- REST: `http://127.0.0.1:8765/api/recall?q=&namespace=&limit=20`, `/api/retain`, `/api/graph/ego`, `/healthz`, `/mcp`
- MCP: `remember`, `recall`, `graph_ego`, `reflect` (deprecated — returns a marker, no queue writes; nightly consolidation replaces it), `status`, `boot` (see `ark_memory/mcp.py`)
- Smoke kit: `python scripts/memory_smoke_test.py` verifies a client's end-to-end memory path (healthz, retain, dedup, recall, digest degrade-open, MCP stdio) against any server URL — see docs/hermes_memory_test.md for the Hermes/opencode self-test prompt.


## Automatic recall plugin

- `plugins/ark-recall-hook/` provides automatic `Relevant memories:` injection into opencode sessions (advisory, append-only) - see `plugins/ark-recall-hook/README.md` for activation.
- Tier gating: `retain` accepts `working`/`episodic`; `core`/`procedural` are server-gated via `kind`; `learned` is promotion-only (see `tier_transition_logic.md` at the repo root). Retain responses carry `requested_tier`/`tier_adjusted`.
