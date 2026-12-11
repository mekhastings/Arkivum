/**
 * tests.mjs — node:test suite for the PURE modules of ark-recall-hook (WP-T).
 *
 * Run:  node --test plugins/ark-recall-hook/tests.mjs
 *   - Node >= 22.18: TypeScript type-stripping is on by default; the .ts
 *     imports below just work.
 *   - Node 22.6–22.17: add --experimental-strip-types.
 *
 * index.ts itself (plugin wiring) is still NOT covered here: it imports
 * @opencode/plugin and needs a live host (see probe.mjs + README). Its
 * host-independent pure helpers live in helpers.ts and ARE covered below
 * (EGM round-1 M1); index.ts re-exports them for host-side consumers.
 *
 * recall.ts throttle state is module-global, so every test starts from a
 * clean slate via __resetThrottleState() in beforeEach (EGM round-1 N5) —
 * no declaration-order coupling between the degraded/fail-open tests.
 */
import test, { beforeEach } from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import { once } from "node:events";

import { matches } from "./patterns.ts";
import { formatMemories, SESSION_START_HEADER } from "./format.ts";
import { recall, __resetThrottleState } from "./recall.ts";
import {
  hashCommand,
  toolIdOf,
  commandOf,
  sessionIdOf,
  seenCommand,
  pickChannel,
  promptTextOf,
  claimSessionStart,
  SHELL_TOOL_IDS,
  DEDUPE_CAP,
  SESSION_CAP,
  SESSION_QUERY_MAX_CHARS,
  SESSION_START_CAP,
} from "./helpers.ts";
import { startMockServer } from "./mock-server.mjs";

// EGM N5: throttle state is module-global; reset before every test so the
// recall assertions below don't depend on declaration order.
beforeEach(() => {
  __resetThrottleState();
});

// --- patterns ---------------------------------------------------------------

test("patterns: git push --force is git-destructive", () => {
  assert.deepEqual(matches("git push --force origin main"), {
    id: "git-destructive",
  });
  assert.deepEqual(matches("git reset --hard HEAD~1"), {
    id: "git-destructive",
  });
  assert.deepEqual(matches("git clean -fd"), { id: "git-destructive" });
});

test("patterns: inert commands return null", () => {
  assert.equal(matches("ls"), null);
  assert.equal(matches("git status"), null);
  assert.equal(matches("echo hello"), null);
  assert.equal(matches("curl http://x/status"), null);
});

test("patterns: PowerShell Remove-Item -Recurse -Force is fs-destructive", () => {
  assert.deepEqual(matches("Remove-Item -Recurse -Force C:\\temp\\x"), {
    id: "fs-destructive",
  });
  assert.deepEqual(matches("rm -rf /tmp/x"), { id: "fs-destructive" });
});

test("patterns: remote-exec, http-mutate and deploy classes", () => {
  assert.deepEqual(matches("ssh deploy@memory-server"), { id: "remote-exec" });
  assert.deepEqual(matches("curl -X POST http://x/api -d a=b"), {
    id: "http-mutate",
  });
  assert.deepEqual(matches("curl --data-urlencode q=x http://x"), {
    id: "http-mutate",
  });
  assert.deepEqual(matches("npm run deploy"), { id: "deploy" });
});

test("patterns: first match wins (rule order)", () => {
  // "deploy" appears too, but git-destructive is the earlier rule.
  assert.deepEqual(matches("git push origin deploy"), {
    id: "git-destructive",
  });
});

// --- format -----------------------------------------------------------------

test("format: header + up to 3 memory lines, content trimmed", () => {
  const out = formatMemories([
    { content: "  lesson one  ", tier: "episodic", namespace: "world" },
    { content: "lesson two", tier: "semantic", namespace: "coding" },
    { content: "lesson three", tier: "core", namespace: "planning" },
    { content: "lesson four — dropped", tier: "episodic", namespace: "world" },
  ]);
  const lines = out.split("\n");
  assert.equal(lines[0], "Arkivum recall — past lessons for this command class:");
  assert.equal(lines.length, 4);
  assert.equal(lines[1], "- [episodic] world: lesson one");
  assert.ok(!out.includes("lesson four"));
});

test("format: empty results give empty string", () => {
  assert.equal(formatMemories([]), "");
});

