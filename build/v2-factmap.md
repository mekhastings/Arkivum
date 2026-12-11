# WP-A Fact Map — v2 deck narrative claims vs source

Verified 2026-12-09 against the working tree. **Note:** facts-v2.md/README.md
line citations for `app.py` have drifted; rows below cite current lines.
(`sanitize_fts_query` now app.py:30; graph_ego now app.py:1626; README
single-writer prose at README.md:37; promotion note README.md:104.)

| Slide | Claim (short) | Class | Source / correction |
|---|---|---|---|
| 1 | "Your agents forget everything by Monday" | FICTION-OK | narrative framing; implies no API |
| 1 | "…unless they share one notebook" | VERIFIED | shared memory via API: README.md:18-24,37 |
| 2 | Tue-fix / Wed-re-derivation two-panel scene | FICTION-OK | timeline fiction; "re-derivation" adds no system claim |
| 3 | "One notebook. One writer. Many readers." | VERIFIED | README.md:37; WAL single-writer db.py:9-17 |
| 3 | "one writer keeps the notebook uncorrupted" | VERIFIED | README.md:37 ("single writer"); WAL readers don't block writer, db.py:10 |
| 3 | "everyone else just reads" | **WRONG** | teammates WRITE too, via API (POST /api/retain, app.py:1119); slide 10 says "the whole team writes in". See CORRECTIONS #1 |
| 4 | First caption = question "why screen a note…?" | FICTION-OK | question form; screening exists (app.py:1032) |
| 4 | Write path walks "scrim→gate→lanes" | **WRONG** | order is gate FIRST (422 never_persist, app.py:1017-1022), THEN scrim (app.py:1028-1035), then tier lanes (app.py:1042-1061). See CORRECTIONS #2 |
| 5 | 5 tiers shown (incl. procedural) or "simplified view" | VERIFIED | models.py:7-12; README.md:55-61 |
| 5 | "a note earns episodic when recalled" | **WRONG** | only `kind='digest'` rows with recall_hits>=1 in TTL window promote working→episodic (scripts/nightly_promotion.py:6-12,56). Arbitrary notes are never recall-promoted. See CORRECTIONS #3 |
| 5 | "graduates to learned/core when it keeps paying rent" | **WRONG** | learned is promotion-only and currently unreachable (frequency pinned to 1, app.py:1037-1040); core/procedural reachable only via `kind` (app.py:1045-1057). No recall-based path to learned/core exists. See CORRECTIONS #3 |
| 6 | Query tokens light up → note surfaces in index | VERIFIED | recall FTS5 BM25 AND-query, app.py:30-44,1177-1209 |
| 6 | "slipped into the agent's prompt before it answers" | VERIFIED | hook prints filtered memories to stdout; client harness injects pre-LLM (hook.py:485-518,728-732; AGENTS.md pre-prompt). Caveat: client-invoked, not server-push — caption must not imply the server injects anything |
| 6 | "word-matching + meaning-based search" | VERIFIED | both legs: BM25 (app.py:1177-1212) + ANN/vector cosine w/ min_sim 0.3 floor (app.py:1166,1232-1268). Caveat: ANN leg is OPTIONAL — needs sqlite-vec + embedded rows; degrades to BM25-only (app.py:295-314,412-430,1219-1230). Copy must not claim meaning-search is always on |
| 7 | "a teammate's agent remembers the same thing" | FICTION-OK | unnamed-agent fiction |
| 7 | "two notes' text visibly overlap as the meter fills" | FICTION-OK | visual metaphor for similarity. Caveat: the dup meter is embedding cosine ≥0.97 (app.py:77; record_schema.md:115-117), NOT literal text overlap — literal token overlap is only the contradiction test (app.py:84-85). Keep copy as "similarity", never "the system compares word-for-word" |
| 7 | "merge suggestion, not merge — advisory" | VERIFIED | suggestions never auto-applied (app.py:75-76); only explicit POST /api/merge sets superseded_by (app.py:1421-1476); record_schema.md:112-114 |
| 8 | "restore 90 days, then nightly GC hard-deletes" | VERIFIED | tombstone_gc.py:21-22,43-47; DELETE stamps deleted_at, purges nothing (app.py:1487-1559); restore window check app.py:1582-1589 |
| 8 | WHY-90-days caption ("catch a wrong delete, bounded storage") | FICTION-OK | rationale framing; the 90-day number itself is verified above |
| 9 | Offline writes spool to ~/.ark/spool.jsonl | VERIFIED | hook.py:158-162 (_spool_path), 165-183 (_spool_append) |
| 9 | cap 500 | VERIFIED | hook.py:155 (_SPOOL_MAX=500), 176 |
| 9 | drain in batches of 100 | VERIFIED | hook.py:216 (_BATCH_MAX=100), 286-288; record_schema.md:212-213 |
| 9 | "a rejected 422 is never spooled" | VERIFIED | hook.py:204-208 ('rejected' tri-state), 412-415 (never spool); record_schema.md:209-211 |
| 9 | offline write is "a later correction the server never received" | FICTION-OK | story logic; consistent with flush-on-next-success (hook.py:409-411) |
| 10 | "six redaction patterns" | VERIFIED | redaction.py:46-56 (6 PINNED: PEM_KEY, AWS_ACCESS_KEY, GITHUB_TOKEN, API_KEY, BEARER_TOKEN, HEX_SECRET). Caveat: custom patterns can be added (redaction.py:20-25,104-108) — say "six built-in patterns", not "exactly six" |
| 10 | "redaction runs before hashing" | VERIFIED | redaction.py:28-30; scrim at app.py:1032 precedes content_hash at app.py:1073 |
| 10 | "never reject (poison-loop)" | VERIFIED | D3: rejection banned, spool would poison-loop (redaction.py:31-32; app.py:1029-1030) |
| 10 | "capped at 10 × 280 chars so a flooded notebook can't drown the agent" | VERIFIED | ≤10 memories (hook.py:506-507), ≤280 chars each (hook.py:482); record_schema.md:225-233. "Drown" clause = framing |
| 11 | "follows links outward… never a full dump" | VERIFIED | WITH RECURSIVE BFS window, LIMIT applied (app.py:1664-1692); hops clamped 1-3 (app.py:1629) |
| 11 | "up to 80 notes" | FICTION-OK | default limit=80 (app.py:1630) but caller may raise to 200; nodes are ENTITY nodes (@mentions/hashtags derived from notes, app.py:1101-1108), not notes. Safe as "up to 80 linked nodes" — see note under CORRECTIONS |
| 12 | Side-by-side callback of slide 2 panels; amber note surfacing | FICTION-OK | callback references verified mechanics (slides 2/6) only |
| 12 | "Wednesday never had to repeat Tuesday" | FICTION-OK | takeaway sentence; no new system claim |

