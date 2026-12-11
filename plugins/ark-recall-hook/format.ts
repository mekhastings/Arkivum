/**
 * format.ts — renders recalled memories as an advisory instruction block
 * (WP-T spike). Pure module, exercised directly by tests.mjs.
 *
 * Shape: header line + up to 3 "- [<tier>] <namespace>: <content>" lines,
 * total capped at ~600 chars with an ellipsis. Content is trimmed and
 * internal whitespace collapsed to single spaces so one memory can never
 * break the line-oriented block format.
 *
 * Two headers: the dangerous-command advisory keeps the command-class header;
 * the WP4 session-start injection uses SESSION_START_HEADER ("Relevant
 * memories:") — exported so index.ts and tests compose the identical block.
 */

import type { RecallMemory } from "./recall.ts";

const HEADER = "Arkivum recall — past lessons for this command class:";
/** Header of the WP4 session-start injection block. */
export const SESSION_START_HEADER = "Relevant memories:";
const MAX_MEMORIES = 3;
const MAX_TOTAL_CHARS = 600;
const ELLIPSIS = "…";

export function formatMemories(
  results: RecallMemory[],
  header: string = HEADER,
): string {
  if (!Array.isArray(results) || results.length === 0) return "";

  const lines: string[] = [header];
  for (const memory of results.slice(0, MAX_MEMORIES)) {
    const content = String(memory.content)
      .trim()
      .replace(/\s+/g, " ");
    const tier = memory.tier ?? "?";
    const namespace = memory.namespace ?? "?";
    lines.push(`- [${tier}] ${namespace}: ${content}`);
  }

  let block = lines.join("\n");
  if (block.length > MAX_TOTAL_CHARS) {
    block = block.slice(0, MAX_TOTAL_CHARS - ELLIPSIS.length) + ELLIPSIS;
  }
  return block;
}
