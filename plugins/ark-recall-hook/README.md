# ark-recall-hook (WP-T spike + WP4 session-start injection)

opencode V2 plugin with two injection behaviors, both **advisory** and
**fail-open**:

1. **Session-start injection (WP4)** — when a session's first user prompt is
   admitted, recall runs against that prompt's text and a `Relevant memories:`
   block is injected into the session context automatically ("the agent must
   get memory automatically"). See [Session-start injection (WP4)](#session-start-injection-wp4).
2. **Dangerous-command advisory (WP-T)** — lessons surface when the agent is
   about to run a dangerous-class shell command (`git push --force`, `rm -rf`,
   `ssh`, mutating `curl`, `Remove-Item -Recurse -Force`, `deploy`, ...).
3. **Session-end capture (WP-D)** — when a session goes idle after finishing
   work, the recent transcript is handed to `hook.py --session-end` as a
   fire-and-forget subprocess so the server can extract durable claims.
   See [Session-end capture (WP-D)](#session-end-capture-wp-d). This is a
   capture path, not an injection: nothing lands in the session context.

> **Oracle ruling (accepted spike outcome — CLASS 1 advisory-late injection):**
> the lesson is **advisory**, injected at the **T+1 step boundary**. It is
> **not** pre-execution: the command that triggered the recall has already
> been admitted and executes without seeing the lesson. The hook is
> **append-only** — it never vetoes, never blocks, and NEVER mutates
> `event.input`.

## Files

| File | Role |
|---|---|
| `package.json` | Plugin manifest. Sole dep: `@opencode/plugin` (`"latest"` — resolved to 2.5.1 at build time; the `latest` tag is not pinned, so version resolution is uncertain across installs). |
| `index.ts` | The plugin: `Plugin.define({ id: "ark-recall-hook", setup })`, registers `ctx.tool.hook("execute.before", ...)`, channel-B `ctx.session.hook("context", ...)`, WP4 `ctx.session.hook("prompt", ...)` (session-start injection), and WP-D `ctx.session.hook("experimental.idle", ...)` (session-end capture). Re-exports the pure helpers below. |
| `helpers.ts` | Pure host-independent helpers (event-shape readers, djb2 hash, dedupe/session-cap map, channel picker, WP4 `promptTextOf`/`claimSessionStart`) — unit-tested directly; `index.ts` needs a live host, so the testable logic lives here. |
| `patterns.ts` | Pure command-class regex rules (`matches(cmd) -> {id} \| null`). |
| `recall.ts` | Pure fail-open client for `GET /api/recall` (500 ms timeout, no retry, degraded-log throttle; optional `namespace` argument — WP4). |
| `namespace.ts` | Pure-ish project-namespace resolution: `slugify`/`parseRepoName`/`readOriginUrl` (git config, dir or worktree), `deriveNamespace` (origin url → manifests → folder basename), `findProjectDir` (bounded upward walk for `.ark-project`/`.git`), `resolveAndProvision` (auto-writes the `.ark-project` anchor), `mergeMemories` (dedupe + cap 3). No plugin API; unit-tested directly. |
| `format.ts` | Pure renderer: header + up to 3 `- [<tier>] <namespace>: <content>` lines, ~600-char cap. Two headers: the command-class advisory header (default) and `SESSION_START_HEADER` (`"Relevant memories:"`, WP4). |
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

## Session-start injection (WP4)

When a session's first user prompt is admitted, the plugin fetches recall for
that prompt's text and injects a `Relevant memories:` block into the session
context — the agent gets shared memory automatically, with no user action.

### Chosen hook: `ctx.session.hook("prompt", ...)` — and why

The installed `@opencode/plugin@2.5.1` typings were the source of truth:

- The older candidates **do not exist** in this API: `chat.message` and
  `experimental.chat.system.transform` have zero matches anywhere in
  `dist/`, and the plugin `Context` (`dist/promise/plugin.d.ts:27-64`) has no
  `chat` domain — only `session`, `tool`, `event`, etc.
- `SessionHooks` (`dist/promise/session.d.ts:197-215`) offers
  `fork | prompt | context | compaction | generate | title | ...`. Of these,
  **`prompt` is the only hook that both fires when a user message is admitted
  and carries the user's text**: `SessionPrompt` (`session.d.ts:14-20`) is
  `{ sessionID, messageID, prompt: DeepMutable<PromptInput.Prompt>, delivery }`,
  and `PromptInput.Prompt` (`@opencode/schema` `prompt-input.d.ts:46-47`) is
  `{ text: Schema.String, files?, agents?, skills? }`.
- `context` was **rejected** despite already being registered (channel B):
  auxiliary requests (title generation, compaction, generate) "share the
  Session's hook identity" (`session.d.ts:62-65`) and `SessionContext` carries
  no `kind` field (`SessionRequestKind` appears only on the
  model.resolve/http/ws events) — a once-per-session guard could be consumed
  by a title-build context event before the agent loop ever sees the memory.
  It also buries the user text inside provider-metadata-wrapped `messages`.

### Delivery, dedupe, query

- **Delivery** reuses the proven append-only channel
  `ctx.session.instructions.entry.put(...)` (same `putInstruction` as channel
  A — defensive, throttled "injection unavailable" log, never mutates event
  input, CLASS 1 ruling intact). The block lands in the next context build —
  the model request for the admitted prompt when the host awaits the hook
  callback (`ModelHooks` returns `Promise<Registration>`, so awaiting is
  supported), worst case the following step.
- **Query** = the first user prompt's text, trimmed and capped at 200 chars
  (`promptTextOf`, `helpers.ts`), with stopwords stripped (`extractKeywords`,
  parity with `hook.py` `_keywords`) because recall uses strict BM25 AND
  semantics. Because the `prompt` hook sees the user
  text directly, no namespace-only fallback is needed. A blank first prompt
  does not consume the session's one-shot.
- **Dedupe** = at most **one attempt per session** (`claimSessionStart`,
  bounded set, oldest evicted at 256). A failed/empty recall is not retried
  within the session — same no-retry-storm philosophy as the command dedupe.
- **Namespace** = the session-start recall queries BOTH the resolved **project
  namespace** (e.g. `project:arkivum`) and `world` — run in parallel, merged,
  deduped (by `id`, else content), capped at 3, **project first** so project
  memories rank ahead. The project namespace is resolved from the git origin
  url, else a manifest name (`package.json`/`pyproject.toml`/`Cargo.toml`/
  `go.mod`), else the project-folder name (`namespace.ts`), and the
  `.ark-project` anchor file is **auto-provisioned** (zero manual config) on
  `workspace.ready` — or lazily from the process CWD on the first prompt if
  that event never fires. A non-empty **`ARK_NAMESPACE`** env override keeps
  the old single-namespace semantics (no merge, no provisioning). The
  dangerous-command path sends no namespace (server-wide search, unchanged).
- **Boot fallback** = when the targeted recall merges EMPTY, the plugin falls
  back to `/api/boot` (importance × recency-decay, query-free) per namespace
  within the same one-shot attempt; boot never replaces a non-empty targeted
  result (shortcomings-report §4 ruling — boot ignores the task).
- **Fail-open** = identical to the WP-T path: missing `ARK_API_KEY` logs once
  and stays inert; server error / 401 / 500 ms timeout => no injection, at
  most one throttled `ark: recall degraded (...)` line, never a broken
  session. Everything is wrapped in try/catch and nothing is thrown into the
  host.

## Session-end capture (WP-D)

When a session finishes model work and goes idle, the plugin hands the recent
transcript to the Python side so durable claims can be captured
automatically ("memory fills without agent discipline"). This path is a
**capture**, not an injection — nothing is added to the session context.

### Trigger: `ctx.session.hook("experimental.idle", ...)` — d.ts evidence

The remediation plan (docs/remediation-plan-phases-1-5.md:136) says "on
`session.idle` (verify event name against plugin API during implementation)".
There is **no plain `session.idle` session hook** in the installed API, but a
genuine idle trigger exists on two surfaces:

- **Chosen: the `experimental.idle` session hook.** `SessionHooks` includes
  `"experimental.idle": SessionIdle`
  (`node_modules/@opencode/plugin/dist/promise/session.d.ts:214`), and
  `SessionIdle` is `{ sessionID, background }` (`session.d.ts:193-196`).
  Its doc comment is exactly the wanted semantics: *"Runs when a Session
  finishes model work and has no pending input, just before it goes idle. It
  does not run after interruption, failure, or control-only work"*
  (`session.d.ts:181-186`). It is a first-class hook surface this plugin
  already registers against, and `background` describes work still running.
- **Not used: the event bus.** `OpenCodeEvent` does include a
  `type: "session.idle"` member (`@opencode/client/dist/promise/client.d.ts:429`;
  event schema `@opencode/schema/dist/session-status-event.d.ts:126`),
  subscribable via `ctx.event.subscribe({ types: [...] })`
  (`dist/promise/event.d.ts:4-5`). Kept as a documented alternative; the
  session hook was preferred because it is the plugin's existing
  registration surface.

Known coverage gap (upstream semantics): the hook does NOT fire after
interruption or failure, so interrupted sessions are not auto-captured.

### Transcript source

`ctx.session.context({ sessionID })` — a real `SessionDomain` member
(`dist/promise/session.d.ts:216`, `Pick<SessionApi, ..., "context", ...>`);
the client signature is `(input: { sessionID }) => Promise<SessionMessageInfo[]>`
(`@opencode/client/dist/promise/client.d.ts:313`). The renderer takes the
**last 20** user/assistant messages (parity with `hook.py --session-turns`
default) and only their **text** parts (`SessionMessageUser.text`,
types.d.ts:1823; assistant text parts, types.d.ts:956-960), capped at 100k
chars. The call is race-guarded by a 3 s timeout so a slow read can never
stall the session's idle transition. **Limitation:** if the read fails or the
API is missing in a build, the capture degrades to a minimal marker file
(session id + timestamp) — no APIs are fabricated, and the server can decide
what to do with a marker.

### Subprocess contract (kill-switched, debounced, fire-and-forget)

- Spawns `python <repo>/ark_memory/hook.py --session-end <transcript-file>`
  (WP-B contract: file arg or stdin; the file arg is used so failures stay
  inspectable). The temp transcript file is unlinked when the child exits.
  This keeps the **stdlib transport rule**: TypeScript never speaks HTTP —
  `hook.py` owns the `POST /api/digest` transport.
- Python executable override: `ARK_SESSION_CAPTURE_PY` (default `python`).
  `hook.py` is resolved relative to this plugin file via `import.meta.url`
  (ESM — `package.json "type": "module"`).
- **Kill switch: `ARK_SESSION_CAPTURE=false`** skips capture entirely.
- **Debounce:** the idle hook fires after *every* finished turn, so captures
  are capped at **one per session per quiet window** (default 10 minutes;
  override with `ARK_SESSION_CAPTURE_QUIET_MS`, positive integer ms). The
  per-session timestamp map is bounded at 256 sessions.
- **Fail-open + non-blocking:** `detached` + `unref()` child, stdio ignored,
  hard kill after 10 s. Every path is try/catch; nothing throws into the
  host, nothing mutates `event.input`, and the host never awaits the capture
  (the transcript read is the only awaited step, timeout-guarded).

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
  stays inert — both behaviors).
- `ARK_MEMORY_URL` — optional; defaults to `http://127.0.0.1:8765` (set to your memory server's URL when remote).
- `ARK_NAMESPACE` — optional (WP4); when set and non-empty it scopes the
  **session-start** recall to that SINGLE namespace (override semantics — the
  world+project merge and `.ark-project` auto-provisioning are skipped). When
  unset (default), session-start queries `world` plus the auto-resolved/
  auto-provisioned project namespace (merged, deduped, cap 3). The
  dangerous-command advisory is unaffected (server-wide search).

### Operator steps still pending (registration is NOT done)

The plugin is deliberately **not registered** yet — it is blocked on operator
env setup. To activate:

1. Export the env vars into the opencode server environment:
   `ARK_API_KEY` (required), `ARK_MEMORY_URL` (if remote), `ARK_NAMESPACE`
   (optional).
2. Add the registration snippet to `opencode.jsonc`:
   `"plugins": [..., "./plugins/ark-recall-hook"]`.
3. Restart opencode so the plugin (and the new env) is picked up.

Do NOT edit `~/.config/opencode/opencode.jsonc` from agent sessions until the
operator has done steps 1-3.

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
fail-open paths, `namespace` resolution/provisioning/merge) and the
host-independent helpers re-exported by `index.ts`
(via `helpers.ts`: event-shape readers, dedupe/session caps, channel picker,
WP4 `promptTextOf`/`claimSessionStart`). The WP4 session-start path is tested
end-to-end minus the host glue: `promptTextOf` -> `recall` (mock server /
401 / no-key) -> `formatMemories(..., "Relevant memories:")`, plus the
namespace query-param assertions (sent when passed, absent for the
dangerous-command path). The plugin wiring itself (hook registration, live
injection) still needs a live host — see probe.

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
- No namespace/tier filtering or ranking tweaks beyond the WP4 session-start
  `namespace` param (`limit=3` everywhere; the dangerous-command path keeps
  server defaults — no namespace, no tier filter).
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
