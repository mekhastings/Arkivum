# Heuristic Management Admin Guide

This guide explains how tiering and maintenance heuristics actually work in
Arkivum. (Rewritten 2026-12-07, Phase 0 F4: the previous version documented
`auto_retain` patterns and namespace mappings that no code has ever read.)

## Overview

Every memory is stored in exactly one tier: `working`, `episodic`, `learned`,
`core`, `procedural`. Retain (`POST /api/retain`) decides the stored tier with
a hybrid policy (decision D5, "Option C"):

- **Explicit `working` / `episodic`** from the client: honored as-is. The
  `working` tier is the TTL scratch path (`ttl_seconds` hides expired rows
  from recall/boot automatically).
- **`core` / `procedural`**: server-gated via `kind` only. A client-specified
  `tier: "core"` is logged and ignored; set `kind: "core"` (or
  `kind: "procedural"`) instead.
- **`learned`**: promotion-only. Never settable at retain; client values are
  logged and ignored. Promotion is driven by frequency/importance thresholds
  (see below).

The retain response always reports the tier actually stored (`tier` field),
so clients never have to guess. Ignored client tiers are logged at INFO
(`retain: ignoring client tier=...`).

## Configuration: what is live vs. dead

`ark_memory/heuristics_config.json` was almost entirely dead; Phase 4 wired
`decay_rate` and Phase 6 (WP-G) wired `recall_tier_multipliers`. Current
state:

- **Live:** `decay_rate` -- the recency component of `/api/boot` ranking
  (`effective_importance = importance * decay_rate^(age_days/30)`), the
  decay factor of the `/api/recall` fusion score, and the nightly archival
  sweep signal (`scripts/nightly_maintenance.py`). Any missing/out-of-range
  value falls back to 0.95 (`_load_decay_rate`, `app.py:100-112`).
- **Live:** `recall_tier_multipliers` (added Phase 6 / WP-G) -- per-tier
  multipliers applied to the `/api/recall` fusion score (unknown tier falls
  back to 1.0; `_load_tier_multipliers` / `_TIER_MULTIPLIERS`,
  `app.py:115-141`, applied in the recall fusion loop at `app.py:1299`). Shipped values: core 1.5,
  procedural 1.5, learned 1.25, episodic 1.0, working 0.8. Same
  guarded-load pattern as `decay_rate`: missing/malformed or non-positive
  values fall back to the shipped defaults.
- **Restart required for both keys above:** `decay_rate` and
  `recall_tier_multipliers` are frozen into module globals (`_DECAY_RATE`,
  `_TIER_MULTIPLIERS`) at server start -- editing the JSON takes effect
  only after a service restart.
- Operator-visible default change (Phase 6 / WP-G): `/api/recall` `min_sim`
  now defaults to 0.3 (was 0.0) -- rows matched by the ANN (vector
  similarity) leg only are excluded below 0.3 cosine similarity. Opt out
  per request with `?min_sim=0`. This is a request parameter, not a config
  key.
- Live thresholds still live in code: `tiering.py`
  (`identify_content_type`: importance > 0.8 AND frequency >= 3 -> learned)
  and `migration.py` (`PROMOTION_THRESHOLD = 3`).
- The `weights`, `promotion_thresholds`, and `audit_log_path` sections are
  documentation-only until a phase wires them. Do not expect edits there to
  take effect.

## Tier migrations (CLI)

`ark_memory/migration.py` is a standalone batch CLI (never imported by the
server): `python -m ark_memory.migration <db_path> <namespace1,namespace2>
[--dry-run]`. It moves `working -> episodic` and promotes
`episodic -> learned` when `frequency >= 3`, logging each action to the
`migration_audit` table (created by `db.py` SCHEMA; F2 fixed the previously
missing table whose INSERT failures were silently swallowed).

Note: nothing in the running server increments `memories.frequency` yet
(retain hardcodes frequency 1 for tier decisions), so Heuristic A only fires
for rows whose frequency was set out-of-band. Real frequency tracking is a
Phase 4 item.

## Privacy at ingest (Phase 1)

