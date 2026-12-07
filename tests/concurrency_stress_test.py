"""Phase 3 concurrency gate (D1) -- expanded stress harness.

Plan requirement: run against a faithful replica of the live memory-server
config (the real app's get_db applies the production HDD_PRAGMAS; HDD-class
commit latency is injected at the aiosqlite layer) with the extended
scenarios:
  S1  mixed load: N=8 agents doing retain/recall/feedback concurrently
  S2  kill-mid-write: in-flight retains cancelled mid-transaction
  S3  disk-full simulation: INSERT fault injection + recovery check

Pass criteria (plan Phase 3 gate):
  * zero lost writes (every 201'd id present, no stray stress rows)
  * zero clobbered importance (single-vote memories land at 0.55 exactly)
  * recall p95 < 500 ms under load
  * no busy_timeout expiry ("database is locked") errors
  * integrity_check + FTS5 integrity-check clean after kills/faults
  * disk-full faults surface as 5xx with no partial rows, then recovery

Usage: python tests/concurrency_stress_test.py [--agents 8] [--ops 30]
       [--latency-ms 5] [--skip S2,S3]
Exit code 0 = gate PASS, 1 = FAIL. Archive stdout as the decision artifact
(docs/stress-gate-phase3-*.md).
"""
import argparse
import asyncio
import os
import platform
import random
import sqlite3
import sys
import tempfile
import time
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import aiosqlite
from httpx import ASGITransport, AsyncClient

_real_connect = aiosqlite.connect
APP = None  # set in run() after env is configured


def make_connect(latency_ms: float, fail_inserts: int = 0):
    """Wrap aiosqlite.connect: HDD-class commit latency + optional INSERT
    fault injection (disk-full simulation). Returns (connect, state)."""
    state = {"fail_inserts": fail_inserts}

    def connect(*args, **kwargs):
        conn = _real_connect(*args, **kwargs)
        orig_execute = conn.execute
        orig_commit = conn.commit

        async def execute(sql, *a, **k):
            if (state["fail_inserts"] > 0
                    and sql.lstrip().upper().startswith("INSERT INTO MEMORIES")):
                state["fail_inserts"] -= 1
                raise aiosqlite.OperationalError("database or disk is full")
            return await orig_execute(sql, *a, **k)

        async def commit():
            if latency_ms > 0:
                await asyncio.sleep(random.uniform(0.0, latency_ms / 1000.0))
            return await orig_commit()

        conn.execute = execute
        conn.commit = commit
        return conn

    return connect, state


def sql(db_path, q, args=()):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(q, args).fetchall()
    finally:
        conn.close()


async def scenario_mixed_load(client, db_path, agents, ops, report):
    async def agent(aid):
        mine = []
        fed_local = set()
        for i in range(ops):
            pick = random.random()
            try:
                if pick < 0.6:
                    content = f"stress corpus s1agent {aid} op {i} {uuid.uuid4().hex[:10]}"
                    r = await client.post("/api/retain", json={
                        "namespace": "world", "content": content,
                        "agent": f"s1agent-{aid}"})
                    if r.status_code == 201:
                        mine.append(r.json()["id"])
                    else:
                        report["errors"].append(f"retain -> {r.status_code}: {r.text[:120]}")
                elif pick < 0.9:
                    t0 = time.perf_counter()
                    r = await client.get("/api/recall",
                                         params={"q": "stress corpus", "limit": 5})
                    report["recall_ms"].append((time.perf_counter() - t0) * 1000.0)
                    if r.status_code != 200:
                        report["errors"].append(f"recall -> {r.status_code}")
                elif mine:
                    mid = random.choice(mine)
                    if mid in fed_local:
                        continue
                    fed_local.add(mid)
                    r = await client.post("/api/feedback",
                                          json={"memory_id": mid, "score": 1.0})
                    if r.status_code == 200:
                        report["fed"].add(mid)
                    else:
                        report["errors"].append(f"feedback -> {r.status_code}")
            except Exception as exc:
                msg = str(exc)
                report["errors"].append(f"agent {aid}: {msg}")
                if "locked" in msg.lower():
                    report["locked"] += 1
            await asyncio.sleep(random.uniform(0.001, 0.01))
        report["ids"].extend(mine)

    await asyncio.gather(*(agent(a) for a in range(agents)))

    rows = sql(db_path, "SELECT id, importance FROM memories WHERE agent LIKE 's1agent-%'")
    in_db = {r[0]: r[1] for r in rows}
    expected = set(report["ids"])
    report["lost_writes"] = sorted(expected - set(in_db))
    report["stray_rows"] = sorted(set(in_db) - expected)
    # zero clobbered importance: exactly one +1 vote on the 0.5 default
    # lands at 0.55; any deviation is a clobber (F5 read-then-write race).
    report["clobbered"] = [
        mid for mid in sorted(report["fed"])
        if mid in in_db and abs((in_db[mid] if in_db[mid] is not None else 0.5) - 0.55) > 1e-6
    ]
    ms = sorted(report["recall_ms"])
    report["recall_p95_ms"] = ms[max(0, int(len(ms) * 0.95) - 1)] if ms else float("inf")


