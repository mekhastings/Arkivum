# UI State Schema Mapping (Phase 2)

## Overview
This document defines the unified UI state schema for Project Arkivum. It ensures a 1:1 mapping between the backend memory tiers and the frontend visualization components (Dual List and Graph views).

## Core Data Model
Every memory object in the UI must conform to this structure:

```json
{
  "id": "uuid",
  "content": "string",
  "tier": "working | episodic | learned | core | procedural",
  "metadata": {
    "importance": 0.0-1.0,
    "frequency": integer,
    "context_id": "string",
    "timestamp": "ISO8601",
    "source_thread": "string",
    "tags": ["string"]
  },
  "vector_embedding": ["float"],
  "fts5_score": float
}
```

## Tier-Specific UI Behaviors

### 1. Working Tier (Ephemeral/Active)
- **Visual:** Highlighted with a pulsing "Live" indicator; high-contrast border.
- **Action:** Auto-archived to Episodic on thread closure or after 30 minutes of inactivity.
- **Graph View:** Connected only to the current active node; transient edges (dotted).
- **Persistence:** High volatility; cleared/archived frequently.
- **Indexing:** Excluded from FTS5 keyword recall.

### 2. Episodic Tier (Contextual/Short-term)
- **Visual:** Grouped by `context_id` with a subtle background tint matching the context theme.
- **Action:** Eligible for promotion to "Learned" via Heuristic A (Frequency $\ge$ 3).
- **Graph View:** Clustered by context proximity; solid edges within clusters.
- **Persistence:** Retained for the duration of the active context.
- **Indexing:** FTS5 keyword recall and Vector Storage integration enabled.

### 3. Learned Tier (Patterns)
- **Visual:** Distinct color/icon indicating a persistent pattern; "Learned" badge.
- **Action:** Accessible across all contexts; eligible for promotion to "Core".
- **Graph View:** High centrality in the global graph; thicker edges than Episodic.
- **Persistence:** Persists across similar contexts but not yet "core".
- **Indexing:** FTS5 keyword recall and Vector Storage integration enabled.

### 4. Core Tier (Fundamental Facts)
- **Visual:** Static, high-contrast styling; gold/diamond icon; non-interactive in standard views.
- **Action:** Read-only via standard UI; requires explicit "Admin" action to modify.
- **Graph View:** Root nodes or fixed anchors; thickest edges.
- **Persistence:** Fundamental facts and identity. Immutable unless explicitly updated by a core process.
- **Indexing:** FTS5 keyword recall enabled.

### 5. Procedural Tier (System Instructions/Skills)
- **Visual:** Distinct "System" styling; hidden by default in standard views, accessible via "Settings".
- **Action:** Read-only; defines agent behavior and capabilities.
- **Graph View:** Hidden from global graph unless specifically queried or inspected.
- **Persistence:** System instructions and skills. Immutable.
- **Indexing:** Excluded from standard search; indexed for internal system recall only.

## Component Mapping
- **Dual List View:** Filters by `tier` and sorts by `timestamp`.
- **Force Graph:** Uses `vector_embedding` for spatial positioning and `tier` for node styling.