## CORRECTIONS REQUIRED

1. **Slide 3 caption** — "everyone else just reads" contradicts the write path
   and slide 10's own framing. Replace with:
   > "One writer keeps the notebook uncorrupted; everyone else — reading and
   > writing — goes through the API, never the file."

2. **Slide 4 walkthrough order** — code checks the reject-gate BEFORE the
   redaction screen (app.py:1017-1022 gate, app.py:1028-1035 scrim). If v1's
   beats show scrim→gate, re-order to **gate → redaction screen → tier lanes**,
   or phrase beat 1 as "first: is this note allowed at all?" before the screen.

3. **Slide 5 copy** — "a note earns episodic when recalled, graduates to
   learned/core when it keeps paying rent" is fiction-adjacent but states false
   promotion behavior. Real rule: only digest-kind notes recalled inside their
   TTL promote working→episodic (nightly_promotion.py:6-12); learned/core are
   never recall-promoted. Replace with:
   > "Notes saved as task digests get a deadline. One that's recalled before
   > its deadline earns a place in episodic memory. The deeper tiers — learned,
   > core, procedural — are earned by what a note IS, not by how often it's
   > pulled."

   (If the slide shows all 5 tiers, this also satisfies naive-reader #1.)

**Non-blocking precision notes (not WRONG, but WP-C must not overstate):**
- Slide 6: meaning-based search is conditional (embeddings available); when
  unavailable the system is word-matching only — do not caption it as always-on.
- Slide 7: the similarity meter is embedding-based; never caption as literal
  word-for-word text comparison.
- Slide 11: prefer "up to 80 linked nodes" over "80 notes" (nodes = entities;
  ceiling is caller-configurable to 200).