async def scenario_kill_mid_write(client, db_path, report):
    tasks = [
        asyncio.create_task(client.post("/api/retain", json={
            "namespace": "world",
            "content": f"stress corpus s2kill candidate {k} {uuid.uuid4().hex[:8]}",
            "agent": "s2kill"}))
        for k in range(6)
    ]
    await asyncio.sleep(0.03)  # let some reach mid-transaction
    for t in tasks[:3]:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)

    r = await client.get("/api/recall", params={"q": "stress corpus"})
    report["s2_healthy_after"] = r.status_code == 200

    conn = sqlite3.connect(db_path)
    try:
        report["s2_integrity"] = conn.execute("PRAGMA integrity_check").fetchone()[0]
        try:
            conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('integrity-check')")
            report["s2_fts_ok"] = True
        except sqlite3.DatabaseError as exc:
            report["s2_fts_ok"] = False
            report["errors"].append(f"S2 FTS integrity: {exc}")
    finally:
        conn.close()


async def scenario_disk_full(db_path, report):
    patched, _state = make_connect(latency_ms=0.0, fail_inserts=3)
    aiosqlite.connect = patched
    try:
        before = sql(db_path, "SELECT COUNT(*) FROM memories")[0][0]
        codes = []
        async with AsyncClient(
                transport=ASGITransport(app=APP, raise_app_exceptions=False),
                base_url="http://test") as ac:
            for k in range(3):
                r = await ac.post("/api/retain", json={
                    "namespace": "world",
                    "content": f"stress corpus s3full probe {k} {uuid.uuid4().hex[:8]}",
                    "agent": "s3full"})
                codes.append(r.status_code)
        after = sql(db_path, "SELECT COUNT(*) FROM memories")[0][0]
        report["s3_codes"] = codes
        report["s3_no_partial"] = after == before
    finally:
        aiosqlite.connect = _real_connect

    # recovery once the "disk" is back
    async with AsyncClient(
            transport=ASGITransport(app=APP, raise_app_exceptions=False),
            base_url="http://test") as ac:
        r = await ac.post("/api/retain", json={
            "namespace": "world",
            "content": f"stress corpus s3 recovery probe {uuid.uuid4().hex[:8]}",
            "agent": "s3full"})
        report["s3_recovered"] = r.status_code == 201


