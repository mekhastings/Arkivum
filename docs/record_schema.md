# Arkivum Memory-Record Schema (canonical)

- **schema_version:** 8 (`PRAGMA user_version`; migrations in
  `ark_memory/schema_migration.py` -- `_migrate_v6` hit counters, `_migrate_v7`
  applied-merge tracking, `_migrate_v8` consolidation tracking
  (`memories.consolidated_at`); version bump in `apply_schema_migration`)
- **doc_version:** 1.1
- **date:** 2026-12-09
- **source commit:** `63b2035` (plus the in-flight working-tree hardening --
  degraded-label fix in `hook.py` and these doc updates -- present in the
  working tree at verification time)

Every claim below was verified against the code at that state. Citations are
`file:line` or `file:symbol` (symbol preferred where lines drift). This doc is
descriptive, not prescriptive: where the plan and the code disagree, the code
wins and the disagreement is called out inline.

---

## 1. Record fields — `memories` table

Base DDL: `ark_memory/db.py:36-53`. Columns added later by guarded migrations
(`_guarded_add_column`, `ark_memory/schema_migration.py:25-28`); note that the
base `SCHEMA` string already contains the v4 columns (`deleted_at`, `harness`)
for **fresh** DBs (`ark_memory/db.py:49-52`), while pre-existing DBs receive
them via migration v4 (`ark_memory/schema_migration.py:87-88`).

| Column | SQLite type | Constraints | Added in | Meaning |
|---|---|---|---|---|
| `id` | TEXT | PRIMARY KEY | base (`db.py:37`) | 12-hex-char id, `uuid4().hex[:12]` (`db.py:106-107`) |
| `tier` | TEXT | `CHECK(tier IN ('working','episodic','learned','core','procedural')) NOT NULL` | base (`db.py:38`) | Memory tier; enum mirrors `models.py:7-12` |
| `namespace` | TEXT | NOT NULL | base (`db.py:39`) | Scope key; client pattern `^[a-z0-9:_\-\.]+$` (`models.py:20`), e.g. `world`, `coding`, `project:slug` |
| `agent` | TEXT | nullable | base (`db.py:40`) | Optional client agent label, max 64 chars (`models.py:23`) |
| `harness` | TEXT | nullable | v4 (`schema_migration.py:88`; fresh DBs `db.py:52`) | Client-declared provenance label (`opencode`/`codex`/...), recorded verbatim; honest label, not device assurance (`models.py:27-30`, `app.py:1095-1098`) |
| `kind` | TEXT | NOT NULL | base (`db.py:41`) | Content kind, default `"fact"`, max 32 (`models.py:22`); `core`/`procedural` kinds pass through tier policy (`tiering.py:15-16`) |
| `content` | TEXT | NOT NULL | base (`db.py:42`) | Memory text; client max 10000 chars (`models.py:21`); stored post-scrim (`app.py:1028-1035`) |
| `metadata_json` | TEXT | nullable | base (`db.py:43`) | JSON-serialized `metadata` dict from the request (`models.py:25`, `app.py:1065`). **Plan note:** the plan calls this `metadata`; the column is `metadata_json`, the request field is `metadata` |
| `importance` | REAL | NOT NULL | base (`db.py:44`) | 0.0-1.0, default 0.5 (`models.py:26`); nudged by feedback `clamp(imp + 0.05*score, 0, 1)` (`app.py:1400-1404`) |
| `frequency` | INTEGER | DEFAULT 0 | base (`db.py:45`) | **Live since remediation Phase 2.** A fresh row starts at 1, but a near-dupe re-retain (cosine >= `dedup_near_threshold`, default 0.92) folds into the existing row with `frequency + 1` (`app.py:_retain_one` near-dupe probe, ~1437-1453), and multi-row recall/boot responses bump `frequency` for results beyond the first (`app.py:_log_recall_hits`, ~387-394). The learned branch (`importance>0.8 AND frequency>=3`, `tiering.py:25-26`) is therefore reachable in normal operation. Tests: `tests/test_near_dupe_retain.py`, `tests/test_hit_counters.py` |
| `created_at` | INTEGER | NOT NULL | base (`db.py:46`) | Unix seconds, `now_ts() = int(time.time())` (`db.py:109-110`) |
| `updated_at` | INTEGER | NOT NULL | base (`db.py:47`) | Unix seconds |
| `ttl_seconds` | INTEGER | nullable | base (`db.py:48`) | Optional expiry; recall/boot filter `created_at + ttl_seconds > now` (`app.py:1198-1200`) |
| `deleted_at` | INTEGER | nullable | v4 (`schema_migration.py:87`) | Soft-delete tombstone: NULL = live, set = hidden from every read path, restorable for 90 days (`app.py:restore_memory`) |
| `hash_sha256` | TEXT | nullable + index `idx_memories_hash` | v3 (`schema_migration.py:39,42`) | Exact-dedup hash of scrirmed content: NFC + casefold + whitespace normalization (`app.py:1067-1090`) |
| `superseded_by` | TEXT | nullable + index `idx_memories_superseded` | v3 (`schema_migration.py:40,43`) | Set on merge; points at the canonical memory that replaces this one (`app.py:1454-1457`, `models.py:46-48`) |
| `vec` | BLOB | nullable | v3 (`schema_migration.py:41`) | Embedding BLOB; consolidated from the legacy `memory_vec` table in the same migration (`schema_migration.py:60-72`) |
| `recall_hits` | INTEGER | DEFAULT 0 | v6 (`schema_migration.py:_migrate_v6`) | Retrieval hit counter: +1 per /api/recall or /api/boot response that returns the row. Not emitted by the recall/boot response shapes -- but `/export` (json) selects every column except `vec`, so it DOES appear in export snapshots (`app.py:export_snapshot`) |
| `last_recalled_at` | INTEGER | nullable | v6 (`schema_migration.py:_migrate_v6`) | Unix seconds of the most recent recall/boot return; NULL until the row is returned once. Same export caveat as `recall_hits` |

