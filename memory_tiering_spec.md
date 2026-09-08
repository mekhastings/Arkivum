# Memory Tiering & Persistence Specification (Phase 2)

## Overview
This document defines the backend persistence and memory tiering architecture for Arkivum, as identified during Phase 1 discovery. The goal is a high-concurrency, low-latency system that maintains ACID compliance while providing multi-modal recall.

## 1. Memory Tiering Architecture (3-Layer / 5-Tier)
The system must strictly adhere to the following tiering logic:

### Layer A: Working Memory (Ephemeral/Active)
*   **Working Tier:** Current active context, immediate user inputs, and transient session data. High volatility; cleared or archived frequently.

### Layer B: Episodic Memory (Contextual/Short-term)
*   **Episodic Tier:** Specific "events" or interactions within a specific scope (e.g., a single conversation thread). Retained for the duration of the active context.
*   **Learned Tier:** Patterns and preferences extracted from episodic data that persist across similar contexts but are not yet "core."

### Layer C: Core Memory (Persistent/Long-term)
*   **Core Tier:** Fundamental facts, user identity, and high-level project constants. Immutable unless explicitly updated by a core process.
*   **Procedural Tier:** System instructions, workflows, and codified skills (e.g., `sprint-retro`).

## 2. Persistence Layer Requirements
### SQLite Configuration
*   **Journal Mode:** `WAL` (Write-Ahead Logging) is mandatory to allow concurrent readers while a single writer holds the lock.
*   **Synchronous Mode:** `NORMAL` for optimal performance in WAL mode, ensuring integrity without the overhead of `FULL`.
*   **Concurrency Management:** Connection pool cap must remain at $\ge 15$ to handle high-frequency LLM traffic.

### Retrieval & Indexing
*   **FTS5 Integration:** Virtual tables with BM25 ranking for keyword recall across all tiers except "Working."
*   **Vector Storage:** Semantic search integration for episodic and learned tiers to support multi-modal retrieval.

## 3. Implementation Milestones (Backend)
1.  **Schema Hardening:** Finalize migration scripts for the 5-tier structure in `ark_memory/db.py`.
2.  **Tier Transition Logic:** Implement automated "aging" logic to move data from Working $\rightarrow$ Episodic $\rightarrow$ Learned.
3.  **Concurrency Stress Test:** Verify WAL integrity under a simulated load of 15 concurrent writers and 50+ readers (coordinated by @ark-qa).

## 4. Task Chunk 2: Memory Tiering Spec Integration (Completed)
*   **Data Access Mapping:** Integrated `identify_content_type` into the core `/api/retain` endpoint in `ark_memory/app.py`.
*   **Learned vs Core Logic:** Implemented logic to distinguish between high-importance patterns ("Learned") and immutable constants ("Core").
*   **Persistence Update:** Verified that all new memory entries are correctly tagged with their respective tier types during ingestion.