# Milestone 4: Production Readiness & Regression

## Overview
Transitioning the Arkivum system from development to production readiness. This phase focuses on hardening the migration engine, establishing a comprehensive regression suite, and ensuring documentation reflects current manual synchronization logic.

## Tasks
- [ ] **Documentation Update:** Reflect transition to manual FTS5 sync in `ark_memory/db.py`. (Owner: @pm)
- [ ] **Regression Suite:** Create `tests/regression_suite.py` with 10k record production simulation. (Owner: @qa)
- [ ] **Architecture Update:** Update `CODEMAP.md` for migration engine and QA structure. (Owner: @backend)

## Acceptance Criteria
- All files must be committed to `feature/m4-prod-readiness`.
- Regression suite must pass with 10k records.
- Documentation must explicitly mention manual FTS5 sync.
- CODEMAP.md must match the current codebase structure.

## Status
- **Current Branch:** feature/m4-prod-readiness
- **Last Verified Artifacts:** c2090e5 (Migration engine hardened)
