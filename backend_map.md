# Backend Architecture Map - Arkivum

## Persistence Layer (SQLite)
The system utilizes a high-concurrency SQLite configuration optimized for low-latency reads and reliable writes via WAL mode.

### Configuration Parameters
- **Journal Mode:** `WAL` (Write-Ahead Logging) is mandatory to allow concurrent readers while a single writer holds the lock. Verified in `ark_memory/db.py`.
- **Synchronous Mode:** `NORMAL` for optimal performance in WAL mode, ensuring integrity without the overhead of `FULL`. Verified in `ark_memory/db.py`.
- **Journal Size Limit:** Set to 33554432 bytes (32MB) to manage log growth. Verified in `ark_memory/db.py`.

### Core Schema Entities
- **memories**: The primary storage for all data points. Includes multi-tier classification (`working`, `episodic`, `learned`, `core`, `procedural`), namespace isolation, and importance scoring.
- **memories_fts**: FTS5 virtual table providing full-text search capabilities on content, namespace, and tier (`ark_memory/db.py:54`). Synchronized via triggers (`memories_ai`, `memories_ad`, `memories_au`, `ark_memory/db.py:55-63`).
- **memories.vec**: Embeddings live in the `vec` BLOB column on `memories` itself; the standalone `memory_vec` table was dropped in the v3 consolidation (`ark_memory/schema_migration.py:60-72`).
- **memories.recall_hits / last_recalled_at**: Retrieval hit counters (v6, `ark_memory/schema_migration.py:118-133`); bumped inline by recall/boot responses (`ark_memory/app.py:_log_recall_hits`).
- **memories.consolidated_at**: Consolidation stamp (v8, `ark_memory/schema_migration.py:_migrate_v8`); set on cluster members by the nightly consolidation worker so they are never re-clustered.
- **memories.deleted_at / superseded_by**: Tombstone columns — `deleted_at` soft delete (v4, `ark_memory/schema_migration.py:87`), `superseded_by` merge/promotion lineage (v3, `ark_memory/schema_migration.py:40`).
- **entities & links**: Graph tables retained for legacy reads (`/api/graph/ego`, MCP `graph_ego`; `ark_memory/db.py:65-66`). **As of Phase 5:** regex @mention extraction was excised from the retain path — legacy entity data stays queryable, but new retains no longer create entity/link rows.
- **reflect_queue**: **DEPRECATED (Phase 3), retained-but-never-written.** The reflect engine (`reflect_worker.py`) was excised; the table survives as a tombstone so pre-Phase-3 DBs still migrate (`ark_memory/db.py:71`). Nightly consolidation (`ark_memory/consolidate.py`) replaces the pipeline.

## Data Flow Summary
1. **Ingestion:** Data enters via API/MCP tools -> processed into `memories`.
2. **Indexing:** Triggers automatically update `memories_fts` for immediate recall availability.
3. **Retrieval:** 
    - **Semantic:** Vector search over `memories.vec` (vec0; the standalone `memory_vec` table was dropped in v3).
    - **Keyword:** FTS5 query on `memories_fts`.
    - **Relational:** Legacy graph reads via `entities` and `links` (`/api/graph/ego`, MCP `graph_ego`); no new rows are written since the Phase 5 extraction excision.
4. **Consolidation (replaces the excised reflect pipeline, Phase 3):** the nightly worker `ark_memory/consolidate.py` (`python -m ark_memory.consolidate`, gated by `deploy/cron-nightly.sh` + `ARK_CONSOLIDATE_ENABLED`) clusters live episodic rows per namespace (cosine >= 0.80, min 3), LLM-synthesizes one summary row with provenance via `ark_memory/llm_client.py`, stamps `consolidated_at` on members in one transaction, and defers/backoff via a JSON state file. Degrades open: no LLM = deferred clusters, exit 0. The old `/api/reflect*` endpoints return deprecated markers only.
5. **Hit logging:** Recall/boot returns increment `recall_hits`/`last_recalled_at` inline and bump `frequency` for results beyond the first (best-effort batched UPDATE; exceptions swallowed so counters never fail a read) — `ark_memory/app.py:_log_recall_hits`.
6. **Nightly promotion:** `scripts/nightly_promotion.py` promotes hits-proven digests (tier `working` + kind `digest` + `recall_hits >= 1` inside their TTL window) to `episodic` with `ttl_seconds` cleared; idempotent, never raises (see Scripts below).

