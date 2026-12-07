# Heuristic Management Admin Guide

This guide explains how tiering and maintenance heuristics actually work in
Arkivum. (Rewritten 2026-12-07, Phase 0 F4: the previous version documented
`auto_retain` patterns and namespace mappings that no code has ever read.)

## Overview

Every memory is stored in exactly one tier: `working`, `episodic`, `learned`,
`core`, `procedural`. Retain (`POST /api/retain`) decides the stored tier with
a hybrid policy (decision D5, "Option C"):

- **Explicit `working` / `episodic`** from the client: honored as-is. The
  `working` tier is the TTL scratch path (`ttl_seconds` hides expired rows
  from recall/boot automatically).
- **`core` / `procedural`**: server-gated via `kind` only. A client-specified
  `tier: "core"` is logged and ignored; set `kind: "core"` (or
  `kind: "procedural"`) instead.
- **`learned`**: promotion-only. Never settable at retain; client values are
  logged and ignored. Promotion is driven by frequency/importance thresholds
  (see below).

The retain response always reports the tier actually stored (`tier` field),
so clients never have to guess. Ignored client tiers are logged at INFO
(`retain: ignoring client tier=...`).

## Configuration: what is live vs. dead

`ark_memory/heuristics_config.json` exists but is **almost entirely dead**:
no code path loads it today.

- Live thresholds live in code: `tiering.py`
  (`identify_content_type`: importance > 0.8 AND frequency >= 3 -> learned)
  and `migration.py` (`PROMOTION_THRESHOLD = 3`).
- `decay_rate` in the config is reserved for Phase 4 of the hardening plan
  (recency component of boot ranking + archival sweep signal). It is not
  wired yet; editing it changes nothing.
- The `weights`, `promotion_thresholds`, and `audit_log_path` sections are
  documentation-only until a phase wires them. Do not expect edits there to
  take effect.

## Tier migrations (CLI)

`ark_memory/migration.py` is a standalone batch CLI (never imported by the
server): `python -m ark_memory.migration <db_path> <namespace1,namespace2>
[--dry-run]`. It moves `working -> episodic` and promotes
`episodic -> learned` when `frequency >= 3`, logging each action to the
`migration_audit` table (created by `db.py` SCHEMA; F2 fixed the previously
missing table whose INSERT failures were silently swallowed).

Note: nothing in the running server increments `memories.frequency` yet
(retain hardcodes frequency 1 for tier decisions), so Heuristic A only fires
for rows whose frequency was set out-of-band. Real frequency tracking is a
Phase 4 item.

## Privacy at ingest (Phase 1)

`POST /api/retain` scrims secrets before storage (decision D3: scrim-only,
never reject -- the hook spool retries 4xx forever). The pinned pattern
inventory (v1, `ark_memory/redaction.py`) covers PEM private keys, AWS
access keys, GitHub tokens (`ghp_`/`github_pat_`), `sk-` API keys, generic
`Bearer` tokens, and long hex secrets; matches become greppable
`[REDACTED:<TYPE>]` tokens and the response carries an additive
`redacted: true` flag. The pattern list is extensible without code changes:
point `ARK_REDACT_PATTERNS` at a JSON file of `{"name", "regex"}` entries.
Filesystem paths are deliberately NOT scrimmed at ingest (false positives
on ordinary memories); path stripping stays at inject time
(`hook._clean_content`). Scrim runs before the dedup hash, so dedup
operates on stored (scrirmed) text.

`metadata.never_persist = true` is honored server-side: the retain is
refused with 422 and nothing is stored, queued, or retried. The marker is
strict -- only the JSON boolean `true` counts (`1`/`"true"` do not).
**Out of server control (documented per plan):** client-side surfaces -- the
hook's local spool (`~/.ark/spool.jsonl`) and harness session logs -- can
still contain the content before it ever reaches the server. Clear those
locally if a memory must not exist anywhere. (Note for client authors: a
422 refusal is terminal for the row -- the hook's generic spool would retry
it forever, so never-persist clients must drop the payload locally, not
rely on server retries.)

**Known limitation:** the scrim pass covers `content` only. Secrets placed
in `metadata` values are stored verbatim (the plan scoped ingest scrubbing
to content). Do not put secrets in metadata.

## Feedback dedup (F6)

`POST /api/feedback` dedups re-votes via an in-memory
`(client_ip, memory_id, hour)` table. This table **resets on restart and is
per-worker** -- acceptable for the current single-worker LAN deployment;
revisit when per-client API keys land (deferred decision D2). The importance
increment itself is a single atomic clamped UPDATE (F5), so concurrent votes
never clobber each other.

## Auth notes (F1)

`GET /export` requires the API key (it is a full memory snapshot).
`GET /healthz` stays open (liveness only, no data). The nightly backup cron
(`deploy/cron-nightly.sh`) sources `/etc/ark-memory/ark-memory.env` to pass
the key.

## Troubleshooting

- **Memory stored in an unexpected tier**: check the `tier` field in the
  retain response, then the server log for `ignoring client tier=`.
- **Working-tier scratch memory still visible**: verify `ttl_seconds` was
  set; recall/boot filter expired working rows automatically.
- **Feedback vote appears lost**: it may have been deduped within the same
  hour (`status: "duplicate"` in the response), or the server restarted
  (dedup table is in-memory).