Supporting objects: `memories_fts` is `fts5(content, namespace, tier)` with
`tokenize='porter unicode61'` (`db.py:54`) kept in sync by three triggers
`memories_ai/ad/au` (`db.py:55-64`); legacy `'delete'`-command triggers on old
DBs are dropped and recreated at startup
(`schema_migration.py:repair_legacy_fts_triggers`, 184-222).
Index `idx_mem_ns_tier ON memories(namespace,tier,created_at)` (`db.py:67`).
Connection pragmas (HDD-tuned): WAL, `synchronous=NORMAL`, temp_store=MEMORY,
cache_size -8192, foreign_keys=ON, journal_size_limit 32 MiB, busy_timeout 5000
(`db.py:9-17`); fresh DBs also get `auto_vacuum=FULL` before WAL (`db.py:20-33`).

**v6 additive note (WP-I hit counters):** `recall_hits` / `last_recalled_at`
were added forward-only by migration v6 (`_migrate_v6`); `/api/recall` and
`/api/boot` bump them for returned ids only via one batched best-effort
inline UPDATE (`app.py:_log_recall_hits` -- exceptions swallowed with a
logged warning, because a hit-counter failure must never fail a read), which
pre-v6 DBs skip silently. No recall/boot response shape emits the columns;
`/export` (json) does include them, since it selects every column except
the `vec` BLOB (`app.py:export_snapshot`). The counters reflect REST
recall-family and boot responses only (`/api/search` delegates to
`recall()`, so it counts too): MCP direct-mode recall and MCP boot are
not counted (deferred wiring, tracked in the recall-intelligence plan).

