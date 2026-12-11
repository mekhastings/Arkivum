# Arkivum Tour v2 — Scenario-Based Narrative Enhancement

## 0. Goal & constraints

The v1 deck (`docs/arkivum-tour.html`) passes QA but is organized **by feature**, and its
diagrams read as "blocks moving." v2 re-organizes the same 12 slides around **one
scenario-driven story** so a viewer decides "does this solve my problem" without needing
repo knowledge.

Hard constraints (unchanged from v1):
- Same file, same engine, same beat scheduler. This is a **content + choreography rewrite**,
  not an engine rewrite. Fragments in `build/` are re-authored; `integrate.cjs` re-runs.
- Zero external refs, offline file://, 375px→desktop, reduced-motion, CONFIG timings.
- **Machine-agnostic copy rule (NEW, user-mandated):** no host names, no ports
  (8765), no OS/service names (systemd), no hardware stats (HDD, 600M, 35%, disk sizes), no LAN
  IPs. A viewer evaluating "does this work for me" doesn't care about one person's box.
  (Host-specific literals were removed from this repo by the 2026-12-10 scrub; the closed
  token list lives in integrate.cjs, extended per deployment via ARK_SCRUB_TOKENS.)
  - Keep: `file:line` citations in footnotes (they evidence the code, not the machine).
  - Replace "One writer on the HDD" → "One writer. Many readers."
  - Architecture/hero SVG labels: generic agent names (opencode, codex, claude, muse, WSL…)
    stay — they are *roles*, not machines. "<host>:<port>" → "Memory server".

## 1. The narrative spine: "One memory's day"

A single scenario runs through every slide. Characters:

- **Ava** — a developer working with **Agent A** (Tuesday).
- **Agent B** — Ava's second agent, next morning (Wednesday). Same project, no memory.
- **Agent C** — a teammate's agent, later that week (the duplicate/contradiction foil).

The story: Ava solves a painful deploy problem with Agent A on Tuesday. On Wednesday,
Agent B would re-derive it from scratch — unless Tuesday's fix was remembered. The whole
deck is *what happens to that one memory* from birth to long-term life, and what the
system does to keep it trustworthy.

Slide titles shift from feature-labels to story beats (mechanism named in the subtitle,
not the headline):

