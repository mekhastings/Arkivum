#!/bin/sh
# nightly index/reflect + backup - only when runner idle and Disk I/O low, ionice -c3
set -e
if pgrep -f "Runner.Listener" >/dev/null; then echo "runner busy, skip"; exit 0; fi
ionice -c3 nice -n19 sqlite3 /srv/ark-memory/memory.db "PRAGMA optimize; PRAGMA wal_checkpoint(TRUNCATE);"
ionice -c3 nice -n19 tar -czf /srv/backups/ark-memory-$(date +%F).tar.gz -C /srv ark-memory/memory.db || true
# export markdown snapshot (read-only). Since Phase 0 F1, /export requires the
# API key; source the service env file when provisioned (open-server fallback
# when ARK_API_KEY is unset keeps this working in dev).
if [ -r /etc/ark-memory/ark-memory.env ]; then . /etc/ark-memory/ark-memory.env; fi
# Write to a temp file and promote only on success: a failed curl (e.g. 401
# from a misprovisioned key) must not leave an empty .md backup behind.
if [ -n "$ARK_API_KEY" ]; then
  ionice -c3 curl -sf -H "X-API-Key: $ARK_API_KEY" "http://127.0.0.1:8765/export?format=md" -o /srv/backups/.ark-memory-$(date +%F).md.tmp || true
else
  ionice -c3 curl -sf "http://127.0.0.1:8765/export?format=md" -o /srv/backups/.ark-memory-$(date +%F).md.tmp || true
fi
if [ -s /srv/backups/.ark-memory-$(date +%F).md.tmp ]; then
  mv /srv/backups/.ark-memory-$(date +%F).md.tmp /srv/backups/ark-memory-$(date +%F).md
else
  rm -f /srv/backups/.ark-memory-$(date +%F).md.tmp
  echo "export failed or empty; backup skipped" >&2
fi

# FTS5 delete trigger fires automatically on DELETE from memories table
sqlite3 /srv/ark-memory/memory.db "DELETE FROM memories WHERE ttl_seconds IS NOT NULL AND created_at + ttl_seconds < strftime('%s','now');" || true
sqlite3 /srv/ark-memory/memory.db "PRAGMA fts5_optimize(memories_fts);" || true
