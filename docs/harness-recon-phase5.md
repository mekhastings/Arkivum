# Harness recon: hermes / Antigravity (agy) / pi — context-injection surfaces

Date: 2026-12-07 · Machine: dev-workstation (Windows) · Every claim below is backed by a
directory listing or file read captured on that date. Canonical record reference:
[record_schema.md](record_schema.md). Server: `http://127.0.0.1:8765`
(serves `/hook.py`, `/skill.md`, `/install.py`).

Per the hardening plan (Phase 5 step 3): recon first, then copy-paste snippets
referencing the canonical doc — deliberately **no generated packs** for these
frameworks (doc-sync liability).

Arkivum integration primitives (all frameworks share these):

```bash
# session start (~10ms)
python -m ark_memory.hook --boot --namespace world --limit 10
# per prompt, before the LLM call (~15ms); prints "Relevant memories:" to stdout
python -m ark_memory.hook --prompt "<the user's message>"
# env: ARK_MEMORY_URL=http://127.0.0.1:8765  (optional ARK_PROJECT=slug)
```

---

## 1. Hermes — no pre-prompt hook surface; an ark-pm plugin exists

Evidence (verified listings):

- `D:\hermes` contains only `data\` and `install.ps1` — an installed runtime,
  not a config home (no README/package.json/src).
- `$env:USERPROFILE\.hermes` contains `chrome-debug\`, `plans\`, `profiles\`,
  `.env`, `state.db.bak` — no `settings.json`, no hooks/rules surface.
- `$env:USERPROFILE\hermes-data` contains `plugins\ark-pm\`:
  - `skills\memory_read.py`, `skills\memory_write.py` — callable skills that
    read/write Arkivum memories **via a local SQLite file**
    (`ArkivumDatabase`, default `./arkivum.db`) with tier/access-control
    checks (`lib\scope.py`), plus `lib\` (database/memory/scope/versioning/
    audit), `schema.sql`, and three `.db` files.
  - `D:\hermesProjects\Arkivum` also exists: a historical workspace checkout
    (`planning_retro.md` references it), not a live config.

**Conclusion:** no pre-prompt hook or rules surface is observable on this
machine. The ark-pm plugin IS an Arkivum-related tooling surface, but note
two caveats before adopting it: (1) it is not a pre-prompt injection
mechanism (skills must be invoked explicitly), and (2) its direct local-DB
access diverges from the shared-server single-writer architecture — evaluate
whether it targets a stale local copy (`schema.sql` + tmp `.db` files suggest
a prototype) before wiring anything through it.

**Fallback recommendation:** wherever hermes exposes instructions (a rules file,
system-prompt appendix, or manual workflow), point it at the skill:

```text
Arkivum shared memory is available. At session start run:
  python -m ark_memory.hook --boot --namespace world --limit 10
Before answering, run:
  python -m ark_memory.hook --prompt "<the user's message>"
Use the printed "Relevant memories:" lines as context.
Reference: https://github.com/mekhastings/Arkivum (docs/record_schema.md,
skill served at http://127.0.0.1:8765/skill.md).
```

---

## 2. Antigravity (agy) — user-level surface NOT found; use workspace rules

Evidence (verified listings):

- `$env:USERPROFILE\.antigravity` contains `extensions\` (VS Code-fork extension
  installs: golang.go, clangd, python, docker, containers, ruby-lsp…),
  `argv.json`, `extensions\extensions.json` — IDE application data, no agent
  hook surface.
- `$env:USERPROFILE\.antigravity-ide` contains `extensions\`, `argv.json` — same.
- This workspace has `.agents\skills\ark-memory\SKILL.md` but **no** rules
  directory yet.

**Conclusion:** Antigravity is a VS Code fork; its context-injection convention
is workspace-level rules markdown (path convention varies by version —
`.agents/rules/` or `.agent/rules/`; **verify against your Antigravity
version**). No user-profile hook exists.

**Recommended snippet** — create `.agents/rules/arkivum-memory.md` in each
workspace (plain markdown; no templating required):

```markdown
# Arkivum shared memory

At session start, run and treat stdout as session context:
  python -m ark_memory.hook --boot --namespace world --limit 10

Before answering a user request, run and use the output:
  python -m ark_memory.hook --prompt "<the user's message verbatim>"

Memories print as "Relevant memories:" lines; never invent memory content.
Record decisions worth keeping via the skill (remember/recall/boot tools) or
POST http://127.0.0.1:8765/api/retain.
Full record reference: docs/record_schema.md.
```

---

## 3. Pi — no injection surface observable; version 1.5.0

Evidence (verified listings):

- `$env:USERPROFILE\.pi\agent` contains `bin\`, `install\`, `sessions\`,
  `auth.json` (secrets — not read), `models-store.json`, `settings.json`.
- `settings.json` contains exactly `{"lastChangelogVersion": "1.5.0"}` →
  pi 1.5.0; it is not a hook surface.
- No `~\.pi\extensions` directory exists; no extension sources are installed
  at the user level, so no extension API could be observed from disk.

**Conclusion:** pi may support extensions/skills in some versions, but nothing
on this machine exposes a pre-prompt injection surface. (`models-store.json`
configures model capacity such as `contextWindow` — that is a capacity knob,
**not** an injection mechanism; do not treat it as one.)

**Fallback recommendation:** same workspace-rules snippet as Antigravity above
(pi honors AGENTS.md-style instruction files in recent versions — verify
against `pi --help` / your version), or wrap the two hook commands in a shell
alias the user invokes at session start.

---

## Summary

| Framework | Hook surface found | Evidence basis | Recommendation |
|---|---|---|---|
| hermes | No pre-prompt surface (ark-pm plugin = local-DB skills, see caveats) | `D:\hermes` = data+installer; `~\.hermes` no settings; `~\hermes-data\plugins\ark-pm` exists | Evaluate ark-pm caveats, else rules-file pointer (snippet §1) |
| Antigravity | No (user-level) | `~\.antigravity*` = VS Code-fork app data | Workspace rules file `.agents/rules/arkivum-memory.md` (snippet §2) |
| pi | No (none installed) | `~\.pi\agent` has settings/models/sessions only; pi 1.5.0 | Workspace-rules snippet (§2) or session-start alias |

All three land on the same fallback: a plain-markdown rules pointer plus the two
stdlib hook commands. When any framework later ships a real pre-prompt hook
surface, the snippet to wire is the `--boot` / `--prompt` pair above; the
canonical record reference is `docs/record_schema.md`.