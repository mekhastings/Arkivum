/**
 * patterns.ts — command-class rules for ark-recall-hook (WP-T spike).
 *
 * Pure module: no I/O, no plugin API. Exercised directly by tests.mjs.
 *
 * Rule order matters: matches() returns the FIRST hit, so narrower classes
 * are listed before the broad `deploy` class. Patterns are intentionally
 * coarse — over-matching only costs one recall lookup (advisory injection),
 * it never blocks or mutates anything (oracle ruling, CLASS 1).
 */

export interface PatternRule {
  /** Stable rule id, used for reporting/dedup documentation. */
  id: string;
  /** Case-insensitive matcher over a shell command string. */
  re: RegExp;
}

export const RULES: readonly PatternRule[] = [
  { id: "remote-exec", re: /\b(ssh|scp|rsync)\b/i },
  {
    // Design regex verbatim; `git push --force` matches via the `push`
    // alternative (any `git push` matches, with or without --force).
    id: "git-destructive",
    re: /git\s+(push|reset\s+--hard|clean\s+-\w*f|checkout\s+--\s*\.)/i,
  },
  {
    id: "http-mutate",
    re: /curl\b[\s\S]*(?:-X\s*(?:POST|PUT|DELETE|PATCH)|--data|\s-d(?![\w-]))/i,
  },
  {
    // Design regex verbatim: only `rm -rf`-family flag orderings and the
    // PowerShell Remove-Item form. `rm -fr` is NOT matched (documented in
    // README, "not-in-spike").
    id: "fs-destructive",
    re: /rm\s+-[rR][fF]|Remove-Item\s+.*-Recurse\s+.*-Force/i,
  },
  { id: "deploy", re: /\bdeploy\b/i },
];

export interface MatchResult {
  id: string;
}

/** Returns the first matching rule's id, or null when the command class is inert. */
export function matches(command: string): MatchResult | null {
  for (const rule of RULES) {
    if (rule.re.test(command)) {
      return { id: rule.id };
    }
  }
  return null;
}