**Nightly promotion (WP-J2, DG4):** `scripts/nightly_promotion.py` consumes
`recall_hits` / `last_recalled_at` to promote proven digests: a `kind='digest'`
row with `recall_hits >= 1` whose `last_recalled_at` falls inside its own ttl
window (`last_recalled_at + ttl_seconds >= now`) moves from `working` to
`episodic` with `ttl_seconds` cleared; promoted rows leave the `working` tier,
so the run is idempotent. Zero-hit digests are untouched and expire via the
TTL purge in `nightly_maintenance.py`. A NULL `ttl_seconds` / NULL
`last_recalled_at` still promotes with a skip-log (the script docstring is the
authority); tombstoned (`deleted_at` set) or superseded (`superseded_by` set)
digests are never promoted (guarded when those columns exist). Promotion log
lines carry the row's namespace as `ns=`.

### Tier values & D5 policy

Enum (`models.py:7-12`): `working`, `episodic`, `learned`, `core`, `procedural`.
Server-side retain policy (F3/D5, `app.py:1042-1061`):

- Client may explicitly set **`working`** or **`episodic`** — honored (`app.py:1058-1059`).
- Client `core`/`procedural` requests are **ignored** (logged); they are reachable only via `kind` (`app.py:1051-1057`, `tiering.py:15-16`).
- Client `learned` is **promotion-only**, never settable at retain (`app.py:1047-1057`).
- No/ignored tier falls through to `identify_content_type(importance, kind, frequency)` (`app.py:1061`, `tiering.py:9-23`): kind `core`/`procedural` pass through; `learned` needs importance>0.8 AND frequency>=3 (currently unreachable, see `frequency` row); everything else defaults to `episodic`.
- The actually-stored tier is returned in the retain response (`app.py:1094,1116`).

---

## 2. Bookkeeping tables

### `merge_suggestions` (v3; `schema_migration.py:49-59`)

| Column | Type | Constraints | Added in |
|---|---|---|---|
| `id` | INTEGER | PRIMARY KEY AUTOINCREMENT | v3 |
| `old_id` | TEXT | NOT NULL, REFERENCES memories(id) ON DELETE CASCADE | v3 |
| `new_id` | TEXT | NOT NULL, REFERENCES memories(id) ON DELETE CASCADE | v3 |
| `namespace` | TEXT | NOT NULL | v3 |
| `similarity` | REAL | NOT NULL | v3 |
| `status` | TEXT | NOT NULL DEFAULT `'pending'`, CHECK IN (`pending`,`merged`,`dismissed`) | v3 |
| `created_at` | INTEGER | NOT NULL | v3 |
| `kind` | TEXT | NOT NULL DEFAULT `'dup'`, CHECK IN (`dup`,`contradiction`) | v5 (`schema_migration.py:106-111`) |

`UNIQUE(old_id, new_id)` (`schema_migration.py:57`); index on `(status, created_at)` (`schema_migration.py:59`).
Lifecycle: the paced scan inserts `pending` rows (advisory only — nothing is
auto-applied, D4, `admin_guide.md` §"Ranking decay & contradiction detection");
a merge flips the row to `merged` and sets `memories.superseded_by`; a human
review can `dismiss`. Thresholds: cosine >= 0.97 same-namespace = `dup`;
0.85 <= cosine < 0.97 with both contents >= 40 chars and zero shared
non-stopword FTS5/BM25 tokens = `contradiction` (`app.py:77,84-85`;
`admin_guide.md` §"Ranking decay & contradiction detection"). The scan itself
is out of scope here (see `_dedup_scan`, `app.py:571`).

### `ann_index_pending` (v3; `schema_migration.py:45-48`)

`id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE, created_at INTEGER NOT NULL`.
Every fresh insert is queued here (`app.py:1109-1113`); the maintenance loop
drains it to backfill `memories.vec` (embed backfill; skipped rows for
superseded/tombstoned memories, `app.py:468-474`). Tombstoned rows leave the ANN
index on every resync (`app.py:_sync_vec_table`, 360-362).

### `reflect_queue` (base + v2) — DEPRECATED (remediation Phase 3)