`POST /api/retain` scrims secrets before storage (decision D3: scrim-only,
never reject -- a rejection would strand the payload client-side). The pinned pattern
inventory (v1, `ark_memory/redaction.py`) covers PEM private keys, AWS
access keys, GitHub tokens (`ghp_`/`github_pat_`), `sk-` API keys, generic
`Bearer` tokens, and long hex secrets; matches become greppable
`[REDACTED:<TYPE>]` tokens and the response carries an additive
`redacted: true` flag. The pattern list is extensible without code changes:
point `ARK_REDACT_PATTERNS` at a JSON file of `{"name", "regex"}` entries.
Filesystem paths are deliberately NOT scrimmed at ingest (false positives
on ordinary memories); path stripping stays at inject time
(`hook._clean_content`). Scrim runs before the dedup hash, so dedup
operates on stored (scrirmed) text.

`metadata.never_persist = true` is honored server-side: the retain is
refused with 422 (the check is the first thing `app.py:_retain_one` does)
and nothing is stored, queued, or retried. The marker is strict -- only the
JSON boolean `true` counts (`1`/`"true"` do not).
**Out of server control (documented per plan):** client-side surfaces -- the
hook's local spool (`~/.ark/spool.jsonl`) and harness session logs -- can
still contain the content before it ever reaches the server. Clear those
locally if a memory must not exist anywhere. (Note for client authors: a
422 refusal is terminal for the row on every hook path -- a single
retain's 422 is never spooled (`hook.py:_post_retain` returns `'rejected'`),
and a batch-wide 422 falls back to per-item singles whose per-item 422s are
dropped (`hook.py:_spool_flush`). Never-persist clients must drop the
payload locally, not rely on server retries.)

**Known limitation:** the scrim pass covers `content` only. Secrets placed
in `metadata` values are stored verbatim (the plan scoped ingest scrubbing
to content). Do not put secrets in metadata.

## Tombstones, restore & GC (Phase 2)

`DELETE /api/memories/{id}` is a **soft delete**: the row is stamped
`deleted_at` and hidden from every read path (recall BM25 + ANN candidates,
boot, graph/ego, export json+md), but nothing is purged. Exact-dedup ignores
tombstoned hashes, so re-retaining the same content inserts a fresh row while
the original stays restorable.

- **Restore:** `POST /api/restore/{id}` clears the tombstone inside the
  90-day window (unknown, live, or expired ids all 404). The row keeps its
  content, FTS entry, entities, and `memories.vec` BLOB; the vec0 index entry
  is re-added by the next maintenance resync.
- **GC:** the nightly cron (`deploy/cron-nightly.sh`) hard-deletes tombstones
  older than 90 days (same predicate as `ark_memory.tombstone_gc`, covered by
  fixture-timestamp tests). The FTS delete trigger fires per row; vec0 orphans
  heal on the next resync.
- **Recovery story:** tombstone + 90-day window + nightly `/export` snapshots.
  Deliberately cut (EGM zoom-out): revision history, undo, optimistic version
  guards.
- **Provenance:** retain accepts an optional `harness` string (client-declared
  label like `opencode`/`codex`), recorded verbatim. It is an honest label --
  identity is the shared API key, not device-level assurance.
- **Pre-migration DBs** (no `deleted_at` column) keep the legacy hard-delete
  behavior; the column arrives with the user_version=4 migration at startup.

## Batch writes & the concurrency gate (Phase 3)

- **`POST /api/retain_batch`** flushes a spool as one request:
  `{"items": [RetainRequest, ...]}` (1-100 items). Every item runs the
  identical single-retain pipeline (scrim, tier policy, exact-dedup --
  including duplicates *within* the same batch -- entities, embedding queue),
  and the whole batch commits **once**, so a crash mid-batch leaves nothing
  partial. The response is `201 {"results": [{index, status, ...}, ...]}`;
  per-item `status` is one of `created` / `duplicate` / `rejected`
  (`never_persist`) / `error`. A poison item never fails its batch neighbors.
  Client contract for spool flush: drop **only** items reported `rejected`
  (`never_persist`). Items reported `error` were NOT persisted (e.g.
  disk-full) and must be re-sent in the next flush -- a 201 carrying
  per-item `error` statuses is not a transport failure, so a retry loop
  keyed on HTTP status alone would silently lose them. Retries are
  idempotent via exact-dedup. Batch-wide 4xx refusals get their own
  handling -- see next section.
