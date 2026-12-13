/**
 * namespace.ts — project-namespace resolution for ark-recall-hook
 * session-start injection.
 *
 * Purpose: the session-start recall queries BOTH "world" AND the resolved
 * project namespace (e.g. "project:arkivum"), and the `.ark-project` anchor
 * file is auto-provisioned so the feature works with zero manual config.
 *
 * Mostly-pure module: node:fs is allowed (anchor provisioning + git-config
 * sniffing), but there is NO plugin API — exercised directly by tests.mjs.
 * Every fs access is wrapped; nothing here throws into the host.
 *
 * Namespace precedence (resolveAndProvision):
 *   1. explicit argument (non-empty)
 *   2. .ark-project (upward walk)
 *   3. ARK_PROJECT env
 *   4. git origin url      -> project:<slug-of-repo-name>
 *   5. manifest names      -> package.json / pyproject.toml / Cargo.toml / go.mod
 *   6. stop-dir basename   -> project:<slug-of-folder>
 *   7. else "world"
 */

import {
  existsSync,
  mkdirSync,
  readFileSync,
  statSync,
  writeFileSync,
} from "node:fs";
import { basename, dirname, isAbsolute, join, resolve } from "node:path";
import type { RecallMemory } from "./recall.ts";

/** Cap for merged session-start memories (mirrors format.ts MAX_MEMORIES). */
export const MAX_MERGE = 3;
/** Bound for the upward project-dir walk (findProjectDir). */
const WALK_MAX_DEPTH = 64;
/** Hard cap for slugify (mirrors the Python slugify). */
const SLUG_MAX = 64;

/** Trim, lowercase, "_"->"-", runs of non-[a-z0-9-] -> "-", collapse and
 *  strip "-" dashes, cap 64 chars — mirrors the Python slugify. */
export function slugify(s: string): string {
  if (typeof s !== "string") return "";
  let out = s.trim().toLowerCase().replace(/_/g, "-");
  out = out.replace(/[^a-z0-9-]+/g, "-");
  out = out.replace(/-+/g, "-").replace(/^-+|-+$/g, "");
  return out.slice(0, SLUG_MAX);
}

/** Last path-or-colon segment of a remote url, trailing ".git" stripped,
 *  slugified. Handles https (with/without .git), ssh/scp
 *  (git@host:owner/repo.git), ssh:// and plain local paths; "" when nothing
 *  usable remains. */
export function parseRepoName(remoteUrl: string): string {
  if (typeof remoteUrl !== "string" || remoteUrl.trim() === "") return "";
  const trimmed = remoteUrl.trim();
  const colon = trimmed.lastIndexOf(":");
  const slash = trimmed.lastIndexOf("/");
  let last: string;
  if (colon > slash) {
    last = trimmed.slice(colon + 1); // scp form with no later slash
  } else if (slash >= 0) {
    last = trimmed.slice(slash + 1);
  } else {
    last = trimmed; // bare name, no separators
  }
  last = last.replace(/[\\/]+$/, "");
  last = last.replace(/\.git$/i, "");
  return slugify(last);
}

/** Extract `url = <value>` from inside the `[remote "origin"]` section of a
 *  git config body. Keys may be quoted; tabs/spaces around `=` are fine. */
function originUrlFromConfig(config: string): string {
  let inOrigin = false;
  for (const raw of config.split(/\r?\n/)) {
    const line = raw.trim();
    const section = line.match(/^\[([^\]]*)\]/);
    if (section) {
      inOrigin = /^remote\s+"origin"$/.test(section[1].trim());
      continue;
    }
    if (!inOrigin) continue;
    const url = line.match(/^url\s*=\s*(.+)$/i);
    if (url) return url[1].trim();
  }
  return "";
}

/** The origin url for a `.git` entry: a directory (normal clone — read
 *  `<gitDir>/config`) or a FILE (worktree — parse the `gitdir: <path>`
 *  pointer, then read that config best-effort). "" on any failure.
 *  Never throws. */
export function readOriginUrl(gitDir: string): string {
  try {
    const st = statSync(gitDir);
    if (st.isDirectory()) {
      return originUrlFromConfig(readFileSync(join(gitDir, "config"), "utf8"));
    }
    if (st.isFile()) {
      // Worktree pointer file: "gitdir: <path>" (may be relative).
      const text = readFileSync(gitDir, "utf8");
      const m = text.match(/^\s*gitdir:\s*(.+?)\s*$/m);
      if (m === null) return "";
      let target = m[1];
      if (target === "") return "";
      if (!isAbsolute(target)) target = resolve(dirname(gitDir), target);
      return originUrlFromConfig(readFileSync(join(target, "config"), "utf8"));
    }
  } catch {
    // missing/unreadable .git entry: fail open
  }
  return "";
}

/** Best-effort manifest name lookups at dir: package.json "name" (with the
 *  "@scope/" prefix stripped), pyproject.toml `[project]` name, Cargo.toml
 *  first `name = "..."`, go.mod module last segment. Raw name or "". */
function manifestName(dir: string): string {
  try {
    const pkg = JSON.parse(readFileSync(join(dir, "package.json"), "utf8")) as {
      name?: unknown;
    };
    if (typeof pkg?.name === "string" && pkg.name !== "") {
      return pkg.name.replace(/^@[^/]+\//, "");
    }
  } catch {
    // absent/malformed package.json: fall through
  }
  try {
    const raw = readFileSync(join(dir, "pyproject.toml"), "utf8");
    const idx = raw.indexOf("[project]");
    if (idx >= 0) {
      const tail = raw.slice(idx + "[project]".length);
      const m = tail.match(/^\s*name\s*=\s*"([^"]+)"/m);
      if (m !== null) return m[1];
    }
  } catch {
    // absent/malformed pyproject.toml: fall through
  }
  try {
    const raw = readFileSync(join(dir, "Cargo.toml"), "utf8");
    const m = raw.match(/^\s*name\s*=\s*"([^"]+)"/m);
    if (m !== null) return m[1];
  } catch {
    // absent/malformed Cargo.toml: fall through
  }
  try {
    const raw = readFileSync(join(dir, "go.mod"), "utf8");
    const m = raw.match(/^\s*module\s+(\S+)/m);
    if (m !== null) {
      const segs = m[1].split("/");
      return segs[segs.length - 1] ?? "";
    }
  } catch {
    // absent/malformed go.mod: fall through
  }
  return "";
}

