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
- **memories.recall_hits / last_recalled_at**: Retrieval hit counters (v6, `ark_memory/schema_migration.py:118-133`); bumped inline by recall/boot responses (`ark_memory/app.py:265-292`).
- **memories.deleted_at / superseded_by**: Tombstone columns — `deleted_at` soft delete (v4, `ark_memory/schema_migration.py:87`), `superseded_by` merge/promotion lineage (v3, `ark_memory/schema_migration.py:40`).
- **entities & links**: Graph database structure representing relationships between memory nodes (`ark_memory/db.py:65-66`). Supports weighted edges and multi-labeling.
- **reflect_queue**: A state machine for the reflection engine, tracking goals through `pending`, `processing`, `done`, and `failed` statuses (`ark_memory/db.py:71`).

## Data Flow Summary
1. **Ingestion:** Data enters via API/MCP tools -> processed into `memories`.
2. **Indexing:** Triggers automatically update `memories_fts` for immediate recall availability.
3. **Retrieval:** 
    - **Semantic:** Vector search in `memory_vec`.
    - **Keyword:** FTS5 query on `memories_fts`.
    - **Relational:** Graph traversal via `entities` and `links`.
4. **Reflection:** The reflection engine polls `reflect_queue`, updates status, and triggers memory consolidation/retrieval as needed.
5. **Hit logging:** Recall/boot returns increment `recall_hits`/`last_recalled_at` inline (best-effort batched UPDATE; exceptions swallowed so counters never fail a read) — `ark_memory/app.py:265-292`, called at app.py:1215, 1221, 1229, 1318, 1367.
6. **Nightly promotion:** `scripts/nightly_promotion.py` promotes hits-proven digests (tier `working` + kind `digest` + `recall_hits >= 1` inside their TTL window) to `episodic` with `ttl_seconds` cleared; idempotent, never raises (see Scripts below).

## Tiering Logic Integration (D5 tier policy, current)
- **Entry point:** `/api/retain` in `ark_memory/app.py:1042-1061`; classifier `identify_content_type` in `ark_memory/tiering.py:9-23`.
- **D5 hybrid policy:** client-set tier `core`/`procedural`/`learned` is nulled at retain and logged (app.py:1050-1057); explicit `working`/`episodic` is honored (app.py:1058-1059).
- **Kind-based gating:** stored tier falls back to `identify_content_type(importance, kind, frequency)` — `kind` core/procedural passes through, everything else defaults to `episodic` (`ark_memory/tiering.py:15-23`).
- **Frequency is pinned to 1** (app.py:1037-1040), so the learned-by-frequency branch (importance>0.8 AND frequency>=3, tiering.py:19) is dead by design; `learned` is promotion-only at retain, never client-settable (app.py:1047).

## Scripts & Plugins
- **scripts/nightly_maintenance.py** (cron `15 3 * * *`): TTL purge of expired `working` rows, FTS rebuild, WAL checkpoint, advisory archival-sweep candidates, hook drift probe (`scripts/nightly_maintenance.py:1-17`). Advisory only — archives via tombstone API, never hard deletes (line 174).
- **scripts/nightly_promotion.py** (cron `25 3 * * *`, operator-installed): DG4 digest promotion — `working` + `digest` + `recall_hits >= 1` in TTL window → `episodic`, `ttl_seconds` cleared; idempotent, never raises to cron (`scripts/nightly_promotion.py:1-31`).
- **scripts/install.py**: one-line cross-platform client installer (hook + MCP + skill).
- **scripts/enable_auto_vacuum.py, install-hook.sh, install-skill.{sh,ps1}**: auxiliary setup helpers.
- **ark_memory/seed_data.py**: seed data loader (`seed_database`, line 72) — module, not under scripts/.
- **plugins/ark-recall-hook/**: opencode V2 plugin SPIKE — injects advisory lessons at the step boundary (advisory-late, never pre-execution, client-side, not deployed; `plugins/ark-recall-hook/README.md:8-13`).