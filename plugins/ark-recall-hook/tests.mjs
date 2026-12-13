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
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { matches } from "./patterns.ts";
import { formatMemories, SESSION_START_HEADER } from "./format.ts";
import { recall, bootMemories, __resetThrottleState } from "./recall.ts";
import {
  slugify,
  parseRepoName,
  readOriginUrl,
  deriveNamespace,
  findProjectDir,
  readArkProjectNamespace,
  resolveAndProvision,
  mergeMemories,
  MAX_MERGE,
} from "./namespace.ts";
import {
  hashCommand,
  toolIdOf,
  commandOf,
  sessionIdOf,
  seenCommand,
  pickChannel,
  promptTextOf,
  claimSessionStart,
  extractKeywords,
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

// --- namespace resolution + .ark-project provisioning -----------------------
// namespace.ts is a pure-ish module (node:fs allowed, no plugin API) and is
// exercised directly here; index.ts only wires resolveAndProvision/
// mergeMemories into the session-start path.

test("namespace: slugify mirrors the Python rules", () => {
  assert.equal(slugify("My_Repo"), "my-repo");
  assert.equal(slugify(""), "");
  assert.equal(slugify("   "), "");
  assert.equal(slugify("Spaced   Out!!"), "spaced-out");
  assert.equal(slugify("ABC---def"), "abc-def");
  assert.equal(slugify("--x--"), "x"); // leading/trailing dashes stripped
  assert.equal(slugify("A".repeat(70)).length, 64); // 64-char cap
});

test("namespace: parseRepoName handles https, scp, local paths; garbage -> ''", () => {
  assert.equal(parseRepoName("https://github.com/owner/repo.git"), "repo");
  assert.equal(parseRepoName("https://github.com/owner/repo"), "repo");
  assert.equal(parseRepoName("git@github.com:owner/repo.git"), "repo");
  assert.equal(parseRepoName("git@github.com:repo.git"), "repo");
  assert.equal(parseRepoName("ssh://git@github.com/owner/repo.git"), "repo");
  assert.equal(parseRepoName("/home/u/MyRepo"), "myrepo");
  assert.equal(parseRepoName("https://github.com/Scope/Pkg X.git"), "pkg-x");
  assert.equal(parseRepoName(""), "");
  assert.equal(parseRepoName("###"), "");
});

test("namespace: readOriginUrl reads directory and worktree gitdir forms", (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "ark-ns-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  // normal clone: .git is a directory with a config file
  const dir = path.join(root, "repo");
  fs.mkdirSync(dir);
  fs.mkdirSync(path.join(dir, ".git"));
  fs.writeFileSync(
    path.join(dir, ".git", "config"),
    '[core]\n\trepositoryformatversion = 0\n[remote "origin"]\n\turl = git@github.com:owner/My-Repo.git\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n',
  );
  assert.equal(
    readOriginUrl(path.join(dir, ".git")),
    "git@github.com:owner/My-Repo.git",
  );
  // worktree: .git is a FILE pointing at the real gitdir
  const real = path.join(root, "real-gitdir");
  fs.mkdirSync(real);
  fs.writeFileSync(
    path.join(real, "config"),
    '[remote "origin"]\n  url = https://example.com/x/y.git\n',
  );
  const wt = path.join(root, "wt");
  fs.mkdirSync(wt);
  fs.writeFileSync(path.join(wt, ".git"), `gitdir: ${real}\n`);
  assert.equal(readOriginUrl(path.join(wt, ".git")), "https://example.com/x/y.git");
  // missing path / garbage: "" — never throws
  assert.equal(readOriginUrl(path.join(root, "nope")), "");
  assert.equal(readOriginUrl(""), "");
});

test("namespace: deriveNamespace reads manifests, falls back to basename", (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "ark-ns-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  // package.json name with @scope/ prefix stripped
  const pkg = path.join(root, "pkgdir");
  fs.mkdirSync(pkg);
  fs.writeFileSync(
    path.join(pkg, "package.json"),
    JSON.stringify({ name: "@scope/Pkg Name" }),
  );
  assert.equal(deriveNamespace(pkg), "project:pkg-name");
  // no manifests, no .git -> slugified basename
  const bare = path.join(root, "Bare Dir");
  fs.mkdirSync(bare);
  assert.equal(deriveNamespace(bare), "project:bare-dir");
  // origin url wins over manifests
  const repo = path.join(root, "repo");
  fs.mkdirSync(repo);
  fs.mkdirSync(path.join(repo, ".git"));
  fs.writeFileSync(
    path.join(repo, ".git", "config"),
    '[remote "origin"]\n\turl = https://github.com/mekhastings/Arkivum.git\n',
  );
  fs.writeFileSync(
    path.join(repo, "package.json"),
    JSON.stringify({ name: "ignored" }),
  );
  assert.equal(deriveNamespace(repo), "project:arkivum");
});

test("namespace: findProjectDir stops at .ark-project/.git; readArkProjectNamespace validates", (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "ark-ns-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const deep = path.join(root, "a", "b", "c");
  fs.mkdirSync(deep, { recursive: true });
  fs.mkdirSync(path.join(root, "a", ".git")); // stop marker two levels up
  assert.equal(findProjectDir(deep), path.resolve(path.join(root, "a")));
  // .ark-project validation: missing / malformed / empty -> null
  assert.equal(readArkProjectNamespace(root), null);
  fs.writeFileSync(path.join(root, ".ark-project"), "{ not json");
  assert.equal(readArkProjectNamespace(root), null);
  fs.writeFileSync(
    path.join(root, ".ark-project"),
    JSON.stringify({ namespace: "   " }),
  );
  assert.equal(readArkProjectNamespace(root), null);
  fs.writeFileSync(
    path.join(root, ".ark-project"),
    JSON.stringify({ namespace: "  project:x  " }),
  );
  assert.equal(readArkProjectNamespace(root), "project:x");
});

test("namespace: resolveAndProvision creates .ark-project from folder basename", (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "ark-ns-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const dir = path.join(root, "My_Cool-Project");
  fs.mkdirSync(dir);
  // (i) first call: no .git/manifest/.ark-project -> derive from basename, provision
  const first = resolveAndProvision(dir);
  assert.deepEqual(first, {
    namespace: "project:my-cool-project",
    provisioned: true,
  });
  const file = path.join(dir, ".ark-project");
  assert.ok(fs.existsSync(file), ".ark-project must be written");
  const parsed = JSON.parse(fs.readFileSync(file, "utf8"));
  assert.equal(parsed.namespace, "project:my-cool-project");
  assert.equal(parsed.version, 1);
  // second call: the anchor is honored, nothing re-provisioned
  const second = resolveAndProvision(dir);
  assert.deepEqual(second, {
    namespace: "project:my-cool-project",
    provisioned: false,
  });
});

test("namespace: resolveAndProvision honors a pre-existing .ark-project", (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "ark-ns-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const dir = path.join(root, "proj");
  fs.mkdirSync(dir);
  fs.writeFileSync(
    path.join(dir, ".ark-project"),
    JSON.stringify({ namespace: "project:existing", version: 1 }),
  );
  const res = resolveAndProvision(dir);
  assert.deepEqual(res, { namespace: "project:existing", provisioned: false });
});

test("namespace: resolveAndProvision derives from git origin url", (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "ark-ns-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const dir = path.join(root, "somewhere");
  fs.mkdirSync(dir);
  fs.mkdirSync(path.join(dir, ".git"));
  fs.writeFileSync(
    path.join(dir, ".git", "config"),
    '[core]\n\trepositoryformatversion = 0\n[remote "origin"]\n\turl = https://github.com/mekhastings/Arkivum.git\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n',
  );
  const res = resolveAndProvision(dir);
  assert.deepEqual(res, { namespace: "project:arkivum", provisioned: true });
  const parsed = JSON.parse(fs.readFileSync(path.join(dir, ".ark-project"), "utf8"));
  assert.equal(parsed.namespace, "project:arkivum");
});

test("namespace: mergeMemories dedupes (id, then content), preserves order, caps", () => {
  const a = { content: "one", tier: "episodic", namespace: "world" };
  const b = { content: "two", tier: "core", namespace: "project:x" };
  const c = { content: "three", tier: "semantic", namespace: "world" };
  const d = { content: "four", tier: "episodic", namespace: "world" };
  // no id -> dedupe by content, order preserved
  assert.deepEqual(mergeMemories([[a, b], [b, c]]), [a, b, c]);
  // cap at MAX_MERGE (3): the fourth is dropped
  assert.equal(MAX_MERGE, 3);
  assert.deepEqual(mergeMemories([[a, b], [c, d]]), [a, b, c]);
  // id present -> dedupe by id (content irrelevant)
  const x1 = { id: "m1", content: "same text" };
  const x2 = { id: "m1", content: "different text" };
  const x3 = { id: "m2", content: "same text" };
  assert.deepEqual(mergeMemories([[x1], [x2, x3]]), [x1, x3]);
  // empty / malformed inputs are inert
  assert.deepEqual(mergeMemories([[], []]), []);
  assert.deepEqual(mergeMemories([[null, { content: 42 }, a]]), [a]);
});

// --- extractKeywords (stopword stripping, parity with hook.py _keywords) ----
// The recall API AND-matches every query token (strict BM25), so filler words
// in a natural first prompt would AND-match almost nothing and the session-
// start recall would silently return nothing. extractKeywords mirrors
// ark_memory/hook.py:523-529 (_STOPWORDS + _keywords) exactly.

test("helpers: extractKeywords strips stopwords and case-folds", () => {
  // "you/me/the" are stopwords; "can" and "help" are NOT in the stopword set
  // (hook.py:523 verbatim — "can" is absent), so both survive.
  assert.equal(
    extractKeywords("can you help me fix the deploy bug"),
    "can help fix deploy bug",
  );
  // case folding + stopword stripping
  assert.equal(extractKeywords("THE FastAPI Deploy"), "fastapi deploy");
  // non-stopword tokens survive verbatim (punctuation NOT stripped — parity
  // with the Python version, which also leaves punctuation attached)
  assert.equal(extractKeywords("how do I deploy?"), "i deploy?");
});

test("helpers: extractKeywords falls back to the original text", () => {
  // hook.py:528-529: every token a stopword => original returned unchanged.
  assert.equal(extractKeywords("how are you"), "how are you");
  // "" has no tokens => fallback returns the original "".
  assert.equal(extractKeywords(""), "");
  // whitespace-only: Python's str.split() parity — no tokens, original kept.
  assert.equal(extractKeywords("   "), "   ");
});

test("session-start: promptHandler-shaped query sends the keyword-stripped q", async (t) => {
  // Integration-ish: compose exactly like index.ts's promptHandler —
  // promptTextOf -> extractKeywords -> recall — and verify the wire query.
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

  const text = promptTextOf({
    prompt: { text: "can you help me fix the deploy bug" },
  });
  const q = extractKeywords(text ?? "");
  await recall(q, {
    ARK_API_KEY: "k",
    ARK_MEMORY_URL: `http://127.0.0.1:${server.address().port}`,
  });
  assert.ok(seenUrl !== null, "server must have been hit");
  const sentQ = new URL(seenUrl, "http://127.0.0.1").searchParams.get("q");
  assert.equal(sentQ, "can help fix deploy bug");
});

// --- /api/boot fallback (shortcomings §4: boot only when targeted merge empty) --
// promptHandler stays host-only, so these compose exactly like index.ts's
// promptHandler: recall(s) -> merge -> if EMPTY, boot(s) -> merge. The
// capturing two-endpoint server below mirrors the "captured server" pattern
// used by the recent session-start tests (seenUrl/request-capturing
// http.createServer), extended with route splitting + URL history.

function startBootServer({
  recallRows = [],
  bootRows = [],
  recallStatus = 200,
  bootStatus = 200,
} = {}) {
  const urls = [];
  let seenKey = null;
  const server = http.createServer((req, res) => {
    urls.push(req.url ?? "");
    const isBoot = (req.url ?? "").startsWith("/api/boot");
    seenKey = req.headers["x-api-key"] ?? null;
    res.writeHead(isBoot ? bootStatus : recallStatus, {
      "content-type": "application/json",
    });
    res.end(JSON.stringify({ results: isBoot ? bootRows : recallRows }));
  });
  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      server.removeListener("error", reject);
      resolve({
        url: `http://127.0.0.1:${server.address().port}`,
        urls,
        getKey: () => seenKey,
        stop: () =>
          new Promise((done) => {
            server.close(() => done());
          }),
      });
    });
  });
}

