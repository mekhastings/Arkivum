# ark-recall-hook (WP-T spike)

opencode V2 plugin that injects **advisory lessons from the Arkivum shared
memory** into a session when the agent is about to run a dangerous-class
shell command (`git push --force`, `rm -rf`, `ssh`, mutating `curl`,
`Remove-Item -Recurse -Force`, `deploy`, ...).

> **Oracle ruling (accepted spike outcome — CLASS 1 advisory-late injection):**
> the lesson is **advisory**, injected at the **T+1 step boundary**. It is
> **not** pre-execution: the command that triggered the recall has already
> been admitted and executes without seeing the lesson. The hook is
> **append-only** — it never vetoes, never blocks, and NEVER mutates
> `event.input`.

## Files

| File | Role |
|---|---|
| `package.json` | Plugin manifest. Sole dep: `@opencode/plugin` (`"latest"` — resolved to 2.5.0 at build time; the `latest` tag is not pinned, so version resolution is uncertain across installs). |
| `index.ts` | The plugin: `Plugin.define({ id: "ark-recall-hook", setup })`, registers `ctx.tool.hook("execute.before", ...)` + channel-B `ctx.session.hook("context", ...)`. Re-exports the pure helpers below. |
| `helpers.ts` | Pure host-independent helpers (event-shape readers, djb2 hash, dedupe/session-cap map, channel picker) — unit-tested directly; `index.ts` needs a live host, so the testable logic lives here. |
| `patterns.ts` | Pure command-class regex rules (`matches(cmd) -> {id} \| null`). |
| `recall.ts` | Pure fail-open client for `GET /api/recall` (500 ms timeout, no retry, degraded-log throttle). |
| `format.ts` | Pure renderer: header + up to 3 `- [<tier>] <namespace>: <content>` lines, ~600-char cap. |
| `mock-server.mjs` | Stand-in Arkivum server for demos/tests (port 8781, `PORT` override). |
| `probe.mjs` | Step-1 probe: log-only `execute.before` hook that dumps the live event shape (also serves as the design's "probe-plugin.mjs"). |
| `tests.mjs` | `node:test` suite for the pure modules. |

## Visibility lag (read this first)

The hook fires at `execute.before`, but the injection target is
`ctx.session.instructions.entry.put(...)`, which lands in the **next context
build**. Therefore:

- **T+0** — agent issues `git push --force ...`; the hook fires, recall runs,
  the lesson is queued as a session instruction. The command executes.
- **T+1** — the next model call's context includes the lesson; the agent may
  course-correct for *subsequent* steps.

This is the CLASS 1 ruling: *lesson injected at T+1 step boundary — advisory,
not pre-execution*. Any expectation of pre-execution interception would be a
different (veto-like) class and is out of scope for this spike.

## Assumptions (probe-confirm before trusting production behavior)

Verified against `@opencode/plugin@2.5.0` type declarations at build time:

- `Plugin.define({ id, setup })` exists and `setup` may return a cleanup.
- `ctx.tool.hook("execute.before", ...)` event carries `{ tool: string,
  sessionID, messageID, id, input: unknown, codemode, agent, info? }`.
- `ctx.session.hook("context", ...)` event extends `SessionRequest` and
  carries `sessionID`.
- Arkivum `/api/recall` returns `{ results: [...], low_confidence }` and
  `require_api_key` accepts `X-API-Key` (or `Authorization`) —
  `ark_memory/app.py`.

Assumed / probe-required (documented risk, defensive code in place):

- **Tool id**: the shell tool may be `"bash"` or `"shell"` — BOTH ids are
  accepted until `probe.mjs` confirms which one this build uses.
- **`event.input`** is `unknown`; the handler only acts when it narrows to
  `{ command: string }`.
- **`sessionID` presence** on the execute.before event is undocumented-risk:
  channel A (direct `instructions.entry.put`) is used when present; when
  absent, channel B parks the block in the anonymous `__no-session__`
  pending bucket. The `context` hook **never** drains that bucket into an
  unrelated session — unattributable parked blocks are dropped with one log
  line on the next drain (EGM N2: no cross-session misattribution), so until
  the probe confirms `sessionID` presence, channel B is effectively log-only.
- **`ctx.session.instructions.entry.put({ sessionID, key, value })`** follows
  the approved design; the API is marked Experimental upstream, so it is
  accessed defensively: a missing shape or a throwing `put` degrades to a
  no-op plus ONE throttled `ark: recall injection unavailable (...)` log
  line (at most one per 60s — EGM N4).

## Probe instructions (manual — needs a live opencode)

1. In `opencode.jsonc`, temporarily point the `plugins` array at the probe:
   `"plugins": ["./plugins/ark-recall-hook/probe.mjs"]` (do NOT commit).
2. Restart the opencode server, open a session, ask the agent to run any
   shell command (e.g. `ls`).
3. Watch the server log for `[ark-probe]` lines: tool id, `Object.keys(input)`,
   `sessionID`/`messageID` presence. Record findings, restore the config.

Headless partial check (does NOT replace the live probe — fake ctx/event only):

```sh
node plugins/ark-recall-hook/probe.mjs --selftest
```

## Install (documented only — this spike does NOT edit your config)

Add to `opencode.jsonc` (`mcp`-style nesting per V2; plugins live at top
level in your config — adjust to your existing shape):

```jsonc
"plugins": ["./plugins/ark-recall-hook"]
```

Then install the dependency if the host does not auto-resolve it:

```sh
cd plugins/ark-recall-hook && npm install
```

### Required environment

- **`ARK_API_KEY`** — REQUIRED for production use. It is **not currently in
  the machine environment**; the operator must add it to the opencode server
  env before the hook can recall anything (without it the hook logs once and
  stays inert).
- `ARK_MEMORY_URL` — optional; defaults to `http://127.0.0.1:8765` (set to your memory server's URL when remote).

## Mock demo (no Arkivum server needed)

```sh
# terminal 1 — stand-in memory server on :8781 (PORT overrides)
node plugins/ark-recall-hook/mock-server.mjs

# terminal 2 — tiny recall smoke (expects the fixed LESSON JSON back)
curl "http://127.0.0.1:8781/api/recall?q=git%20push&limit=3"
```

For the full plugin demo: install per above, set
`ARK_MEMORY_URL=http://127.0.0.1:8781` and any non-empty `ARK_API_KEY` in the
opencode server env, then ask the agent to run `git push --force` (or `rm -rf
/tmp/x`). Expect an `ark-recall:<n>` instruction block at the next step
boundary (T+1), containing the mock lesson. Ctrl-C in terminal 1 prints the
request count.

## Tests

```sh
node --test plugins/ark-recall-hook/tests.mjs
```

- Node >= 22.18: type-stripping is on by default; the `.ts` imports work.
- Node 22.6–22.17: use `node --experimental-strip-types --test ...`.

Covers the pure modules (`patterns`, `format`, `recall` incl. mock server,
fail-open paths) and the host-independent helpers re-exported by `index.ts`
(via `helpers.ts`: event-shape readers, dedupe/session caps, channel
picker). The plugin wiring itself (hook registration, live injection) still
needs a live host — see probe.

## Rollback

1. Remove the `"./plugins/ark-recall-hook"` line from `opencode.jsonc`.
2. Delete the `plugins/ark-recall-hook/` directory.

No other repo state is touched by the spike.

## Not-in-spike (design §7)

The design document itself is not present in this repo; the list below is
reconstructed from the task constraints and should be reconciled against §7
when the design doc is available:

- No veto/blocking of tool execution (advisory only — CLASS 1 ruling).
- No mutation or rewriting of `event.input` / the command (append-only).
- No retry/backoff: one 500 ms attempt per trigger, fail-open.
- No API-key management UI or rotation (operator sets `ARK_API_KEY`).
- No namespace/tier filtering or ranking tweaks (`limit=3`, server defaults).
- No writes to Arkivum (retain/feedback) from the hook — recall is read-only.
- No telemetry/metrics beyond the throttled degraded log line.
- No `rm -fr` (reversed-flag) matching — the design regex is `rm\s+-[rR][fF]`
  verbatim; coarse over-matching (e.g. `deploy` inside a URL) is accepted.
- No cross-restart persistence (dedupe + pending maps are session-scoped).
- No rate limiting beyond the per-session dedupe cap (64 command hashes).
- No Windows-specific handling beyond the two fs-destructive patterns.

## Known limitations

- Dedupe is checked **before** recall: a degraded/empty recall still consumes
  the command's one-shot per session (no retry storm, but a later successful
  recall for the exact same command won't re-inject).
- `djb2` hashing for dedupe can collide (worst case: one skipped re-injection).
- No coverage for `wget` / `Invoke-RestMethod` (or other fetch-style commands
  outside the design regex list) — documented limit; extend `patterns.ts` if
  a class must be added.
- Channel B is a fallback of last resort; prefer confirming `sessionID`
  presence via the probe.
