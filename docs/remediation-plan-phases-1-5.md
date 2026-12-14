# Arkivum Remediation Plan — Phases 1-5

Status: direction approved 2026-12-13; decisions locked:
- Auto-merge sim >= 0.92 with tombstone-with-reason + weekly merged-away audit
- LLM = llama-swap `qwen4-35b-a3b` via OpenAI-protocol `ARK_LLM_URL`, skip-and-defer, degraded no-LLM mode is the tested default
- Local hybrid embeddings default-on (`ARK_EMBED_MODE=local`), MemoryMax raised to 1G

Advisory plan — implementation workers execute phases in order; each phase ships independently.

Verified anchors used below (from recon + direct reads): `_retain_one` app.py:1193-1328 (exact dedup app.py:1286-1295, `frequency = 1` app.py:1235), recall app.py:1371-1552 (FTS-first, ANN leg optional), `_dedup_scan` app.py:699-829 -> advisory `merge_suggestions`, `POST /api/merge` app.py:1654, `scripts/nightly_maintenance.py` (TTL purge, FTS rebuild, archive-candidate report, harness drift), `scripts/nightly_promotion.py`, `ark_memory/reflect_worker.py` (dead-end at reflect_worker.py:135), `ark_memory/heuristics_config.json` (keys: `promotion_thresholds`, `weights`, `decay_rate`, `recall_tier_multipliers`, `audit_log_path`), `deploy/ark-memory.service` (MemoryMax=600M line 27), `deploy/cron-nightly.sh` (module-runner pattern: `python3 -m ark_memory.tombstone_gc`), tests live in `tests/test_*.py` (root, with `conftest.py`) and `ark_memory/tests/`.

---

## Phase 1 — Applied merges + FTS fail-open ("integrity that acts")

**Objective:** merge suggestions >= 0.92 actually get applied (tombstone-with-reason, audited), and recall returns ANN-only results when FTS matches nothing.
**Owner-value:** kills the two biggest advisory-only illusions in one shippable slice.

### 1.1 File-level changes
- **NEW `ark_memory/merge_apply.py`** — runnable as `python3 -m ark_memory.merge_apply` (follow `tombstone_gc` module pattern: `busy_timeout`, direct-DB CLI arg, pre-migration no-op guards). Responsibilities:
  - `pending(db, min_sim)` -> select non-applied `merge_suggestions` rows with sim >= threshold within same namespace.
  - `apply_one(db, sugg)` -> reuse the existing merge semantics from `POST /api/merge` (app.py:1654: sets `superseded_by` old->new, same namespace) BUT: tombstone the old row (`deleted_at=now`) and record reason `auto-merged sim={sim} into={new_id}` (column `deleted_reason` — see migration below); mark the suggestion `applied_at=now, applied_by='auto'`; re-embed nothing.
  - `weekly_audit(db, week)` -> write `$ARK_BACKUP_DIR/merged-away-<YYYY-Www>.md` listing every auto-merge (old id, new id, sim, content snippet, timestamp). Also print summary lines to stdout for cron logs.
  - Safety: never merge across namespaces; never auto-apply when the "new" row is itself tombstoned/superseded; single transaction per suggestion.
