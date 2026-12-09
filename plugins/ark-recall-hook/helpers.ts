/**
 * helpers.ts — host-independent pure helpers for ark-recall-hook (WP-T spike).
 *
 * Pure module: no plugin API, no I/O — exercised directly by tests.mjs
 * (EGM round-1 M1). index.ts imports @opencode/plugin and needs a live host,
 * so the testable logic lives here; index.ts re-exports these names so
 * consumers can still import them from the plugin module itself.
 */

/** Tool ids accepted as "the shell tool" (probe-confirm; both accepted). */
export const SHELL_TOOL_IDS: ReadonlySet<string> = new Set(["bash", "shell"]);
/** Per-session dedupe cap; oldest entry evicted when full. */
export const DEDUPE_CAP = 64;
/** Max tracked sessions in the dedupe map; oldest-inserted evicted (EGM N1). */
export const SESSION_CAP = 64;

/** djb2 — dedupe only; collisions are acceptable (worst case: one skipped
 *  re-injection of the same command class). */
export function hashCommand(command: string): string {
  let h = 5381;
  for (let i = 0; i < command.length; i++) {
    h = ((h << 5) + h + command.charCodeAt(i)) | 0;
  }
  return (h >>> 0).toString(36);
}

/** First string-valued tool id among the known event-shape fields. */
export function toolIdOf(event: unknown): string | undefined {
  const e = event as
    | { tool?: unknown; toolID?: unknown; toolId?: unknown; name?: unknown }
    | null;
  if (!e) return undefined;
  for (const candidate of [e.tool, e.toolID, e.toolId, e.name]) {
    if (typeof candidate === "string" && candidate !== "") return candidate;
  }
  return undefined;
}

/** The shell command of an event, or undefined when absent/blank (the
 *  handler treats both as a no-op — EGM M1 test 3). */
export function commandOf(event: unknown): string | undefined {
  const input = (event as { input?: unknown } | null)?.input;
  if (typeof input !== "object" || input === null) return undefined;
  const command = (input as { command?: unknown }).command;
  if (typeof command !== "string" || command.trim() === "") return undefined;
  return command;
}

/** Session id of an event (`sessionID` first, then `session.id`). */
export function sessionIdOf(event: unknown): string | undefined {
  const e = event as { sessionID?: unknown; session?: { id?: unknown } } | null;
  if (!e) return undefined;
  if (typeof e.sessionID === "string" && e.sessionID !== "") return e.sessionID;
  if (typeof e.session?.id === "string" && e.session.id !== "") return e.session.id;
  return undefined;
}

/**
 * Channel A dedupe: returns true when the command was already seen for this
 * session key (and records the hash otherwise). Bounds both axes (EGM N1):
 * a session's hash set evicts its oldest entry at DEDUPE_CAP, and the map
 * evicts the oldest-inserted session key beyond SESSION_CAP sessions.
 */
export function seenCommand(
  seen: Map<string, Set<string>>,
  sessionKey: string,
  hash: string,
): boolean {
  let hashes = seen.get(sessionKey);
  if (!hashes) {
    hashes = new Set<string>();
    seen.set(sessionKey, hashes);
    while (seen.size > SESSION_CAP) {
      const oldestSession = seen.keys().next().value;
      if (oldestSession === undefined) break;
      seen.delete(oldestSession);
    }
  }
  if (hashes.has(hash)) return true;
  if (hashes.size >= DEDUPE_CAP) {
    const oldest = hashes.values().next().value;
    if (oldest !== undefined) hashes.delete(oldest);
  }
  hashes.add(hash);
  return false;
}

/** Channel selection (EGM M1 test 6): with a sessionID the block can be
 *  injected directly (channel A); without one it can only be parked as
 *  pending (channel B — never injected cross-session, EGM N2). */
export type RecallChannel = "direct" | "pending";

export function pickChannel(sessionID: string | undefined): RecallChannel {
  return sessionID === undefined ? "pending" : "direct";
}