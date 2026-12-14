"""Phase 3 consolidation worker tests (plan 3.4 criteria 1-2, 3.5).

Hermetic: NO network, NO fastembed. ``consolidate._embed_texts`` is
monkeypatched with deterministic vectors (identical unit vectors -> sim
1.0 cluster; orthogonal outliers stay separate). The LLM is a fake
``ark_memory.llm_client`` module injected via sys.modules -- the real
llm_client.py is a concurrent Phase 3 deliverable, and consolidation must
work (and be testable) with or without it on disk; consolidate._synthesize
does a function-scoped ``from ark_memory import llm_client`` so the
injected module is what ``llm_client.complete`` resolves to.

Fixture builds a tmp file DB through the production path (init_db +
apply_schema_migration), mirrors tests/test_merge_apply.py. The config
section is pinned via a tmp heuristics file + ``consolidate._CONFIG_PATH``
monkeypatch so the tests are green whether or not the concurrent worker has
landed the "consolidate" keys in the real heuristics_config.json. Nothing
here ever touches a DB outside tmp_path.
"""
import asyncio
import json
import sqlite3
import sys
import time
import types

import pytest

import ark_memory
from ark_memory import consolidate, merge_apply
from ark_memory.db import init_db
from ark_memory.schema_migration import _MIGRATIONS, apply_schema_migration

pytestmark = pytest.mark.unit

DAY = 86400.0
SYNTH = "SYNTHESIZED SUMMARY OF THREE RELATED CLAIMS"


# --- helpers / fixtures ------------------------------------------------------


@pytest.fixture
def db(tmp_path, monkeypatch):
    """v8 tmp file DB + isolated state file + pinned consolidate config."""
    path = str(tmp_path / "ark_consolidate_test.db")

    async def _build():
        handle = await init_db(path)
        await handle.close()
        await asyncio.to_thread(apply_schema_migration, path)

    asyncio.run(_build())
    config = tmp_path / "heuristics_test.json"
    config.write_text(json.dumps({
        "consolidate": {
            "cluster_min_sim": 0.80,
            "cluster_min_size": 3,
            "defer_backoff_nights": 7,
        }
    }), encoding="utf-8")
    monkeypatch.setattr(consolidate, "_CONFIG_PATH", str(config))
    monkeypatch.setenv("ARK_CONSOLIDATE_STATE", str(tmp_path / "consolidate_state.json"))
    monkeypatch.delenv("ARK_CONSOLIDATE_ENABLED", raising=False)
    conn = sqlite3.connect(path)
    yield path, conn
    conn.close()


def _add_memory(conn, mid, content, namespace="world", tier="episodic",
                deleted_at=None, superseded_by=None):
    ts = time.time()
    conn.execute(
        "INSERT INTO memories(id, tier, namespace, agent, kind, content,"
        " metadata_json, importance, frequency, created_at, updated_at,"
        " deleted_at, superseded_by) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (mid, tier, namespace, "test", "note", content, None,
         0.5, 0, int(ts), int(ts), deleted_at, superseded_by),
    )
    conn.commit()


def _patch_embed(monkeypatch, counter=None):
    """Deterministic embedding seam: 'dupe...' -> [1,0], anything else ->
    [0,1]. Three dupe rows cluster at sim 1.0; outliers never reach
    cluster_min_size. ``counter`` (optional list) records call counts."""
    def fake(texts):
        if counter is not None:
            counter.append(len(texts))
        return [[1.0, 0.0] if t.startswith("dupe") else [0.0, 1.0] for t in texts]

    monkeypatch.setattr(consolidate, "_embed_texts", fake)


def _patch_llm(monkeypatch, result):
    """Fake ark_memory.llm_client module in sys.modules; ``complete`` records
    every call. Returns the call list."""
    calls = []

    def complete(messages, max_tokens=None):
        calls.append({"messages": messages, "max_tokens": max_tokens})
        return result

    fake = types.ModuleType("ark_memory.llm_client")
    fake.complete = complete
    monkeypatch.setitem(sys.modules, "ark_memory.llm_client", fake)
    monkeypatch.setattr(ark_memory, "llm_client", fake, raising=False)
    return calls


def _summaries(conn):
    return conn.execute(
        "SELECT id, tier, namespace, agent, kind, content, metadata_json,"
        " importance, frequency, vec FROM memories WHERE agent='consolidate'"
    ).fetchall()


