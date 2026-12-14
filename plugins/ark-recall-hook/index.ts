/**
 * ark-recall-hook — WP-T spike plugin (opencode V2).
 *
 * Behavior contract (oracle ruling, CLASS 1 advisory-late injection):
 * - ADVISORY ONLY. The hook never blocks, never vetoes, and NEVER mutates
 *   event.input. A lesson surfaces as a session instruction at the NEXT
 *   context build (T+1 step boundary) — the command that triggered the
 *   recall executes without it. See README "Visibility lag".
 * - Append-only injection via ctx.session.instructions.entry.put(...).
 * - Fail-open: every path is wrapped in try/catch; nothing is thrown into
 *   the host; recall degradation never breaks tool execution.
 *
 * API shapes verified against @opencode/plugin@2.5.1 type declarations:
 * - Plugin.define({ id, setup }) exists (dist/promise/plugin.d.ts).
 * - ctx.tool.hook("execute.before", ...) event carries { tool: string,
 *   sessionID, messageID, id, input: unknown, ... } (dist/promise/tool.d.ts).
 * - ctx.session.hook("context", ...) event extends SessionRequest and
 *   carries sessionID (dist/promise/session.d.ts).
 * - WP4 session-start injection uses ctx.session.hook("prompt", ...): the
 *   event is SessionPrompt { sessionID, messageID, prompt, delivery }, where
 *   prompt is PromptInput.Prompt = { text: string, ... } — the first-user-
 *   message text is directly readable (dist/promise/session.d.ts:14-20,201;
 *   @opencode/schema prompt-input.d.ts). The older candidates
 *   `chat.message` / `experimental.chat.system.transform` DO NOT exist in
 *   this API (no matches anywhere in dist/; Context has no `chat` domain),
 *   and `context` was rejected because auxiliary requests (title/compaction)
 *   share the session hook identity without a visible `kind` — the
 *   once-per-session guard could be consumed by a title build. See README.
 * - ctx.session.instructions.entry.put({ sessionID, key, value }) follows
 *   the approved design; it is Experimental API, so it is accessed
 *   defensively and a missing shape or a throwing put degrades to no-op
 *   plus one throttled "ark: recall injection unavailable (...)" log line.
 *
 * Tool-id assumption: the shell tool id is "bash" or "shell" — BOTH are
 * accepted defensively until the live probe (probe.mjs) confirms which one
 * this opencode build uses. See README "Assumptions".
 *
 * WP-D (Phase 4 auto-capture) adds a session-end transcript capture on the
 * genuine idle session hook ctx.session.hook("experimental.idle", ...):
 * SessionHooks["experimental.idle"] is typed in the installed declarations
 * (dist/promise/session.d.ts:214) and its event carries { sessionID,
 * background } (SessionIdle, session.d.ts:193-196 — "Runs when a Session
 * finishes model work and has no pending input, just before it goes idle.
 * It does not run after interruption, failure, or control-only work"). An
 * event-bus "session.idle" type also exists (@opencode/client OpenCodeEvent
 * union, dist/promise/client.d.ts:429), but the session hook is the
 * first-class surface this plugin already registers against. The capture
 * spawns `python <repo>/ark_memory/hook.py --session-end <transcript-file>`
 * fire-and-forget (detached, unref'd, hard kill timeout) — the stdlib
 * transport rule stays in Python; TS never speaks HTTP here. Kill switch:
 * ARK_SESSION_CAPTURE === "false" skips it entirely. See README
 * "Session-end capture".
 */
