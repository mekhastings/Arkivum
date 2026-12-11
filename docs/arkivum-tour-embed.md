# Embedding the Arkivum architecture tour

`arkivum-tour.html` is fully self-contained: no CDN, no webfonts, no network
requests. All snippets below use relative filenames — adjust the path to
wherever you host the file.

## 1. Full-page link

Host `arkivum-tour.html` on any static host (or serve the repo's `docs/`
directory) and link to it:

    [▶ Open the Arkivum architecture tour](arkivum-tour.html)

## 2. iframe snippet

Paste into any HTML page or wiki that permits iframes:

    <iframe src="arkivum-tour.html" style="width:100%;aspect-ratio:16/9;border:0" loading="lazy" title="Arkivum architecture tour"></iframe>

## 3. GitHub README caveat (stated honestly)

GitHub's .md rendering strips `<script>` tags and blocks iframes to external
hosts, so the interactive deck cannot run inline inside a README. Use a
badge/link to the hosted file instead (section 1), or paste the iframe snippet
into a GitHub Pages site or wiki where it is allowed.

## 4. Offline / file://

The deck works straight from disk: open it via `file://` (double-click the
file) with zero network requests. Beats, playback controls (prev / pause /
next buttons, space to pause, arrow keys to navigate), and all timings run
locally.

## 5. Timings

All motion timing lives in the `CONFIG` block at the top of the `<script>` in
`arkivum-tour.html`: `beatMs` (base gap between beats), `advanceAfterLastBeat`
(dwell before auto-advancing), per-slide / per-beat overrides in
`CONFIG.slides`, and the reading-aware pacing knobs `readingWps` (assumed
reading speed, words per second) and `minBeatMs` (floor for beats that reveal
readable text — each text-bearing beat is held for at least
`words / readingWps` seconds, never under `minBeatMs`). The content canvas
aspect is `CONFIG.aspect` (`"16/9"`; slides drop to `3/2` below 700px width).
Editing `CONFIG` is the only knob — there are no URL query parameters.