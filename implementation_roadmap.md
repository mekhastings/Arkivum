# Implementation Roadmap - Phase 2

## Overview
This roadmap outlines the transition from discovery to implementation for Project Arkivum. The primary goals are to implement a robust multi-tier memory system, optimize backend concurrency via SQLite WAL, and build a high-performance visualization layer.

---

## Phase 2.1: Foundation & Schema Alignment
*Goal: Align all components on the shared data model and infrastructure specs.*

### Backend Milestones
|- [ ] **WAL Configuration:** Finalize and apply `synchronous=NORMAL` and `journal_size_limit` across all production instances. (Owner: @ark-backend | Artifact: `backend_map.md` | AC: SQLite config verified via terminal)
|- [ ] **Memory Tiering Spec Integration:** Map the 3-layer/5-tier architecture into the core data access layer. (Owner: @ark-backend | Artifact: `memory_tiering_spec.md` | AC: Data access methods return correct tier types)

### Frontend Milestones
|- [ ] **UI State Schema Mapping:** Define a unified UI state schema that maps 1:1 to the `memory_tiering_spec.md`. (Owner: @ark-ui | Artifact: `ui_map.md` | AC: Schema matches backend spec exactly)
|- [ ] **Component Modularization:** Begin refactoring `ark-memory-browser` into a modular Web Component with separated dual list and graph views. (Owner: @ark-ui | Artifact: `ui_map.md` | AC: Dual list and Graph are separate components)

### QA Milestones
|- [ ] **Quality Baseline Verification:** Audit existing linting against the new Phase 2 requirements. (Owner: @ark-qa | Artifact: `quality_baseline.md` | AC: Mypy/Ruff pass on all core files)

---

## Phase 2.2: Core Backend & Memory Tiering
*Goal: Implement the mechanics of data movement and persistence.*

### Backend Milestones
|- [ ] **Tier Transition Logic:** Implement the lifecycle mechanics for moving data from Working $\rightarrow$ Episodic $\rightarrow$ Learned tiers (as defined in `tier_transition_logic.md`). (Owner: @ark-backend | Artifact: `tier_transition_logic.md` | AC: Data moves correctly between tiers)
|- [ ] **Concurrency Optimization:** Optimize SQLite write paths to handle high-frequency LLM traffic without blocking UI reads. (Owner: @ark-backend | Artifact: `backend_map.md` | AC: Write latency < 50ms under load)

### QA Milestones
|- [ ] **Tier Migration Integrity Tests:** Develop and execute tests for data consistency during tier transitions. (Owner: @ark-qa | Artifact: `quality_baseline.md` | AC: Zero data loss/corruption in migration)

---

## Phase 2.3: Frontend State Sync & Visualization
*Goal: Build the reactive bridge between backend tiers and the user interface.*

### Frontend Milestones
|- [ ] **Reactive Tier Observer:** Implement an observer pattern to automatically update UI views on backend tier transitions. (Owner: @ark-ui | Artifact: `ui_map.md` | AC: View updates within 100ms of state change)
|- [ ] **Graph Optimization:** Integrate lazy loading and spatial indexing for the `force-graph` component. (Owner: @ark-ui | Artifact: `ui_map.md` | AC: Smooth rendering with >500 nodes)
|- [ ] **Concurrency Buffer:** Develop a "UI Update Buffer" to batch rapid state changes and prevent visual flickering during peak write loads. (Owner: @ark-ui | Artifact: `ui_map.md` | AC: No visible flicker during high-frequency updates)

### QA Milestones
|- [ ] **Visual Consistency Audit:** Verify that UI updates remain synchronized with backend states under high load. (Owner: @ark-qa | Artifact: `quality_baseline.md` | AC: Visual state matches DB state 100% of time)

---

## Phase 2.4: Hardening & Stress Testing
*Goal: Validate the system under production-level stress.*

### Backend/QA Milestones
|- [ ] **WAL Concurrency Stress Tests:** Execute simultaneous write tests to verify WAL integrity and ACID compliance. (Owner: @ark-qa | Artifact: `quality_baseline.md` | AC: No SQLite locks or corruption)
|- [ ] **FTS5 Index Consistency:** Verify search index stability under heavy load. (Owner: @ark-qa | Artifact: `quality_baseline.md` | AC: Search results remain consistent)
|- [ ] **Concurrency Buffer Validation:** Specific QA scenarios to validate the UI buffer's ability to maintain state during peak loads. (Owner: @ark-qa | Artifact: `quality_baseline.md` | AC: Buffer handles >100 updates/sec without lag)

---

## Source of Truth References
- `discovery_summary.md`
- `backend_map.md`
- `ui_map.md`
- `quality_baseline.md`
- `memory_tiering_spec.md`
- `tier_transition_logic.md`