# SIT suite — dev instance, over the wire

Exercised target: `http://127.0.0.1:8766` (**dev only, never prod `:8765`**).
The prod guard in `conftest.py` fails the session on any `:8765` URL, and the
session exits (no fake green) if dev `/healthz` is unreachable.

## Run

```bash
pytest tests/sit -v
ARK_SIT_URL=http://127.0.0.1:8766 pytest tests/sit -v   # explicit
pytest tests/sit -v --junitxml=sit-report.xml               # CI-style report
```

## Coverage

| file | proves |
|---|---|
| `test_sit_health_ui.py` | healthz, `/ui/` serves bundle w/ component boot, hook.py served, openapi routes |
| `test_sit_retain_recall.py` | retain → recall round-trip over HTTP |
| `test_sit_isolation.py` | namespace lanes + tier filters don't leak |
| `test_sit_ttl.py` | 3s TTL, polled until gone (≤25s) |
| `test_sit_graph.py` | `@mention` entity → ego window contains center; missing center 404 |
| `test_sit_hook.py` | real `hook.py` subprocess (`--prompt`, `--boot`) with `ARK_MEMORY_URL` pinned to dev |
| `test_sit_mcp.py` | MCP stdio `remember` → `recall` proxied to dev |

Known dev-instance issue (not asserted, tracked separately): server-mounted
`/mcp` HTTP returns 500 on dev — see `test_sit_mcp.py` docstring.

## Data policy

Tests write uniquely-prefixed namespaces (`sit-<timestamp>-*`) and **leave**
them for debug. Purge:

```bash
python tests/sit/purge_sit.py --prefix sit-          # list from here
# deletion runs on memory-server (no DELETE route) — command is printed
```

## Out of scope (later threads)

Vitest render tests, Playwright nightly (cron from Windows), CI wiring.
