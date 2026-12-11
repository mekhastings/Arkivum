# Arkivum Tour v2 — Clean Fact Sheet

Source of truth for ALL slide copy in the v2 narrative rewrite. Supersedes
`build/facts.md` (which is a stale v1-plan dump — its §4 slide list is obsolete;
its §2 table is the verified-fact base, reproduced below verbatim).

**Verified 2026-12-09 against the working tree. Do not add facts not in this table.**
Citations render as `file:line` monospace footnotes on slides.

**Machine-agnostic rule (user-mandated):** no host names, ports, OS/service
names, hardware stats, or LAN IPs in visible copy. The rows below mentioning
them are allowed as *source references only* — translate to generic framing:
- "single writer on the memory server spinning HDD" → "one memory server, one writer, many readers"
- "systemd guardrails MemoryMax/CPUQuota" → drop entirely from copy (never verified)
- port 8765 → "the API"

| Fact | Source |
|---|---|
| "One WAL. Many agents." tagline; REST/MCP/hook/UI surfaces | README.md:18-24 |
| Single writer service; many readers via API, never open the file directly | README.md:33, AGENTS.md |
| DB pragmas: WAL, synchronous=NORMAL, temp_store=MEMORY, cache_size=-8192, journal_size_limit=32MB, busy_timeout=5000 | ark_memory/db.py:9-17 |
| systemd guardrails MemoryMax=600M, CPUQuota=35% (UNVERIFIED, repo-stated — **EXCLUDE from v2 copy per machine-agnostic rule**) | README.md:65-66, deploy/ark-memory.service:17 |
| 3 layers / 5 tiers: working (TTL), episodic+learned (durable), core+procedural (durable) | README.md:51-57, models.py:7-12 |
| Write path: retain -> never_persist 422 -> scrim -> tier assign (D5) -> exact-dedup hash -> insert 200 dup / 201 -> async embed backfill | docs/record_schema.md §3 (app.py:1017-1116) |
| Tier policy D5: client may set working/episodic; core/procedural only via kind; learned promotion-only | docs/record_schema.md §1, app.py:1042-1061 |
| Recall: sanitize_fts_query does `"t1" AND "t2"`, namespace+tier+TTL filters; FTS5 BM25 rank | README.md:61, app.py:19 |
| Fusion score: (alpha*v + (1-alpha)*b) * (1 + 2*imp) * decay ** (age/30) * tier mult; min_sim 0.3 ANN floor; decay 0.95 | docs/record_schema.md:160-166 (app.py:1282-1308, 1166) |
| Hit counters recall_hits/last_recalled_at; /export only surface | docs/record_schema.md:59-69 |
| Nightly promotion: digest kind, recall_hits>=1, in TTL -> working->episodic | README.md:99-100, scripts/nightly_promotion.py |
| Exact dedupe: sha256 over scrirmed content, NFC+casefold+whitespace, per-namespace among live rows | docs/record_schema.md:43, app.py:1067-1090 |
| Dedup thresholds: cosine >= 0.97 same-ns = dup; 0.85-0.97 + >=40 chars + zero shared tokens = contradiction; advisory only | docs/record_schema.md:112-119 (app.py:77,84-85) |
| Merge sets superseded_by -> canonical; old row hidden from every read path | docs/record_schema.md:44, app.py:1421-1476 |
| Tombstone: DELETE stamps deleted_at, nothing purged; hidden from reads; restore 90 days; nightly GC hard-deletes after | docs/record_schema.md:169-176, tombstone_gc.py:21-22 |
| Client spool: ~/.ark/spool.jsonl, cap 500, merge-on-rewrite; 422 never spooled; flush in batches of 100; corrupt lines dropped | docs/record_schema.md:200-224 (hook.py) |
| Hook cap 10x280: <=10 memories, <=280 chars each; low-importance/noise/dup/short rows filtered | docs/record_schema.md:225-233 |
| Scrim redaction: 6 pinned patterns (PEM_KEY, AWS_ACCESS_KEY, GITHUB_TOKEN, API_KEY, BEARER_TOKEN, HEX_SECRET); [REDACTED:TYPE]; runs BEFORE hashing; never reject (D3 poison-loop) | ark_memory/redaction.py:1-56 |
| API key gate on every /api/* endpoint (Bearer / X-API-Key) | app.py:898-902 |
| Graph: /api/graph/ego, hops<=3, WITH RECURSIVE BFS, windowed 80-150 nodes, never full dump | README.md:63, app.py:209 |
| Harness label: client-declared provenance, honest label not device assurance | docs/record_schema.md:33,187-190 |
| Tests 191+1xfail, coverage 89% (UNVERIFIED badge — repo-stated only; **EXCLUDE from v2 copy**) | README.md:8-9 |

**Narrative devices that are NOT facts (allowed as fiction, must not imply API):**
Ava, Agent A/B/C, the week timeline (Tue-Fri), "shared notebook" metaphor,
the recurring amber memory card. Any claim about system behavior must trace to
the table above.