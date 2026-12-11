# Memory server setup & operations — ark-memory

> This file documents setup/operations of the shared memory server. All
> host-specific values below are placeholders: set `ARK_DATA_DIR` (server data
> dir) and `ARK_MEMORY_URL` (client-side, default `http://127.0.0.1:8765`) to
> your deployment values.

## Configuration (env)

| Env var | Default | Where | Purpose |
|---|---|---|---|
| `ARK_MEMORY_URL` | `http://127.0.0.1:8765` | clients | Memory server base URL for hook/MCP/REST; set to the server's URL when remote. |
| `ARK_EMBEDDING_URL` | unset (BM25-only fallback) | server | OpenAI-protocol `/v1/embeddings` endpoint override for vector recall. |
| `ARK_EMBED_MODE` | `remote` | server | Embedding mode: `remote` (legacy HTTP embedder) / `auto` (local first, remote fallback) / `local` (local only) — see "Optional: local hybrid embedding" below. |
| `ARK_DB` | `./memory.db` | server/tests | Direct SQLite path (skips the HTTP hop). |
| `ARK_DATA_DIR` | server deployment dir | server/CI | Data directory holding `memory.db`, scratch, venv. |
| `ARK_API_KEY` | empty (open mode) | server + clients | `X-API-Key` secret; see "Manual step 1" below. |

v4.2 (hybrid BM25 + ANN recall, delete API) is live on the memory server and the deploy
pipeline is fully automated. This doc records what is already in place and the
two short manual steps that remain: the API-key enforcement flip and housekeeping.

## What is already running (verified 2026-12-07)

- `ark-memory.service` runs the latest `main`; `healthz` OK, 40 memories,
  40/40 vectors in sync (`memory_vec_idx` == `memories`), delete API live, and
  the legacy pre-`8af95fb` FTS `'delete'` triggers are repaired at startup.
- The server is currently in **open mode** (no `ARK_API_KEY` in its environment),
  so every `/api/*` route answers without a key until the flip in step 1 below.
- Embeddings: `embeddinggemma-300m-Q4_0` via llama-swap at
  `http://<embed-server>:8080/v1/embeddings` (OpenAI `/v1/embeddings` protocol,
  `ARK_EMBED_MODEL` names the alias). The circuit breaker falls back to BM25-only
  if the embedder is cold or unreachable; `ARK_EMBEDDING_URL` is only needed to
  override the default.

## Optional: local hybrid embedding (opt-in, measured)

The server supports an **in-process local embedding model** for the ANN leg of
recall. It is **opt-in**: the code default stays `ARK_EMBED_MODE=remote` (the
remote llama-swap embedder above).

- `ARK_EMBED_MODE`: `remote` (default, legacy HTTP embedder) | `auto` (local
  fastembed first, remote fallback on failure/timeout) | `local` (local only).
- Model pin `nomic-ai/nomic-embed-text-v1.5-Q` (768-dim, int8 quantized, CPU
  onnxruntime); override with `ARK_EMBED_LOCAL_MODEL`.
- Tunables: `ARK_LOCAL_TIMEOUT_S` (default 10.0), `ARK_BACKFILL_CHUNK` (500),
  `ARK_BACKFILL_SLEEP_S` (0.2).
- Deps pinned in `pyproject.toml`: `fastembed==0.9.1` + `onnxruntime` (the
  `<1.33` ceiling is a cp314 deviation — PyPI publishes no cp314 onnxruntime
  `<1.24`).
- Measured (`docs/ranking-eval-phase7-local.log`, phase 7, seed 42, N=60,
  `python scripts/eval_recall.py --k 5 --n 60 --seed 42`): hybrid recall@5
  **0.983** vs BM25-only **0.183** (delta +0.80); peak RSS **417MB**; one
  known hard-case miss documented in the log; offline re-run proven.

### Version gate + reindex runbook

The active embedding identity (model/dim/prefix/normalize) is stored in the
`embed_meta` table. On boot, a model/dim mismatch **disables ANN** (BM25-only
serving; warning log `embed model/dim mismatch — ANN disabled until reindex`)
and **never auto-drops** anything. Recovery:

```bash
sudo systemctl stop ark-memory.service
python scripts/reindex_vectors.py --dry-run   # planned counts, no writes
python scripts/reindex_vectors.py --yes       # full reindex
sudo systemctl start ark-memory.service
```

Exit codes: 0 ok / 2 usage refusal / 1 wall-budget abort (`ARK_REINDEX_WALL_S`,
default 3600s — size it for the full pass on large DBs). Abort semantics:
committed batches stay, but a re-run **converges, not resumes** (requeue picks
vec-IS-NULL live rows only). Reindex also dismisses pending
`merge_suggestions`. Same-dim model swaps still require this operator reindex
(the resync check is count-only). Details: `docs/record_schema.md`,
"Embed model pin" section.

**Before enabling `auto` on the memory server:** the local leg is serialized
(semaphore 1; OMP/ORT threads capped at 2) — plan QPS before enabling on
shared boxes — and the timeout does not cancel the underlying thread (bounded
drain is a known limitation). Check `MemoryMax` headroom first: the unit caps
at 600M and the measured 417MB peak leaves limited room, so a `MemoryMax`
review is a separate open gate. Promotion to default-on remains gated on the
open promotion blockers (ROC retune, bounded drain, OOM policy, QPS/SLO
validation) even though the eval passed — hybrid stays opt-in in this release.

