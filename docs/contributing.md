# Contributing

## Branch flow

`main` = prod (`:8765`) · `development` = integration (`:8766`) · `feature/m<N>-<slug>` = active work.

1. Branch from `development`: `git checkout development && git pull && git checkout -b feature/m5-my-thing`.
2. Keep milestones small; one PR per milestone, back into `development`.
3. PRs need green CI (`pytest --cov --cov-fail-under=80`, `ruff`, `mypy --strict`) + a review before merge. `main` deploys on merge — never push straight to it.

## PR checklist

- [ ] `pytest -q` green, new behavior covered (unit preferred, integration for WAL semantics)
- [ ] `ruff check ark_memory` + `mypy --strict ark_memory` clean
- [ ] REST/MCP shape changes documented in `docs/api.md`
- [ ] Schema/pragma changes noted in `docs/architecture.md`
- [ ] No secrets, IPs beyond the documented LAN default, or machine-specific paths in code

## Code style

- `ruff` line-length 100, target `py311`. `mypy --strict` — type every new function.
- Keep the hot path dependency-free: **`hook.py` stays stdlib-only** (`urllib`). If your change needs a third-party import in the hook, it doesn't belong in the hook — put it server-side.
- Prefer targeted recall over broad: new recall features must keep `AND` semantics default.

## Reporting issues

Open an issue with: what you ran (server + agent side), expected vs actual (paste `curl` + output), `healthz` result, and whether prod `:8765` or dev `:8766`. Logs from `journalctl -u ark-memory` (or `-dev`) beat screenshots.