test("boot: bootMemories sends X-API-Key + namespace/limit, parses {results}", async (t) => {
  const srv = await startBootServer({
    bootRows: [
      { content: "BOOT: always tag releases", tier: "core", namespace: "world" },
      { content: 42 }, // non-string content: filtered out
    ],
  });
  t.after(() => srv.stop());
  const rows = await bootMemories("world", 3, {
    ARK_API_KEY: "test-key",
    ARK_MEMORY_URL: srv.url,
  });
  assert.equal(rows.length, 1);
  assert.equal(rows[0].content, "BOOT: always tag releases");
  assert.equal(srv.getKey(), "test-key");
  const seenUrl = srv.urls[0];
  assert.ok(seenUrl.startsWith("/api/boot?"), `url was ${seenUrl}`);
  assert.ok(seenUrl.includes("namespace=world"), `url was ${seenUrl}`);
  assert.ok(seenUrl.includes("limit=3"), `url was ${seenUrl}`);
});

test("boot: bootMemories degrades on non-2xx ([] + throttled line)", async (t) => {
  const srv = await startBootServer({ bootStatus: 503 });
  t.after(() => srv.stop());
  const original = console.log;
  const lines = [];
  console.log = (line) => {
    lines.push(String(line));
  };
  let rows;
  try {
    rows = await bootMemories("world", 3, {
      ARK_API_KEY: "k",
      ARK_MEMORY_URL: srv.url,
    });
  } finally {
    console.log = original;
  }
  assert.deepEqual(rows, []);
  assert.equal(
    lines.filter((l) => l.includes("ark: recall degraded")).length,
    1,
    "exactly one degraded line expected",
  );
});