## Tiering Logic Integration (D5 tier policy, current — as of Phase 5)
- **Entry point:** `/api/retain` in `ark_memory/app.py:_retain_one`; classifier `identify_content_type` in `ark_memory/tiering.py:9-29`.
- **D5 hybrid policy:** client-set tier `core`/`procedural`/`learned` is nulled at retain and logged; explicit `working`/`episodic` is honored (tests: `tests/test_retain_tier_visibility.py`, `tests/test_recall_unit.py::test_retain_ignores_server_gated_client_tiers_with_logging`).
- **Kind-based gating:** stored tier falls back to `identify_content_type(importance, kind, frequency)` — `kind` core/procedural passes through, everything else defaults to `episodic` (`ark_memory/tiering.py:21-29`).
- **Frequency is LIVE (as of Phase 2):** a fresh row starts at 1, but the write-time near-dupe probe in `_retain_one` increments an existing row's `frequency` on every sim >= 0.92 re-retain (`app.py:1437-1453`; thresholds from `heuristics_config.json` `dedup_near_threshold`/`dedup_link_threshold`, defaults 0.92/0.85), and `_log_recall_hits` bumps `frequency` for co-recalled results. The learned branch (importance>0.8 AND frequency>=3, `tiering.py:25-26`) is therefore reachable; `learned` remains promotion-only at retain, never client-settable (`app.py:_retain_one` tier gating). Tier helper functions live in `ark_memory/tiering.py` (there is no `ark_memory/logic.py`).

## Scripts & Plugins
- **scripts/nightly_maintenance.py** (cron `15 3 * * *`): TTL purge of expired `working` rows, **low-value purge** (Phase 4: tombstone-only — never a hard delete — of rows age >= `low_value_purge.days` (default 90), never-recalled, `frequency <= 0`, exempting core/provenance/consolidated), FTS rebuild, WAL checkpoint, advisory archival-sweep candidates, hook drift probe (`scripts/nightly_maintenance.py:1-19`).
- **ark_memory/consolidate.py** (nightly via `deploy/cron-nightly.sh`, kill switch `ARK_CONSOLIDATE_ENABLED`): the shipped consolidation worker — safe-merge net, episodic clustering, LLM synthesis with provenance, deferral state; replaces the excised reflect_worker (Phase 3). Sibling stdlib cron modules: `ark_memory/tombstone_gc.py` (90-day tombstone GC), `ark_memory/merge_apply.py` (auto-merge of `kind='dup'` suggestions at sim >= 0.92).
- **scripts/nightly_promotion.py** (cron `25 3 * * *`, operator-installed): DG4 digest promotion — `working` + `digest` + `recall_hits >= 1` in TTL window → `episodic`, `ttl_seconds` cleared; idempotent, never raises to cron (`scripts/nightly_promotion.py:1-31`).
- **scripts/install.py**: one-line cross-platform client installer (hook + MCP + skill).
- **scripts/enable_auto_vacuum.py, install-hook.sh, install-skill.{sh,ps1}**: auxiliary setup helpers.
- **ark_memory/seed_data.py**: seed data loader (`seed_database`, line 72) — module, not under scripts/.
- **plugins/ark-recall-hook/**: opencode V2 plugin — advisory lesson injection at the step boundary (advisory-late, never pre-execution, client-side, append-only; accepted spike outcome per `plugins/ark-recall-hook/README.md:19-24`), session-start recall injection (WP4), and session-end capture (WP-D: `experimental.idle` -> `hook.py --session-end`, kill switch `ARK_SESSION_CAPTURE=false`).