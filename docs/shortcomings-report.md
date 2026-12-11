# Arkivum System Shortcomings Report

**Date:** 2026-11-27  
**Scope:** All components — hook, recall, retain, graph, reflection, UI  
**Purpose:** Candid assessment of what doesn't work well today, why it matters, and how it degrades usefulness across a chat or agentic loop. No solutions proposed - pure diagnosis.

> **Status update (2026-12-11):** Shortcoming **#1 (no semantic search)** has since been addressed by the **opt-in local hybrid embedding** work (`ARK_EMBED_MODE=remote|auto|local`; measured recall@5 **0.983** hybrid vs **0.183** BM25-only — see README, "Optional: local hybrid embedding"). The default stays BM25-only until the open promotion blockers close, so the diagnosis below remains accurate for default deployments. All other sections were **not** re-assessed — treat this report as a point-in-time snapshot of 2026-11-27.

---

## Severity Scale

| Level | Meaning |
|-------|---------|
| **Critical** | Breaks core value proposition; system fails to deliver on its primary purpose |
| **High** | Significantly degrades reliability or trust; causes repeated wrong behavior |
| **Medium** | Noticeable friction; works but produces suboptimal results in common scenarios |
| **Low** | Edge cases or nice-to-have gaps; system functions but could be better |

---

## 1. NO SEMANTIC SEARCH (Critical)

### What it is

The `memory_vec` table exists in the schema (`db.py:44`) with an `embedding BLOB` column, but nothing populates it and nothing queries it. The `RecallParams.semantic` field is hardcoded to `False`. All recall — including the auto-injected hook — uses pure keyword BM25 matching against FTS5.

### Why it's bad

BM25 AND semantics require exact token overlap between query and stored content. If a user stores `"I prefer dark mode"` and later asks `"what color theme do I like?"`, the recall returns zero results because "color" and "theme" never appear in the stored text. The tokens don't match even though the intent is identical.

This means the system only works when the user's phrasing at query time closely mirrors their phrasing at storage time. Any paraphrase, synonym use, or different angle produces empty results despite relevant memories existing.

### Impact on agentic loops

An agent asking follow-up questions that naturally rephrase earlier context gets no memory injection. Each turn becomes disconnected from prior turns unless the agent happens to reuse exact keywords. This breaks the illusion of continuity that shared memory is supposed to provide. Over a 20-turn session, relevance degrades exponentially as agents shift vocabulary mid-task.

---

## 2. AGGRESSIVE 2-RESULT CAP (High)

### What it is

The hook's `format_memories()` function filters and caps output at **exactly 2 clean results** per namespace (`hook.py:111`). The filter chain requires importance >= 0.4, content length > 15 chars, no file paths, no SHA hashes, deduplication by content hash. A fetch of 5 candidates gets reduced to 2 or fewer.

### Why it's bad

Two results are insufficient for complex queries that legitimately need more context. If a user asks about "deployment decisions" and three equally relevant memories exist across different namespaces, only two surface — the third is silently discarded. There's no way for the agent to request more because the hook output is invisible (see #6).

The importance threshold of 0.4 also means any memory stored with `importance=0.3` (a reasonable value for casual observations) is permanently hidden from auto-recall, even if it's highly relevant to the current query.

### Impact on agentic loops

Agents receive incomplete context without knowing it's incomplete. They may make decisions based on partial information, unaware that a third relevant memory exists but was filtered out. This creates subtle inconsistency: two agents asking the same question at different times get different answers depending on which memories happened to rank in positions 1-2 vs position 3+.

---

## 3. KEYWORD MATCHING IS BRITTLE (High)

### What it is

The hook strips stopwords (`hook.py:124`) and uses remaining tokens for BM25 AND matching. If all meaningful words are stopwords or don't appear in stored content, recall returns nothing. The `sanitize_fts_query()` function further sanitizes by stripping anything not alphanumeric/underscore/hyphen, then wraps each token in quotes for exact FTS5 matching.

### Why it's bad

Short queries like `"how do I"` or `"what was that"` produce empty keyword lists after stopword removal, yielding zero results. Queries with technical terms that were misspelled at storage time won't match. Queries about concepts expressed through different vocabulary (e.g., "fast" vs "quick" vs "speed") get no hits even when semantically identical memories exist.