test("session-start fallback: targeted empty + boot rows => block from boot rows", async (t) => {
  const srv = await startBootServer({
    recallRows: [],
    bootRows: [
      { content: "BOOT: always tag releases before deploy", tier: "core", namespace: "world" },
    ],
  });
  t.after(() => srv.stop());
  const env = { ARK_API_KEY: "test-key", ARK_MEMORY_URL: srv.url };
  // Compose exactly like index.ts's promptHandler (merge path, two namespaces).
  const text = promptTextOf({ prompt: { text: "how do I deploy the memory server?" } });
  const q = extractKeywords(text ?? "");
  const nsList = ["world", "project:x"];
  const settled = await Promise.allSettled(nsList.map((ns) => recall(q, env, ns)));
  let merged = mergeMemories(settled.map((r) => (r.status === "fulfilled" ? r.value : [])));
  assert.deepEqual(merged, [], "targeted recall must be empty to trigger the fallback");
  const bootSettled = await Promise.allSettled(nsList.map((ns) => bootMemories(ns, 3, env)));
  merged = mergeMemories(bootSettled.map((r) => (r.status === "fulfilled" ? r.value : [])));
  const block = formatMemories(merged, SESSION_START_HEADER);
  const lines = block.split("\n");
  assert.equal(lines[0], SESSION_START_HEADER);
  assert.ok(block.includes("BOOT: always tag releases before deploy"));
  const bootUrls = srv.urls.filter((u) => u.startsWith("/api/boot"));
  assert.equal(bootUrls.length, 2, "boot fires once per namespace");
});

