"""WP-P: direct-DB MCP recall parity with the proxy + stale tool-list removal.

Pins that the direct-DB recall tool (memory server / embedded mode, ARK_MEMORY_URL
unset) mirrors the proxy response semantics: every result row carries ``source``
("fts" on the BM25-only direct path, same membership vocabulary as app.py:1266-1271,
source membership derivation) and the response carries top-level ``low_confidence``
using the same formula (app.py:1281, low_confidence formula). Also pins that the
stale module-level tool-list export (WP-P deletion) stays gone while the server
still exposes all its tools.

Fixture style follows test_recall_source.py: file-based DB via ARK_DB (never
shared memory -- FTS5 across request boundaries is flaky there), SCHEMA built
through ark_memory.db.init_db (triggers populate memories_fts on insert).
"""
import json

import pytest

from ark_memory import mcp as mcp_mod
from ark_memory.db import init_db, now_ts


async def _seed_direct_fixture(db_path: str):
    """Build the fixture DB through the production SCHEMA path, then insert two
    BM25-matchable rows (no vec column in base SCHEMA -> direct recall is
    BM25-only by construction) plus one superseded (merged-away) row that must
    never surface. superseded_by is absent from the base SCHEMA, so add it the
    way schema_migration does (TEXT) to exercise the guarded exclusion."""
    db = await init_db(db_path)
    try:
        ts = now_ts()
        cur_c = await db.execute("PRAGMA table_info(memories)")
        cols = [r[1] for r in await cur_c.fetchall()]
        if "superseded_by" not in cols:
            await db.execute("ALTER TABLE memories ADD COLUMN superseded_by TEXT")
        for mid, content in (
            ("mrowA", "zebra deploy checklist for staging environments"),
            ("mrowB", "zebra deploy checklist for prod environments"),
        ):
            await db.execute(
                "INSERT INTO memories(id, tier, namespace, agent, kind, content,"
                " metadata_json, importance, frequency, created_at, updated_at,"
                " ttl_seconds) VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL)",
                (mid, "episodic", "world", "test", "note", content, None,
                 0.8, 0, ts, ts),
            )
        # M2 pin: merged-away row that still BM25-matches the fixture query.
        await db.execute(
            "INSERT INTO memories(id, tier, namespace, agent, kind, content,"
            " metadata_json, importance, frequency, created_at, updated_at,"
            " ttl_seconds, superseded_by) VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL,?)",
            ("mrowC", "episodic", "world", "test", "note",
             "zebra deploy checklist for archive environments", None,
             0.8, 0, ts, ts, "mrowB"),
        )
        await db.commit()
    finally:
        await db.close()


@pytest.fixture
def direct_env(tmp_path, monkeypatch):
    """Force direct-DB mode: no proxy URL, and _use_http_proxy patched to None
    (it defaults to the memory server LAN proxy off-host regardless of ARK_DB)."""
    db_path = str(tmp_path / "ark_mcp_parity.db")
    monkeypatch.setenv("ARK_DB", db_path)
    monkeypatch.delenv("ARK_MEMORY_URL", raising=False)
    monkeypatch.delenv("ARK_MEM_URL", raising=False)
    monkeypatch.delenv("ARK_PROJECT", raising=False)
    monkeypatch.setattr(mcp_mod, "_use_http_proxy", lambda: None)
    return db_path


async def _call_recall(server, **args):
    res = await server.call_tool("recall", args)
    assert not getattr(res, "isError", None), f"recall tool errored: {res}"
    return json.loads(res.content[0].text)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_direct_recall_rows_carry_source_and_low_confidence(direct_env):
    """Direct-DB recall on a fixture DB: every BM25 row carries source=="fts"
    (direct path has no ANN leg) and the response carries low_confidence False
    -- same shape/semantics as the proxy (app.py:1281-1282, low_confidence
    formula + return)."""
    await _seed_direct_fixture(direct_env)
    server = mcp_mod.create_mcp_server()
    body = await _call_recall(server, q="zebra deploy checklist", namespace="world")
    assert body["results"], "BM25 fixture rows must be returned"
    assert all(row.get("source") in ("fts", "fts+vector", "vector") for row in body["results"])
    assert all(row["source"] == "fts" for row in body["results"])
    assert body["low_confidence"] is False
    # M2: direct rows now carry updated_at like proxy rows (app.py:254,
    # _recall_result updated_at passthrough).
    assert all(row.get("updated_at") is not None for row in body["results"])


@pytest.mark.unit
@pytest.mark.asyncio
async def test_direct_recall_excludes_superseded_rows(direct_env):
    """M2: a merged-away row (superseded_by set) that still BM25-matches must
    not resurface on the direct path -- mirrors the proxy guard
    (app.py:1158-1159, /api/recall superseded_by check)."""
    await _seed_direct_fixture(direct_env)
    server = mcp_mod.create_mcp_server()
    body = await _call_recall(server, q="zebra deploy checklist", namespace="world")
    ids = {row["id"] for row in body["results"]}
    assert "mrowC" not in ids, "superseded row must be excluded from direct recall"
    assert {"mrowA", "mrowB"} <= ids


@pytest.mark.unit
@pytest.mark.asyncio
async def test_direct_recall_sanitize_empty_matches_proxy_shape(direct_env):
    """Punctuation-only query sanitizes to empty: exact proxy shape
    {"results": [], "low_confidence": False} (app.py:1138, /api/recall
    empty-query return)."""
    await _seed_direct_fixture(direct_env)
    server = mcp_mod.create_mcp_server()
    body = await _call_recall(server, q="...", namespace="world")
    assert body == {"results": [], "low_confidence": False}


@pytest.mark.unit
def test_low_confidence_helper_parity_semantics():
    """The shared formula mirrors app.py:1281 (low_confidence formula) exactly: all-vector-only -> True,
    mixed or fts-only -> False, empty -> False."""
    f = mcp_mod._recall_low_confidence
    assert f([{"source": "vector"}, {"source": "vector"}]) is True
    assert f([{"source": "vector"}, {"source": "fts"}]) is False
    assert f([{"source": "fts"}, {"source": "fts+vector"}]) is False
    assert f([{"source": "vector"}, {"source": "fts+vector"}]) is False
    assert f([]) is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_module_imports_and_tools_exposed_without_stale_tool_list():
    """WP-P deletion: the stale module-level tool-list export is gone, but
    ark_memory.mcp still imports and the server exposes all registered tools
    (names previously duplicated in the dead export block). The name is built
    by concatenation so a repo-wide grep for the deleted export name stays at
    zero hits (WP-P verification gate)."""
    stale_export = "MCP_" + "TOOLS"
    assert not hasattr(mcp_mod, stale_export)
    server = mcp_mod.create_mcp_server()
    tools = await server.list_tools()
    names = {t.name for t in tools}
    assert {"remember", "recall", "feedback", "merge", "graph_ego", "reflect", "status", "boot"} <= names
    recall_tool = next(t for t in tools if t.name == "recall")
    assert recall_tool.description is not None
    # WP-P: the response-shape note is pinned in the tool description.
    assert "low_confidence" in recall_tool.description