The AND semantics compound this: a query `"deploy FastAPI SQLite"` requires ALL three tokens to appear together in stored content. If one memory says "FastAPI deployment on SQLite" and another says "deploying FastAPI with PostgreSQL", neither matches the combined query because no single document contains all three tokens.

### Impact on agentic loops

Agents naturally vary their language across turns. A prompt like "remember how we configured the database" may not match any stored memory if none of them use those exact words. The agent gets no context injection, loses continuity, and must either re-explain or proceed blind. This is especially damaging for multi-session work where vocabulary shifts between planning, implementation, and review phases.

---

## 4. BOOT MODE INJECTS NOISE (Medium)

### What it is

At session start, `--boot` mode fetches the 10 most recent memories by `created_at` regardless of relevance (`hook.py:60-73`). These are then filtered through the same importance/length/path checks as recall, but recency-based selection means many injected items are irrelevant to the actual task.

### Why it's bad

Recent memories include file paths, setup commands, git operations, and other operational noise that the filter catches only partially. The `_clean_content()` function strips Windows paths and SHA hashes but leaves behind context like `"SETUP.md"` or `"deploy/ark-memory.service"` which still consume system prompt tokens without providing useful information.

The 10-item fetch is also wasteful — most get filtered out, meaning the hook does work (HTTP round-trip, JSON parsing) for results it then discards.

### Impact on agentic loops

Early turns in a session are polluted with irrelevant context, consuming token budget and potentially confusing the model about what's important. If the first few injected memories are file operations from a previous unrelated task, the agent may incorrectly assume those files are relevant to the current task. This creates false leads that waste agent effort.

---

## 5. BLACK BOX INJECTION (Medium)

### What it is

Opencode injects the hook output silently into the system prompt before the model sees it. The model has no visibility into:
- Whether any memories were found at all
- Why specific memories were selected over others
- How many candidates were filtered out
- Whether the recall query used keywords or the full prompt

The only signal is what appears in context — and if nothing appears, the model can't distinguish between "no relevant memories" and "hook failed."

### Why it's bad

Without feedback, the model cannot adapt its strategy. If a query returns no results, the agent doesn't know whether to rephrase, broaden the search, or accept that nothing exists. It also can't request more context from the memory system because there's no mechanism for the model to initiate a direct recall call — it must rely on the hook's automatic behavior.

### Impact on agentic loops

Agents operate with incomplete meta-knowledge about their own context. They may waste turns trying to recall information that was already searched and found absent, or they may assume missing context means the answer is unknown rather than recognizing the recall simply didn't surface relevant items due to keyword mismatch. This creates inefficient loops where agents circle back to the same questions without realizing the memory system has already been consulted.

---

## 6. NO RECALL FEEDBACK LOOP (Medium)

### What it is

The system has no mechanism for implicit or explicit feedback on recall quality. There's no way to signal "this memory was useful" or "this memory was irrelevant." Memories are stored with a static `importance` value at ingest time but never updated based on how often or effectively they're recalled.

### Why it's bad

Over time, low-value memories accumulate and compete with high-value ones for the limited 2-result slot. The system can't learn which memories agents actually find useful versus which ones were just stored and forgotten. Importance scores decay in relevance as new memories arrive, but there's no recency-weighted ranking — only importance-based filtering.

### Impact on agentic loops

As the memory database grows (hundreds of entries), recall quality degrades because stale or low-signal memories occupy the top positions by importance score alone. Agents increasingly get irrelevant results not because the search is broken, but because the ranking signal (importance) doesn't correlate with actual usefulness. This creates a slow degradation pattern that's hard to detect until the system feels "broken."

---

## 7. PROJECT NAMESPACE SCOPING IS FRAGILE (Medium)

### What it is

Project namespace detection (`hook.py:140-183`) uses heuristics: `ARK_PROJECT` env var, git remote URL parsing, directory name matching against a hardcoded exclusion list. If none match, no project-scoped recall happens. The exclusion list includes common names like `"src"`, `"repo"`, `"work"`, `"code"` — but misses many legitimate project names.

### Why it's bad

