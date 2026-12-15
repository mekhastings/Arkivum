# Tier Transition Logic & Lifecycle Management (shipped reality, Phase 5)

This file previously described a Phase 2 *design* (a "Heuristic Engine" in a
planned `ark_memory/logic.py`, an LLM extraction pipeline at thread closure).
None of that shipped as designed. The tier helpers live in
`ark_memory/tiering.py` (there is no `ark_memory/logic.py`), the extraction
pipeline was replaced by the nightly consolidation worker
(`ark_memory/consolidate.py`), and the reflect pipeline it fed was excised in
remediation Phase 3. What follows describes only behavior that exists in the
code and is asserted by a test (mapping table at the bottom).

## 1. Tier gating at retain (D5 policy)

`POST /api/retain` (`ark_memory/app.py:_retain_one`):

- Client may explicitly set **`working`** or **`episodic`** — honored.
- Client `core`/`procedural` requests are **ignored** (logged); those tiers are
  reachable only via `kind` — `identify_content_type` (`ark_memory/tiering.py`)
  passes kind `core`/`procedural` through.
- Client `learned` is **promotion-only**, never settable at retain.
- No/ignored tier falls through to
  `identify_content_type(importance, kind, frequency)`: kind
  `core`/`procedural` pass through; `importance > 0.8 AND frequency >= 3`
  yields `learned`; everything else defaults to `episodic`.
- The retain response carries `requested_tier` / `tier_adjusted` so a client
  can tell whether its request was honored.

## 2. Live frequency signals (Phase 2/3)

`frequency` is **live**, not pinned:

- **Near-dupe fold:** a re-retain whose content embeds at cosine
  `>= 0.92` (`dedup_near_threshold`) against a live same-namespace row folds
  into that row — `frequency + 1`, `updated_at` refreshed,
  `importance = MAX(old, new)` — and returns `200 duplicate` with `"near": true`.
- **Advisory link band:** `0.85 <= sim < 0.92` (`dedup_link_threshold`) inserts
  a fresh row plus one advisory `merge_suggestions` row; nothing auto-applies
  below the auto-merge threshold.
- **Co-recall:** every multi-row recall/boot response bumps `frequency` for
  results beyond the first (`_log_recall_hits`), plus `recall_hits` /
  `last_recalled_at` for all returned rows.

The learned branch of `identify_content_type` is reachable through these
signals in normal operation.

## 3. What actually moves rows between tiers

- **working -> episodic:** `scripts/nightly_promotion.py` promotes
  `kind='digest'` rows with `recall_hits >= 1` inside their TTL window
  (idempotent; promoted rows leave `working`, so re-runs are no-ops).
- **episodic -> learned:** nightly via
  `python -m ark_memory.promote_learned` (`ark_memory/promote_learned.py`,
  cron line in `deploy/cron-nightly.sh`, kill switch
  `ARK_PROMOTE_ENABLED=false`). One transaction promotes live
  (`deleted_at IS NULL`) `episodic` rows with `frequency >= 3` AND
  `importance >= 0.8` — thresholds from `heuristics_config.json`
  `promotion_thresholds.episodic_to_learned` /
  `promotion_thresholds.episodic_to_learned_importance`; corrupt/missing
  config degrades to the defaults (3 / 0.8). Idempotent: promoted rows leave
  `episodic`, so re-runs only move newly-qualifying rows. Tombstoned rows are
  never touched. Separately, on a *future* retain of similar content, once
  `importance > 0.8 AND frequency >= 3`, `identify_content_type` classifies
  it `learned`. The async batch helper `tiering.promote_episodic_to_learned`
  remains seed/test tooling only; the cron worker is the sync stdlib module.
- **learned -> core:** manual/explicit only. There is no automatic path and no
  retain-time route into `core`/`procedural` other than `kind`.
- `tiering.get_tier_transition` / `tiering.migrate_memories` are unit-tested
  module helpers; the write path does not call them per-row.

## 4. Consolidation (replaces the old "Heuristic B" and the reflect pipeline)

`python -m ark_memory.consolidate` (nightly via `deploy/cron-nightly.sh`,
kill switch `ARK_CONSOLIDATE_ENABLED=false`):

1. `merge_apply.run` as a no-op safety net (failure never fatal).
2. Greedy per-namespace clustering of live, un-consolidated episodic rows at
   cosine `>= 0.80` (`cluster_min_sim`), clusters of `>= 3`
   (`cluster_min_size`).
3. LLM synthesis through `ark_memory/llm_client.py` (degrade-open: any
   failure returns `None`, never raises) writes exactly ONE summary row with
   `metadata_json.provenance` = member ids, and stamps `consolidated_at` on
   every member — one transaction. Members are never superseded or tombstoned.
4. Deferral/backoff state in a JSON file (`ARK_CONSOLIDATE_STATE` or
   `<db_dir>/consolidate_state.json`); corrupt state degrades open.

The old reflect pipeline (`reflect_worker.py`, `/api/reflect*` queue writes)
is excised; the endpoints return deprecated markers and the `reflect_queue`
table is retained tombstone-by-never-write.

