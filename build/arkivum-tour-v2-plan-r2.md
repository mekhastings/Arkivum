# Arkivum Tour v2 — REFINED PLAN (post-EGM consolidation)

Supersedes `arkivum-tour-v2-plan.md` (draft). Refined by three EGM critics:
naive-reader (17 findings), hostile-design (19), zoom-out/minimalist (20 + MVP).
Conflicts resolved as noted inline. Fact base: `build/facts-v2.md` (clean).

## 0. Scope decision (RESOLVED — zoom-out wins over full rewrite)

The v1 deck's choreography is sound on 9 of 12 slides; the user's complaint
("moving blocks", "no narrative", "machine names") is a **copy/framing problem
plus three genuinely weak slides**. v2 is therefore a **targeted re-author,
in place**, not a rewrite:

- **Retitle + beat-tagged copy only (9):** hero, architecture, write-path,
  lifecycle, dupes, tombstone, resilience, security, graph.
- **Re-choreograph (3):** problem (new two-panel scene), recall (replace the
  fusion-formula beat — worst "moving blocks" element in the deck — with
  query→the-Tuesday-note-in-the-index continuity), summary (side-by-side
  callback to slide 2's panels).
- **Engine:** NO changes. No `.cap` subsystem, no caption hook (RESOLVED:
  zoom-out #14/#15 — captions are beat-tagged copy lines reusing existing
  `.tl`/`.b-copy`/`.c-copy` classes and existing floating notes; net DOM
  neutral-or-negative. Design #9's structural check re-worded accordingly).
- **Target file:** `docs/arkivum-tour.html` overwritten in place via
  `integrate.cjs`. **BLOCKER FIX (design #11): before any re-authoring,
  copy the QA-passed v1 to `build/arkivum-tour-v1.bak.html`.** Rollback =
  re-run integrate from v1 fragments or restore the .bak.

## 1. Narrative device (RESOLVED — zoom-out #13: drop the named cast)

No Ava, no Agent A/B/C. The deck uses:
- **Second person:** "you fixed it with your coding agent on Tuesday…"
- **Timestamps:** Tuesday 6:04 pm → Wednesday 9:02 am → Thursday → Friday.
- **One recurring object:** the amber-bordered memory card (the "Tuesday note").
- "a teammate's agent" appears unnamed on the dupes slide, motivated by one
  line on slide 3: "your whole team shares this notebook" (naive-reader #12).

Story spine per slide (titles = story beats, mechanism in subtitle/copy):

| # | id | v2 title | Change type |
|---|----|----------|-------------|
| 1 | hero | **Your agents forget everything by Monday.** | Retitle. Keep hub SVG as answer-tease; first caption: "…unless they share one notebook." (zoom-out #1, naive-reader #14) |
| 2 | problem | **Tuesday you solved it. Wednesday your agent solves it wrong — again.** | RE-CHOREOGRAPH: two-panel scene, left "Tuesday: you + agent fix the deploy", right "Wednesday: new session, same wrong turn". Fix v1's inconsistency: re-derivation, not "breaks the same way" (naive-reader #13) |
| 3 | architecture | **One notebook. One writer. Many readers.** | Retitle + delete beat 4 (guardrail chips). Add caption "one writer keeps the notebook uncorrupted; everyone else just reads" (design #4, naive-reader #17). Replace chip beat content with qualitative guardrail caption — no numbers (design #3) |
| 4 | write-path | **Tuesday 6:04 pm — "remember this."** | Retitle + recaption only (v1 already walks one record through scrim→gate→lanes). First beat opens with the *question* "why screen a note before saving it?" (naive-reader #9: problem-before-mechanism) |
| 5 | lifecycle | **Does this note deserve to stick around?** | Retitle + recaption. Copy must not contradict tier count: show 5 tiers incl. procedural, or say "simplified view" (naive-reader #1) |
| 6 | recall | **Wednesday 9:02 am — your agent is asked "how do we deploy?"** | RE-CHOREOGRAPH: kill the fusion-formula beat; instead query tokens light up → the amber Tuesday note (same class/color as slide 4) surfaces in the index → "slipped into the agent's prompt before it answers" (naive-reader #11). Spell out retrieval in plain words: "word-matching + meaning-based search" (naive-reader #2) |
| 7 | dupes | **Thursday: a teammate's agent remembers the same thing.** | Retitle + recaption. Keep the contradiction beat — caption explains similarity in plain terms: two notes' text visibly overlap as the meter fills (naive-reader #3). "merge suggestion", not "merge" — advisory (facts) |
| 8 | tombstone | **Friday: the note turns out to be wrong.** | Retitle + recaption. Add WHY-90-days caption: "long enough to catch a wrong delete, bounded so storage can't grow forever" (naive-reader #6) |
| 9 | resilience | **The laptop dies on the train home.** | Retitle + DELETE beat 5 (systemd gauges) + recaption. Fix story logic: the offline write is a *later correction* the server never received (naive-reader #8). Keep spool 500 / batch 100 as the quantitative anchor (design round-1 #6). No day needed beyond "Friday evening" anchor for timeline (naive-reader #7) |
| 10 | security | **A notebook the whole team writes in is a risk.** | Retitle + recaption. "scrim" → "redaction screen" everywhere visible, defined at first use on slide 4 (naive-reader #4). Hook caption: "the snippet agents paste into the prompt is capped at 10 × 280 chars so a flooded notebook can't drown the agent" (naive-reader #10) |
| 11 | graph | **"What else does this touch?"** | Retitle + recaption. "follows links outward from the note, up to 80 notes" replaces "ego BFS"; click-to-recenter described as UI behavior, not assumed knowledge (naive-reader #5) |
| 12 | summary | **Wednesday never had to repeat Tuesday.** | RE-CHOREOGRAPH: side-by-side callback of slide 2's two panels (right panel now shows the amber note surfacing). Close with one sentence per takeaway, no bullets |

## 2. Narration rules (verifiable forms only — design #1)

1. **Causation-over-motion** → enforceable proxy: every beat-tagged copy line
   must state a cause→effect pair; WP-G spot-checks 5 captions manually
   (naive-reader #16). Not a grep.
2. **One actor per beat** → mechanical: exactly one `[data-beat="n"]` visual
   actor per beat on re-choreographed slides; decor carries no `data-beat`.
   QA counts `[data-beat]` groups per slide.
3. **Captions** = existing prose classes, retagged with `data-beat`, replacing
   (not adding to) each slide's single paragraph (zoom-out #14).
4. **Amber-note recurrence** → one shared CSS class (`.tnote`) defined in the
   style block with a single owner contract (design #2); identical markup on
   slides 4,5,6,7,8,12; **grep-checkable**: `.tnote` present in all six
   sections (replaces "visually traceable" eyeball test, design #10).
5. **Problem-before-mechanism** → lintable proxy: slide 4's first caption is
   a question, slide 6's first caption is the agent's question (design #1).

## 3. Machine-agnostic scrub (CLOSED list — design #5)

Enforce in `integrate.cjs` as a build-fail grep, not post-hoc QA:
generic machine tokens (`8765`, LAN-IP prefix, `systemd`, `MemoryMax`, `CPUQuota`,
`HDD`, `spinning`, `tmpfs`, `ionice`, `IOWeight`, `Nice`) — in **markup text,
attributes, AND aria-labels** (zoom-out #18: aria-labels are copy for screen
readers; scrub them too). Host-specific literals (server hostname, workstation
model, wifi iface, repo dir name, disk-size stat) were removed from the repo by
the 2026-12-10 scrub; per-deployment host tokens are supplied via
`ARK_SCRUB_TOKENS` (comma-separated).
Whitelist: `file:line` citations (code evidence). `build/facts-v2.md` row
annotations mark the two EXCLUDE items (guardrails, test badge).

## 4. Work packages

- **WP-A Fact map** — map every new copy claim directly to source lines
  (NOT through v1 facts.md — zoom-out #19); flag any claim not in facts-v2.
- **WP-B Style contract** (runs FIRST, serial): `.tnote` amber-card class +
  token spec + two-panel scene CSS for problem/summary; committed to the
  engine style block; slide authors may not redefine it.
- **WP-C Slides 1-4** (slides-a.html): hero retitle, problem RE-CHOREOGRAPH,
  architecture retitle+beat-4-deletion, write-path recaption.
- **WP-D Slides 5-8** (slides-b.html): lifecycle/dupes/tombstone recaption +
  why-90-days + similarity-visual; resilience retitle+gauge-deletion.
- **WP-E Slides 9-11 + summary + embed.md** (slides-c.html): security/graph
  recaption, summary RE-CHOREOGRAPH, embed.md refreshed for new title.
- **WP-F Integration** (sole writer, owns ALL of — design #6/#7):
  - retitle parameter in `integrate.cjs` (currently hardcodes v1 title),
  - rebuild `CONFIG.slides` arrays from re-authored beats,
  - **mechanical check: per-section max `data-beat` == CONFIG array length +1**,
  - closed scrub-list grep (build-fail),
  - `.tnote` presence grep on slides 4-8,12,
  - re-copy embed.md.
- **WP-G QA gate** — v1's 10 tests unchanged + (h) scrub grep clean,
  (i) `.tnote` grep, (j) beat-count-vs-CONFIG, (k) manual legibility: one
  non-authoring reviewer answers 3 fixed questions after slide 6
  ("why does this exist? what happened Tuesday→Wednesday? what stops a
  teammate's duplicate?") — concrete protocol (design #8, zoom-out #17).

## 5. Acceptance criteria (all measurable)

1. Scrub-list grep over final file returns zero (incl. aria-labels).
2. `.tnote` class present in sections: write-path, lifecycle, recall, dupes,
   tombstone, summary (6/6).
3. Per section: distinct bN classes == CONFIG.slides[id].length + 1.
4. WP-G legibility protocol passes (3/3 questions).
5. Manual spot-check: 5 beat captions state cause→effect (human judgment,
   documented in QA report).
6. All v1 QA gate tests still pass (offline, reduced-motion, 375px, autoplay,
   iframe, nav).
7. `build/arkivum-tour-v1.bak.html` exists before WP-C starts.

## 6. Guardrails

- Disjoint files per WP (a/b/c fragments); WP-B serial before C/D/E.
- No engine changes; no new CSS subsystems beyond `.tnote` + two-panel scene.
- Diff-only edits on fragments; `integrate.cjs` edits are targeted hunks.
- Narrative fiction (characters-as-"you", timestamps, notebook metaphor) must
  never imply an API or behavior absent from facts-v2.md.