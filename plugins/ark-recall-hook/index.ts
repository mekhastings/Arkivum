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
 * API shapes verified against @opencode/plugin@2.5.0 type declarations:
 * - Plugin.define({ id, setup }) exists (dist/promise/plugin.d.ts).
 * - ctx.tool.hook("execute.before", ...) event carries { tool: string,
 *   sessionID, messageID, id, input: unknown, ... } (dist/promise/tool.d.ts).
 * - ctx.session.hook("context", ...) event extends SessionRequest and
 *   carries sessionID (dist/promise/session.d.ts).
 * - ctx.session.instructions.entry.put({ sessionID, key, value }) follows
 *   the approved design; it is Experimental API, so it is accessed
 *   defensively (optional chaining) and a missing shape degrades to no-op.
 *
 * Tool-id assumption: the shell tool id is "bash" or "shell" — BOTH are
 * accepted defensively until the live probe (probe.mjs) confirms which one
 * this opencode build uses. See README "Assumptions".
 */
import { Plugin } from "@opencode/plugin";
import { matches } from "./patterns.ts";
import { recall } from "./recall.ts";
import { formatMemories } from "./format.ts";

/** Tool ids accepted as "the shell tool" (probe-confirm; both accepted). */
const SHELL_TOOL_IDS: ReadonlySet<string> = new Set(["bash", "shell"]);
/** Per-session dedupe cap; oldest entry evicted when full. */
const DEDUPE_CAP = 64;
/** Pending-map key used when an event carries no session id (channel B). */
const PENDING_KEY_NO_SESSION = "__no-session__";

/** djb2 — dedupe only; collisions are acceptable (worst case: one skipped
 *  re-injection of the same command class). */
function hashCommand(command: string): string {
  let h = 5381;
  for (let i = 0; i < command.length; i++) {
    h = ((h << 5) + h + command.charCodeAt(i)) | 0;
  }
  return (h >>> 0).toString(36);
}

function toolIdOf(event: unknown): string | undefined {
  const e = event as
    | { tool?: unknown; toolID?: unknown; toolId?: unknown; name?: unknown }
    | null;
  if (!e) return undefined;
  for (const candidate of [e.tool, e.toolID, e.toolId, e.name]) {
    if (typeof candidate === "string" && candidate !== "") return candidate;
  }
  return undefined;
}

function commandOf(event: unknown): string | undefined {
  const input = (event as { input?: unknown } | null)?.input;
  if (typeof input !== "object" || input === null) return undefined;
  const command = (input as { command?: unknown }).command;
  return typeof command === "string" ? command : undefined;
}

function sessionIdOf(event: unknown): string | undefined {
  const e = event as { sessionID?: unknown; session?: { id?: unknown } } | null;
  if (!e) return undefined;
  if (typeof e.sessionID === "string" && e.sessionID !== "") return e.sessionID;
  if (typeof e.session?.id === "string" && e.session.id !== "") return e.session.id;
  return undefined;
}

export default Plugin.define({
  id: "ark-recall-hook",
  async setup(ctx) {
    /** channel A dedupe: session key -> seen command hashes (capped). */
    const seen = new Map<string, Set<string>>();
    /** channel B fallback: session key -> pending blocks, drained by the
     *  context hook when the execute.before event had no sessionID. */
    const pending = new Map<string, string[]>();
    let injectCounter = 0;
    const disposers: Array<() => void> = [];

    /** Returns true when the command was already seen for this session. */
    const alreadySeen = (sessionKey: string, hash: string): boolean => {
      let hashes = seen.get(sessionKey);
      if (!hashes) {
        hashes = new Set<string>();
        seen.set(sessionKey, hashes);
      }
      if (hashes.has(hash)) return true;
      if (hashes.size >= DEDUPE_CAP) {
        const oldest = hashes.values().next().value;
        if (oldest !== undefined) hashes.delete(oldest);
      }
      hashes.add(hash);
      return false;
    };

    const putInstruction = async (sessionID: string, block: string): Promise<void> => {
      injectCounter += 1;
      await ctx.session?.instructions?.entry?.put?.({
        sessionID,
        key: `ark-recall:${injectCounter}`,
        value: block,
      });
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
        if (alreadySeen(sessionKey, hashCommand(command))) return;

        const results = await recall(command);
        if (results.length === 0) return;
        const block = formatMemories(results);
        if (block === "") return;

        if (sessionID === undefined) {
          // Channel B (fallback): no sessionID on the event — hold the block
          // for the context hook instead of dropping it.
          const blocks = pending.get(sessionKey) ?? [];
          blocks.push(block);
          pending.set(sessionKey, blocks);
          return;
        }
        // Channel A (primary): append-only instruction injection.
        await putInstruction(sessionID, block);
      } catch {
        // Never throw, never mutate event.input (oracle ruling, CLASS 1).
      }
    };

    const contextHandler = async (event: unknown): Promise<void> => {
      try {
        const sessionID = sessionIdOf(event);
        const keys =
          sessionID === undefined
            ? [...pending.keys()]
            : [sessionID, PENDING_KEY_NO_SESSION];
        for (const key of keys) {
          const blocks = pending.get(key);
          if (blocks === undefined || blocks.length === 0) continue;
          pending.delete(key);
          if (sessionID === undefined) {
            console.log(
              "ark: recall-hook dropping pending blocks (context event has no sessionID)",
            );
            continue;
          }
          for (const block of blocks) {
            await putInstruction(sessionID, block);
          }
        }
      } catch {
        // Never throw.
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
    };
  },
});
