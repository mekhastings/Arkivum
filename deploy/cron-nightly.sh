#!/bin/sh
# nightly index/reflect + backup - only when runner idle and Disk I/O low, ionice -c3
set -e
if pgrep -f "Runner.Listener" >/dev/null; then echo "runner busy, skip"; exit 0; fi
ionice -c3 nice -n19 sqlite3 /opt/ark-memory/memory.db "PRAGMA optimize; PRAGMA wal_checkpoint(TRUNCATE);"
ionice -c3 nice -n19 tar -czf /var/backups/ark-memory/ark-memory-$(date +%F).tar.gz -C /srv ark-memory/memory.db || true
# export markdown snapshot (read-only)
ionice -c3 curl -s http://127.0.0.1:8765/export?format=md > /var/backups/ark-memory/ark-memory-$(date +%F).md || true

# FTS5 delete trigger fires automatically on DELETE from memories table
sqlite3 /opt/ark-memory/memory.db "DELETE FROM memories WHERE ttl_seconds IS NOT NULL AND created_at + ttl_seconds < strftime('%s','now');" || true
sqlite3 /opt/ark-memory/memory.db "PRAGMA fts5_optimize(memories_fts);" || true