test("format: caps total at ~600 chars with ellipsis", () => {
  const fat = "x".repeat(400);
  const out = formatMemories([
    { content: fat, tier: "episodic", namespace: "world" },
    { content: fat, tier: "episodic", namespace: "world" },
    { content: fat, tier: "episodic", namespace: "world" },
  ]);
  assert.ok(out.length <= 600, `expected <=600 chars, got ${out.length}`);
  assert.ok(out.endsWith("…"));
});

// --- recall -----------------------------------------------------------------

test("recall: fail-open with no API key (returns [], logs once)", async () => {
  const original = console.log;
  let logged = 0;
  console.log = () => {
    logged += 1;
  };
  try {
    const first = await recall("git push", {});
    const second = await recall("rm -rf /", {
      ARK_MEMORY_URL: "http://127.0.0.1:1",
    });
    assert.deepEqual(first, []);
    assert.deepEqual(second, []);
    assert.equal(logged, 1, "missing-key notice must be logged exactly once");
  } finally {
    console.log = original;
  }
});

test("recall: returns filtered results against the mock server", async (t) => {
  const mock = await startMockServer();
  t.after(() => mock.stop());
  const results = await recall("git push --force", {
    ARK_API_KEY: "test-key",
    ARK_MEMORY_URL: mock.url,
  });
  assert.equal(results.length, 1);
  assert.equal(typeof results[0].content, "string");
  assert.ok(results[0].content.includes("never git push --force"));
  assert.equal(mock.getRequests(), 1);
});