def _member(conn, mid):
    return conn.execute(
        "SELECT consolidated_at, deleted_at, superseded_by FROM memories WHERE id=?",
        (mid,),
    ).fetchone()


def _read_state(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _write_state(path, state):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f)


async def _make_v7_db(path):
    """Pre-v8 DB: raw SCHEMA via init_db, then the SAME loop
    apply_schema_migration uses but stopping at v7 -- consolidated_at is
    absent while everything else is current (tests/test_hit_counters.py
    _make_v5_db pattern). Async because callers are async tests already
    running inside the event loop (asyncio_mode=auto)."""
    handle = await init_db(path)
    await handle.close()
    conn = sqlite3.connect(path)
    try:
        cur = conn.cursor()
        for target in (2, 3, 4, 5, 6, 7):
            _MIGRATIONS[target](cur)
            cur.execute(f"PRAGMA user_version = {target}")
        conn.commit()
    finally:
        conn.close()


# --- 1. migration v8 ----------------------------------------------------------


async def test_v8_migration_adds_consolidated_at_idempotent(tmp_path):
    """v7 DB -> apply_schema_migration adds memories.consolidated_at (NULL
    on pre-existing rows), bumps user_version to >= 8, and a second run is a
    safe no-op (tests/test_hit_counters.py migration pattern, copied not
    imported)."""
    path = str(tmp_path / "v8_migration.db")
    await _make_v7_db(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO memories(id, tier, namespace, agent, kind, content,"
            " metadata_json, importance, frequency, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("legacy-row", "episodic", "world", None, "note", "pre-v8 row",
             None, 0.5, 0, int(time.time()), int(time.time())),
        )
        conn.commit()
    finally:
        conn.close()

    await asyncio.to_thread(apply_schema_migration, path)

    conn = sqlite3.connect(path)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(memories)")}
        assert "consolidated_at" in cols
        assert conn.execute("PRAGMA user_version").fetchone()[0] >= 8
        (consolidated_at,) = conn.execute(
            "SELECT consolidated_at FROM memories WHERE id='legacy-row'"
        ).fetchone()
        assert consolidated_at is None  # additive column: pre-existing rows NULL
    finally:
        conn.close()

    # Idempotent re-run: no-op, column + version unchanged.
    await asyncio.to_thread(apply_schema_migration, path)
    conn = sqlite3.connect(path)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(memories)")}
        assert "consolidated_at" in cols
        assert conn.execute("PRAGMA user_version").fetchone()[0] >= 8
    finally:
        conn.close()


# --- 2. criterion 1: clustered rows -> one summary with provenance ------------


def test_criterion1_cluster_synthesizes_summary(db, monkeypatch):
    """3 clustered episodic rows -> exactly 1 new summary row whose
    metadata_json.provenance lists the 3 member ids; all 3 members have
    consolidated_at set; members are NOT tombstoned and NOT superseded.
    Tombstoned/superseded/non-episodic look-alikes and a 2-row outlier
    cluster are excluded."""
    path, conn = db
    _patch_embed(monkeypatch)
    calls = _patch_llm(monkeypatch, SYNTH)
    for i in range(3):
        _add_memory(conn, f"dupe{i}", f"dupe row {i} about the zebra deploy")
    # Excluded decoys that would otherwise join the sim-1.0 cluster.
    _add_memory(conn, "dupe-dead", "dupe row but tombstoned", deleted_at=time.time())
    _add_memory(conn, "dupe-super", "dupe row but superseded", superseded_by="other")
    _add_memory(conn, "dupe-working", "dupe row but working tier", tier="working")
    # Outliers: mutual sim 1.0 but only 2 members < cluster_min_size 3.
    _add_memory(conn, "outlier-a", "quarterly budget review notes")
    _add_memory(conn, "outlier-b", "unrelated planning ramblings")

    stats = consolidate.run(path)

    assert stats["summaries"] == 1
    assert len(calls) == 1  # exactly one LLM call for the one big cluster
    rows = _summaries(conn)
    assert len(rows) == 1
    (sid, tier, ns, agent, kind, content, meta_json, importance, frequency, vec) = rows[0]
    assert len(sid) == 12  # uuid4-hex[:12], mirrors ark_memory.db.new_id
    assert tier == "episodic" and ns == "world" and agent == "consolidate"
    assert kind == "note" and content == SYNTH
    meta = json.loads(meta_json)
    assert sorted(meta["provenance"]) == ["dupe0", "dupe1", "dupe2"]
    assert meta["synthesis"] is True
    assert importance == 0.5 and frequency == 1 and vec is None
    for mid in ("dupe0", "dupe1", "dupe2"):
        consolidated_at, deleted_at, superseded_by = _member(conn, mid)
        assert consolidated_at is not None  # member stamped
        assert deleted_at is None           # NEVER tombstoned
        assert superseded_by is None        # NEVER superseded
    for oid in ("outlier-a", "outlier-b", "dupe-dead", "dupe-super", "dupe-working"):
        assert _member(conn, oid)[0] is None  # untouched


