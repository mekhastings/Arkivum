# Dependency Currency Plan — Arkivum UI (closes or dismisses 20 Dependabot alerts)

**Status:** Approved (4-round review loop complete; all findings resolved). Registry pins verified 2026-12-11: happy-dom 21.0.4 = latest, vite ^7 -> 7.3.8, vitest ^3 -> 3.2.7.
**Reframe:** dependency currency hygiene, not incident response. All 20 alerts are in the `ui/` dev dependency tree (direct + transitive; vite/vitest/happy-dom tooling and its deps) that never ships. Production artifact (`dist/ark-memory-browser.js`, runtime deps chart.js + force-graph) has ZERO alerts. vite dev server never runs in production (`ui/vite.config.js` has no server/middleware section — GHSA-9jrq-w75r-8gcw surface absent).

## Current state (verified: 18/18 file:line anchors exact)

- devDeps: vite 5.4.21 (`ui/package-lock.json`:2037), vitest 1.6.1 (:2120), happy-dom 14.12.3 (:1474); lockfileVersion 3 (:4)
- Runtime deps: chart.js ^4.4.0, force-graph ^1.44.0 — clean (`ui/package.json`:14-15)
- vite config: 17 lines, `build.lib` + inline `test:` block, no server/plugins (`ui/vite.config.js`:3-16)
- UI tests: ONE file, explicit vitest imports, no globals mode (`ui/src/ark-memory-browser.test.js`:1)
- CI: test job pytest-only — vitest NEVER runs in CI (`ci.yml`:8-22); deploy builds ui, no tests (:50-51)
- Node pin: deploy `node-version: "20"` (`ci.yml`:42)
- Lockfile committed and load-bearing for `npm ci`: root `.gitignore` ignores `node_modules/` (:26) and dist outputs (:6-7) but does NOT exclude `package-lock.json`
- `.github/dependabot.yml` does not exist

## Decisions locked (no implementer discretion)

1. **Bump:** vite `^7.0.0`, vitest `^3.0.0` (conservative — these ride the deploy path; vite 8's Node floor is unverified and the self-hosted deploy job is fragile), happy-dom `^21.0.4` (VERIFIED 2026-12-11: 21.0.4 is the npm latest; test-only surface — installed by the deploy `npm ci` but never exercised by the build; latest closes more alerts than ^18; `npm test` is the gate). vite + vitest move together. Resolved pins: vite 7.3.8, vitest 3.2.7 (VERIFIED 2026-12-11 via npm view).
2. **Node:** `ci.yml` node-version `"20"` -> `"22"` in BOTH jobs. Note: this is currency hygiene (Node 20 EOL April 2026), NOT required by the bump — vite 7 works on >=20.19. `"engines": {"node": ">=20.19.0 <21 || >=22.12.0"}` in `ui/package.json` (matches vite 7 engines; excludes EOL Node 21) is self-documenting only (npm does not enforce without engine-strict; CI pins 22).
3. **Vitest config:** KEEP inline `test:` block in `vite.config.js` (vitest 3 tolerates it; fewer files touched). Do NOT split.
4. **Lock hygiene:** `npm install` (not `npm update`) in `ui/`; commit regenerated `package-lock.json` in the same PR; verify `npm ci` passes locally from the new lock BEFORE pushing.
5. **Kill the silent fallback:** `ci.yml`:50 `npm ci --ignore-scripts || npm install` -> `npm ci --ignore-scripts` (hard-fail). Rationale: the fallback hides lockfile drift on the deploy runner; `npm ci` must be deterministic post-upgrade.
6. **CI test coverage (the one real gate added):** new step in the `test` job: `actions/setup-node@v4` (repo convention, `ci.yml`:40 — NOT v5, unverified major) with `node-version: "22"` + `cd ui && npm ci --ignore-scripts && npm test`.
7. **Residual policy:** after the bump run `npm audit` in `ui/`; record residual count + GHSA IDs in the commit message; dismiss each still-open Dependabot alert with reason "dev-only tooling; not shipped; no production exposure" + one-line comment. No overrides, ever. Note: the cross-spawn alerts (whatever numbers they carry on the alerts page) may have NO upstream patched version — dismissal with that rationale is the expected end-state for those, not a failure.
8. **Rollback:** merge a revert PR to `main`; the deploy job rebuilds `dist` + restarts automatically. If the runner is broken: manual `cd /opt/ark-memory/ui && npm ci --ignore-scripts && npm run build`. No data/state migration — pure toolchain bump.

## Phase 1 — single PR (the whole job)

**Files in scope:** `ui/package.json`, `ui/package-lock.json`, `.github/workflows/ci.yml`. Nothing else. (`vite.config.js` and the test file are expected untouched; if happy-dom 21 breaks one of the 4 APIs below, fix ONLY that.)

**Edits:**
1. `ui/package.json`: devDeps -> `"happy-dom": "^21.0.4"`, `"vite": "^7.0.0"`, `"vitest": "^3.0.0"`; add `"engines": {"node": ">=20.19.0 <21 || >=22.12.0"}`.
2. `ui/`: `npm install` -> regenerate lock -> `npm ci` locally (proves lock soundness) -> `npm run build` -> `npm test`.
3. `.github/workflows/ci.yml`:
   - test job: append ui-test step (`actions/setup-node@v4`, `node-version: "22"`, `cd ui && npm ci --ignore-scripts && npm test`).
   - deploy job: `node-version: "20"` -> `"22"`; remove `|| npm install` fallback (Decision 5).
4. Pre-push: `npm audit` in `ui/`; record residual count + GHSA IDs in the commit message.

**happy-dom 14->21 verification surface (the only test file):** `customElements.define` guarded by `customElements.get` (:7), `global.fetch = vi.fn` monkeypatch (:8), shadowRoot traversal (:20-21, :31-33), `setTimeout` flushing (:19, :30). Fallback if `global.fetch =` misbehaves: `vi.stubGlobal('fetch', ...)`. Watch: the fetch mock is never restored — if vitest 3 tightens `restoreMocks` defaults, add `afterEach(() => vi.restoreAllMocks())`.

**Compatibility gate (empirical, not peer metadata):** `npm test` green locally + CI ui-test step green. Note (VERIFIED 2026-12-11): `npm view vitest@3 peerDependencies` lists NO vite entry at all — vitest bundles vite as a direct dependency, so there is no project-level peer gate to check — the empirical gate above is the only gate.

## Tests that prove it

1. `cd ui && npm ci` from the committed lock -> exit 0 (lock sound for the deploy runner).
2. `cd ui && npm run build` -> `dist/ark-memory-browser.js` emitted.
3. `cd ui && npm test` -> green (vitest 3 + happy-dom 21, the 4-API surface above).
4. PR run: new ui-test step green on `ubuntu-latest`.
5. Merge to `main`: deploy job green — `npm ci` hard-fail passes, build on Node 22, service restarts, `/healthz` 200 (existing gates unchanged).
6. `cd ui && npm audit --audit-level=high; echo $?` -> record output in commit message; dismiss residuals per Decision 7; Dependabot alerts recompute async (check next day, not same-hour).

## Explicitly out of scope

- Runtime deps (chart.js, force-graph): zero alerts, untouched.
- Python deps: no Dependabot alerts; `pip-audit` is a separate future exercise.
- dependabot.yml, audit CI gates, overrides: CUT by review (PR spam for solo maintainer; gates break deploys on non-exploitable transitive CVEs).
- Server/CI infrastructure: unchanged apart from the two ci.yml edits above.