## 5. Aging & purge (nightly)

`scripts/nightly_maintenance.py`: TTL purge of expired `working` rows;
**low-value purge** (Phase 4) — tombstone-only (never hard delete), age
`>= 90` days (`low_value_purge.days`), never-recalled (`recall_hits` 0/NULL)
and `frequency <= 0`, exempting core/provenance/consolidated rows; FTS
rebuild; advisory archival candidates. `ark_memory.tombstone_gc` hard-deletes
tombstones older than the 90-day restore window.

## Behavior -> test mapping (criterion 2)

| Behavior | Test(s) |
|---|---|
| Retain tier gating: learned gated, episodic honored, visibility fields | `tests/test_retain_tier_visibility.py::test_learned_tier_request_is_gated_and_reported`, `::test_episodic_tier_request_is_honored`, `::test_no_tier_requested_reports_absent`, `::test_duplicate_response_carries_visibility_fields` |
| Client core/procedural ignored; core via kind server-gated | `tests/test_recall_unit.py::test_retain_ignores_server_gated_client_tiers_with_logging`, `::test_retain_core_via_kind_still_server_gated` |
| `identify_content_type` / `get_tier_transition` semantics | `ark_memory/test_tiering.py::test_identify_core_procedural`, `::test_identify_learned`, `::test_identify_default`, `::test_tier_transition_working_to_episodic`, `::test_tier_transition_episodic_to_learned`, `::test_tier_transition_stay` |
| Near-dupe fold: frequency+1 / importance MAX / 200 near-duplicate | `tests/test_near_dupe_retain.py::test_near_fold_returns_duplicate_and_increments_frequency`, `::test_near_fold_retain_one_status_dict`, `::test_learned_eligibility_frequency_live`, `::test_cross_namespace_near_match_does_not_fold` |
| Advisory link band 0.85-0.92 -> merge_suggestions | `tests/test_near_dupe_retain.py::test_link_band_fresh_insert_with_one_merge_suggestion`, `::test_best_candidate_wins_link_band` |
| Probe degrades open on embed failure | `tests/test_near_dupe_retain.py::test_embed_failure_degrades_open` |
| Hit counters + co-recall frequency bump | `tests/test_hit_counters.py::test_recall_increments_returned_ids_only`, `::test_second_recall_accumulates`, `::test_boot_increments_hit_counters`, `::test_co_recall_bumps_frequency_beyond_first`, `::test_single_result_recall_does_not_bump_frequency`, `::test_v6_migration_adds_columns_idempotent` |
| Digest promotion working -> episodic (idempotent, guarded) | `tests/test_nightly_promotion.py::test_hit_digest_promoted`, `::test_zero_hit_digest_untouched`, `::test_expired_ttl_window_not_promoted`, `::test_tombstoned_digest_not_promoted`, `::test_idempotent_double_run_promotes_once` |
| Consolidation: cluster -> one summary row + provenance + member stamps | `tests/test_consolidate.py::test_criterion1_cluster_synthesizes_summary`, `::test_v8_migration_adds_consolidated_at_idempotent` |
| Consolidation deferral/backoff; LLM/embed failure degrade-open; kill switch | `tests/test_consolidate.py::test_criterion2_llm_none_defers_and_backs_off`, `::test_criterion2_embed_failure_skips_namespace_degrades_open`, `::test_corrupt_state_file_degrades_open`, `::test_cli_main_returns_zero_and_disabled_env_does_no_work`, `::test_merge_safety_net_invoked_and_failure_nonfatal` |
| LLM client never raises (returns None on any failure) | `tests/test_llm_client.py::test_refused_connection_returns_none`, `::test_http_500_returns_none`, `::test_timeout_returns_none`, `::test_malformed_json_body_returns_none`, `::test_empty_or_malformed_payload_returns_none`, `::test_happy_path_returns_content_and_sends_correct_request` |
| Low-value purge predicates (tombstone-only, age, never-recalled, frequency) | `tests/test_low_value_purge.py::test_low_value_purge_criterion6`, `::test_low_value_purge_frequency_predicate`, `::test_low_value_purge_days_from_config`, `::test_main_end_to_end_low_value_purge` |
| Nightly maintenance end-to-end (TTL purge + FTS + archive advisory) | `tests/test_nightly_archive.py::test_archive_candidates_classification`, `::test_main_end_to_end_reports_and_exits_zero` |
| Nightly episodic->learned promotion (thresholds, tombstone exclusion, idempotent, degrade-open) | `tests/test_promote_learned.py::test_qualifying_row_promoted`, `::test_below_thresholds_untouched`, `::test_tombstoned_qualifying_row_not_promoted`, `::test_idempotent_second_run_promotes_zero`, `::test_load_thresholds_reads_config`, `::test_load_thresholds_degrades_on_corrupt_or_missing_config`, `::test_main_nonexistent_db_returns_zero`, `::test_main_normal_run_returns_zero_and_prints_count`, `::test_preinit_db_without_memories_table_returns_zero` |