| # | Slide id | v1 title (feature) | v2 title (story) | Beat function |
|---|----------|--------------------|------------------|---------------|
| 1 | hero | One WAL. Many agents. | **Your agents have amnesia between sessions.** | Hook: name the pain the viewer already feels |
| 2 | problem | You did work from a different agent yet you know nothing. | **Tuesday: Ava fixes the deploy. Wednesday: Agent B breaks it the same way.** | Concrete two-panel scene: Agent A solves → Agent B redoes it wrong. "You already paid for that answer once." |
| 3 | architecture | One writer on the HDD… | **So we keep one shared notebook every agent can read.** | The one-writer/many-readers idea as a *notebook*, not infra. Generic labels only. |
| 4 | write-path | The write path, gate by gate. | **Tuesday 6:04 pm — "remember this."** | Follow the memory INTO the notebook: Agent A's `POST /api/retain` passes the security screen (redaction visible on-screen), the API gate, then lands. Each gate beat shows *what it catches*, not just that it exists. |
| 5 | lifecycle | Memory lifecycle — five tiers | **Does it deserve to stick around?** | The memory ages: starts `working` (today's context), earns `episodic` when recalled, graduates to `learned`/`core` when it keeps paying rent. Tier promotion = the memory *proving usefulness*. |
| 6 | recall | Recall — hybrid retrieval | **Wednesday 9:02 am — Agent B asks "how do we deploy?"** | The payoff slide. Agent B's prompt triggers recall; the Tuesday memory surfaces in ms (FTS AND + vector leg); injected silently. Diagram: query tokens → the exact note from slide 4 lighting up in the index. |
| 7 | dupes | Near-dupes & contradictions | **Thursday: a teammate's agent remembers the same thing.** | Agent C writes a near-identical note. Cosine ≥ 0.97 → the two notes visibly **fuse** (merge suggestion), instead of the notebook filling with noise. |
| 8 | tombstone | Tombstones — delete is reversible… 90 days | **Friday: the "fix" turns out to be wrong.** | Ava deletes the memory. Diagram: tombstone card, hidden-from-reads immediately, 90-day restore window countdown, then GC hard-deletes. Trust story: deletes are recoverable *while you figure out if they were right*. |
| 9 | resilience | Offline writes spool… | **The laptop dies on the train home.** | Ava's fix, typed offline. Write fails → spools locally → drains on reconnect. "The notebook never misses a page because the wifi did." |
| 10 | security | Scrim first, gate every call, cap the hook | **A shared notebook everyone writes in is a risk.** | Why the gates from slide 4 exist: secrets scrirmed before storage (show a raw key getting masked), API key gate, hook injection cap (≤10 × 280 chars). Scrims-don't-reject rationale (poison-loop). |
| 11 | graph | Windowed ego BFS | **"What else does this touch?"** | Ava asks Agent B about *relations*, not text: BFS ego window from the deploy memory — 80-node window, click-to-recenter. Same windowed idea, story framing. |
| 12 | summary | One WAL. Many agents. | **Wednesday never had to repeat Tuesday.** | Close the loop: side-by-side of slide 2's two panels — B now opens knowing. Three-takeaway close (no bullets: one sentence each). |

## 2. Diagram narration rules (the "moving blocks" fix)

Every diagram beat must answer **what changes, and why** — enforced via:

1. **Causation over motion.** An element may only move if the move *is* the explanation.
   Examples: duplicate notes physically slide together and become one (merge); a secret
   string gets striped by `[REDACTED:AWS…]` as it passes under the screen; the query
   highlight *is* the Tuesday note from slide 4 (visual continuity: same color, same card
   shape, reused across slides 4→5→6→7→8).
2. **One actor per beat.** Each beat animates exactly one cause→effect pair. Beats that
   currently stamp 3+ unrelated chips simultaneously get re-choreographed.
3. **Caption-per-beat.** Every animated beat gets a one-line caption in the margin
   (fades in with the beat) stating the causation: "the gate redacts before storage —
   nothing sensitive ever touches disk". Captions are new DOM (`.cap` class), styled
   small/muted, timed with their beat.
4. **Recurrence as the connective tissue.** The Tuesday memory card (distinct accent,
   e.g. amber border) appears on slides 4, 5, 6, 7, 8, 12. The viewer tracks ONE object.
5. **Problem-before-mechanism ordering inside slides.** Each slide's first beat shows the
   situation/question; later beats reveal the mechanism. Never open on the mechanism.

## 3. Machine-agnostic scrub list (concrete)

From grep of current deck:
- L694/705 hero SVG: aria-label + server-hostname text → "memory server" (no port).
- L771: "One writer on the HDD" → "One writer. Many readers."
- L772/797/798: architecture aria-label + hostname/`systemd` texts → "memory server".
- L808-811: `MemoryMax 600M` / `CPUQuota 35%` chips + guardrail caption → replace beat 4
  content with the *narrative* beat: the notebook is small on purpose (guardrails exist so
  memory never competes with your agents) — no numbers.
- L1002-1006 resilience: drop the two systemd gauges + `c-note`; keep the spool/drain
  story (spool 500 / batch 100 are protocol facts, not machine facts — keep).
- Sweep: any other `8765`, LAN-IP prefixes, `HDD`, `tmpfs`, `ionice` occurrences in copy.
- `file:line` citations: KEEP (footnote-level, dev audience, evidence not machine stats).

## 4. Work packages (same pipeline as v1)

- **WP-A Narrative fact-check:** every story claim mapped to facts.md/source line; flag any
  invented detail (agents as characters are OK; invented APIs are not).
- **WP-B Engine deltas (small):** `.cap` caption style; optional beat-caption hook; nothing
  else — reuse `fly-in/grow/morph/sweep/draw/fade/stamp`.
- **WP-C/D/E Slide rewrites** (3 fragments, disjoint files, reuse v1 CSS scaffolds where
  choreography survives; re-author copy + beats per §1/§2).
- **WP-F Integration:** re-run `integrate.cjs` (fragment file names unchanged); scrub check.
- **WP-G QA:** same 10-test gate + new: (h) machine-agnostic grep returns zero hits for
  the scrub list; (i) recurrence check — Tuesday card identifiable on slides 4-8,12.

## 5. Acceptance criteria (v2 additions)

1. A first-time viewer can state, after slide 6, *why* the system exists — without reading
   any footnote. (Naive-reader test.)
2. Zero machine/host/OS/hardware tokens in visible copy (grep-enforced list above).
3. Every animated beat has a caption stating cause→effect (structural check: every
   `[data-beat]` diagram element's slide has matching `.cap` count ≥ beat count on
   diagram slides).
4. The Tuesday memory is visually traceable across ≥5 slides (one accent color/shape).
5. All v1 acceptance criteria still pass (offline, reduced motion, 375px, timings, QA gate).