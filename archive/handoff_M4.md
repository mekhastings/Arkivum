# Phase 3 Roadmap: Core Backend & Memory Tiering

> **Correction (2026-12-07, hardening Phase 0 F4):** historical document,
> references fixed in place. `ark_memory/logic.py` was never shipped -- the
> tiering logic lives in `ark_memory/tiering.py`. `ark_memory/migration.py`
> is a standalone CLI (`python -m ark_memory.migration`), not a server-side
> engine; its audit rows go to the `migration_audit` table. Frequency-based
> promotion (Heuristic A) is not wired into the running server yet.

## Overview
Phase 3 focuses on the operationalization of the memory tiering architecture. This includes building the migration engine to move data between tiers, implementing heuristic-based promotion logic, and establishing the final seeding/tuning procedures for production readiness.

## Milestone 1: Migration Engine & Batch Processing (Phase 3.1)
**Goal:** Enable reliable batch movement of memories across tiers while preserving FTS5 indexes and metadata integrity.
- **Tasks:**
    - [ ] **Refine `ark_memory/migration.py`**: Enhance current scripts to support multi-namespace migrations and dry-run modes. (Owner: @ark-backend)
    - [ ] **Index Maintenance**: Verify that batch updates do not corrupt FTS5 indexes; implement re-indexing triggers if necessary. (Owner: @ark-architect)
    - [ ] **Migration Logging**: Implement a persistent log of all migration actions for auditability. (Owner: @ark-backend)
- **Artifacts:** `migration_scripts/`, `audit_logs/`

## Milestone 2: Heuristic Engine & LLM Extraction (Phase 3.2)
**Goal:** Automate the "Learned" tier promotion using frequency analysis and LLM-driven summarization.
- **Tasks:**
    - [ ] **Heuristic A Implementation**: Finalize frequency-based promotion logic in `ark_memory/tiering.py` (originally misnamed `logic.py`; not wired server-side yet). (Owner: @ark-backend)
    - [ ] **LLM Extraction Hook**: Create a hook to trigger an LLM summary during thread closure to identify "Learned" facts. (Owner: @ark-pm / @ark-backend)
    - [ ] **Heuristic Tuning**: Establish the `PROMOTION_THRESHOLD` and other weights via a configuration file (`heuristics_config.json`). (Owner: @ark-boss)
- **Artifacts:** `ark_memory/tiering.py`, `heuristics_config.json`

## Milestone 3: Data Seeding & Production Tuning (Phase 3.3)
**Goal:** Populate the system with initial "Core" and "Learned" data and tune heuristics for production load.
- **Tasks:**
    - [ ] **Initial Core Seed**: Manually curate and seed global constants into the "Core" tier. (Owner: @ark-pm)
    - [ ] **Heuristic Calibration**: Run a 48-hour "shadow mode" test to observe promotion rates and adjust thresholds. (Owner: @ark-qa / @ark-boss)
    - [ ] **UI State Sync**: Finalize the mapping between backend tiers and frontend state components. (Owner: @ark-ui)
- **Artifacts:** `seed_data.json`, `tuning_report.md`

## Milestone 4: Hardening & QA (Phase 3.4)
**Goal:** Final verification of tiering stability under high concurrency.
- **Tasks:**
    - [ ] **Concurrency Stress Test**: Simulate multiple agents writing/reading across tiers simultaneously to verify WAL performance. (Owner: @ark-qa)
    - [ ] **End-to-End Validation**: Verify a memory item successfully migrates from Working -> Episodic -> Learned in a single session lifecycle. (Owner: @ark-qa)
- **Artifacts:** `qa_report_phase3.md`

## Summary of Owners
- **@ark-backend**: Migration scripts, Heuristic logic, WAL performance.
- **@ark-ui**: UI State mapping, Frontend sync.
- **@ark-pm**: LLM hooks, Core seeding, Roadmap coordination.
- **@ark-qa**: Stress testing, End-to-end validation.
- **@ark-boss**: Heuristic tuning, Final sign-off.

## Reference Files
- `handoff_M3.md` (Status Report)
- `memory_tiering_spec.md` (Architecture Spec)
- `ark_memory/migration.py` (tier-migration CLI; audit rows -> `migration_audit` table)
