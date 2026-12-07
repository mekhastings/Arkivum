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