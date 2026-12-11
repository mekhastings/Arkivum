"""WP2: MCP HTTP-proxy-path errors must carry status+detail, not be masked.

Before WP2, any 4xx/5xx from the memory server raised httpx.HTTPStatusError
inside _http_get (raise_for_status), which FastMCP masked as
"Error executing tool ...". Now every _http_get proxy call site catches
HTTPStatusError and returns structured JSON ({"error": <FastAPI detail>,
"http_status": <code>, ...}) via _proxy_error_json.

Mocking style follows test_embed_breaker.py: stand in for httpx.AsyncClient
via monkeypatch, but serve REAL httpx.Response objects so raise_for_status()
raises a genuine HTTPStatusError -- only the network is faked, httpx error
semantics stay real.

Placement note: the proxy/direct parity check for the missing-center error
shape lives here (not in test_mcp_parity.py) because it pins the WP2 error
ENVELOPE across both transports and needs the httpx fake; keeping the mock
plumbing co-located avoids leaking it into the recall-parity suite.
"""
import json

import httpx
import pytest

from ark_memory import mcp as mcp_mod
from ark_memory.db import init_db


def _fake_client_factory(response):
    """Stand in for httpx.AsyncClient serving one pre-built response."""

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, params=None, headers=None):
            return response

        async def post(self, url, json=None, params=None, headers=None):
            return response

    return _FakeAsyncClient


def _json_response(status: int, detail: str, url: str = "http://ark.test/api/x"):
    return httpx.Response(status, json={"detail": detail}, request=httpx.Request("GET", url))


@pytest.fixture
def proxy_env(monkeypatch):
    """Force proxy mode: ARK_MEMORY_URL short-circuits _use_http_proxy()."""
    monkeypatch.setenv("ARK_MEMORY_URL", "http://ark.test")
    monkeypatch.delenv("ARK_MEM_URL", raising=False)
    monkeypatch.delenv("ARK_DIRECT", raising=False)
    monkeypatch.delenv("ARK_PROJECT", raising=False)


async def _call(server, name, args):
    res = await server.call_tool(name, args)
    assert not getattr(res, "isError", None), f"{name} tool errored (masking regression?): {res}"
    return json.loads(res.content[0].text)


# --- test 1: proxy 404 carries status+detail ---------------------------------

@pytest.mark.unit
@pytest.mark.asyncio
async def test_graph_ego_proxy_404_returns_structured_error(proxy_env, monkeypatch):
    """Proxy graph_ego against a server 404 {"detail": "center not found"}:
    parseable JSON with the detail and http_status -- not a masked
    "Error executing tool" (WP2)."""
    monkeypatch.setattr(httpx, "AsyncClient", _fake_client_factory(
        _json_response(404, "center not found", "http://ark.test/api/graph/ego")))
    server = mcp_mod.create_mcp_server()
    body = await _call(server, "graph_ego", {"center": "world:missing"})
    assert body["error"] == "center not found"
    assert body["http_status"] == 404
    assert body["center"] == "world:missing"


# --- test 2: parity -- proxy vs direct missing-center error shape ------------

@pytest.mark.unit
@pytest.mark.asyncio
async def test_graph_ego_proxy_and_direct_missing_center_shape_parity(tmp_path, monkeypatch):
    """Direct path returns {"error": "center not found", "center": ...};
    proxy path returns the same keys (superset: + http_status)."""
    db_path = str(tmp_path / "ark_mcp_parity_ego.db")
    await init_db(db_path)  # empty entities table -> center not found
    monkeypatch.setenv("ARK_DB", db_path)
    monkeypatch.delenv("ARK_MEMORY_URL", raising=False)
    monkeypatch.delenv("ARK_MEM_URL", raising=False)
    monkeypatch.setattr(mcp_mod, "_use_http_proxy", lambda: None)
    server = mcp_mod.create_mcp_server()
    direct = await _call(server, "graph_ego", {"center": "world:nosuch"})
    assert direct["error"] == "center not found"

    # same server instance env flipped to proxy + mocked 404
    monkeypatch.setattr(mcp_mod, "_use_http_proxy", lambda: "http://ark.test")
    monkeypatch.setattr(httpx, "AsyncClient", _fake_client_factory(
        _json_response(404, "center not found", "http://ark.test/api/graph/ego")))
    proxy = await _call(server, "graph_ego", {"center": "world:nosuch"})
    assert proxy["error"] == direct["error"]
    assert proxy["center"] == direct["center"]
    assert direct.keys() <= proxy.keys()  # proxy envelope is a superset
    assert proxy["http_status"] == 404