> **Deprecated, retained-but-never-written.** The reflect pipeline was
> excised in remediation Phase 3: `reflect_worker.py` is deleted, the
> `/api/reflect*` endpoints return 200 deprecated markers with no queue
> writes (`app.py:2372-2403`), and the MCP `reflect` tool returns a
> deprecated marker (`mcp.py:440-443`). The nightly consolidation worker
> (`python -m ark_memory.consolidate`, `ark_memory/consolidate.py`) replaces
> the pipeline. The tables remain as tombstones by never-write so pre-Phase-3
> DBs still migrate cleanly; no writer exists.

Base (`db.py:71-78`): `id TEXT PK`, `namespace TEXT NOT NULL`, `goal TEXT`,
`status TEXT CHECK IN ('pending','processing','done','failed') DEFAULT 'pending'`,
`created_at`, `updated_at`; index `idx_reflect_status` (`db.py:79`).
v2 adds `result TEXT`, `error TEXT`, `attempts INTEGER DEFAULT 0`
(`schema_migration.py:6-8`) and creates `reflect_dead_letter` (`id INTEGER PK`,
`job_id INTEGER REFERENCES reflect_queue(id)`, `error_message TEXT`,
`attempt_count INTEGER`, `last_attempt_at INTEGER`, `schema_migration.py:9-12`).
Both migrations verify their changes before bumping `user_version`
(`schema_migration.py:13-22,73-77,90-94,112-115`).

Also present but out of the record lifecycle: `entities`/`links` graph tables
(`db.py:65-66`) and `migration_audit` (`db.py:84-91`). The `entities`/`links`
tables are retained **only** for legacy reads (`/api/graph/ego`, MCP
`graph_ego`): the Phase 5 excision removed regex @mention extraction from the
retain path, so new retains no longer create entity/link rows (see the
"Phase 5 excision" comment in `app.py:_retain_one`, ~1460-1462).

---

## 3. Record lifecycle (text diagram)

```
client retain (POST /api/retain | /api/retain_batch)
  -> never_persist check -> 422 "rejected", client drops        (app.py:1017-1022)
  -> scrim redaction (secrets -> [REDACTED:<TYPE>]; no reject)  (app.py:1028-1035)
  -> tier assignment (D5 policy above)                          (app.py:1042-1061)
  -> exact-dedup: hash lookup per namespace among LIVE,
     non-superseded rows -> 200 duplicate | else insert 201     (app.py:1067-1116)
  -> (async) embed backfill via ann_index_pending               (app.py:1109-1113)
  -> (async, paced) dedup/contradiction scan -> merge_suggestions (advisory only)
                                                                (app.py:571,788)
  -> recall / boot reads: tombstoned + superseded rows filtered on every leg
     (recall BM25+ANN: app.py:1190-1200,1243-1244; boot: app.py:1348-1354);
     recall fusion score (recall(), app.py:1282-1308) =
     (alpha*v + (1-alpha)*b) * (1 + 2*imp) * decay_rate ** (age_days/30) *
     tier_multiplier, with a min_sim floor (default 0.3, app.py:1166) on the
     ANN candidate leg only (app.py:1261-1263); boot score = importance *
     decay_rate ** (age_days/30) (boot()._score, app.py:1358-1364); decay_rate
     (default 0.95) and the tier multipliers are guarded-loaded at start and
     frozen into module globals -- restart required (app.py:100-112,115-141)
  -> feedback: importance = clamp(importance + 0.05*score, 0, 1) (app.py:1400-1404)
  -> merge (POST merge): old row gets superseded_by = new id    (app.py:1421-1476)
  -> tombstone (DELETE /api/memories/{id}): stamps deleted_at,  (app.py:1487-1559)
     nothing purged; row + FTS entry survive for provenance
  -> restore window: 90 days, POST /api/restore/{id} inside it  (tombstone_gc.py:21-22,
     app.py:1568-1594; TOMBSTONE_MAX_AGE_S imported as single
     source of truth, app.py:1562-1565)
  -> nightly GC hard-delete of tombstones older than 90 days
     (ark_memory.tombstone_gc via deploy/cron-nightly.sh, admin_guide.md
     §"Tombstones, restore & GC")
```

---

## 4. Glossary (written for a fresh agent with zero institutional knowledge)