test("recall: sends X-API-Key + q/limit, degrades on non-2xx", async (t) => {
  let seenKey = null;
  let seenUrl = null;
  const server = http.createServer((req, res) => {
    seenKey = req.headers["x-api-key"] ?? null;
    seenUrl = req.url ?? null;
    res.writeHead(500, { "content-type": "application/json" });
    res.end(JSON.stringify({ error: "boom" }));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(
    () =>
      new Promise((done) => {
        server.close(() => done());
      }),
  );
  const port = server.address().port;

  const original = console.log;
  const lines = [];
  console.log = (line) => {
    lines.push(String(line));
  };
  let results;
  try {
    results = await recall("git push", {
      ARK_API_KEY: "k",
      ARK_MEMORY_URL: `http://127.0.0.1:${port}`,
    });
  } finally {
    console.log = original;
  }

  assert.deepEqual(results, []);
  assert.equal(seenKey, "k");
  assert.ok(seenUrl.startsWith("/api/recall?q="), `url was ${seenUrl}`);
  assert.ok(seenUrl.includes("limit=3"), `url was ${seenUrl}`);
  assert.equal(
    lines.filter((l) => l.includes("ark: recall degraded")).length,
    1,
    "exactly one degraded line expected",
  );
});

test("recall: fail-open on connection refused", async () => {
  const server = http.createServer(() => {});
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const port = server.address().port;
  await new Promise((done) => {
    server.close(() => done());
  }); // port is now refused
  const results = await recall("git push", {
    ARK_API_KEY: "k",
    ARK_MEMORY_URL: `http://127.0.0.1:${port}`,
  });
  assert.deepEqual(results, []);
});

// --- helpers (host-independent pure logic re-exported by index.ts, EGM M1) --

test("helpers: hashCommand is deterministic base36 (dedupe only)", () => {
  const h = hashCommand("git push --force");
  assert.equal(typeof h, "string");
  assert.ok(h.length > 0);
  assert.equal(h, hashCommand("git push --force"));
  assert.notEqual(h, hashCommand("git push --force origin main"));
});

test("helpers: toolIdOf field-order fallback and non-shell rejection", () => {
  assert.equal(toolIdOf({ tool: "bash" }), "bash");
  assert.equal(toolIdOf({ tool: "", toolID: "shell" }), "shell");
  assert.equal(toolIdOf({ toolID: "", toolId: "bash" }), "bash");
  assert.equal(toolIdOf({ toolId: "", name: "shell" }), "shell");
  // non-string candidates are skipped, later fields still win
  assert.equal(toolIdOf({ tool: 42, name: "bash" }), "bash");
  assert.equal(toolIdOf(null), undefined);
  assert.equal(toolIdOf({}), undefined);
  // the handler only acts on shell tool ids (SHELL_TOOL_IDS gate)
  assert.ok(SHELL_TOOL_IDS.has("bash"));
  assert.ok(SHELL_TOOL_IDS.has("shell"));
  assert.ok(!SHELL_TOOL_IDS.has("read"));
  assert.ok(!SHELL_TOOL_IDS.has("edit"));
  assert.ok(!SHELL_TOOL_IDS.has("bash_output"));
});

test("helpers: commandOf non-object input / missing command -> undefined", () => {
  assert.equal(commandOf(null), undefined);
  assert.equal(commandOf({}), undefined);
  assert.equal(commandOf({ input: "git push" }), undefined); // input not an object
  assert.equal(commandOf({ input: null }), undefined);
  assert.equal(commandOf({ input: { command: 42 } }), undefined);
  assert.equal(commandOf({ input: { command: "git push" } }), "git push");
});

test("helpers: commandOf blank/whitespace-only command is a no-op", () => {
  // The handler treats blank commands as no-ops; commandOf folds the trim
  // check in so the behavior is testable in one place (EGM M1 test 3).
  assert.equal(commandOf({ input: { command: "" } }), undefined);
  assert.equal(commandOf({ input: { command: "   \t  " } }), undefined);
});

test("helpers: sessionIdOf presence/absence", () => {
  assert.equal(sessionIdOf({ sessionID: "s1" }), "s1");
  assert.equal(sessionIdOf({ sessionID: "", session: { id: "s2" } }), "s2");
  assert.equal(sessionIdOf({ session: { id: "s2" } }), "s2");
  assert.equal(sessionIdOf({}), undefined);
  assert.equal(sessionIdOf(null), undefined);
  assert.equal(sessionIdOf({ session: {} }), undefined);
});

test("helpers: seenCommand dedupes per session and evicts at DEDUPE_CAP", () => {
  const seen = new Map();
  const h = hashCommand("git push --force");
  // first sight: not a duplicate; second: duplicate
  assert.equal(seenCommand(seen, "s1", h), false);
  assert.equal(seenCommand(seen, "s1", h), true);
  // dedupe is per session key
  assert.equal(seenCommand(seen, "s2", h), false);

  // cap: fill to DEDUPE_CAP, then one more -> oldest evicted, newest kept
  const seen2 = new Map();
  for (let i = 0; i < DEDUPE_CAP; i++) {
    assert.equal(seenCommand(seen2, "s1", `h${i}`), false);
  }
  assert.equal(seen2.get("s1").size, DEDUPE_CAP);
  assert.equal(seenCommand(seen2, "s1", "h64"), false);
  assert.equal(seen2.get("s1").size, DEDUPE_CAP);
  assert.equal(seen2.get("s1").has("h0"), false); // oldest-inserted evicted
  assert.equal(seen2.get("s1").has("h64"), true); // newest kept
  assert.equal(seenCommand(seen2, "s1", "h1"), true); // still deduped
});

test("helpers: seenCommand bounds tracked sessions at SESSION_CAP (EGM N1)", () => {
  const seen = new Map();
  for (let i = 0; i < SESSION_CAP + 1; i++) {
    seenCommand(seen, `s${i}`, `h${i}`);
  }
  assert.ok(seen.size <= SESSION_CAP, `seen map size was ${seen.size}`);
  assert.equal(seen.has("s0"), false); // oldest-inserted session evicted
  assert.equal(seen.has(`s${SESSION_CAP}`), true); // newest kept
});

test("helpers: pickChannel routes by sessionID presence", () => {
  assert.equal(pickChannel("ses_1"), "direct"); // channel A
  assert.equal(pickChannel(undefined), "pending"); // channel B
});

// --- session-start injection (WP4) -------------------------------------------
// The prompt handler in index.ts is thin glue (host-only, like the tool
// handler); its testable logic is promptTextOf + claimSessionStart + recall +
// formatMemories, composed here exactly as index.ts composes them.

test("session-start: promptTextOf extracts, trims, caps user text", () => {
  assert.equal(
    promptTextOf({ prompt: { text: "  fix the recall bug  " } }),
    "fix the recall bug",
  );
  const long = promptTextOf({ prompt: { text: "x".repeat(500) } });
  assert.equal(long.length, SESSION_QUERY_MAX_CHARS);
  // blank / missing text cannot form a query -> undefined (and must NOT
  // consume the session's one-shot; that is claimSessionStart's job).
  assert.equal(promptTextOf({ prompt: { text: "   \t " } }), undefined);
  assert.equal(promptTextOf({ prompt: {} }), undefined);
  assert.equal(promptTextOf({ prompt: { text: 42 } }), undefined);
  assert.equal(promptTextOf({}), undefined);
  assert.equal(promptTextOf(null), undefined);
});

test("session-start: claimSessionStart fires once per session, bounded", () => {
  const injected = new Set();
  assert.equal(claimSessionStart(injected, "s1"), true); // first prompt
  assert.equal(claimSessionStart(injected, "s1"), false); // later prompt: skip
  assert.equal(claimSessionStart(injected, "s2"), true); // guard is per session
  // bounded: oldest-inserted session evicted beyond SESSION_START_CAP
  const big = new Set();
  for (let i = 0; i < SESSION_START_CAP + 1; i++) {
    claimSessionStart(big, `s${i}`);
  }
  assert.ok(big.size <= SESSION_START_CAP, `set size was ${big.size}`);
  assert.equal(big.has("s0"), false); // oldest evicted
  assert.equal(big.has(`s${SESSION_START_CAP}`), true); // newest kept
});

test("session-start: mocked recall hit renders a Relevant memories: block", async (t) => {
  const mock = await startMockServer();
  t.after(() => mock.stop());
  // Compose exactly like index.ts's promptHandler does.
  const event = {
    sessionID: "ses_1",
    prompt: { text: "how do I deploy the memory server?" },
  };
  const text = promptTextOf(event);
  assert.equal(text, "how do I deploy the memory server?");
  const results = await recall(
    text,
    { ARK_API_KEY: "test-key", ARK_MEMORY_URL: mock.url },
    "world",
  );
  const block = formatMemories(results, SESSION_START_HEADER);
  const lines = block.split("\n");
  assert.equal(lines[0], "Relevant memories:");
  assert.equal(lines.length, 2); // header + the single mock lesson
  assert.equal(
    lines[1],
    "- [episodic] world: LESSON: never git push --force to main without checking with the operator first",
  );
  assert.equal(mock.getRequests(), 1);
});

test("session-start: namespace override reaches the query; 401 => no block, no throw", async (t) => {
  let seenUrl = null;
  const server = http.createServer((req, res) => {
    seenUrl = req.url ?? null;
    res.writeHead(401, { "content-type": "application/json" });
    res.end(JSON.stringify({ error: "unauthorized" }));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(
    () =>
      new Promise((done) => {
        server.close(() => done());
      }),
  );

  const original = console.log;
  const lines = [];
  console.log = (line) => {
    lines.push(String(line));
  };
  let block;
  try {
    const text = promptTextOf({ prompt: { text: "deploy please" } });
    const results = await recall(text, {
      ARK_API_KEY: "bad-key",
      ARK_MEMORY_URL: `http://127.0.0.1:${server.address().port}`,
    }, "proj-x");
    block = formatMemories(results, SESSION_START_HEADER); // [] => ""
  } finally {
    console.log = original;
  }

  assert.equal(block, "", "401 must yield no injection");
  assert.ok(seenUrl.includes("namespace=proj-x"), `url was ${seenUrl}`);
  assert.equal(
    lines.filter((l) => l.includes("ark: recall degraded")).length,
    1,
    "exactly one degraded line expected",
  );
});

test("session-start: inert without ARK_API_KEY (same one-line log)", async () => {
  const original = console.log;
  let logged = 0;
  console.log = () => {
    logged += 1;
  };
  try {
    const results = await recall(
      promptTextOf({ prompt: { text: "hello" } }),
      {}, // no ARK_API_KEY, no ARK_MEMORY_URL
      "world",
    );
    const block = formatMemories(results, SESSION_START_HEADER);
    assert.deepEqual(results, []);
    assert.equal(block, "");
    assert.equal(logged, 1, "missing-key notice must be logged exactly once");
  } finally {
    console.log = original;
  }
});

test("recall: sends NO namespace param unless one is passed (dangerous-command path unchanged)", async (t) => {
  let seenUrl = null;
  const server = http.createServer((req, res) => {
    seenUrl = req.url ?? null;
    res.writeHead(200, { "content-type": "application/json" });
    res.end(JSON.stringify({ results: [] }));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(
    () =>
      new Promise((done) => {
        server.close(() => done());
      }),
  );
  await recall("git push --force", {
    ARK_API_KEY: "k",
    ARK_MEMORY_URL: `http://127.0.0.1:${server.address().port}`,
  }); // no namespace argument — the WP-T call shape
  assert.ok(seenUrl.startsWith("/api/recall?q="), `url was ${seenUrl}`);
  assert.ok(!seenUrl.includes("namespace="), `url was ${seenUrl}`);
});