A project named `my-toolkit` in a repo called `personal-tools` won't be detected because neither the directory name nor the parsed remote slug matches. Project-scoped memories are then invisible to auto-recall even when the agent is working directly inside that project's directory.

The fallback to cwd basename also fails for nested projects or monorepos where the immediate directory isn't the actual project root.

### Impact on agentic loops

Agents working on specific projects get no project-specific context injected, forcing them to rely only on global namespaces (world, coding). This defeats the purpose of namespace scoping — the whole point of `project:slug` is to isolate context per-project, but if detection fails, isolation never activates and agents either miss relevant project memories or accidentally leak cross-project context through broader namespace searches.

---

## 8. FTS5 INDEX DEGRADES WITHOUT MAINTENANCE (Low)

### What it is

FTS5 virtual tables accumulate deleted entries in their internal structures. Without periodic `PRAGMA fts5_optimize()`, search performance degrades and index size grows beyond what's needed. The cron script (`deploy/cron-nightly.sh`) includes this optimization, but it only runs nightly — not after bulk operations or schema changes.

### Why it's bad

After deleting expired TTL memories or running migration scripts that modify many rows simultaneously, the FTS5 index becomes bloated until the next nightly run. During this window, recall queries may be slower than necessary and return slightly stale ranking data.

### Impact on agentic loops

Minimal for typical usage patterns. Only noticeable after large batch operations (bulk memory deletion, mass imports). For a single agent doing normal retain/recall cycles, the impact is negligible.

---

## 9. SINGLE-WRITER BOTTLENECK (Low)

### What it is

All writes go through one FastAPI instance on the memory server via REST API (`/api/retain`). The WAL mode handles concurrent reads well, but writes are serialized through a single process. If that service goes down or becomes unresponsive, no agent can save new memories.

### Why it's bad

There's no fallback writer, no local caching for offline scenarios, and no write queue for when the server is temporarily unavailable. Agents operating without network access to the memory server have zero memory persistence — they can read from cached context but cannot contribute back.

### Impact on agentic loops

If the server restarts during an active session (e.g., deployment), agents lose their ability to persist new learnings until the service comes back up. Any insights gained during the outage window are lost unless manually re-entered later. This is a reliability concern rather than a correctness one.

---

## 10. NO MEMORY DEDUPLICATION AT INGEST (Low)

### What it is

The `/api/retain` endpoint stores every POST as a unique entry with no duplicate detection. Similar or near-identical memories accumulate over time, consuming storage and competing for recall slots without adding information value.

### Why it's bad

If an agent calls retain twice with slightly different phrasing of the same fact ("I prefer dark mode" vs "dark mode is my preference"), both get stored separately. Over hundreds of entries, this creates noise that dilutes recall quality — two nearly-identical entries take up space that could serve distinct information.

### Impact on agentic loops

Subtle but cumulative. As the database grows, agents see more redundant results in their limited 2-result window, reducing the effective diversity of available context. This isn't immediately noticeable but degrades over weeks of continuous use as duplicate density increases.

---

## Summary Matrix

| # | Shortcoming | Severity | Affects Recall | Affects Retain | Affects Graph |
|---|-------------|----------|---------------|----------------|---------------|
| 1 | No semantic search | Critical | Yes | No | No |
| 2 | Aggressive 2-result cap | High | Yes | No | No |
| 3 | Keyword matching is brittle | High | Yes | No | No |
| 4 | Boot mode injects noise | Medium | Yes | No | No |
| 5 | Black box injection | Medium | Yes | No | No |
| 6 | No recall feedback loop | Medium | Yes | Indirectly | No |
| 7 | Project scoping fragile | Medium | Yes | No | Indirectly |
| 8 | FTS5 index degrades | Low | Occasionally | No | No |
| 9 | Single-writer bottleneck | Low | No | Yes | No |
| 10 | No dedup at ingest | Low | Gradually | Yes | No |

**Core problem:** The system's primary value proposition — providing relevant context to agents across sessions — is undermined by the fact that relevance requires exact keyword overlap, and agents naturally vary their language. Without semantic search, the memory system only works when agents happen to use identical phrasing between storage and retrieval, which is rare in natural conversation and planning workflows.
