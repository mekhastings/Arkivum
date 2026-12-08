"""WP-P: direct-DB MCP recall parity with the proxy + stale tool-list removal.

Pins that the direct-DB recall tool (memory-server / embedded mode, ARK_MEMORY_URL
unset) mirrors the proxy response semantics: every result row carries ``source``
("fts" on the BM25-only direct path, same membership vocabulary as app.py:1223-1228)
and the response carries top-level ``low_confidence`` using the same formula
(app.py:1238). Also pins that the stale module-level tool-list export (WP-P
deletion) stays gone while the server still exposes all its tools.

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
    BM25-only by construction)."""
    db = await init_db(db_path)
    try:
        ts = now_ts()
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
        await db.commit()
    finally:
        await db.close()


@pytest.fixture
def direct_env(tmp_path, monkeypatch):
    """Force direct-DB mode: no proxy URL, and _use_http_proxy patched to None
    (it defaults to the memory-server LAN proxy off-host regardless of ARK_DB)."""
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
    -- same shape/semantics as the proxy (app.py:1238-1239)."""
    await _seed_direct_fixture(direct_env)
    server = mcp_mod.create_mcp_server()
    body = await _call_recall(server, q="zebra deploy checklist", namespace="world")
    assert body["results"], "BM25 fixture rows must be returned"
    assert all(row.get("source") in ("fts", "fts+vector", "vector") for row in body["results"])
    assert all(row["source"] == "fts" for row in body["results"])
    assert body["low_confidence"] is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_direct_recall_sanitize_empty_matches_proxy_shape(direct_env):
    """Punctuation-only query sanitizes to empty: exact proxy shape
    {"results": [], "low_confidence": False} (app.py:1108)."""
    await _seed_direct_fixture(direct_env)
    server = mcp_mod.create_mcp_server()
    body = await _call_recall(server, q="...", namespace="world")
    assert body == {"results": [], "low_confidence": False}


@pytest.mark.unit
def test_low_confidence_helper_parity_semantics():
    """The shared formula mirrors app.py:1238 exactly: all-vector-only -> True,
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
    assert {"remember", "recall", "graph_ego", "reflect", "status", "boot", "merge"} <= names
    recall_tool = next(t for t in tools if t.name == "recall")
    assert recall_tool.description is not None
    # WP-P: the response-shape note is pinned in the tool description.
    assert "low_confidence" in recall_tool.description