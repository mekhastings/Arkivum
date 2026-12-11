// WP5 integrator: assemble docs/arkivum-tour.html from engine + slide fragments.
// Reads build/engine.html, build/slides-{a,b,c}.html; writes docs/arkivum-tour.html.
"use strict";
const fs = require("fs");
const path = require("path");
const root = path.resolve(__dirname, "..");
const read = (p) => fs.readFileSync(path.join(root, p), "utf8");

let engine = read("build/engine.html");
const fragNames = ["build/slides-a.html", "build/slides-b.html", "build/slides-c.html"];

// 1) Split each fragment into <style> block + section markup.
const styles = [];
const sections = [];
for (const f of fragNames) {
  const src = read(f);
  const m = src.match(/<style>[\s\S]*?<\/style>/);
  if (!m) throw new Error(`${f}: no <style> block found`);
  styles.push(m[0]);
  sections.push(src.replace(m[0], "").trim());
}

// 2) Replace the three demo sections in <main> with the real sections.
const startMarker = "<!-- ================= DEMO SLIDE A";
const endMarker = "</main>";
const iStart = engine.indexOf(startMarker);
const iEnd = engine.indexOf(endMarker);
if (iStart < 0 || iEnd < 0 || iStart > iEnd) throw new Error("demo section markers not found");
engine = engine.slice(0, iStart) + sections.join("\n\n") + "\n\n" + engine.slice(iEnd);

// 3) Inject fragment styles into <head> (before </head>).
engine = engine.replace("</head>", styles.join("\n") + "\n</head>");

// 4) Title + CONFIG.slides real per-beat timing arrays.
// v2 narrative title (plan r2 §1 hero). Parameterized so fragment re-authors
// never leave a stale v1 title behind (design-critic finding #6).
const DOC_TITLE = "Arkivum — One memory's day";
engine = engine.replace(
  "<title>Arkivum Beat Engine — Prototype</title>",
  `<title>${DOC_TITLE}</title>`
);
const timing = {
  hero: [900, 1200, 900, 1000],
  problem: [1100, 1300, 1200],
  architecture: [900, 1100, 1200, 1100],
  "write-path": [900, 1200, 1300, 1000, 1000, 1100],
  lifecycle: [1000, 1200, 1400, 1100, 1200],
  recall: [900, 1100, 1400, 1100],
  dupes: [1100, 1200, 1100],
  tombstone: [1000, 1300, 1000, 1200],
  resilience: [1000, 1300, 1000],
  security: [1000, 1100, 1000, 1100],
  graph: [900, 1600, 1100],
  summary: [1000, 1200],
};
const cfgBlock =
  "  slides: {\n" +
  Object.entries(timing)
    .map(([k, v]) => `    "${k}": [${v.join(", ")}],`)
    .join("\n") +
  "\n  },\n";
engine = engine.replace(/  slides: \{[\s\S]*?\},\n/, cfgBlock);

// 5) Sanity checks before writing.
const slideCount = (engine.match(/<section class="slide"/g) || []).length;
if (slideCount !== 12) throw new Error(`expected 12 slides, found ${slideCount}`);
if (/demo-[abc]/.test(engine)) throw new Error("demo slide remnants remain");
const extRefs = engine.match(/https?:\/\/|@import|<link\b/gi) || [];
if (extRefs.length) throw new Error("external references found: " + extRefs.join(", "));

// 5b) v2 build-fail gates (plan r2 §3 scrub + §5 acceptance criteria 1-3).
// Checked against the FULL assembled output (markup text, attributes, and
// aria-labels; zoom-out finding #18).
// NOTE (repo scrub 2026-12-10): the original closed list also contained
// host-specific literals (server hostname, workstation model, wifi iface,
// repo dir name, disk-size stat). Those were removed from the repo; add your
// own deployment's host tokens via ARK_SCRUB_TOKENS (comma-separated) before
// building a deck for that deployment.
const scrubTokens = [
  "8765", "192[.]168", "systemd", "MemoryMax", "CPUQuota",
  "HDD", "spinning", "tmpfs", "ionice",
  "IOWeight", "\\bNice\\b",
  ...(process.env.ARK_SCRUB_TOKENS || "").split(",").map((s) => s.trim()).filter(Boolean),
];
for (const t of scrubTokens) {
  const hits = engine.match(new RegExp(t, "g"));
  if (hits) throw new Error(`scrub failure (plan r2 §3): "${t}" found ${hits.length}x — machine-specific copy not allowed in visible output`);
}

// .tnote recurrence (criterion 2): amber "Tuesday note" must appear in 6 sections.
const tnoteSlides = new Set(["write-path", "lifecycle", "recall", "dupes", "tombstone", "summary"]);

// Beat-count-vs-CONFIG reconciliation (criterion 3 + design finding #6):
// per section, max data-beat must equal CONFIG.slides[id].length + 1.
const sectionRe = /<section class="slide" data-slide="([^"]+)"[\s\S]*?(?=<section class="slide"|<\/main>)/g;
const seenIds = new Set();
let sm;
while ((sm = sectionRe.exec(engine)) !== null) {
  const id = sm[1];
  const body = sm[0];
  seenIds.add(id);
  if (tnoteSlides.has(id) && !/\bclass="[^"]*\btnote[^"]*"/.test(body)) {
    throw new Error(`recurrence failure (plan r2 §5.2): section "${id}" lacks a .tnote amber card`);
  }
  const beatVals = [...body.matchAll(/data-beat="(\d+)"/g)].map((x) => Number(x[1]));
  const maxBeat = beatVals.length ? Math.max(...beatVals) : 0;
  const cfg = timing[id];
  if (!cfg) throw new Error(`section "${id}" has no CONFIG.slides timing entry`);
  if (maxBeat !== cfg.length + 1) {
    throw new Error(
      `beat desync (plan r2 §5.3): "${id}" max data-beat=${maxBeat}, CONFIG array length=${cfg.length} (require max == length + 1)`
    );
  }
}
const missingIds = Object.keys(timing).filter((k) => !seenIds.has(k));
if (missingIds.length) throw new Error("CONFIG.slides ids with no section: " + missingIds.join(", "));

const outDir = path.join(root, "docs");
fs.mkdirSync(outDir, { recursive: true });
fs.writeFileSync(path.join(outDir, "arkivum-tour.html"), engine, "utf8");
fs.copyFileSync(path.join(root, "build/embed.md"), path.join(outDir, "arkivum-tour-embed.md"));
console.log(`OK: docs/arkivum-tour.html written (${engine.split("\n").length} lines, ${slideCount} slides)`);
console.log("OK: docs/arkivum-tour-embed.md copied");