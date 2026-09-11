"""Purge SIT data from the DEV database.

There is NO DELETE route on the server (openapi has retain/recall/ego only),
so purge runs as sqlite on the dev host itself — never over the wire, never
against prod. Read-only listing works from here; deletion prints the exact
command to run on memory-server.

Usage:
  python tests/sit/purge_sit.py --prefix sit-            # list only (safe, from here)
  python tests/sit/purge_sit.py --prefix sit-20260911    # narrow to one run
  # then on memory-server (dev host):
  sqlite3 /opt/ark-memory-dev/memory.db "DELETE FROM memories WHERE namespace LIKE 'sit-%';"
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import httpx  # noqa: E402

BASE_URL = os.getenv("ARK_SIT_URL", "http://127.0.0.1:8766").rstrip("/")
if ":8765" in BASE_URL:
    raise SystemExit(f"refusing prod target: {BASE_URL}")


def main() -> int:
    ap = argparse.ArgumentParser(description="List SIT rows on dev (purge runs on memory-server)")
    ap.add_argument("--prefix", default="sit-", help="namespace prefix to match")
    ap.add_argument("--limit", type=int, default=50, help="rows to preview")
    args = ap.parse_args()

    r = httpx.get(f"{BASE_URL}/export", params={"format": "json"}, timeout=30)
    r.raise_for_status()
    rows = [m for m in r.json() if str(m.get("namespace", "")).startswith(args.prefix)]
    print(f"{len(rows)} memories with prefix {args.prefix!r} on {BASE_URL}")
    for m in rows[: args.limit]:
        print(f"  {m.get('namespace')} {m.get('tier')} {m.get('id')} {str(m.get('content'))[:80]}")
    if len(rows) > args.limit:
        print(f"  ... and {len(rows) - args.limit} more")
    if rows:
        print("\nTo purge, run ON memory-server (dev host only):")
        print(f"  sqlite3 /opt/ark-memory-dev/memory.db "
              f"\"DELETE FROM memories WHERE namespace LIKE '{args.prefix}%';\"")
        print("NOTE: memories_fts has an insert-only trigger — run REINDEX memories_fts after.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