test("session-start fallback: targeted rows => /api/boot NOT called", async (t) => {
  const srv = await startBootServer({
    recallRows: [
      { content: "LESSON: check migrations before deploy", tier: "episodic", namespace: "world" },
    ],
    bootRows: [{ content: "BOOT: must never appear" }],
  });
  t.after(() => srv.stop());
  const env = { ARK_API_KEY: "test-key", ARK_MEMORY_URL: srv.url };
  const text = promptTextOf({ prompt: { text: "deploy please" } });
  const q = extractKeywords(text ?? "");
  const results = await recall(q, env, "world");
  // Mirror the index.ts gate: boot runs ONLY when the merge is empty.
  let merged = mergeMemories([results]);
  if (merged.length === 0) {
    const bootSettled = await Promise.allSettled(["world"].map((ns) => bootMemories(ns, 3, env)));
    merged = mergeMemories(bootSettled.map((r) => (r.status === "fulfilled" ? r.value : [])));
  }
  assert.equal(merged.length, 1);
  assert.ok(!merged.some((m) => m.content === "BOOT: must never appear"));
  assert.equal(
    srv.urls.filter((u) => u.startsWith("/api/boot")).length,
    0,
    "boot must NOT be called when targeted recall hit (§4 ruling)",
  );
});

test("session-start fallback: both targeted and boot fail => silent, no throw", async (t) => {
  const srv = await startBootServer({ recallStatus: 500, bootStatus: 500 });
  t.after(() => srv.stop());
  const env = { ARK_API_KEY: "k", ARK_MEMORY_URL: srv.url };
  const original = console.log;
  console.log = () => {};
  let merged;
  try {
    const results = await recall("can help fix deploy", env, "world");
    merged = mergeMemories([results]);
    if (merged.length === 0) {
      const bootSettled = await Promise.allSettled(["world"].map((ns) => bootMemories(ns, 3, env)));
      merged = mergeMemories(bootSettled.map((r) => (r.status === "fulfilled" ? r.value : [])));
    }
  } finally {
    console.log = original;
  }
  assert.deepEqual(merged, []);
  assert.equal(formatMemories(merged, SESSION_START_HEADER), "", "silent: no injection");
});