- **Concurrency gate (D1):** `tests/concurrency_stress_test.py` is a
  one-shot harness (not part of pytest) driving the real app through
  `get_db` (production pragmas) with HDD-class commit latency injected,
  plus kill-mid-write and disk-full fault scenarios. It passed all checks on
  2026-12-07 (archived decision artifact:
  `docs/stress-gate-phase3-20261207.log`), so plan Branch A shipped:
  `retain_batch` only, no durable queue. Re-run with
  `python tests/concurrency_stress_test.py [--agents 8] [--ops 30]
  [--latency-ms 5] [--skip S2,S3]`; exit code 0 = gate PASS.
  The harness DB is built through the production migration path (dedup,
  tombstone/superseded filters and the importance-weighted recall ordering
  all execute under load). Fidelity limits, recorded so the decision
  artifact is not over-read: recall's embedder/ANN branch stays dark (no
  embedder service in the replica), and no scenario races a 100-item batch
  against single writers -- add that as an S4 before any future re-gate.

### Batch-wide 4xx refusals (post-hardening finding 7)

"Finding 7" comes from the post-hardening review of the Phase 3 batch path
(the label is kept in `hook.py` comments): a flush retry loop keyed on HTTP
status alone is wrong at both ends -- a *permanent* refusal retried forever
poisons the spool, while a *validation* refusal destroys items that were
never individually judged. `hook.py:_spool_flush` now branches on the
batch-wide status:

- **422 -- FastAPI whole-body validation, NOT a per-item verdict.**
  `RetainBatchRequest` validates the ENTIRE body before the endpoint runs
  (`models.py`: items are `RetainRequest`s -- content <= 10000 chars,
  namespace charset `^[a-z0-9:_\-\.]+$`), so ONE malformed item rejects the
  whole batch with 422. (The endpoint itself always answers 201 for a
  well-formed batch; auth failure is 401 from `require_api_key`, never
  422.) The hook does NOT drop the chunk: it prints
  `ark: batch rejected (HTTP 422) -- retrying items individually` on stderr
  and re-sends the chunk as per-item singles. Each item then gets its own
  verdict: `ok` delivered, `rejected` (per-item `never_persist` 422) dropped
  permanently, `fail` kept for the next flush -- the good items still ship.
- **403 (or any other code in `hook.py:_BATCH_PERMANENT_CODES`)** -- the
  server will refuse again, so the chunk is dropped, but only after
  `_mark_degraded("spool_flush", ...)` records a visible degraded signal;
  stderr carries `ark: batch rejected by server (HTTP 403) -- dropping
  chunk of N item(s)`.
- **Everything else (401, 408, 429, 5xx, timeouts, transport failure)**
  keeps the whole chunk for the next flush. 401 stays retryable because a
  misconfigured key can be fixed later and re-sends are idempotent via
  exact-dedup.

