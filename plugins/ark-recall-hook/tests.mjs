/**
 * tests.mjs — node:test suite for the PURE modules of ark-recall-hook (WP-T).
 *
 * Run:  node --test plugins/ark-recall-hook/tests.mjs
 *   - Node >= 22.18: TypeScript type-stripping is on by default; the .ts
 *     imports below just work.
 *   - Node 22.6–22.17: add --experimental-strip-types.
 *
 * index.ts (plugin wiring) is intentionally NOT covered here: it imports
 * @opencode/plugin and needs a live host (see probe.mjs + README).
 *
 * Ordering note: the "degraded" tests rely on recall.ts's 60s log throttle,
 * so the non-2xx test (which asserts the degraded line) must be declared
 * BEFORE the connection-refused test (which only asserts fail-open []).
 */
import test from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import { once } from "node:events";

import { matches } from "./patterns.ts";
import { formatMemories } from "./format.ts";
import { recall } from "./recall.ts";
import { startMockServer } from "./mock-server.mjs";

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