/** Derive a `project:<slug>` namespace for dir: (a) git origin repo name,
 *  (b) manifest names, (c) dir basename; "" when no slug is usable.
 *  All fs access wrapped — never throws. */
export function deriveNamespace(stopDir: string): string {
  try {
    // (a) origin url -> repo name
    const repo = parseRepoName(readOriginUrl(join(stopDir, ".git")));
    if (repo !== "") return `project:${repo}`;
    // (b) manifests
    const slug = slugify(manifestName(stopDir));
    if (slug !== "") return `project:${slug}`;
    // (c) basename
    const base = slugify(basename(stopDir));
    if (base !== "") return `project:${base}`;
  } catch {
    // never throw into the host
  }
  // (d) nothing usable
  return "";
}

/** Upward walk (bounded 64) from startDir: the first directory containing
 *  `.ark-project` OR `.git` (file or directory — worktrees use a file),
 *  else null. */
export function findProjectDir(startDir: string): string | null {
  try {
    let dir = resolve(startDir);
    for (let i = 0; i < WALK_MAX_DEPTH; i++) {
      if (
        existsSync(join(dir, ".ark-project")) ||
        existsSync(join(dir, ".git"))
      ) {
        return dir;
      }
      const parent = dirname(dir);
      if (parent === dir) break; // filesystem root
      dir = parent;
    }
  } catch {
    // never throw into the host
  }
  return null;
}

/** Trimmed "namespace" from `<dir>/.ark-project` when it is a non-empty
 *  string; null otherwise (missing file, malformed JSON, wrong shape). */
export function readArkProjectNamespace(dir: string): string | null {
  try {
    const parsed = JSON.parse(readFileSync(join(dir, ".ark-project"), "utf8")) as {
      namespace?: unknown;
    };
    if (parsed !== null && typeof parsed === "object" &&
        typeof parsed.namespace === "string") {
      const ns = parsed.namespace.trim();
      if (ns !== "") return ns;
    }
  } catch {
    // missing/malformed anchor: null
  }
  return null;
}

/** Resolve (and auto-provision) the project namespace for startDir:
 *  1. explicit argument (non-empty)
 *  2. .ark-project (upward walk)
 *  3. ARK_PROJECT env
 *  4. git origin remote of the walk-stop dir -> "project:<slug>"
 *  5. manifest name at the walk-stop dir -> "project:<slug>"
 *  6. basename of the walk-stop dir -> "project:<slug>"
 *  7. else "world"
 *
 * Returns { namespace, provisioned }.
 * Never throws. */
export function resolveAndProvision(
  startDir: string,
  explicit?: string | null | undefined
): {
  namespace: string;
  provisioned: boolean;
} {
  try {
    // 1. explicit
    if (explicit && explicit.trim() !== "") {
      return { namespace: explicit.trim(), provisioned: false };
    }

    // 2. .ark-project (upward walk)
    const stop = findProjectDir(startDir);
    if (stop !== null) {
      const existing = readArkProjectNamespace(stop);
      if (existing !== null) {
        return { namespace: existing, provisioned: false };
      }
    }

    // 3. ARK_PROJECT env
    const env = process.env.ARK_PROJECT;
    if (env && env.trim() !== "") {
      return { namespace: env.trim(), provisioned: false };
    }

    // 4-6. derivation at the walk-stop dir (or startDir if no stop found)
    const deriveDir = stop ?? resolve(startDir);
    const namespace = deriveNamespace(deriveDir);

    // 7. else "world"
    if (namespace === "") {
      return { namespace: "world", provisioned: false };
    }

    // Provisioning
    const writeDir = stop ?? deriveDir;
    try {
      mkdirSync(writeDir, { recursive: true });
      writeFileSync(
        join(writeDir, ".ark-project"),
        JSON.stringify({ namespace, version: 1 }, null, 2) + "\n",
      );
      return { namespace, provisioned: true };
    } catch {
      // provisioning failed: the derived namespace still works for this run
      return { namespace, provisioned: false };
    }
  } catch {
    return { namespace: "world", provisioned: false };
  }
}

/** Concatenate recall lists IN ORDER, dedupe by `id` when present (else by
 *  trimmed content string), preserve order, cap at MAX_MERGE. Pure —
 *  unit-testable. Malformed entries are skipped defensively. */
export function mergeMemories(lists: RecallMemory[][]): RecallMemory[] {
  const out: RecallMemory[] = [];
  const seenIds = new Set<string>();
  const seenContents = new Set<string>();
  for (const list of lists) {
    if (!Array.isArray(list)) continue;
    for (const memory of list) {
      if (memory === null || typeof memory !== "object") continue;
      if (typeof memory.content !== "string") continue;
      const id = (memory as { id?: unknown }).id;
      if (typeof id === "string" && id !== "") {
        if (seenIds.has(id)) continue;
        seenIds.add(id);
      } else {
        const content = memory.content.trim();
        if (seenContents.has(content)) continue;
        seenContents.add(content);
      }
      out.push(memory);
      if (out.length >= MAX_MERGE) return out;
    }
  }
  return out;
}