**No dead-letter store.** A dropped chunk (403 path) or dropped item
(per-item 422) exists nowhere on the client after the drop, and there is no
retry queue for it. Recovery is manual: the harness session logs (or the
operator's own record of what was sent) are the only remaining copies --
re-send by hand if the content is still wanted. The stderr warnings above
are the only in-band signal that a drop happened: watch hook stderr for
`ark: batch rejected`, and note the 422 singles fallback ends with a drop
tally line `ark: N item(s) permanently rejected -- dropped` counting how
many items that flush dropped permanently.

**Concurrent writers (two hook processes, one machine).** The spool file is
shared, so an append can land while a flush is mid-flight. Every writer uses
a per-process temp name (`<spool>.<pid>.tmp` with an atomic `os.replace`),
so concurrent writers never corrupt each other's temp file, and the flush
re-reads the spool just before rewriting it, keeping any line that landed
during its network I/O (merge-on-rewrite: retries first, then late-appends).
Merge-on-rewrite closes the seconds-long network window, but a
microsecond-scale lockless window remains between the re-read and
`os.replace`; a fully lockless design was chosen deliberately --
platform-split locking would violate the single-file replicable constraint.
A line may therefore be re-sent once more; that is safe because the server
exact-dedups retains, making duplicate re-sends idempotent. A line appended
inside that window may instead be lost (the flush's rewrite overwrites it;
with nothing to rewrite the file is removed) -- same manual-recovery story
as the dead-letter-free drops above. Note the spool
cap is soft in one direction: with merge-on-rewrite a flush can transiently
write up to ~2x the cap (retries + late appends); the bound self-heals on
the next `_spool_append`.

## Ranking decay & contradiction detection (Phase 4)

- **Boot ranking:** `/api/boot` scores memories as
  `importance * decay_rate^(age_days/30)` with `decay_rate` from
  `heuristics_config.json` (0.95 default) -- a much gentler curve than the
  old hardcoded `exp(-age/30)`. Before/after evidence for the change is
  archived in `docs/ranking-eval-phase4-20261207.log` (fixed 12-question
  eval set, `python tests/eval_ranking.py`; hit@5 must not regress).
- **Contradiction detection:** the paced near-dup scan
  (`_dedup_scan`, unchanged cadence) now classifies its advisory rows.
  Cosine >= 0.97 + same namespace -> `kind='dup'` (as before). In the band
  0.85 <= cosine < 0.97, a pair is flagged `kind='contradiction'` only when
  both contents are >= 40 chars and FTS5/BM25 finds **no** shared
  non-stopword token between them (high semantic similarity + zero lexical
  overlap = suspect contradiction). The `merge_suggestions.kind` column
  (migration v5) is additive; pre-v5 rows default to `'dup'`, which is
  factually correct -- they all came from the dup band. Recall responses
  carry the suggestion additively (`merge_suggestion.kind`).
- **Advisory invariant (D4):** nothing is ever auto-applied or auto-
  deleted. `kind='contradiction'` rows are review prompts: merge, dismiss,
  or tombstone by hand.
- **Nightly archival sweep:** `scripts/nightly_maintenance.py` now prints
  archival candidates -- live, non-core, older than 30 days with
  effective importance < 0.05 -- to the cron log. Report only; archiving
  means a human calls the tombstone endpoint (`DELETE /api/memories/{id}`).
  This run also fixed a pre-existing crash: `wal_checkpoint(TRUNCATE)`
  executed before `commit()` held the write transaction open and failed
  with `SQLITE_LOCKED` on every run.

## Feedback dedup (F6)

`POST /api/feedback` dedups re-votes via an in-memory
`(client_ip, memory_id, hour)` table. This table **resets on restart and is
per-worker** -- acceptable for the current single-worker LAN deployment;
revisit when per-client API keys land (deferred decision D2). The importance
increment itself is a single atomic clamped UPDATE (F5), so concurrent votes
never clobber each other.

## Auth notes (F1)

`GET /export` requires the API key (it is a full memory snapshot).
`GET /healthz` stays open (liveness only, no data). The nightly backup cron
(`deploy/cron-nightly.sh`) sources `/etc/ark-memory/ark-memory.env` to pass
the key.

## Digest mode & nightly promotion (recall intelligence, v6)

`/api/recall` and `/api/boot` increment two v6 counter columns on every row
they return: `recall_hits` and `last_recalled_at`
(`ark_memory/app.py:_log_recall_hits`; exceptions swallowed, never affects
the response; column-presence probed so pre-v6 DBs keep working —
`docs/record_schema.md` "v6 additive note"). The counters are internal: they
do **not** appear in recall/boot response shapes.

Clients distill completed tasks with
`python -m ark_memory.hook --digest "<2-4 sentences>"`
(`ark_memory/hook.py:digest()`): stored as `kind='digest'`, `tier='working'`,
`importance=0.5`, TTL 7 days (`ARK_DIGEST_TTL` overrides, clamped `>=1`).
Offline retains spool and flush on the next success; a 422 is dropped, not
retried. Outcome lines are differentiated (`digest retained` / `digest spooled`
/ `digest rejected (server 422) -- dropped` / `digest empty`).

`scripts/nightly_promotion.py` (cron `25 3 * * *`, operator-installed per
the setup guide in the repo root, 10 minutes after the maintenance/TTL-purge cron)
promotes *proven* digests: `kind='digest'` rows with `recall_hits >= 1` whose
`last_recalled_at` falls inside their own ttl window move
`working -> episodic` with `ttl_seconds` cleared. Rows tombstoned or
superseded are guarded on both the SELECT and the UPDATE (TOCTOU re-check);
NULL-ttl candidates are promoted with a skip-log line; zero-hit digests are
untouched and expire via TTL purge. The script never raises (errors go to
stderr, rc 0), is idempotent (promotion moves the tier out of `working`), and
logs one `promoted <id> ns=<namespace> kind=digest hits=<n>` line per row.

## Troubleshooting

- **Memory stored in an unexpected tier**: check the `tier` field in the
  retain response, then the server log for `ignoring client tier=`.
- **Working-tier scratch memory still visible**: verify `ttl_seconds` was
  set; recall/boot filter expired working rows automatically.
- **Feedback vote appears lost**: it may have been deduped within the same
  hour (`status: "duplicate"` in the response), or the server restarted
  (dedup table is in-memory).