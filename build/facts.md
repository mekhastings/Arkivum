# Plan: Arkivum Animated Architecture Tour (`docs/arkivum-tour.html`)

Date: 2026-12-09 | Mode: planner-only, Build fans out from this file.

## 1. Goal

A single, fully self-contained HTML presentation that visualizes the Arkivum
shared-memory system: architecture, data flow, memory lifecycle (including
dupes / near-dupes / contradictions), and safeguards/security. Animated with a
**beat choreography model** (elements grow/move/morph through each
explanation), dark theme for a dev audience, responsive from 375px mobile to
desktop, zero CDN/external references, editable in-file CONFIG timings, and
embeddable in wikis/HTML pages via iframe or link.

Confirmed user decisions:
- Output: `docs/arkivum-tour.html` (repo-versioned).
- GitHub caveat: ship file + embed snippets; README badge/link + iframe
  snippet; document that GitHub strips `<script>` in .md rendering.
- Timings: inline `CONFIG` block only (no URL query surface).
- Style: dark, dev-audience, techy; concise copy + `file:line` footnotes.
- Slides must animate and grow/move through their explanation (beat model).

## 2. Fact sheet (verified 2026-12-09 against working tree)

All slide copy must draw ONLY from these verified facts. Citations format
`file:line` or `file:symbol`, shown in small monospace footnotes on slides.

