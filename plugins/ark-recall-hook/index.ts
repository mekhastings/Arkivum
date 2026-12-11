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
 */
import { Plugin } from "@opencode/plugin";
import { matches } from "./patterns.ts";
import { recall } from "./recall.ts";
import { formatMemories, SESSION_START_HEADER } from "./format.ts";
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
     *  (ARK_NAMESPACE override, default "world") and delivering a
     *  "Relevant memories:" block through the same append-only
     *  instructions channel as channel A. Fail-open: missing key, server
     *  error, or timeout => no injection, never a broken session. */
    const promptHandler = async (event: unknown): Promise<void> => {
      try {
        const sessionID = sessionIdOf(event);
        if (sessionID === undefined) return;
        const text = promptTextOf(event);
        // Blank/absent text: nothing to query with; do NOT consume the
        // session's one-shot (a later real prompt can still trigger).
        if (text === undefined) return;
        if (!claimSessionStart(sessionStartSeen, sessionID)) return;
        const results = await recall(
          text,
          undefined,
          process.env.ARK_NAMESPACE || "world",
        );
        if (results.length === 0) return;
        const block = formatMemories(results, SESSION_START_HEADER);
        if (block === "") return;
        await putInstruction(sessionID, block);
      } catch {
        // Never throw into the host (fail-open, same as the tool handler).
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
    };
  },
});