# --- 3. criterion 2: LLM None -> defer, backoff, retry ------------------------


def test_criterion2_llm_none_defers_and_backs_off(db, monkeypatch):
    """complete -> None: zero new rows, zero exceptions, main exit 0, state
    file records the deferral; an immediate second run skips the cluster
    WITHOUT calling the stub; once the backoff window has passed (state
    rewind) it retries."""
    path, conn = db
    _patch_embed(monkeypatch)
    calls = _patch_llm(monkeypatch, None)
    for i in range(3):
        _add_memory(conn, f"dupe{i}", f"dupe row {i}")
    state_file = consolidate._state_path(path)

    rc = consolidate.main(["prog", path])
    assert rc == 0  # all-deferred run is still SUCCESS
    assert len(calls) == 1
    assert _summaries(conn) == []  # NOTHING written to memories
    for i in range(3):
        assert _member(conn, f"dupe{i}")[0] is None  # members unstamped

    state = _read_state(state_file)
    key = consolidate._cluster_key(["dupe0", "dupe1", "dupe2"])
    assert state[key]["attempts"] == 1
    assert abs(state[key]["last_try"] - time.time()) < 60

    # Immediate second run: inside the 7-night window -> stub NOT called.
    rc = consolidate.main(["prog", path])
    assert rc == 0
    assert len(calls) == 1
    assert _summaries(conn) == []

    # Backoff expiry (state manipulation): rewind last_try past the window.
    state[key]["last_try"] -= 8 * DAY
    _write_state(state_file, state)
    rc = consolidate.main(["prog", path])
    assert rc == 0
    assert len(calls) == 2  # retried after the window passed
    state = _read_state(state_file)
    assert state[key]["attempts"] == 2  # still deferred -> counter incremented


def test_criterion2_embed_failure_skips_namespace_degrades_open(db, monkeypatch):
    """Embed failure skips the namespace (logged), never crashes, exit 0,
    and does not pollute the deferral state."""
    path, conn = db
    for i in range(3):
        _add_memory(conn, f"dupe{i}", f"dupe row {i}")

    def boom(texts):
        raise RuntimeError("fastembed unavailable")

    monkeypatch.setattr(consolidate, "_embed_texts", boom)
    calls = _patch_llm(monkeypatch, SYNTH)

    stats = consolidate.run(path)
    assert stats["skipped_namespaces"] == 1
    assert stats["summaries"] == 0 and stats["deferred"] == 0
    assert calls == []
    assert _summaries(conn) == []


# --- 4. criterion 2b: pre-v8 DB skips gracefully ------------------------------


async def test_pre_v8_db_skips_gracefully(tmp_path, monkeypatch):
    """No consolidated_at column (pre-v8 DB) -> consolidation skips that DB
    with a log line, exit 0, no LLM call, no writes."""
    path = str(tmp_path / "prev8.db")
    await _make_v7_db(path)
    monkeypatch.setenv("ARK_CONSOLIDATE_STATE", str(tmp_path / "state.json"))
    monkeypatch.delenv("ARK_CONSOLIDATE_ENABLED", raising=False)
    _patch_embed(monkeypatch)
    calls = _patch_llm(monkeypatch, SYNTH)

    rc = consolidate.main(["prog", path])

    assert rc == 0
    assert calls == []
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 0
    finally:
        conn.close()


# --- 5. merge safety net -------------------------------------------------------