| Fact | Source |
|---|---|
| "One WAL. Many agents." tagline; REST :8765/api/*, MCP :8765/mcp, hook, UI :8765/ui | README.md:18-24 |
| Single writer `systemd ark-memory.service` on the memory server; many readers via REST, never open the file directly | README.md:33, AGENTS.md |
| HDD pragmas: WAL, synchronous=NORMAL, temp_store=MEMORY, cache_size=-8192, journal_size_limit=32MB, busy_timeout=5000 | ark_memory/db.py:9-17 |
| systemd guardrails: MemoryMax=600M, CPUQuota=35%, IOWeight=10, Nice=10; cron-nightly ionice -c3 | README.md:65-66, deploy/ark-memory.service:17 (UNVERIFIED: not read directly this session; repo-stated) |
| 3 layers / 5 tiers: working (TTL), episodic+learned (durable), core+procedural (durable) | README.md:51-57, models.py:7-12 |
| Write path: retain -> never_persist 422 -> scrim -> tier assign (D5) -> exact-dedup hash -> insert 200 dup / 201 -> async embed backfill | docs/record_schema.md section 3 (cites app.py:1017-1116) |
| Tier policy D5: client may set working/episodic; core/procedural only via kind; learned promotion-only | docs/record_schema.md section 1, app.py:1042-1061 |
| Recall: sanitize_fts_query does `"t1" AND "t2"`, namespace+tier+TTL filters; FTS5 BM25 rank | README.md:61, app.py:19 |
| Fusion score: (alpha*v + (1-alpha)*b) * (1 + 2*imp) * decay_rate ** (age_days/30) * tier_multiplier; min_sim floor 0.3 on ANN leg; decay default 0.95 | docs/record_schema.md:160-166 (app.py:1282-1308, app.py:1166) |
| Hit counters recall_hits/last_recalled_at (v6); batched best-effort inline UPDATE; /export only surface | docs/record_schema.md:59-69, app.py:_log_recall_hits |
| Nightly digest promotion: kind=digest, recall_hits>=1, in TTL window -> working->episodic, ttl cleared; idempotent | README.md:99-100, scripts/nightly_promotion.py |
| Exact dedupe: hash_sha256 over scrirmed content, NFC + casefold + whitespace normalization, per-namespace among live non-superseded rows | docs/record_schema.md:43, app.py:1067-1090 |
| Dedup scan thresholds: cosine >= 0.97 same-namespace = dup; 0.85 <= cosine < 0.97 with contents >= 40 chars and zero shared non-stopword BM25 tokens = contradiction; advisory only (merge_suggestions) | docs/record_schema.md:112-119 (app.py:77,84-85) |
| Merge sets memories.superseded_by -> canonical; old row hidden from every read path | docs/record_schema.md:44, app.py:1421-1476,1454-1457 |
| Tombstone: DELETE stamps deleted_at, nothing purged; hidden from reads; restore 90 days via POST /api/restore/{id}; nightly GC hard-delete after 90d | docs/record_schema.md:169-176, tombstone_gc.py:21-22 |
| Client spool: ~/.ark/spool.jsonl, _SPOOL_MAX=500, merge-on-rewrite; tri-state ok/rejected/fail; 422 never_persist permanent never spooled; flush via retain_batch chunks of _BATCH_MAX=100; batch-wide 403 drops chunk with degraded mark; corrupt lines discarded | docs/record_schema.md:200-224 (hook.py symbols) |
| Hook output cap "10x280": <= 10 memories, <= 280 chars each; filter chain: importance < 0.4 skipped, path/SHA noise stripped, dup cleaned content skipped, < 15 chars skipped | docs/record_schema.md:225-233 (hook.py:format_memories, _clean_content) |
| Scrim redaction: 6 pinned patterns (PEM_KEY, AWS_ACCESS_KEY, GITHUB_TOKEN, API_KEY sk-, BEARER_TOKEN, HEX_SECRET >= 40 hex); renders [REDACTED:TYPE]; custom patterns via ARK_REDACT_PATTERNS JSON; scrim runs BEFORE content_hash; rejection banned (D3: spool would poison-loop); paths deliberately NOT scrimmed at ingest | ark_memory/redaction.py:1-56 |
| API key gate: require_api_key checks ARK_API_KEY vs Authorization Bearer / X-API-Key on every /api/* write+read endpoint (retain, recall, boot, feedback, merge, delete, restore, admin, graph, stats) | app.py:898-902 + grep of Depends(require_api_key) |
| Graph: GET /api/graph/ego?center=&hops=2&limit=80, WITH RECURSIVE BFS, windowed 80-150 nodes, never serializes 1000+ | README.md:63, app.py:209 |
| Harness label: client-declared provenance, honest label not device assurance | docs/record_schema.md:33,187-190 |
| Tests: 191 passed + 1 xfail, coverage 89% (repo badge claim) | README.md:8-9 (UNVERIFIED: badge state not run this session; phrase as repo-stated) |

## 3. Technical design

### 3.1 Deliverable
Single file `docs/arkivum-tour.html`:
- Zero external references: no CDN, no <link>, no @import, no http(s) fetches,
  no external fonts (system font stack), all graphics inline SVG/CSS.
- Works opened from file://, hosted, or inside a sandboxed iframe (no `top`
  navigation, no window.parent writes).
- Companion: `docs/arkivum-tour-embed.md` with README badge/link snippet and
  iframe snippet + GitHub `<script>`-stripping caveat.

### 3.2 CONFIG (inline, top of <script>)
```js
const CONFIG = {
  autoplay: true,
  beatMs: 900,              // default gap between beats
  advanceAfterLastBeat: 6000, // pause before auto-advancing slide
  slides: {                 // per-slide per-beat duration overrides (ms)
    // "write-path": [700, 1200, 900, 1100, 800, 1400],
  },
};
```
No URL query parameters (user decision). Editing CONFIG is the only timing knob.

### 3.3 Beat choreography engine
- Every slide is a <section class="slide" data-slide="id"> containing
  elements tagged `data-beat="n"` and `data-anim="fly-in|grow|morph|sweep|draw|fade|stamp"`.
- Scheduler on slide entry: for beat n, add class `beat-n` (CSS transitions
  handle transform/opacity/scale/stroke-dashoffset). Beats advance on a timer
  (CONFIG.beatMs or per-slide override array). Replay from scratch on every
  re-entry. Pause on document hidden (visibilitychange).
- Auto-advance to next slide after last beat + CONFIG.advanceAfterLastBeat
  (skipped when paused/hidden or when user navigates manually — manual nav
  cancels autoplay for current dwell).
- prefers-reduced-motion: skip all beats, render final composed state, no
  movement; autoplay still advances slides.
- Manual nav: keyboard Left/Right/Space/Home/End, on-screen dots, touch swipe.
- Progress bar per slide reflecting beat position.

### 3.4 Responsiveness
- Fluid layout: clamp() typography, CSS grid/flex, SVG viewBox scaling.
- Verified at 375px (mobile), 768px (tablet), 1920px+ (desktop).
- Beat layouts must not overlap at 375px (mobile: beats stack vertically or
  simplify via media query).

### 3.5 Accessibility & polish
- Semantic headings per slide; aria-live off during beats (avoid screen-reader
  spam); footnotes are real <cite>-style text.
- Theme: dark (#0d1117-ish), accent per tier color, monospace citations.

## 4. Slide deck (12 slides, one idea each)

Each slide: animated graphic + max 3 short sentences + citation footnote.
Beat counts are targets; authors may tune within reason.

1. **hero** — "One WAL. Many agents." Hub-and-spoke: client nodes pulse into
   one core. Beats: clients appear -> links draw -> core grows -> title fades in.
   Cites README.md:18-24.
2. **problem** — Cross-tool amnesia: disconnected agent icons; memories fall
   away between them. Beats: agents appear isolated -> memory fragments drop
   and fade -> single shared hub solution teases. Cites README.md:29-33.
3. **architecture** — memory server single writer -> SQLite WAL -> many readers
   (REST/MCP/hook/UI); HDD-tuning chips animate in. Beats: server core ->
   WAL ring -> reader spokes fly in -> pragma chips stamp on. Cites
   db.py:9-17, deploy/ark-memory.service:17 (repo-stated).
4. **write-path** — retain pipeline: never_persist 422 bounce -> scrim filter
   ([REDACTED:TYPE] tokens flash) -> tier lanes sort -> dup dissolves ->
   insert lands -> embed queue pulses. 6 beats. Cites record_schema.md §3,
   redaction.py, app.py:1017-1116.
5. **lifecycle** — state machine working -> episodic -> learned; TTL clock
   evaporates one card; digest card with hit badge promotes upward;
   core/procedural anchored with lock. Beats: cards enter -> drift across
   lanes -> TTL tick -> promotion jump -> locks stamp. Cites tiering.py:9-23,
   nightly_promotion.py, record_schema.md:71-81.
6. **recall** — query tokens AND-merge over FTS5; ANN leg joins; fusion
   formula renders with live values; hit counter ticks. Beats: tokens fly ->
   AND gate -> BM25+ANN legs -> formula assembles -> score counts up. Cites
   app.py:19, app.py:1282-1308, app.py:1166.
7. **dupes** — two near-identical cards slide together; cosine meter sweeps
   to 0.97; merge into one with superseded_by thread; third card at 0.88 with
   zero shared tokens gets contradiction flag; advisory-only badge. Cites
   app.py:77,84-85, merge_suggestions schema.
8. **tombstone** — card stamped, dims behind "hidden from reads" wall; 90-day
   arc draws; restore arrow replays; GC claw sweeps at arc end. Cites
   tombstone_gc.py:21-22, app.py:1487-1594.
9. **resilience** — spool queue: 500-cap fill, tri-state retry coloring,
   batch flush of 100, degraded mark; systemd guardrail gauges. Cites
   record_schema.md:200-224, README.md:65-66.
10. **security** — scrim filter: raw secret strings enter, [REDACTED:TYPE]
    tokens exit; API-key gate on endpoints; 10x280 hook output cap;
    "scrims only, never reject (D3)". Cites redaction.py:46-56, app.py:898-902.
11. **graph** — BFS window expands hops/limit; node count clamps at 80-150;
    "never serializes 1000+" stamp. Cites app.py:209, README.md:63.
12. **summary** — recap montage of prior slide motifs; embed guide: README
    link snippet + iframe snippet + GitHub caveat. Cites embed doc.

## 5. Work packages (parallelizable; mark deps)

Build directory for fragments: `build/` (gitignored or
removed after integration; integrator owns final file).

- **WP0 — Fact sheet** (no deps)
  - Goal: persist section 2 table verbatim to `build/facts.md` for authors.
  - Files: `build/facts.md` (new).
  - Edits: copy section 2 exactly; add note "phrasings for UNVERIFIED rows".
  - Test: `build/facts.md` exists; contains all 20+ rows above.
  - Rollback: delete file.

- **WP1 — Shell + engine** (deps: WP0; parallel with WP2-4)
  - Goal: standalone `build/engine.html` proving the beat engine.
  - Files: `build/engine.html` (new).
  - Edits: HTML skeleton; CONFIG block (section 3.2); beat scheduler with
    data-beat/data-anim contract; nav (keys/dots/swipe); progress bar;
    reduced-motion path; visibilitychange pause; responsive CSS system;
    dark theme tokens. Include 3 placeholder demo slides exercising
    fly-in/grow/morph/sweep/draw.
  - Test: open file:// — autoplay cycles placeholders; beats replay on
    re-entry; reduced-motion jumps to final state; 375px layout intact.
  - Rollback: delete file.

- **WP2 — Slides 1-4** (deps: WP0; parallel with WP1/WP3/WP4)
  - Files: `build/slides-a.html` (new).
  - Edits: 4 <section> fragments per section 4 slides 1-4 with beat tags;
    inline SVG art; per-slide copy + citation footnotes; scoped <style>
    prefixed `.s-arch-` etc.
  - Test: fragments paste into engine harness (WP1 provides `build/harness.html`
    loader or manual concat); each slide completes beats and ends coherent.
  - Rollback: delete file.

- **WP3 — Slides 5-8** (deps: WP0; parallel)
  - Files: `build/slides-b.html` (new). Slides 5-8 per section 4.
  - Test/rollback: as WP2.

- **WP4 — Slides 9-12 + embed doc** (deps: WP0; parallel)
  - Files: `build/slides-c.html`, `build/embed.md` (new).
  - Edits: slides 9-12; embed.md = README badge/link snippet, iframe snippet,
    GitHub caveat, file:// usage note.
  - Test/rollback: as WP2.

- **WP5 — Integration** (deps: WP1, WP2, WP3, WP4)
  - Goal: assemble single `docs/arkivum-tour.html`.
  - Files: `docs/arkivum-tour.html` (new), `docs/arkivum-tour-embed.md` (new).
  - Edits: concatenate engine + slide fragments in order; resolve any
    duplicate element IDs; fill CONFIG.slides with real per-slide beat
    arrays; copy embed.md into docs/; remove `build/` (or leave gitignored).
  - Test: file opens; 12 slides navigate; CONFIG durations take effect
    (change one value, observe); grep for external refs returns zero
    (section 6 test 1).
  - Rollback: `git rm docs/arkivum-tour.html docs/arkivum-tour-embed.md` —
    nothing else touched.

- **WP6 — QA gate** (deps: WP5)
  - Goal: prove acceptance criteria; no code changes except trivial fixes.
  - Files: read-only on docs/arkivum-tour.html.
  - Tests (all must pass):
    1. `Select-String -Path docs/arkivum-tour.html -Pattern 'https?://|cdn\.|<link|@import|src="http'`
       -> zero hits in markup/CSS/JS attribute positions (citation text
       mentioning URLs is acceptable only if rendered as plain text; prefer
       zero hits entirely).
    2. Browser: 375px / 768px / 1920px — no overflow, no overlap, beats
       complete, final frame coherent on every slide.
    3. Keyboard nav (arrows/space/Home/End) + touch swipe + dots work.
    4. CONFIG timing override verified on one slide.
    5. prefers-reduced-motion renders final states.
    6. Fact spot-check: 5 random citations against source files.
    7. iframe embed test: `<iframe sandbox src=...>` loads and autoplays.
  - Rollback: n/a (QA only).

## 6. Constraints & guardrails

- Parallel authors touch DISJOINT files only (build/slides-a|b|c.html,
  engine.html, facts.md, embed.md). Only WP5 writes the final deliverable.
- No CDN/external anything in the final file (enforced by WP6 test 1).
- Diff-only edits for any fixups; full-file write only for new files.
- UNVERIFIED items (deploy/ark-memory.service contents, test-count badge)
  must be phrased as "repo-stated" on slides, never as observed fact.

## 7. Acceptance criteria (definition of done)

1. `docs/arkivum-tour.html` opens from file:// with zero network requests.
2. 12 slides, one idea each, beat-animated, ending in coherent final frames.
3. CONFIG block at top controls all timings (beatMs default + per-slide arrays).
4. Responsive 375px-2560px; reduced-motion supported.
5. `docs/arkivum-tour-embed.md` provides README + iframe snippets with the
   GitHub caveat.
6. Every slide carries file:line citations traceable to section 2.