async def run(args):
    global APP
    tmp = tempfile.mkdtemp(prefix="ark_stress_")
    db_path = os.path.join(tmp, "stress.db")
    os.environ["ARK_DB"] = db_path
    os.environ.pop("ARK_API_KEY", None)
    os.environ.pop("ARK_MEMORY_URL", None)

    aiosqlite.connect, _ = make_connect(args.latency_ms)
    try:
        # Fidelity (review M2): build the DB through the production migration
        # path so retain's dedup SELECT, the superseded/tombstone filters and
        # the importance-weighted ORDER BY branch all execute under load.
        # Documented fidelity limit: recall's embedder/ANN branch stays dark
        # -- no row ever gets a vec without the lifespan maintenance loop,
        # and the embedder service is out of scope for this replica.
        from ark_memory.db import init_db
        from ark_memory.schema_migration import apply_schema_migration
        _db = await init_db(db_path)
        await _db.close()
        await asyncio.to_thread(apply_schema_migration, db_path)
        from ark_memory.app import app  # imported after ARK_DB is set
        APP = app
        report = {"ids": [], "fed": set(), "errors": [], "locked": 0, "recall_ms": []}
        async with AsyncClient(
                transport=ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://test") as ac:
            await scenario_mixed_load(ac, db_path, args.agents, args.ops, report)
            if "S2" not in args.skip:
                await scenario_kill_mid_write(ac, db_path, report)
            if "S3" not in args.skip:
                await scenario_disk_full(db_path, report)
    finally:
        aiosqlite.connect = _real_connect
    return report


def verdict(report, args):
    checks = [
        ("zero lost writes", not report["lost_writes"]),
        ("no stray stress rows", not report["stray_rows"]),
        ("zero clobbered importance", not report["clobbered"]),
        (f"recall p95 < 500ms (p95={report.get('recall_p95_ms', -1):.1f}ms)",
         report.get("recall_p95_ms", 1e9) < 500.0),
        ("no busy_timeout expiry errors", report["locked"] == 0),
        ("zero unexpected errors", not report["errors"]),
    ]
    if "S2" not in args.skip:
        checks += [
            ("S2 server healthy after kills", report.get("s2_healthy_after", False)),
            ("S2 integrity_check ok", report.get("s2_integrity") == "ok"),
            ("S2 FTS5 integrity-check ok", report.get("s2_fts_ok", False)),
        ]
    if "S3" not in args.skip:
        checks += [
            ("S3 faults surfaced as 5xx", all(c >= 500 for c in report.get("s3_codes", []))),
            ("S3 no partial rows", report.get("s3_no_partial", False)),
            ("S3 recovers after fault clears", report.get("s3_recovered", False)),
        ]
    print("\n=== GATE CHECKS ===")
    for name, ok in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
    if report["errors"]:
        print(f"\n--- first errors ({len(report['errors'])} total) ---")
        for e in report["errors"][:10]:
            print(f"  {e}")
    if report["lost_writes"]:
        print(f"\nlost writes: {report['lost_writes'][:10]}")
    if report["clobbered"]:
        print(f"\nclobbered importance: {report['clobbered'][:10]}")
    return all(ok for _, ok in checks)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--agents", type=int, default=8)
    ap.add_argument("--ops", type=int, default=30)
    ap.add_argument("--latency-ms", type=float, default=5.0,
                    help="uniform(0, ms) sleep injected before every commit "
                         "(HDD-class fsync simulation)")
    ap.add_argument("--skip", default="", help="comma list of scenarios to skip, e.g. S2,S3")
    args = ap.parse_args()
    args.skip = {s.strip().upper() for s in args.skip.split(",") if s.strip()}

    print("=== Phase 3 concurrency gate (D1) ===")
    print(f"host={platform.node()} python={platform.python_version()} "
          f"sqlite={sqlite3.sqlite_version} platform={platform.platform()}")
    print(f"agents={args.agents} ops/agent={args.ops} "
          f"commit-latency=uniform(0,{args.latency_ms})ms skip={sorted(args.skip) or '-'}")
    report = asyncio.run(run(args))
    print(f"\nS1: {len(report['ids'])} retains, {len(report['fed'])} single-vote feedbacks, "
          f"{len(report['recall_ms'])} recall samples")
    ok = verdict(report, args)
    print(f"\nVERDICT: {'PASS' if ok else 'FAIL'}")
    sys.stdout.flush()
    # Hard exit: aiosqlite worker threads (incl. any left by S2's cancelled
    # mid-write tasks) are non-daemon and would otherwise keep the interpreter
    # alive after the verdict -- the harness is one-shot, so exit explicitly.
    os._exit(0 if ok else 1)


if __name__ == "__main__":
    main()