def test_merge_safety_net_invoked_and_failure_nonfatal(db, monkeypatch):
    """run() invokes merge_apply.run (spy), and a merge_apply failure is
    logged but never aborts consolidation (the cluster still synthesizes)."""
    path, conn = db
    seen = []

    def spy(db_path_arg, *args, **kwargs):
        seen.append(db_path_arg)
        return {"applied": 0}

    monkeypatch.setattr(merge_apply, "run", spy)
    _patch_embed(monkeypatch)
    _patch_llm(monkeypatch, SYNTH)
    for i in range(3):
        _add_memory(conn, f"dupe{i}", f"dupe row {i}")

    consolidate.run(path)
    assert seen == [path]

    # Second pass: merge_apply explodes -> consolidation still succeeds.
    def boom(*args, **kwargs):
        raise RuntimeError("merge worker down")

    monkeypatch.setattr(merge_apply, "run", boom)
    for i in range(3, 6):
        _add_memory(conn, f"dupe{i}", f"dupe row {i}")

    stats = consolidate.run(path)
    assert stats["merged"] is None       # net failure recorded, not raised
    assert stats["summaries"] == 1       # consolidation proceeded anyway
    assert len(_summaries(conn)) == 2


# --- 6. CLI surface -------------------------------------------------------------


def test_cli_main_returns_zero_and_disabled_env_does_no_work(db, monkeypatch):
    path, conn = db
    embed_calls = []
    _patch_embed(monkeypatch, counter=embed_calls)
    calls = _patch_llm(monkeypatch, SYNTH)
    for i in range(3):
        _add_memory(conn, f"dupe{i}", f"dupe row {i}")

    assert consolidate.main(["prog", path]) == 0
    assert len(_summaries(conn)) == 1

    # Disabled: exit 0 and NO work (no embed, no LLM, no writes).
    monkeypatch.setenv("ARK_CONSOLIDATE_ENABLED", "false")
    for i in range(3, 6):
        _add_memory(conn, f"dupe{i}", f"dupe row {i}")
    assert consolidate.main(["prog", path]) == 0
    assert len(_summaries(conn)) == 1
    assert len(calls) == 1
    assert len(embed_calls) == 1  # only the first (enabled) run embedded


def test_cli_missing_db_is_usage_error(monkeypatch):
    monkeypatch.delenv("ARK_DB", raising=False)
    assert consolidate.main(["prog"]) == 2


# --- 7. config loader + corrupt state (guarded loaders) ------------------------


def test_load_consolidate_config_defaults_when_keys_or_file_absent(tmp_path):
    defaults = {
        "cluster_min_sim": consolidate.DEFAULT_CLUSTER_MIN_SIM,
        "cluster_min_size": consolidate.DEFAULT_CLUSTER_MIN_SIZE,
        "defer_backoff_nights": consolidate.DEFAULT_DEFER_BACKOFF_NIGHTS,
    }
    # Missing file -> defaults.
    assert consolidate.load_consolidate_config(str(tmp_path / "nope.json")) == defaults
    # File without the "consolidate" key -> defaults.
    p = tmp_path / "no_key.json"
    p.write_text(json.dumps({"auto_merge_min_sim": 0.9}), encoding="utf-8")
    assert consolidate.load_consolidate_config(str(p)) == defaults
    # Corrupt JSON -> defaults.
    p.write_text("{not json", encoding="utf-8")
    assert consolidate.load_consolidate_config(str(p)) == defaults
    # Keys present -> values used.
    p.write_text(json.dumps({"consolidate": {
        "cluster_min_sim": 0.9, "cluster_min_size": 2, "defer_backoff_nights": 1,
    }}), encoding="utf-8")
    assert consolidate.load_consolidate_config(str(p)) == {
        "cluster_min_sim": 0.9, "cluster_min_size": 2, "defer_backoff_nights": 1,
    }
    # Partial/corrupt section -> per-key fallback to defaults.
    p.write_text(json.dumps({"consolidate": {"cluster_min_sim": "abc"}}), encoding="utf-8")
    assert consolidate.load_consolidate_config(str(p)) == defaults


def test_corrupt_state_file_degrades_open(db, monkeypatch):
    """A garbage state file is treated as empty (logged), the run still
    synthesizes, and the state file is rewritten valid on exit."""
    path, conn = db
    state_file = consolidate._state_path(path)
    with open(state_file, "w", encoding="utf-8") as f:
        f.write("{corrupt!!")
    _patch_embed(monkeypatch)
    _patch_llm(monkeypatch, SYNTH)
    for i in range(3):
        _add_memory(conn, f"dupe{i}", f"dupe row {i}")

    stats = consolidate.run(path)

    assert stats["summaries"] == 1
    state = _read_state(state_file)
    assert state == {}  # success pops the key; file rewritten as valid JSON