test("session-start fallback: ARK_NAMESPACE override => boot used for the override ns", async (t) => {
  const srv = await startBootServer({
    recallRows: [],
    bootRows: [
      { content: "BOOT: override-ns lesson", tier: "episodic", namespace: "proj-y" },
    ],
  });
  t.after(() => srv.stop());
  const env = { ARK_API_KEY: "test-key", ARK_MEMORY_URL: srv.url };
  // Mirror the index.ts override path: single recall, single-ns boot fallback.
  const text = promptTextOf({ prompt: { text: "deploy please" } });
  const q = extractKeywords(text ?? "");
  const override = "proj-y";
  let merged = await recall(q, env, override);
  const bootNsList = [override];
  if (merged.length === 0) {
    const bootSettled = await Promise.allSettled(bootNsList.map((ns) => bootMemories(ns, 3, env)));
    merged = mergeMemories(bootSettled.map((r) => (r.status === "fulfilled" ? r.value : [])));
  }
  assert.equal(merged.length, 1);
  const block = formatMemories(merged, SESSION_START_HEADER);
  assert.equal(block.split("\n")[0], SESSION_START_HEADER);
  assert.ok(block.includes("BOOT: override-ns lesson"));
  const bootUrls = srv.urls.filter((u) => u.startsWith("/api/boot"));
  assert.equal(bootUrls.length, 1);
  assert.ok(bootUrls[0].includes("namespace=proj-y"), `url was ${bootUrls[0]}`);
});
