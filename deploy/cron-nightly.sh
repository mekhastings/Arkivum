#!/bin/sh
# nightly index/reflect + backup - only when runner idle and Disk I/O low, ionice -c3
set -e
if pgrep -f "Runner.Listener" >/dev/null; then echo "runner busy, skip"; exit 0; fi
ionice -c3 nice -n19 sqlite3 /opt/ark-memory/memory.db "PRAGMA optimize; PRAGMA wal_checkpoint(TRUNCATE);"
ionice -c3 nice -n19 tar -czf /var/backups/ark-memory/ark-memory-$(date +%F).tar.gz -C /srv ark-memory/memory.db || true
# export markdown snapshot (read-only). Since Phase 0 F1, /export requires the
# API key; source the service env file when provisioned (open-server fallback
# when ARK_API_KEY is unset keeps this working in dev).
if [ -r /etc/ark-memory/ark-memory.env ]; then . /etc/ark-memory/ark-memory.env; fi
# Write to a temp file and promote only on success: a failed curl (e.g. 401
# from a misprovisioned key) must not leave an empty .md backup behind.
if [ -n "$ARK_API_KEY" ]; then
  ionice -c3 curl -sf -H "X-API-Key: $ARK_API_KEY" "http://127.0.0.1:8765/export?format=md" -o /var/backups/ark-memory/.ark-memory-$(date +%F).md.tmp || true
else
  ionice -c3 curl -sf "http://127.0.0.1:8765/export?format=md" -o /var/backups/ark-memory/.ark-memory-$(date +%F).md.tmp || true
fi
if [ -s /var/backups/ark-memory/.ark-memory-$(date +%F).md.tmp ]; then
  mv /var/backups/ark-memory/.ark-memory-$(date +%F).md.tmp /var/backups/ark-memory/ark-memory-$(date +%F).md
else
  rm -f /var/backups/ark-memory/.ark-memory-$(date +%F).md.tmp
  echo "export failed or empty; backup skipped" >&2
fi

# FTS5 delete trigger fires automatically on DELETE from memories table
sqlite3 /opt/ark-memory/memory.db "DELETE FROM memories WHERE ttl_seconds IS NOT NULL AND created_at + ttl_seconds < strftime('%s','now');" || true
# Phase 2: tombstone GC -- hard-delete rows tombstoned longer than the 90-day
# restore window. Single source of truth: ark_memory.tombstone_gc (busy_timeout,
# PRAGMA foreign_keys=ON orphan cleanup, pre-v4 no-op guard, fixture-timestamp
# tests in tests/test_tombstones.py). FTS delete trigger fires per row; vec0
# orphans heal on the next server-side resync.
ionice -c3 nice -n19 python3 -m ark_memory.tombstone_gc /opt/ark-memory/memory.db || true
sqlite3 /opt/ark-memory/memory.db "PRAGMA fts5_optimize(memories_fts);" || true