- **`ark_memory/db.py`** — migration (next version in existing sequence): `ALTER TABLE memories ADD COLUMN deleted_reason TEXT` (guarded, idempotent, logged to `migration_audit` per existing pattern); `merge_suggestions` gains `applied_at REAL`, `applied_by TEXT` if absent.
- **`ark_memory/app.py`** — recall (app.py:1371-1552): when the FTS leg yields zero matches, do NOT short-circuit to empty; run the ANN leg if available and return those results with the existing `low_confidence` flag set (flag machinery already exists for vector-only hits). Hunk: the early-return guard after the FTS query. Also factor the `POST /api/merge` body so `merge_apply.apply_one` and the endpoint share one function (put shared logic in a small `ark_memory/merge_ops.py` or as a helper in app.py imported by merge_apply — prefer a new stdlib-only helper module so cron doesn't import FastAPI).
- **`scripts/nightly_maintenance.py`** — add a step after the TTL purge: call `merge_apply.pending()` + `apply_one()` + `weekly_audit()`; wrap in try/except so it can never kill the run (match the harness-drift defensiveness).
- **`deploy/cron-nightly.sh`** — add `ionice -c3 nice -n19 python3 -m ark_memory.merge_apply "$INSTALL_DIR/memory.db" || true` after the tombstone_gc line.

### 1.2 Config/env surface
- `heuristics_config.json` += `"auto_merge_min_sim": 0.92` (merge_apply reads it; fallback default 0.92 in code, same guarded-load pattern as `_decay_rate`).
- Env `ARK_BACKUP_DIR` (default `/var/backups/ark-memory`) for the audit file; tests override to tmp.

### 1.3 Acceptance criteria (QA-assertable)
1. Seed two same-namespace memories + a `merge_suggestions` row at sim 0.95 -> run `merge_apply` -> old row has `deleted_at` set and `deleted_reason` containing `auto-merged`, `superseded_by` set, suggestion marked applied; audit .md exists and lists the merge.
2. Suggestion at sim 0.91 -> untouched, still pending.
3. Cross-namespace suggestion at 0.99 -> untouched.
4. Recall with a query that has zero FTS matches but >=1 ANN candidate >= min_sim -> returns that candidate with `low_confidence: true` (before this phase: empty list).
5. Recall with zero FTS and zero ANN -> empty, unchanged.
6. `POST /api/merge` behavior unchanged (manual merge still works; existing tests pass).

### 1.4 Test plan
- NEW `tests/test_merge_apply.py` (cases 1-3, audit file, applied-once idempotency) and `tests/test_recall_fts_failopen.py` (cases 4-5; reuse conftest app/db fixtures and the vec-layer seeding style of `tests/test_vec_layer.py`).
- Extend `tests/test_tombstones.py` for `deleted_reason` round-trip; run `tests/test_delete_api.py` unchanged (must still pass).

### 1.5 Migration/rollback
- Additive columns only (guarded ALTERs, same pattern as v3/v4 migrations). Rollback = revert code; columns are inert. Audit file is append-only output, safe to ignore.

---

## Phase 2 — Write-time near-dupe + live frequency + local-embed default

**Objective:** retain rejects/links semantic near-dupes and finally increments `frequency`; embeddings default to local hybrid so ANN is live in the default serving path.
**Owner-value:** goals 3 and 5 become real in the default config, not in an eval log.

### 2.1 File-level changes
- **`ark_memory/app.py` `_retain_one` (app.py:1193-1328):**
  - After secret scrim + exact sha256 dedup, and only when the ANN leg is available (vec table populated / embed mode not degraded): embed the incoming content synchronously (local fastembed path; on embed failure -> skip near-dupe step, insert as today — degrade-open, never reject-on-embed-error).
  - ANN top-k (k=10) within same namespace, excluding tombstoned/superseded.
  - `sim >= dedup_near_threshold (0.92)`: DO NOT insert; `UPDATE` existing row: `frequency = frequency + 1`, `updated_at = now`, optionally `importance = max(importance, incoming)`; return existing shape `{"status": "duplicate", "id": ..., "near": true}` (keep legacy `duplicate` key so clients/spool parsing doesn't break — dossier: clients key off `status`).
  - `dedup_link_threshold (0.85) <= sim < 0.92`: insert fresh, and write one advisory `merge_suggestion` row (Phase 1's worker will judge it nightly at >= 0.92; anything landing 0.85-0.91 stays advisory only).
  - Delete the "frequency=1 keeps it dead on purpose" comment block (app.py:1232-1235); `identify_content_type` then receives real frequencies — **no change to `tiering.py` needed**, its learned branch becomes reachable.
- **`ark_memory/embed_local.py` / embed-mode config (app.py env reads):** flip `ARK_EMBED_MODE` default `remote` -> `local` (fastembed first; on load failure/timeout fall back to BM25-only with the existing warning path — the breaker/fallback machinery in `tests/test_embed_breaker.py` already exercises this). Keep `remote`/`auto`/`local` values working.
- **`ark_memory/tiering.py`:** no logic change; add a test-only docstring note that frequency is now live.
- **`deploy/ark-memory.service`:** `MemoryMax=600M` -> `MemoryMax=1G`. **Recommendation: raise the cap, do NOT build a separate embed service.** Rationale: measured peak 417MB is in-process fastembed; a separate service adds a network hop, a second unit to supervise, a second MemoryMax to babysit, and duplicate model-load memory anyway — on a 64GB box that's pure operational cost. 1G gives ~2.4x headroom over measured peak; document the alternative (separate embed service) as the escape hatch if the box ever gets tight. Add `Environment=ARK_EMBED_MODE=local` (commented example) and `Environment=ARK_LLM_URL=`/`ARK_LLM_MODEL=` placeholders for Phase 3.
- **`ark_memory/heuristics_config.json`** += `"dedup_near_threshold": 0.92, "dedup_link_threshold": 0.85`.

### 2.2 Config/env surface
- New keys as above. No new required env vars; `ARK_EMBED_MODE` semantics unchanged, default flipped. `ARK_LOCAL_TIMEOUT_S` (existing, 10.0) governs the embed-at-write timeout — near-dupe check must respect it and degrade-open on timeout.

### 2.3 Acceptance criteria
1. Retain content A; retain near-paraphrase A' (embedding sim >= 0.92, verified via the server's own embedder in-test) -> second retain returns 200/duplicate with `near: true`, row count unchanged, existing row `frequency` incremented, `updated_at` bumped.
2. Retain at sim 0.85-0.91 -> inserted AND one new `merge_suggestions` row exists.
3. Retain with embeddings disabled (mode forced to a failing config) -> plain insert, 201, no error (degrade-open).
4. After >= 3 retains of the same near-dupe, `identify_content_type(importance>0.8, ..., frequency>=3)` returns learned-eligible per `tiering.py` (unit-level; not necessarily persisted tier).
5. `ARK_EMBED_MODE` unset -> server boots in local mode (warning-free if fastembed loads); mismatch path in `embed_meta` still disables ANN exactly as before (existing `tests/test_embed_gate.py` passes unchanged).
6. Exact-dedup (sha256) still fires before ANN (identical content -> `near` absent/false, same legacy response).

### 2.4 Test plan
- NEW `tests/test_near_dupe_retain.py` (cases 1-4, 6; embed with the real local model or a deterministic stub embedder — prefer stub for speed, one integration case with real fastembed marked slow).
- Extend `tests/test_embed_routing.py` for the flipped default; `tests/test_embed_gate.py`, `test_embed_breaker.py`, `test_retain_batch.py`, `test_retain_tier_visibility.py` must pass unchanged (regression fence).
- Extend `ark_memory/tests/test_tiering.py` with frequency-live cases.

### 2.5 Migration/rollback
- No schema changes (frequency column already exists). Rollback: set `ARK_EMBED_MODE=remote` (or break local load) to force BM25-only; near-dupe step self-disables when ANN unavailable; revert code if needed. Service-file MemoryMax change is independent.

---

## Phase 3 — Consolidation worker (the loop that writes back to memory)

**Objective:** nightly worker that clusters episodic claims, LLM-synthesizes summary claims **into `memories`** with provenance, and wires co-recall frequency — replacing reflect_worker.
**Owner-value:** goal 2 becomes real; the dead-end pipeline is excised.

### 3.1 New files
- **`ark_memory/llm_client.py`** — stdlib-only (`urllib.request`) OpenAI-protocol chat client. Reads `ARK_LLM_URL` (base URL, default `http://127.0.0.1:8080`), `ARK_LLM_MODEL` (default `qwen4-35b-a3b`), `ARK_LLM_TIMEOUT_S` (default 30). API: `complete(messages, max_tokens) -> str | None` — returns None on ANY failure (connection refused, timeout, 5xx, malformed). Never raises. This is the single choke point for all LLM use; degraded mode is structural, not incidental.
- **`ark_memory/consolidate.py`** — runnable `python3 -m ark_memory.consolidate [db]` (cron-friendly, same CLI pattern as tombstone_gc/merge_apply). Responsibilities per namespace:
  1. **Safe merges:** call Phase 1's `merge_apply` (already applied >= 0.92 nightly; this is a no-op safety net).
  2. **Cluster:** select live episodic claims not consolidated since (new column `consolidated_at REAL` on memories, migration), embed (local, degrade-open), greedy-cluster by sim >= 0.80 (min cluster size 3).
  3. **Synthesize:** for each cluster >= 3, build a digest prompt (contents + timestamps), call `llm_client.complete`; on None -> mark cluster `deferred` (counter/backoff), retry next night, do NOT write. On success -> INSERT a new summary claim: tier `episodic`, `content` = synthesis, `metadata_json.provenance = [source ids]`, set `consolidated_at` on all members. Summary must never `supersede` members automatically (risk-E mitigation: synthesis outranks nothing without high similarity — member rows stay live; a future owner action or Phase-4 rule may tombstone members later).
  4. **Co-recall frequency:** if recall hit logging exists (`tests/test_hit_counters.py` suggests a hit-counter feature — workers must inspect it first), increment `frequency` for rows co-returned in the same recall response beyond the first; if no hook point exists, add a minimal one in the recall handler writing to the existing hit-counter store. Do not invent a parallel table.
- **`ark_memory/app.py`** — recall handler: emit the co-recall signal (one-line hook into the hit-counter path). Nothing else.

### 3.2 Excision
- **`ark_memory/reflect_worker.py` + `tests/test_reflect_queue.py` + `reflect_queue` usage in app.py:** delete the worker script and its cron/test references; keep the `reflect_queue` table (tombstone-by-never-write is safer than dropping a table others may query) but mark deprecated in db.py docstring. If grep shows `/api/reflect*` endpoints serving the queue, leave endpoints returning empty + deprecation note rather than breaking clients.

### 3.3 Config/env surface
- Env: `ARK_LLM_URL`, `ARK_LLM_MODEL`, `ARK_LLM_TIMEOUT_S` (defaults above), `ARK_CONSOLIDATE_ENABLED` (default `true`).
- `heuristics_config.json` += `"consolidate": {"cluster_min_sim": 0.80, "cluster_min_size": 3, "defer_backoff_nights": 7}`.
- `deploy/cron-nightly.sh` += `ARK_CONSOLIDATE` invocation line (after merge_apply); `deploy/ark-memory.service` env placeholders become real.

### 3.4 Acceptance criteria
1. With `ARK_LLM_URL` pointing at a stub server returning a fixed synthesis: 3 clustered episodic rows -> 1 new summary row in `memories` with `metadata_json.provenance` listing the 3 source ids; all 3 members have `consolidated_at` set; members NOT tombstoned.
2. With `ARK_LLM_URL` down (connection refused) or a stub returning 500: zero new rows, zero exceptions, exit code 0, cluster marked deferred (degraded mode = tested default — this test runs in CI with no LLM).
3. `llm_client.complete` unit: timeout, refused connection, malformed JSON body -> all return None, never raise.
4. Two recall responses returning the same co-ranked rows increment those rows' `frequency` (assert via hit-counter store or memories.frequency).
5. `reflect_worker` no longer invokable from cron-nightly.sh; existing test suite green.

### 3.5 Test plan
- NEW `tests/test_llm_client.py` (case 3), `tests/test_consolidate.py` (cases 1-2 with stub LLM via monkeypatched `ARK_LLM_URL` to a local `http.server` or injected fake), extend `tests/test_hit_counters.py` (case 4).
- Remove/retire `tests/test_reflect_queue.py` with the worker.

### 3.6 Migration/rollback
- One additive column (`consolidated_at`), guarded. Rollback: `ARK_CONSOLIDATE_ENABLED=false` disables the worker without code revert; synthesized rows are ordinary memories — recoverable via existing delete/tombstone APIs.

---

## Phase 4 — Automatic capture (client-side, guardrailed)

**Objective:** session-end digest auto-saves 0-5 high-salience claims; negative feedback auto-captures corrections; low-value purge gives the store a metabolism.
**Owner-value:** goal 4 completes — memory fills without agent discipline.

### 4.1 File-level changes
- **`ark_memory/hook.py`** (STDLIB-ONLY — hard constraint): new `--session-end` mode. Reads a transcript file or stdin (last N turns; N from `--session-turns`, default 20), builds the retain payload, posts to a NEW server endpoint. Spool integration reuses the existing spool/retry/batch code — no new transport.
- **`ark_memory/app.py`** — NEW `POST /api/digest`: body = `{namespace, agent, transcript, harness}`. Server-side: truncate to budget; if LLM available -> extract claims via `llm_client` with a strict prompt (decision / correction / preference / root-cause / path-URL only; emit JSON array; unparseable or empty -> retain NOTHING, log, return 200 `{captured: 0}`); cap at 5 claims; each claim retained via `_retain_one` at tier `working` with TTL (default 7 days) and `metadata_json.claim_type`, `source_episode_id = session digest id`. If LLM down: **capture nothing and return `{captured: 0, reason: "llm_unavailable"}`** (locked decision: regex salience fallback is the poison this plan exists to avoid; degraded mode for capture means "no capture").
- **`ark_memory/app.py`** feedback endpoint: when feedback is negative, also retain the attached correction text (if any) as `claim_type=correction`, importance >= 0.8, tier episodic. Existing +/-0.05 nudge unchanged.
- **`plugins/ark-recall-hook/`** (TS, opencode): on `session.idle` (verify event name against plugin API during implementation — dossier says plugin currently does recall injection only), read recent session turns and invoke `hook.py --session-end` (subprocess; keeps stdlib rule and avoids duplicating transport in TS).
- **`scripts/nightly_maintenance.py`** — add low-value purge step: episodic/working rows older than `low_value_purge_days` (90) that were never recalled (hit-counter = 0/absent) and never frequency-incremented -> tombstone via the existing DELETE path (never hard delete), reason `low-value purge`. Exempt: `core`, rows with provenance, rows < `consolidated_at`-eligible age.
- **Codex/claude integration:** document (not code) the stop-hook one-liner in AGENTS.md / hook README: call `hook.py --session-end` on session stop; server behavior is identical.

### 4.2 Config/env surface
- `heuristics_config.json` += `"session_capture": {"max_claims": 5, "ttl_days": 7, "session_turns": 20}` and `"low_value_purge": {"days": 90}`.
- No new env vars (reuses `ARK_LLM_URL` etc.).

### 4.3 Acceptance criteria
1. POST /api/digest with a transcript containing one decision + two chit-chat turns (stub LLM extracting the decision) -> exactly 1 new working-tier row, TTL set, `claim_type` + provenance in metadata; chit-chat absent.
2. Stub LLM returns 500 -> `{captured: 0}`, zero rows created, no exception (degraded default).
3. Stub LLM returns garbage -> `{captured: 0}` (unparseable = no capture, never partial-guess).
4. Six extractable claims -> only 5 retained (cap).
5. Negative feedback with correction text -> correction row at importance >= 0.8, tier episodic, `claim_type=correction`; nudge still applied.
6. Low-value purge: seeded 91-day-old never-recalled episodic row -> tombstoned with `deleted_reason='low-value purge'`; a row with a hit -> survives; core-tier row -> survives.
7. `hook.py` remains stdlib-only (import-lint or AST check in test: no third-party imports).

### 4.4 Test plan
- NEW `tests/test_digest_endpoint.py` (1-4, stub LLM), extend `tests/test_feedback_atomic.py` (5), extend `tests/test_nightly_archive.py` or NEW `tests/test_low_value_purge.py` (6), NEW `tests/test_hook_stdlib_only.py` (7, AST scan of hook.py imports). Extend `tests/test_hook_spool.py` for session-end spooling on server-down.

### 4.5 Migration/rollback
- No schema changes (metadata_json carries claim_type/provenance; TTL uses existing column). Rollback: stop invoking `--session-end` / disable plugin event; purge step removable from nightly independently. Existing TTL purge already bounds any over-capture damage.

---

## Phase 5 — Excision + doc truth

**Objective:** delete the naive entity regex, archive phase-ceremony artifacts, rewrite specs to match shipped code.
**Owner-value:** the repo stops claiming capabilities it doesn't have — the root cause of the "fallen apart" feeling.

### 5.1 File-level changes
- **`ark_memory/app.py`** — remove the regex @mention/hashtag entity extraction (app.py:1306-1313) and its writes to `entities/links` **if and only if** grep confirms no read-path consumer (recall fusion does not use entities per dossier; workers must verify with a repo-wide grep for `entities`/`links` reads first — if a UI or graph endpoint consumes them, keep the table but stop populating from regex, and note it).
- **`tier_transition_logic.md`** — rewrite to describe shipped behavior: frequency live (Phase 2), consolidation real (Phase 3), purge real (Phase 4), references to nonexistent `ark_memory/logic.py` replaced with `tiering.py`; dead Heuristic-B-as-written description replaced by the consolidate.py reality.
- **`docs/record_schema.md`, AGENTS.md** — update env table (`ARK_LLM_URL`, `ARK_LLM_MODEL`, `ARK_CONSOLIDATE_ENABLED`, new defaults incl. `ARK_EMBED_MODE=local`), MemoryMax=1G note, MemoryMax rationale.
- **Repo root:** move `handoff_*`, `sprint1_retro`, `planning_retro`, `implementation_roadmap`, `status_tracker`, `quality_baseline`, `migration_audit.log` into `archive/` (git mv; do not delete — history has value).
- **`ark_memory/heuristics_config.json`:** prune unused keys only if grep proves zero readers; otherwise annotate.

### 5.2 Acceptance criteria
1. Full test suite green; grep shows zero references to removed regex extractor.
2. `tier_transition_logic.md` contains no reference to nonexistent files; every described behavior has a test that asserts it (worker lists the mapping in the PR/commit message).
3. Root directory contains no phase-artifact files (all under `archive/`).
4. `tests/test_graph_unit.py` passes or is retired with a note (depends on 5.1 entity decision).

### 5.3 Test plan / rollback
- Primarily regression: full pytest. Rollback: `git revert`; archive moves are reversible.

---

## Dependencies & parallelization

- **1 -> 2:** independent code areas, but both touch `app.py` — serialize, or split hunks (Phase 1 = recall handler + merge path; Phase 2 = `_retain_one` + embed defaults). Phase 3 depends on Phase 1 (`merge_apply`) and Phase 2 (live frequency, local embed). Phase 4 depends on Phase 3 (`llm_client`). Phase 5 last (doc truth must describe Phases 1-4).
- **Parallelizable:** Phase 1's `merge_apply` module + tests vs Phase 2's recall/embed work are disjoint files (different modules); Phase 5's `archive/` move + doc rewrite can be drafted during Phase 4. Never run two workers editing `app.py` concurrently.

## Risk mitigations mapped to deliverables

| Risk | Mitigation shipped in |
|---|---|
| Garbage distilled by weak LLM | Phase 3: summaries never auto-supersede members; provenance required in `metadata_json`; Phase 1/3 weekly audit files make merges/syntheses reviewable; defer-on-failure means no LLM output is forced. |
| Auto-merge destroys memory wrongly | Phase 1: tombstone-with-reason (never hard delete — 90-day restore window from existing `tombstone_gc`), `merged-away-<week>.md` audit, sim >= 0.92 floor, same-namespace only, idempotent apply. |
| Capture noise floods store | Phase 4: working tier + 7-day TTL, cap 5 claims/session, unparseable-or-down = capture nothing (no regex fallback), low-value purge (Phase 4) gives recovery metabolism; hit-rate observability via existing hit counters. |

## Global test/CI note

Degraded mode (no LLM, no local embed load) is the CI default for every phase: no test may require `ARK_LLM_URL` to be up or fastembed to load; stub/inject at the `llm_client` boundary and via `ARK_EMBED_MODE` overrides. Full suite must pass on a machine with neither available.