- **memory server** — The single server that hosts the shared memory: a
  systemd service (`ark-memory.service`) running one SQLite WAL database. One
  writer, many readers; all clients use the REST API at `127.0.0.1:8765`
  (`ARK_MEMORY_URL` default), never the file directly (`AGENTS.md`).
- **harness** — A client-declared provenance label (`opencode`, `codex`,
  `claude`, ...) recorded verbatim on retain (`models.py:27-30`). It is an
  honest label only — authentication is the shared API key, not device-level
  assurance (`admin_guide.md` §"Tombstones, restore & GC", provenance bullet).
- **scrim** — The ingest redaction layer: secret patterns in retained content
  are replaced with greppable `[REDACTED:<TYPE>]` tokens before hashing and
  storage. Rejection is banned (a rejection would strand the payload
  client-side); file paths
  are deliberately not scrimmed at ingest (`app.py:1028-1032`).
- **tombstone** — Soft delete: `DELETE /api/memories/{id}` stamps
  `deleted_at` and purges nothing; the row is hidden from every read path but
  restorable via `POST /api/restore/{id}` for 90 days, after which the nightly
  GC hard-deletes it (`app.py:delete_memory`, `tombstone_gc.py:21-22`).
- **spool** — The client-side retry queue at `~/.ark/spool.jsonl`
  (`ARK_SPOOL_PATH` override), bounded to the newest 500 entries
  (`_SPOOL_MAX = 500`, `hook.py:_SPOOL_MAX`). With merge-on-rewrite a flush
  can transiently write up to ~2x the cap (retries + late appends); the
  bound self-heals on the next `_spool_append`. The bound bites in two
  places:
  `_spool_append` truncates to the last 500 lines on every enqueue, and the
  `_spool_flush` rewrite truncates the retry list the same way -- so a long
  outage silently ages out the oldest queued items (they are dropped, not
  dead-lettered). Only *retryable* failures are queued: `_post_retain` is
  tri-state `'ok'`/`'rejected'`/`'fail'` (`hook.py:_post_retain`) and 422
  `never_persist` is permanent -- never spooled, never retried. A later
  success flushes the queue via `POST /api/retain_batch` in chunks of 100
  (`hook.py:_spool_flush` / `_BATCH_MAX`), honoring the documented client
  contract (`app.py:retain_batch`; admin_guide §"Batch writes & the
  concurrency gate" and §"Batch-wide 4xx refusals"): `rejected` items dropped, `error` items
  re-sent next flush, batch transport failure keeps the whole chunk,
  batch-wide 422 falls back to per-item singles, batch-wide 403 drops the
  chunk (with a degraded mark). Corrupt (unparseable JSON) spool lines are
  silently discarded when the flush reads the file (`_spool_flush` skips
  them), so a hand-edited or truncated line loses that one item without
  stalling the rest. *Resolved 2026-12-07 (PR #24 follow-up):* the original
  wiring used single `POST /api/retain` calls and treated any non-2xx --
  including 422 -- as retryable, so rejected items poisoned the spool
  forever.
- **hook output cap ("10x280")** — The client-side injection budget in
  `hook.py`: at most **10 memories** injected (`hook.py:format_memories`
  stops at 10; the scoped-recall fallback caps the same way,
  `hook.py:inject_for_prompt`), each capped at **280 chars** (`_clean_content`
  returns `s[:280]`, `hook.py:_clean_content`). The `format_memories`
  filter chain (`hook.py:format_memories`): importance floor `< 0.4` skipped,
  raw file-path/noise rows skipped, paths/SHA256/ssh-key noise stripped from
  content (`hook.py:_clean_content`), exact-duplicate cleaned content skipped,
  cleaned length `< 15` chars skipped, stop at 10 entries.
- **EGM** — Not defined anywhere in the repo; it appears exactly once, in the
  admin guide's scope-cut note ("Deliberately cut (EGM zoom-out): revision
  history, undo, optimistic version guards", `admin_guide.md`
  §"Tombstones, restore & GC"). From usage
  it is some project-scope/product-goal acronym the authors use to justify
  feature cuts. **[verify]** — ask the maintainers; do not expand it.
- **BM25 / FTS5** — The lexical search stack: `memories_fts` is an SQLite
  FTS5 virtual table (porter + unicode61 tokenizers, `db.py:54`) over content/
  namespace/tier, and recall ranks hits with BM25 (score surfaced in
  `MemoryOut.score`, `models.py:78`).
- **sqlite-vec / vec0** — The SQLite extension providing the `vec0` virtual
  table used for embedding (semantic) search; bootstrapped at startup
  (`app.py:861-868`, lifespan `_sync_vec_table`), with `memories.vec` BLOBs as the storage and
  `ann_index_pending` as the backfill queue (v3).
- **WAL** — SQLite write-ahead logging (`PRAGMA journal_mode=WAL`,
  `db.py:10`): writers append to a `-wal` sidecar so many readers work without
  blocking the single writer. `auto_vacuum=FULL` must be set *before* WAL
  because SQLite ignores it once WAL is active (`db.py:20-33,97-98`).
- **dedup watermark** — A high-water mark of the last scanned `created_at` so
  the paced near-dup scan only looks at rows newer than the last pass
  (`_dedup_watermark`, `app.py:162,582-583,701`); reset on restart (`app.py:870`).
- **importance** — Per-memory salience score 0.0-1.0 (`models.py:26`), set at
  retain and nudged by thumbs feedback; it drives tier defaults, boot ranking,
  and the hook's 0.4 injection floor.
- **tier** — The lifecycle class of a memory (`working`/`episodic`/`learned`/
  `core`/`procedural`); see section 1 for who may set what.
- **namespace** — The scope key every memory belongs to (`world`, `coding`,
  `music`, ..., `project:slug`); dedup, recall, and merge are all
  namespace-scoped (`models.py:20`; dedup `app.py:1087`, boot filter
  `app.py:1342-1344`, merge guard `app.py:1450-1451`).

---

## 5. Compatibility note

- **Additive-only migrations.** Every schema change since v2 only adds columns
  or tables — v3 ("Additive only", `schema_migration.py:34`), v4 ("Additive
  only", `schema_migration.py:83`), v5 adds one defaulted column whose default
  satisfies its CHECK for all pre-existing rows (`schema_migration.py:97-111`),
  v6 adds two counter columns (`recall_hits INTEGER DEFAULT 0`,
  `last_recalled_at INTEGER` nullable -- `schema_migration.py:_migrate_v6`).
  Migrations run in one `BEGIN IMMEDIATE` transaction, are idempotent, and
  verify their own changes before bumping `user_version`
  (`schema_migration.py:apply_schema_migration`, 144-168).
- **Pre-v3/v4/v5/v6 DBs degrade gracefully.** A pre-v6 DB simply skips hit
  logging (`_log_recall_hits` guards on column presence). Read and write paths probe
  `PRAGMA table_info(memories)` and guard on column existence: dedup only
  uses `hash_sha256`/`superseded_by`/`deleted_at` when present
  (`app.py:1078-1085`), boot only filters `superseded_by`/`deleted_at` when
  present (`app.py:1350-1354`), merge returns 409 on pre-v3 DBs
  (`app.py:1429`). A pre-v4 DB keeps legacy hard-delete behavior until the
  startup migration lands (`admin_guide.md` §"Tombstones, restore & GC",
  pre-migration bullet); a pre-v5 DB's suggestions
  are all `dup`, which is factually correct (`schema_migration.py:100-104`).
- **No renames, no drops of live data.** The only dropped object in any
  migration is the verified-unused legacy `memory_vec` table, consolidated into
  `memories.vec` inside the v3 transaction (`schema_migration.py:60-72`).

### Plan-vs-code discrepancies found during verification

1. **Spool flush transport (resolved 2026-12-07, PR #24 follow-up):** the
   plan said `POST /api/retain_batch`; the shipped hook originally used
   single `POST /api/retain` and kept 422-rejected items in the spool
   (poison loop). Fixed: tri-state `_post_retain` (422 = permanent, never
   spooled) and a batch flush honoring the documented drop/resend contract
   (see the *spool* glossary entry).
2. **`metadata` naming:** plan lists `metadata`; the column is `metadata_json`
   (request field is `metadata`).
3. **`frequency`:** was pinned to 1 at retain when this doc was written;
   remediation Phase 2 made it live (near-dupe fold + co-recall bumps) — see
   the `frequency` row in section 1.
4. All other plan-listed fields (id, tier, namespace, agent, harness, kind,
   content, importance, timestamps, deleted_at, superseded_by, vec) exist as
   claimed; no invented fields were found, and none were missing.

---

## Embed model pin + dim + prefix scheme + normalize + reindex date

**WP-C (local-embed build): embedding-space version pin + startup gate.**
The vector space in `memories.vec` is only comparable across rows when every
blob was produced by the *same* embedding backend (same model, dim, query/
passage prefixes, normalization). Same-dim model swaps are invisible to the
count-only `_vec_needs_resync`, so the space identity is pinned explicitly.

### `embed_meta` table (base SCHEMA; `ark_memory/db.py`)

```sql
CREATE TABLE IF NOT EXISTS embed_meta(model_id TEXT PRIMARY KEY, dim INTEGER NOT NULL, prefix_scheme TEXT NOT NULL, normalize TEXT NOT NULL, updated_at INTEGER NOT NULL);
```

Single logical row: the identity of the backend that produced the current
`memories.vec` blobs. Written at startup by `app._seed_embed_meta` (first
boot only) and by `scripts/reindex_vectors.py` after a successful reindex.

### Current pins

| Field | Value | Source |
|---|---|---|
| model (local) | `nomic-ai/nomic-embed-text-v1.5-Q` (env `ARK_EMBED_LOCAL_MODEL`) | `embed_local.model_id()` |
| dim (local) | `768` | `embed_local.DIM` |
| prefix scheme (local) | `"search_document: "` / `"search_query: "` (exact, trailing space); recorded joined as `search_document:+search_query:` | `embed_local.PASSAGE_PREFIX` / `QUERY_PREFIX`; prefixes applied inside `embed_local.embed_passages`/`embed_queries` — callers pass RAW text |
| normalize (local) | `l2` (inside `embed_local._l2_normalize`) | `embed_local.py` |
| identity (remote, `MODE=remote` default) | `remote:<ARK_EMBED_MODEL>` (default `embeddinggemma-300m-Q4_0`), dim `ARK_EMBED_DIM` (768), prefix scheme `none`, normalize `l2-app` | `app._active_embed_identity` |

The gate identity reflects the **active** backend (`app._active_embed_identity`,
`ark_memory/app.py`): with hybrid default OFF (`ARK_EMBED_MODE=remote`, the
default) the live vector space is the remote model's, so pinning the local
nomic identity would let default-remote deployments silently mix nomic
queries against remote vectors (never-mix-vector-spaces guardrail).

### Gate semantics (startup)

`app._embed_gate_check(db_path)` runs in `lifespan` after the FTS-trigger
repair and before the vec bootstrap:

- **No `embed_meta` row** (first boot on this DB): seeds the row with the
  active identity (logged at INFO). Gate stays open.
- **Stored identity == active identity**: no-op, gate open.
- **Stored identity != active identity**: sets `app._EMBED_GATE_OK = False`
  and logs `embed model/dim mismatch — ANN disabled until reindex` (verbatim,
  em dash). ANN is then **disabled, never dropped**: `_ensure_vec_table`
  (the chokepoint used by `_sync_vec_table`/`_ann_search`/`_vec_needs_resync`)
  returns `False` while the gate is closed, so recall serves BM25-only, the
  vec0 index is left untouched, and nothing is deleted. Recovery is exactly
  one operator action: `python scripts/reindex_vectors.py --yes`.

### Reindex CLI + suggestion invalidation

`scripts/reindex_vectors.py` (operator-only; `--yes` required, `--dry-run`
for counts, `--batch-size`, `--model`, `ARK_REINDEX_WALL_S` budget default
3600s) drops the vec0 index, clears `memories.vec`, requeues live rows
(`vec IS NULL AND superseded_by IS NULL AND deleted_at IS NULL`, mirroring
`_sync_vec_table` exclusions), re-embeds in committed batches, upserts the
LOCAL identity into `embed_meta`, and invalidates stale advisories:

```sql
UPDATE merge_suggestions SET status='invalidated' WHERE status='pending';
```

**Schema caveat:** the v3 `merge_suggestions.status` CHECK
(`('pending','merged','dismissed')`, `schema_migration.py:55`) rejects
`'invalidated'`, so the script falls back to the schema-legal
`status='dismissed'` for pending rows (logged warning) until a future
migration widens the CHECK. `merged`/`dismissed` rows are never touched.

### Reindex date

- reindex date: \<fill after operator run\>

---

## Phase 3/4 environment variables (shipped)

Verified against the reading code, defaults included. Env is read at call
time (or process start for cron), so tests can monkeypatch and cron always
sees current values.

| Env var | Default | Read at | Purpose |
|---|---|---|---|
| `ARK_LLM_URL` | `http://127.0.0.1:8080` | `llm_client.complete` (`llm_client.py:30,59`) | Base URL of the OpenAI-protocol chat endpoint used for consolidation synthesis (and digest extraction). |
| `ARK_LLM_MODEL` | `qwen4-35b-a3b` | `llm_client.complete` (`llm_client.py:31,60`) | Model name sent in the chat-completion payload. |
| `ARK_LLM_TIMEOUT_S` | `30.0` | `llm_client._timeout_s` (`llm_client.py:35-47`) | Request timeout in seconds; invalid or non-positive values fall back to the default with a warning. |
| `ARK_CONSOLIDATE_ENABLED` | `true` | `consolidate.py:353`; also gates the cron line (`deploy/cron-nightly.sh:46`) | Kill switch: `false` makes the worker a no-op and skips the nightly invocation — rollback without a code revert. |
| `ARK_PROMOTE_ENABLED` | `true` | `deploy/cron-nightly.sh` (promote block) | Kill switch for the nightly episodic->learned promotion step (`ark_memory.promote_learned`): `false` skips the cron invocation. The switch lives in the cron line only; the module itself is unconditional (same split as `ARK_CONSOLIDATE_ENABLED`). |
| `ARK_CONSOLIDATE_STATE` | `<db_dir>/consolidate_state.json` | `consolidate._state_path` (`consolidate.py:109-114`) | JSON deferral/backoff state file (keyed by sorted member ids); corrupt/unwritable state degrades open. |
| `ARK_EMBED_MODE` | `local` (flipped from `remote` in remediation Phase 2, `app.py:98-102`) | `app.py` module load | Server embedding mode: `remote` (legacy HTTP embedder) / `auto` (local first, remote fallback) / `local` (in-process fastembed only). The deploy unit documents the same flip (`deploy/ark-memory.service:23-26`). |
| `ARK_SESSION_CAPTURE` | unset = capture enabled | `plugins/ark-recall-hook/index.ts:483` | `"false"` disables the plugin's automatic session-end capture (`experimental.idle` -> `hook.py --session-end`). |
| `ARK_DIGEST_TTL` | `604800` (7 days) | `hook.py:482,506` | Client-side TTL (seconds) for `--digest` / `--session-end` retained claims; clamped to >= 1. Server-side digest TTL comes from `heuristics_config.json` `session_capture.ttl_days` (default 7, `app.py:1558`). |
| `ARK_SPOOL_PATH` | `~/.ark/spool.jsonl` | `hook.py:159` | Client spool file override for the retry queue. |

The LLM client degrades open structurally: every failure mode (refused
connection, timeout, HTTP error, malformed body) returns `None` and never
raises (`llm_client.py:50-77`; tests in `tests/test_llm_client.py`).