# --- other wrapped _http_get sites -------------------------------------------

@pytest.mark.unit
@pytest.mark.asyncio
async def test_recall_proxy_http_error_returns_structured_json(proxy_env, monkeypatch):
    monkeypatch.setattr(httpx, "AsyncClient", _fake_client_factory(
        _json_response(500, "fts boom", "http://ark.test/api/recall")))
    server = mcp_mod.create_mcp_server()
    body = await _call(server, "recall", {"q": "x"})
    assert body["error"] == "fts boom"
    assert body["http_status"] == 500


@pytest.mark.unit
@pytest.mark.asyncio
async def test_status_proxy_http_error_keeps_shape_and_adds_detail(proxy_env, monkeypatch):
    """status keeps its {"status": "proxy_error", "error": ...} shape for
    non-HTTP failures; HTTP failures now additionally carry detail+status."""
    monkeypatch.setattr(httpx, "AsyncClient", _fake_client_factory(
        _json_response(503, "warming up", "http://ark.test/healthz")))
    server = mcp_mod.create_mcp_server()
    body = await _call(server, "status", {})
    assert body["status"] == "proxy_error"
    assert body["error"] == "warming up"
    assert body["http_status"] == 503


# --- wrapped _http_post sites (same masking bug class) ------------------------

@pytest.mark.unit
@pytest.mark.asyncio
async def test_remember_proxy_422_returns_structured_json(proxy_env, monkeypatch):
    """remember proxy POST hitting a 422 {"detail": ...}: structured JSON with
    detail + http_status, tool NOT isError (WP2 fix round)."""
    monkeypatch.setattr(httpx, "AsyncClient", _fake_client_factory(
        _json_response(422, "content too long", "http://ark.test/api/retain")))
    server = mcp_mod.create_mcp_server()
    body = await _call(server, "remember", {"content": "hello @world"})
    assert body["error"] == "content too long"
    assert body["http_status"] == 422


@pytest.mark.unit
@pytest.mark.asyncio
async def test_merge_proxy_http_error_returns_structured_json(proxy_env, monkeypatch):
    """POST-site pin (merge): narrow HTTPStatusError wrap delivers the FastAPI
    detail + http_status instead of a masked "Error executing tool"."""
    monkeypatch.setattr(httpx, "AsyncClient", _fake_client_factory(
        _json_response(409, "cross-namespace merge refused", "http://ark.test/api/merge")))
    server = mcp_mod.create_mcp_server()
    body = await _call(server, "merge", {"old_id": "mA", "new_id": "mB"})
    assert body["error"] == "cross-namespace merge refused"
    assert body["http_status"] == 409


# --- descriptions match reality ----------------------------------------------

@pytest.mark.unit
@pytest.mark.asyncio
async def test_tool_descriptions_match_reality():
    server = mcp_mod.create_mcp_server()
    tools = {t.name: t for t in await server.list_tools()}
    remember_desc = tools["remember"].description or ""
    assert "promotion-only" in remember_desc  # learned tier
    assert "server-gated" in remember_desc    # core/procedural via kind
    assert "requested_tier" in remember_desc
    ego_desc = tools["graph_ego"].description or ""
    assert "{namespace}:{mention}" in ego_desc
    assert "@mentions" in ego_desc
    assert "no edge writer" in ego_desc