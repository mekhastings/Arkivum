#!/bin/sh
# nightly index/consolidate + backup - only when runner idle and Disk I/O low, ionice -c3
# INSTALL_DIR: repo + venv + memory.db on the memory server (example default
# /opt/ark-memory). BACKUP_DIR: where nightly archives land. Override via env.
set -e
INSTALL_DIR="${ARK_INSTALL_DIR:-/opt/ark-memory}"
BACKUP_DIR="${ARK_BACKUP_DIR:-/var/backups/ark-memory}"
if pgrep -f "Runner.Listener" >/dev/null; then echo "runner busy, skip"; exit 0; fi
ionice -c3 nice -n19 sqlite3 "$INSTALL_DIR/memory.db" "PRAGMA optimize; PRAGMA wal_checkpoint(TRUNCATE);"
ionice -c3 nice -n19 tar -czf "$BACKUP_DIR/ark-memory-$(date +%F).tar.gz" -C "$(dirname "$INSTALL_DIR")" "$(basename "$INSTALL_DIR")/memory.db" || true
# export markdown snapshot (read-only). Since Phase 0 F1, /export requires the
# API key; source the service env file when provisioned (open-server fallback
# when ARK_API_KEY is unset keeps this working in dev).
if [ -r /etc/ark-memory/ark-memory.env ]; then . /etc/ark-memory/ark-memory.env; fi
# Write to a temp file and promote only on success: a failed curl (e.g. 401
# from a misprovisioned key) must not leave an empty .md backup behind.
if [ -n "$ARK_API_KEY" ]; then
  ionice -c3 curl -sf -H "X-API-Key: $ARK_API_KEY" "http://127.0.0.1:8765/export?format=md" -o "$BACKUP_DIR/.ark-memory-$(date +%F).md.tmp" || true
else
  ionice -c3 curl -sf "http://127.0.0.1:8765/export?format=md" -o "$BACKUP_DIR/.ark-memory-$(date +%F).md.tmp" || true
fi
if [ -s "$BACKUP_DIR/.ark-memory-$(date +%F).md.tmp" ]; then
  mv "$BACKUP_DIR/.ark-memory-$(date +%F).md.tmp" "$BACKUP_DIR/ark-memory-$(date +%F).md"
else
  rm -f "$BACKUP_DIR/.ark-memory-$(date +%F).md.tmp"
  echo "export failed or empty; backup skipped" >&2
fi

# FTS5 delete trigger fires automatically on DELETE from memories table
sqlite3 "$INSTALL_DIR/memory.db" "DELETE FROM memories WHERE ttl_seconds IS NOT NULL AND created_at + ttl_seconds < strftime('%s','now');" || true
# Phase 2: tombstone GC -- hard-delete rows tombstoned longer than the 90-day
# restore window. Single source of truth: ark_memory.tombstone_gc (busy_timeout,
# PRAGMA foreign_keys=ON orphan cleanup, pre-v4 no-op guard, fixture-timestamp
# tests in tests/test_tombstones.py). FTS delete trigger fires per row; vec0
# orphans heal on the next server-side resync.
ionice -c3 nice -n19 python3 -m ark_memory.tombstone_gc "$INSTALL_DIR/memory.db" || true
# Remediation Phase 1: apply merge suggestions >= auto_merge_min_sim (0.92) --
# tombstone-with-reason + weekly merged-away audit under $BACKUP_DIR. Stdlib
# module, same pattern as tombstone_gc; || true so it can never kill the run.
ionice -c3 nice -n19 python3 -m ark_memory.merge_apply "$INSTALL_DIR/memory.db" || true
# Remediation Phase 3: nightly consolidation -- safe merges + episodic
# clustering -> LLM synthesis with provenance (ark_memory.consolidate, same
# stdlib module-runner pattern). Degrades open: no LLM -> deferred clusters,
# exit 0. Kill switch: ARK_CONSOLIDATE_ENABLED=false; || true so it can never
# kill the run. Replaces the excised reflect_worker (Phase 3).
if [ "${ARK_CONSOLIDATE_ENABLED:-true}" != "false" ]; then ionice -c3 nice -n19 python3 -m ark_memory.consolidate "$INSTALL_DIR/memory.db" || true; fi
# Remediation follow-up: promote frequently-recalled, high-importance episodic
# memories to learned (nightly tier metabolism; kill switch ARK_PROMOTE_ENABLED=false).
if [ "${ARK_PROMOTE_ENABLED:-true}" != "false" ]; then ionice -c3 nice -n19 python3 -m ark_memory.promote_learned "$INSTALL_DIR/memory.db" || true; fi
sqlite3 "$INSTALL_DIR/memory.db" "PRAGMA fts5_optimize(memories_fts);" || true