## Automated deploy pipeline (no manual restarts for code)

> **Branch note:** the GitHub *default branch* is `main` (flipped 2026-12-08); all work
> targets `main` and CI fires only on `main` pushes/PRs. Base PRs on `main`
> explicitly (`gh pr create --base main`).

`.github/workflows/ci.yml` on every push to `main`: rsyncs the repo to
`$ARK_DATA_DIR`, rebuilds `$ARK_DATA_DIR/.venv`, runs a sqlite-vec smoke
test, then does an **explicit** `systemctl enable` + `systemctl restart` (the old
`enable --now || restart` was a no-op on a running service). The job fails loudly
if `ActiveEnterTimestamp` is unchanged after the restart, or if `/api/boot` still
404s — a silent stale deploy shows as red CI. A `401` from `/api/boot` is
accepted (it means the API-key gate is on).

## sudoers grants (already in place)

- `/etc/sudoers.d/ark-memory-restart` — `NOPASSWD: systemctl restart
  ark-memory.service` for `<ci-user>` and `<user>` (both `/usr/bin` and
  `/bin` paths). Lets CI and remote probes restart the service.
- `/etc/sudoers.d/ark-memory` (Sep 1) — covers `<user>`'s other `systemctl`
  ops (stop/start, needed for the housekeeping below).

## Manual step 1 — API-key enforcement flip

Clients already carry the key: the opencode `ark-memory-local` MCP env sets
`ARK_API_KEY`, and `hook.py` / `mcp.py` send it as `X-API-Key`. The secret is
**never committed** (the repo is **private** — raw.githubusercontent URLs 404 for anonymous fetches; use authenticated `gh api ... -H "Accept: application/vnd.github.raw"`); it lives only in client configs and in
the root-owned env file below. Run as root (or `sudo`) on the memory server — replace
`<shared secret>` with the key already present in `opencode.jsonc`:

```bash
sudo install -d -m 0755 -o root -g root /etc/ark-memory
sudo tee /etc/ark-memory/ark-memory.env >/dev/null <<'EOF'
ARK_API_KEY=<shared secret>
EOF
sudo chown root:root /etc/ark-memory/ark-memory.env
sudo chmod 0640 /etc/ark-memory/ark-memory.env
# systemd reads EnvironmentFile as root at start; restart to flip enforcement:
sudo systemctl restart ark-memory.service
# verify: no key -> 401, with key -> 200
curl -s -o /dev/null -w 'no-key %{http_code}\n' 'http://127.0.0.1:8765/api/boot?limit=1'
curl -s -o /dev/null -w 'key    %{http_code}\n' -H "X-API-Key: <shared secret>" 'http://127.0.0.1:8765/api/boot?limit=1'
```

The unit already has `EnvironmentFile=-/etc/ark-memory/ark-memory.env` (the `-`
prefix keeps the service starting while the file is absent), so no unit change is
needed. To rotate the key later, edit the env file and restart.

## Manual step 2 — housekeeping

Both need `<user>` (the DB owner) and write access to `$ARK_DATA_DIR`.

### a) one-off: rebuild the DB with `auto_vacuum=FULL`

SQLite cannot change `auto_vacuum` after tables exist, so the live DB is
copy-and-rebuilt once (row counts verified before the swap; original kept as
`memory.db.pre-autovac.bak`):

```bash
cd "$ARK_DATA_DIR"
sudo systemctl stop ark-memory.service
.venv/bin/python scripts/enable_auto_vacuum.py memory.db          # dry run -> memory.db.new
.venv/bin/python scripts/enable_auto_vacuum.py memory.db --yes    # verify + atomic swap
sudo systemctl start ark-memory.service
sqlite3 memory.db 'PRAGMA auto_vacuum;'   # expect 2 (FULL)
```

### b) nightly maintenance cron

`scripts/nightly_maintenance.py` (stdlib-only) purges expired TTL rows, rebuilds
`memories_fts`, and checkpoints the WAL. The 6h `incremental_vacuum` pacing
already lives in the server's asyncio loop; this is the nightly-only part.
`cron` is active on the box. Add to `<user>`'s crontab (`crontab -e`):

```cron
15 3 * * * cd "$ARK_DATA_DIR" && .venv/bin/python scripts/nightly_maintenance.py >> /tmp/ark-nightly.log 2>&1
25 3 * * * cd "$ARK_DATA_DIR" && .venv/bin/python scripts/nightly_promotion.py >> /tmp/ark-promote.log 2>&1
```

(Or a root-owned `/etc/cron.d/ark-memory` file with a `<user>` user field.)

The second line (WP-J2 digest promotion) runs 10 minutes after maintenance so
the TTL purge has finished first; it promotes proven digests (`recall_hits >= 1`
within their ttl window) from the working to the episodic tier. Both lines are
**operator-installed** — CI never touches the crontab.

## Verification snapshot

```bash
curl -s http://127.0.0.1:8765/healthz          # {"status":"ok",...}
curl -s http://127.0.0.1:8765/api/stats        # tier_counts sum = memory total
systemctl show ark-memory -p ActiveEnterTimestamp
sqlite3 "$ARK_DATA_DIR/memory.db" 'SELECT COUNT(*) FROM memories; PRAGMA user_version;'
```
