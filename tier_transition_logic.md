# Tier Transition Logic & Lifecycle Management (Phase 2)

## Overview
To maintain the integrity of the 3-layer/5-tier memory architecture, we must define clear mechanics for how data migrates between tiers. This prevents "memory bloat" in active layers and ensures high-value information reaches long-term storage.

## 1. Transition Mechanics

### Working $\rightarrow$ Episodic (Contextual Archiving)
*   **Trigger:** Session termination, thread closure, or a period of inactivity exceeding 30 minutes.
*   **Action:** Move all "Working" data associated with the active context into the "Episodic" tier.
*   **Metadata:** Tag with `context_id`, `timestamp`, and `source_thread`.

### Episodic $\rightarrow$ Learned (Pattern Extraction)
*   **Trigger:** Frequency of access or heuristic-based extraction.
*   **Heuristic A (Frequency):** If a specific fact/preference is accessed $> N$ times across different episodic contexts, it is promoted to "Learned."
*   **Heuristic B (Extraction):** LLM-driven summary of an episodic context identifies recurring preferences or facts; these are written to the "Learned" tier.
*   **Action:** Create a new entry in the Learned tier with a reference back to the source Episodic IDs.

### Learned $\rightarrow$ Core (Explicit Promotion)
*   **Trigger:** Explicit user action ("Save to Core") or high-confidence system extraction of identity/global constants.
*   **Action:** Move data to "Core" and remove from "Learned."
*   **Constraint:** Only immutable facts or global preferences are permitted in the Core tier.

## 2. Procedural Logic (The "Aging" Process)
*   **Background Worker:** A low-priority process will periodically scan Episodic data for promotion to Learned based on Heuristic A.
*   **Cleanup Policy:** Data in the "Working" tier that is not moved to "Episodic" within 24 hours of a session close is purged (unless explicitly saved).

## 3. Implementation Milestones (Backend)
1.  **Migration Scripts:** Develop SQL scripts for batch moving data between tiers while preserving FTS5 indexes.
2.  **Heuristic Engine:** Implement the frequency-based promotion logic in `ark_memory/logic.py`.
3.  **Extraction Pipeline:** Create a hook for LLM-driven "Learned" extraction during thread closure.
