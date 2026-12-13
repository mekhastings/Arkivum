/**
 * recall.ts — fail-open client for the Arkivum /api/recall endpoint
 * (WP-T spike) plus the /api/boot importance × recency fallback.
 *
 * Pure module: no plugin API, exercised directly by tests.mjs.
 *
 * Contract:
 * - single GET {ARK_MEMORY_URL || "http://127.0.0.1:8765"}/api/recall
 *   ?q=<command trimmed, sliced to 500 chars>&limit=3
 *   [&namespace=<ns> — only when a non-empty `namespace` argument is passed;
 *   WP4 session-start passes ARK_NAMESPACE || "world", the dangerous-command
 *   path passes none => server-wide search, unchanged from WP-T]
 * - X-API-Key header from env.ARK_API_KEY (Arkivum app.py require_api_key
 *   accepts X-API-Key or Authorization; we send X-API-Key).
 * - missing key: log-once skip, return [].
 * - AbortSignal.timeout(500), NO retry.
 * - non-2xx / timeout / exception: [] plus one "ark: recall degraded (...)"
 *   console line, throttled to at most one degraded line per 60s.
 * - results filtered to objects with a string `content` field (the live
 *   server returns {results: [...], low_confidence}; a bare array is also
 *   accepted defensively).
 */

export interface RecallMemory {
  content: string;
  score?: number;
  tier?: string;
  namespace?: string;
}

/** Injectable environment (tests pass a stub; production uses process.env). */
export interface RecallEnv {
  ARK_MEMORY_URL?: string;
  ARK_API_KEY?: string;
  [key: string]: string | undefined;
}

const DEFAULT_BASE_URL = "http://127.0.0.1:8765";
const RECALL_TIMEOUT_MS = 500;
const RECALL_LIMIT = 3;
const QUERY_MAX_CHARS = 500;
const DEGRADED_LOG_INTERVAL_MS = 60_000;

let lastDegradedLogAt = 0;
let keyMissingLogged = false;

/** Test hook (EGM N5): reset the module-global throttle state so each unit
 *  test starts from a clean slate (tests.mjs calls this in beforeEach).
 *  Production code never calls this; runtime behavior is unchanged. */
export function __resetThrottleState(): void {
  lastDegradedLogAt = 0;
  keyMissingLogged = false;
}

function logDegradedThrottled(reason: string): void {
  const now = Date.now();
  if (now - lastDegradedLogAt < DEGRADED_LOG_INTERVAL_MS) return;
  lastDegradedLogAt = now;
  console.log(`ark: recall degraded (${reason})`);
}

export async function recall(
  command: string,
  env: RecallEnv = process.env,
  /** WP4: optional namespace filter sent as &namespace=<ns> (e.g. the
   *  session-start default "world" or an ARK_NAMESPACE override). Omitted by
   *  the dangerous-command path => server-wide search, unchanged. */
  namespace?: string,
): Promise<RecallMemory[]> {
  const apiKey = env.ARK_API_KEY;
  if (typeof apiKey !== "string" || apiKey === "") {
    if (!keyMissingLogged) {
      keyMissingLogged = true;
      console.log("ark: ARK_API_KEY not set - recall disabled (logged once)");
    }
    return [];
  }

  const base = env.ARK_MEMORY_URL || DEFAULT_BASE_URL;
  let url: URL;
  try {
    url = new URL("/api/recall", base);
  } catch {
    logDegradedThrottled(`bad ARK_MEMORY_URL (${base})`);
    return [];
  }
  url.searchParams.set("q", command.trim().slice(0, QUERY_MAX_CHARS));
  url.searchParams.set("limit", String(RECALL_LIMIT));
  if (typeof namespace === "string" && namespace !== "") {
    url.searchParams.set("namespace", namespace);
  }

  try {
    const res = await fetch(url, {
      headers: { "X-API-Key": apiKey },
      signal: AbortSignal.timeout(RECALL_TIMEOUT_MS),
    });
    if (!res.ok) {
      logDegradedThrottled(`HTTP ${res.status}`);
      return [];
    }
    const body: unknown = await res.json();
    const raw: unknown = Array.isArray(body)
      ? body
      : (body as { results?: unknown })?.results;
    if (!Array.isArray(raw)) {
      logDegradedThrottled("unexpected response shape");
      return [];
    }
    return raw.filter((item): item is RecallMemory => {
      return (
        typeof item === "object" &&
        item !== null &&
        typeof (item as { content?: unknown }).content === "string"
      );
    });
  } catch (err) {
    // timeout, connection refused, DNS, non-JSON body: all fail-open.
    logDegradedThrottled(err instanceof Error ? err.message : String(err));
    return [];
  }
}

/**
 * bootMemories — query-free importance × recency-decay fallback
 * (GET /api/boot, ark_memory/app.py:1535-1581).
 *
 * Design ruling (shortcomings-report §4): boot IGNORES the task, so it is
 * FALLBACK ONLY — it fires solely when the targeted /api/recall merge is
 * empty; a non-empty targeted result is never replaced.
 *
 * Identical contract to recall(): X-API-Key from env.ARK_API_KEY, missing-key
 * log-once skip, AbortSignal.timeout(RECALL_TIMEOUT_MS), NO retry, non-2xx /
 * timeout / exception => [] plus the same throttled degraded log, results
 * filtered to objects with a string `content` field (bare array accepted
 * defensively).
 */
export async function bootMemories(
  namespace: string,
  limit: number = 3,
  env: RecallEnv = process.env,
): Promise<RecallMemory[]> {
  const apiKey = env.ARK_API_KEY;
  if (typeof apiKey !== "string" || apiKey === "") {
    if (!keyMissingLogged) {
      keyMissingLogged = true;
      console.log("ark: ARK_API_KEY not set - recall disabled (logged once)");
    }
    return [];
  }

  const base = env.ARK_MEMORY_URL || DEFAULT_BASE_URL;
  let url: URL;
  try {
    url = new URL("/api/boot", base);
  } catch {
    logDegradedThrottled(`bad ARK_MEMORY_URL (${base})`);
    return [];
  }
  url.searchParams.set("namespace", namespace);
  url.searchParams.set("limit", String(limit));

  try {
    const res = await fetch(url, {
      headers: { "X-API-Key": apiKey },
      signal: AbortSignal.timeout(RECALL_TIMEOUT_MS),
    });
    if (!res.ok) {
      logDegradedThrottled(`HTTP ${res.status}`);
      return [];
    }
    const body: unknown = await res.json();
    const raw: unknown = Array.isArray(body)
      ? body
      : (body as { results?: unknown })?.results;
    if (!Array.isArray(raw)) {
      logDegradedThrottled("unexpected response shape");
      return [];
    }
    return raw.filter((item): item is RecallMemory => {
      return (
        typeof item === "object" &&
        item !== null &&
        typeof (item as { content?: unknown }).content === "string"
      );
    });
  } catch (err) {
    // timeout, connection refused, DNS, non-JSON body: all fail-open.
    logDegradedThrottled(err instanceof Error ? err.message : String(err));
    return [];
  }
}
