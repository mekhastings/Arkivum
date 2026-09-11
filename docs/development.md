# Development

## Prereqs

- Python 3.11+, `git`, `curl`/`jq` for smoke tests.
- Clone + venv: `git clone https://github.com/mekhastings/Arkivum.git && cd Arkivum && python -m venv .venv && . .venv/bin/activate && pip install -e ".[dev]"`.

## Env vars

| Var | Default | Meaning |
|-----|---------|---------|
| `ARK_DB` | `./memory.db` (`:memory:` shared in tests) | SQLite file the single writer owns |
| `ARK_API_KEY` | empty (open) | if set, clients must send `X-API-Key` |
| `ARK_MEMORY_URL` | `http://127.0.0.1:8765` | server URL for hook/MCP/clients |
| `ARK_PROJECT` | empty | sets `project:<slug>` namespace scoping |

## Run locally

```bash
ARK_DB=./memory.db ARK_API_KEY= uvicorn ark_memory.app:app --host 0.0.0.0 --port 8765 --workers 1 --reload
curl http://127.0.0.1:8765/healthz
python -m ark_memory.hook --prompt "hello" --namespace world --limit 3
python -m ark_memory.mcp --stdio   # speak MCP on stdin/stdout (proxies ARK_MEMORY_URL)
```

Single worker only — two writers on one SQLite file is a lock fight by design.

## Layout

```
ark_memory/      app.py (API) · db.py (schema+pragmas) · tiering.py · hook.py (stdlib client)
                 mcp.py (tools) · schemas.py · models.py · logic.py · migration.py · seed_data.py
tests/           pytest suite (unit <10s · integration real-WAL · contract)
deploy/          ark-memory.service · ark-memory-dev.service · cron-nightly.sh · Caddyfile.example
scripts/         install.py (cross-platform) · install.sh · install.ps1 · install-hook.sh
docs/            architecture.md · api.md · development.md (this) · contributing.md
.agents/skills/ark-memory/SKILL.md   agent skill + memory taxonomy
ui/              force-graph front-end served at /ui
```

## Testing

```bash
pytest -q --override-ini="pythonpath=." --cov=ark_memory --cov-report=term-missing
pytest -m integration   # real WAL file on tmpfs
pytest -m "not integration"  # fast unit loop
```

Coverage gate is 80% (`--cov-fail-under=80` in CI). Markers: `unit` (in-memory, fast) · `integration` (real file, WAL semantics) · contract (wire shapes). Keep unit/integration/contract ≈ 70/20/10.

## Lint + types

```bash
ruff check ark_memory
mypy --strict ark_memory
```

Both run in CI (`ci.yml`) alongside `pytest --cov`. Fix `ruff`/`mypy` before pushing — PRs with red checks don't merge.

## Debugging tips

- `database is locked` → you have two writers. Kill the second `uvicorn --workers 2+` or stray `ARK_DB`-direct script; only the service writes prod.
- Hook prints nothing → hook fails **silent by design** (never breaks the agent). `curl $ARK_MEMORY_URL/healthz` to check the server; recall with `curl …/api/recall?q=…` to isolate.
- Empty recall on multi-word query → intended `AND` semantics: all tokens must co-occur. Drop to one token or check `namespace`/`tier` scoping.
- Migrations: FTS update triggers are disabled by design (batch-migration safety) — after bulk loads, verify `memories_fts` row counts; `migration.py` handles manual sync.