import { spawn } from "node:child_process";
import { existsSync, unlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { Plugin } from "@opencode/plugin";
import { matches } from "./patterns.ts";
import { recall, bootMemories, type RecallMemory } from "./recall.ts";
import { formatMemories, SESSION_START_HEADER } from "./format.ts";
import { resolveAndProvision, mergeMemories } from "./namespace.ts";
import {
  SHELL_TOOL_IDS,
  hashCommand,
  toolIdOf,
  commandOf,
  sessionIdOf,
  seenCommand,
  pickChannel,
  promptTextOf,
  claimSessionStart,
  extractKeywords,
} from "./helpers.ts";

/** Pending-map key used when an event carries no session id (channel B). */
const PENDING_KEY_NO_SESSION = "__no-session__";

/** EGM round-1 M1: the host-independent pure helpers live in helpers.ts
 *  (unit-tested there); re-exported here so consumers can import them from
 *  the plugin module itself. */
export {
  hashCommand,
  toolIdOf,
  commandOf,
  sessionIdOf,
  seenCommand,
  pickChannel,
  extractKeywords,
} from "./helpers.ts";

/** EGM N4: at most one "recall injection unavailable" line per 60s (same
 *  throttle pattern as recall.ts's degraded log). */
const INJECT_LOG_INTERVAL_MS = 60_000;
let lastInjectUnavailableLogAt = 0;
function logInjectionUnavailable(reason: string): void {
  const now = Date.now();
  if (now - lastInjectUnavailableLogAt < INJECT_LOG_INTERVAL_MS) return;
  lastInjectUnavailableLogAt = now;
  console.log(`ark: recall injection unavailable (${reason})`);
}

/** WP-D: ark_memory/hook.py resolved relative to THIS plugin file (ESM —
 *  package.json "type": "module", so import.meta.url): <repo>/plugins/
 *  ark-recall-hook -> <repo>/ark_memory/hook.py. */
const PLUGIN_DIR = dirname(fileURLToPath(import.meta.url));
const HOOK_PY_PATH = resolve(PLUGIN_DIR, "..", "..", "ark_memory", "hook.py");

/** WP-D quiet window (ms): the experimental.idle hook fires after EVERY
 *  finished turn, so captures are debounced to at most one per session per
 *  window. Override with ARK_SESSION_CAPTURE_QUIET_MS (positive integer). */
const CAPTURE_QUIET_MS = (() => {
  const raw = Number.parseInt(process.env.ARK_SESSION_CAPTURE_QUIET_MS ?? "", 10);
  return Number.isFinite(raw) && raw > 0 ? raw : 600_000;
})();
/** Last messages included in the transcript (parity with hook.py
 *  --session-turns default 20 — WP-B contract). */
const CAPTURE_MAX_MESSAGES = 20;
/** Total transcript char cap (keeps the temp file + POST body bounded). */
const CAPTURE_MAX_CHARS = 100_000;
/** ctx.session.context() read guard (ms): the host may await the idle hook,
 *  so a slow transcript read must not stall the session's idle transition. */
const CAPTURE_CONTEXT_TIMEOUT_MS = 3_000;
/** Subprocess hard-kill timeout (ms): the capture never outlives its
 *  welcome; the plugin never waits on it (detached + unref'd). */
const CAPTURE_KILL_MS = 10_000;
/** Bound for the per-session capture timestamps (oldest-inserted evicted —
 *  same pattern as claimSessionStart). */
const CAPTURE_SESSION_CAP = 256;

/** Pure transcript renderer (module scope: no plugin API, testable): last
 *  CAPTURE_MAX_MESSAGES user/assistant TEXT turns -> "## <role>\n<text>"
 *  blocks. Defensive against any message shape (unknown in, strings out);
 *  shapes verified against @opencode/client generated types:
 *  SessionMessageUser { type: "user", text: string } (types.d.ts:1815-1828)
 *  and SessionMessageAssistant { type: "assistant", content: parts }
 *  (types.d.ts:4301-4328) with text parts { type: "text", text: string }
 *  (SessionMessageAssistantText, types.d.ts:956-960). Reasoning/tool parts
 *  are deliberately skipped — prose only, keeps the digest input clean. */
export function transcriptFromMessages(messages: unknown): string {
  if (!Array.isArray(messages)) return "";
  const chunks: string[] = [];
  let chars = 0;
  for (const msg of messages.slice(-CAPTURE_MAX_MESSAGES)) {
    if (msg === null || typeof msg !== "object") continue;
    const m = msg as { type?: unknown; text?: unknown; content?: unknown };
    let text = "";
    if (m.type === "user" && typeof m.text === "string") {
      text = m.text;
    } else if (m.type === "assistant" && Array.isArray(m.content)) {
      text = (m.content as unknown[])
        .filter(
          (p): p is { text: string } =>
            p !== null &&
            typeof p === "object" &&
            (p as { type?: unknown }).type === "text" &&
            typeof (p as { text?: unknown }).text === "string",
        )
        .map((p) => p.text)
        .join("\n");
    }
    const trimmed = text.trim();
    if (trimmed === "") continue;
    const role = typeof m.type === "string" ? m.type : "message";
    const chunk = `## ${role}\n${trimmed}\n\n`;
    if (chars + chunk.length > CAPTURE_MAX_CHARS) break;
    chunks.push(chunk);
    chars += chunk.length;
  }
  return chunks.join("");
}

export default Plugin.define({
  id: "ark-recall-hook",
  async setup(ctx) {
    /** channel A dedupe: session key -> seen command hashes. Bounds both
     *  axes (EGM N1): per-session cap inside seenCommand, plus oldest-
     *  inserted session eviction beyond SESSION_CAP. */
    const seen = new Map<string, Set<string>>();
    /** channel B fallback: blocks parked when an execute.before event had no
     *  sessionID. NEVER injected cross-session (EGM N2): the context hook
     *  drops unattributable entries on drain. */
    const pending = new Map<string, string[]>();
    /** WP4 session-start guard: sessions that already spent their single
     *  session-start injection attempt (claimSessionStart bounds the set). */
    const sessionStartSeen = new Set<string>();
    let injectCounter = 0;
    const disposers: Array<() => void> = [];
    /** Project namespace for the session-start merge (undefined until
     *  resolved); provisionLogged keeps the single "ark: ..." log line per
     *  process. Fail-open: resolution failures stay quiet and may retry on a
     *  later call (the flag is only set once a namespace is actually known). */
    let projectNamespace: string | undefined;
    let provisionLogged = false;

    /** Resolve + auto-provision the project namespace (see namespace.ts).
     *  Logs at most once per process: "ark: provisioned .ark-project ..."
     *  when the anchor was written, "ark: project namespace=..." when an
     *  existing file was honored. Never throws. */
    const ensureProjectNamespace = (startDir?: string): void => {
      if (provisionLogged || projectNamespace !== undefined) return;
      try {
        const dir = startDir ?? process.cwd();
        const { namespace, provisioned } = resolveAndProvision(dir);
        if (namespace === "") return; // nothing usable yet; a later call may retry
        provisionLogged = true;
        projectNamespace = namespace;
        console.log(
          provisioned
            ? `ark: provisioned .ark-project namespace=${namespace} at ${dir}`
            : `ark: project namespace=${namespace}`,
        );
      } catch {
        // fail-open: stay quiet, never throw into the host
      }
    };

    const putInstruction = async (sessionID: string, block: string): Promise<void> => {
      // Defensive access (Experimental upstream API): a missing shape or a
      // throwing put degrades to no-op plus ONE throttled log line
      // (EGM N4 — previously silent optional chaining + empty catch).
      const entry = ctx.session?.instructions?.entry;
      const put = entry?.put;
      if (typeof put !== "function") {
        logInjectionUnavailable("instructions entry API missing");
        return;
      }
      injectCounter += 1;
      try {
        await put.call(entry, {
          sessionID,
          key: `ark-recall:${injectCounter}`,
          value: block,
        });
      } catch (err) {
        logInjectionUnavailable(err instanceof Error ? err.message : String(err));
      }
    };

    const handler = async (event: unknown): Promise<void> => {
      try {
        const toolId = toolIdOf(event);
        if (toolId === undefined || !SHELL_TOOL_IDS.has(toolId)) return;
        const command = commandOf(event);
        if (command === undefined || command.trim() === "") return;
        if (matches(command) === null) return;

        const sessionID = sessionIdOf(event);
        const sessionKey = sessionID ?? PENDING_KEY_NO_SESSION;
        if (seenCommand(seen, sessionKey, hashCommand(command))) return;

        const results = await recall(command);
        if (results.length === 0) return;
        const block = formatMemories(results);
        if (block === "") return;

        if (pickChannel(sessionID) === "pending") {
          // Channel B (fallback): no sessionID on the event — park the block
          // for the context hook. It is NEVER injected into an unrelated
          // session (EGM N2); the context hook drops it on drain.
          const blocks = pending.get(sessionKey) ?? [];
          blocks.push(block);
          pending.set(sessionKey, blocks);
          return;
        }
        // Channel A (primary): append-only instruction injection.
        await putInstruction(sessionID as string, block);
      } catch {
        // Never throw, never mutate event.input (oracle ruling, CLASS 1).
      }
    };

    const contextHandler = async (event: unknown): Promise<void> => {
      try {
        const sessionID = sessionIdOf(event);
        if (sessionID === undefined) {
          // Nothing to attribute: drop parked blocks instead of letting them
          // pile up (EGM N2 keeps them out of unrelated sessions anyway).
          if (pending.size > 0) {
            console.log(
              "ark: recall-hook dropping parked blocks (context event has no sessionID)",
            );
            pending.clear();
          }
          return;
        }
        // Drain ONLY blocks parked for THIS session. The anonymous
        // __no-session__ bucket is dropped with a log line, never injected
        // cross-session (EGM N2 — guarantees no misattribution).
        const blocks = pending.get(sessionID);
        if (blocks !== undefined && blocks.length > 0) {
          pending.delete(sessionID);
          for (const block of blocks) {
            await putInstruction(sessionID, block);
          }
        }
        if (pending.delete(PENDING_KEY_NO_SESSION)) {
          console.log(
            "ark: recall-hook dropping anonymous parked block(s) (no session attribution)",
          );
        }
      } catch {
        // Never throw.
      }
    };

    /** WP4 session-start injection: fires on every admitted user prompt
     *  (ctx.session.hook("prompt", ...)); at most ONE attempt per session —
     *  the first prompt with non-blank text — querying recall with that text
     *  (stopword-stripped via extractKeywords, parity with hook.py _keywords:
     *  the recall API uses strict BM25 AND semantics, so filler words like
     *  "can you help me" would AND-match almost nothing) against BOTH the
     *  resolved project namespace and "world" (merged, deduped, capped at 3;
     *  ARK_NAMESPACE keeps its single-namespace override semantics) and
     *  delivering a "Relevant memories:" block through the same append-only
     *  instructions channel as channel A.
     *  Targeted recall first; /api/boot importance×recency fallback only when
     *  the targeted merge is empty (shortcomings-report §4 ruling — boot
     *  ignores the task, so it NEVER replaces a non-empty targeted result).
     *  Fail-open: missing key, server error, or timeout => no injection,
     *  never a broken session. */
    const promptHandler = async (event: unknown): Promise<void> => {
      try {
        const sessionID = sessionIdOf(event);
        if (sessionID === undefined) return;
        const text = promptTextOf(event);
        // Blank/absent text: nothing to query with; do NOT consume the
        // session's one-shot (a later real prompt can still trigger).
        if (text === undefined) return;
        if (!claimSessionStart(sessionStartSeen, sessionID)) return;

        // Stopword-stripped query (parity with hook.py _keywords): the recall
        // API AND-matches every token, so filler words must go or natural
        // prompts silently recall nothing.
        const q = extractKeywords(text);

        // Namespace selection: a non-empty ARK_NAMESPACE keeps the existing
        // single-namespace override semantics (no merge); otherwise query
        // BOTH the resolved project namespace and "world".
        const override = process.env.ARK_NAMESPACE;
        let merged: RecallMemory[];
        /** Namespaces the /api/boot fallback queries when `merged` is empty
         *  (the override ns, or the merge list built below). */
        let bootNsList: string[] = [];
        if (typeof override === "string" && override !== "") {
          merged = await recall(q, undefined, override);
          bootNsList = [override];
        } else {
          // Lazy resolution fallback: workspace.ready may never have fired
          // (or the event domain may be missing); process.cwd() is normally
          // the project root.
          if (projectNamespace === undefined) ensureProjectNamespace();
          // Project FIRST so project memories rank ahead of world memories.
          const nsList = ["world"];
          if (
            typeof projectNamespace === "string" &&
            projectNamespace !== "" &&
            projectNamespace !== "world" &&
            !nsList.includes(projectNamespace)
          ) {
            nsList.unshift(projectNamespace);
          }
          const settled = await Promise.allSettled(
            nsList.map((ns) => recall(q, undefined, ns)),
          );
          const lists = settled.map((r) =>
            r.status === "fulfilled" ? r.value : [],
          );
          merged = mergeMemories(lists);
          bootNsList = nsList;
        }
        // /api/boot fallback (shortcomings §4 ruling): the strict BM25 AND
        // recall misses natural-language first prompts entirely, so when the
        // targeted merge is EMPTY, boot (importance × recency-decay, query-
        // free) fires per namespace within the SAME one-shot attempt. A
        // non-empty targeted result is never replaced.
        if (merged.length === 0) {
          const bootSettled = await Promise.allSettled(
            bootNsList.map((ns) => bootMemories(ns, 3)),
          );
          merged = mergeMemories(
            bootSettled.map((r) => (r.status === "fulfilled" ? r.value : [])),
          );
        }
        if (merged.length === 0) return;
        const block = formatMemories(merged, SESSION_START_HEADER);
        if (block === "") return;
        await putInstruction(sessionID, block);
      } catch {
        // Never throw into the host (fail-open, same as the tool handler).
      }
    };

    /** WP-D capture state: per-session last-capture timestamps (debounce). */
    const lastCaptureAt = new Map<string, number>();
    let captureMissingLogged = false;

    /** Debounce guard: true the first time a session is captured within (or
     *  after) the quiet window, false if it was captured moments ago. */
    const claimCaptureWindow = (sessionID: string): boolean => {
      const now = Date.now();
      const prev = lastCaptureAt.get(sessionID);
      if (prev !== undefined && now - prev < CAPTURE_QUIET_MS) return false;
      lastCaptureAt.set(sessionID, now);
      while (lastCaptureAt.size > CAPTURE_SESSION_CAP) {
        const oldest = lastCaptureAt.keys().next().value;
        if (oldest === undefined) break;
        lastCaptureAt.delete(oldest);
      }
      return true;
    };

    /** WP-D fire-and-forget: write the transcript to a temp file and spawn
     *  `python <repo>/ark_memory/hook.py --session-end <transcript-file>`
     *  (WP-B contract: file arg or stdin; the file arg is used so failures
     *  stay inspectable). Python executable override:
     *  ARK_SESSION_CAPTURE_PY. Detached + unref'd + hard kill after
     *  CAPTURE_KILL_MS — the host event loop never waits on the capture. */
    const fireCapture = (sessionID: string, transcript: string): void => {
      try {
        if (!existsSync(HOOK_PY_PATH)) {
          if (!captureMissingLogged) {
            captureMissingLogged = true;
            console.log(`ark: session capture disabled (${HOOK_PY_PATH} not found)`);
          }
          return;
        }
        const safeId = sessionID.replace(/[^A-Za-z0-9_-]/g, "_").slice(0, 64);
        const file = join(
          tmpdir(),
          `ark-session-capture-${safeId}-${Date.now()}.txt`,
        );
        writeFileSync(file, transcript, "utf8");
        const python = process.env.ARK_SESSION_CAPTURE_PY ?? "python";
        const child = spawn(python, [HOOK_PY_PATH, "--session-end", file], {
          stdio: "ignore",
          detached: true,
          windowsHide: true,
        });
        const cleanup = (): void => {
          try {
            unlinkSync(file);
          } catch {
            // best-effort temp cleanup
          }
        };
        const killer = setTimeout(() => {
          try {
            child.kill();
          } catch {
            // already gone
          }
        }, CAPTURE_KILL_MS);
        child.on("error", () => {
          clearTimeout(killer);
          cleanup();
        });
        child.on("exit", () => {
          clearTimeout(killer);
          cleanup();
        });
        child.unref(); // the plugin must not wait on the capture
      } catch {
        // fail-open: a capture failure is never a plugin failure
      }
    };

    /** WP-D session-end capture trigger (see module header for the d.ts
     *  evidence): registered on ctx.session.hook("experimental.idle", ...).
     *  Kill switch ARK_SESSION_CAPTURE === "false" skips entirely; the
     *  transcript comes from ctx.session.context({ sessionID }) — a real
     *  SessionDomain member (dist/promise/session.d.ts:216,
     *  Pick<SessionApi, ..., "context", ...>; client signature
     *  (input: { sessionID }) => Promise<SessionMessageInfo[]>,
     *  @opencode/client/dist/promise/client.d.ts:313) — race-guarded by
     *  CAPTURE_CONTEXT_TIMEOUT_MS so a slow read can never stall the idle
     *  transition. A failed/unavailable read degrades to a minimal marker
     *  transcript (documented limitation: session id + timestamp only —
     *  no API is fabricated). */
    const idleHandler = async (event: unknown): Promise<void> => {
      try {
        if (process.env.ARK_SESSION_CAPTURE === "false") return; // kill switch
        const sessionID = sessionIdOf(event);
        if (sessionID === undefined) return;
        if (!claimCaptureWindow(sessionID)) return; // debounce per quiet window

        let messages: unknown = null;
        try {
          const session = ctx?.session as { context?: unknown } | undefined;
          if (typeof session?.context === "function") {
            let timer: ReturnType<typeof setTimeout> | undefined;
            messages = await Promise.race([
              (
                session.context as (input: {
                  sessionID: string;
                }) => Promise<unknown>
              )({ sessionID }),
              new Promise<null>((res) => {
                timer = setTimeout(() => res(null), CAPTURE_CONTEXT_TIMEOUT_MS);
              }),
            ]);
            if (timer !== undefined) clearTimeout(timer);
          }
        } catch {
          // fail-open: fall through to the marker transcript
        }

        const body = transcriptFromMessages(messages);
        const header = `# ark session capture\n# session: ${sessionID}\n# captured: ${new Date().toISOString()}\n\n`;
        fireCapture(
          sessionID,
          body === ""
            ? `${header}(no transcript available via ctx.session.context)\n`
            : `${header}${body}`,
        );
      } catch {
        // Never throw into the host (same contract as every handler above).
      }
    };

    const register = (
      domain: unknown,
      name: string,
      hookHandler: (event: unknown) => unknown,
    ): void => {
      try {
        const hook = (
          domain as
            | { hook?: (name: string, handler: (event: unknown) => unknown) => unknown }
            | null
            | undefined
        )?.hook;
        if (typeof hook !== "function") {
          console.log(`ark: recall-hook cannot register "${name}" (no hook API)`);
          return;
        }
        const registration = hook(name, hookHandler);
        if (registration !== null && typeof registration === "object") {
          const candidate = registration as Record<string, unknown>;
          const dispose =
            candidate.dispose ?? candidate.stop ?? candidate.unsubscribe ?? candidate.off;
          if (typeof dispose === "function") {
            disposers.push(() => (dispose as () => void).call(registration));
          }
        }
      } catch (err) {
        console.log(
          `ark: recall-hook registration failed (${err instanceof Error ? err.message : String(err)})`,
        );
      }
    };

    register(ctx?.tool, "execute.before", handler);
    register(ctx?.session, "context", contextHandler);
    register(ctx?.session, "prompt", promptHandler);
    // WP-D session-end capture trigger (dist/promise/session.d.ts:214 —
    // SessionHooks["experimental.idle"]: SessionIdle { sessionID, background }).
    register(ctx?.session, "experimental.idle", idleHandler);

    // Provision the project namespace early. Verified API shape
    // (node_modules/@opencode/plugin dist/promise/event.d.ts):
    // EventDomain.subscribe(options?: SubscribeOptions) returns an
    // AsyncIterable<SelectedEvent<...>> — NOT a callback registration — and
    // SubscribeOptions filters via `types: ReadonlyArray<...>` and accepts an
    // `signal` (AbortSignal). The workspace.ready event carries
    // location.directory (AbsolutePath). If the event domain is missing or
    // misshapen, skip silently: the lazy path in promptHandler (cwd) covers
    // it. The AbortController ends the for-await loop on plugin dispose.
    const eventDomain = (
      ctx as { event?: { subscribe?: unknown } } | undefined
    )?.event;
    if (eventDomain && typeof eventDomain.subscribe === "function") {
      try {
        const controller = new AbortController();
        const stream = (
          eventDomain.subscribe as (options?: unknown) => unknown
        )({ types: ["workspace.ready"], signal: controller.signal });
        if (
          stream !== null &&
          typeof stream === "object" &&
          typeof (stream as AsyncIterable<unknown>)[Symbol.asyncIterator] ===
            "function"
        ) {
          disposers.push(() => {
            try {
              controller.abort();
            } catch {
              // best-effort cleanup
            }
          });
          void (async () => {
            try {
              for await (const evt of stream as AsyncIterable<{
                type?: unknown;
                location?: { directory?: unknown };
                properties?: { location?: { directory?: unknown } };
              }>) {
                try {
                  if (
                    evt !== null &&
                    typeof evt === "object" &&
                    evt.type !== undefined &&
                    evt.type !== "workspace.ready"
                  ) {
                    continue; // defensive: host ignored the types filter
                  }
                  const dir =
                    evt?.location?.directory ??
                    evt?.properties?.location?.directory;
                  if (typeof dir === "string" && dir !== "") {
                    ensureProjectNamespace(dir);
                  }
                } catch {
                  // never throw into the host
                }
              }
            } catch {
              // stream ended/aborted — fail-open
            }
          })();
        }
      } catch {
        // no usable event domain in this build — the lazy path covers it
      }
    }

    return () => {
      for (const dispose of disposers) {
        try {
          dispose();
        } catch {
          // best-effort cleanup
        }
      }
      seen.clear();
      pending.clear();
      sessionStartSeen.clear();
      lastCaptureAt.clear();
    };
  },
});
