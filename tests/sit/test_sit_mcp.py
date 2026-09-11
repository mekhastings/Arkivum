"""SIT: MCP path — stdio server (the transport agents use) proxying to dev :8766.

NOTE: the server-mounted /mcp HTTP endpoint on dev currently 500s on both
POST initialize and SSE GET (found 2026-09-11). That is a dev-instance bug for
a separate fix — this test covers the working stdio -> HTTP-proxy path and
deliberately does NOT assert on /mcp/ over HTTP.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from .conftest import make_token, sit_ns

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class StdioMCP:
    def __init__(self, base_url: str):
        env = dict(os.environ)
        env["ARK_MEMORY_URL"] = base_url
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "ark_memory.mcp", "--stdio"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, cwd=REPO_ROOT, env=env,
        )
        self._id = 0

    def _send(self, method: str, params: dict | None = None, expect_reply: bool = True):
        self._id += 1
        msg = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            msg["params"] = params
        assert self.proc.stdin
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        if not expect_reply:
            return None
        assert self.proc.stdout
        for _ in range(20):  # skip server->client notices until our reply id arrives
            line = self.proc.stdout.readline()
            assert line, "no reply from MCP stdio server"
            msg = json.loads(line)
            if msg.get("id") == self._id:
                return msg
        raise AssertionError("MCP stdio server never answered our request id")

    def __enter__(self):
        init = self._send("initialize", {"protocolVersion": "2024-11-05",
                                         "capabilities": {},
                                         "clientInfo": {"name": "sit", "version": "0.1"}})
        assert "result" in init, f"init failed: {str(init)[:300]}"
        self._send("notifications/initialized", {}, expect_reply=False)
        return self

    def call(self, tool: str, arguments: dict) -> dict:
        res = self._send("tools/call", {"name": tool, "arguments": arguments})
        assert "result" in res, f"tool {tool} failed: {str(res)[:300]}"
        assert not res["result"].get("isError"), f"tool {tool} error: {str(res)[:300]}"
        return res["result"]

    def __exit__(self, *exc):
        try:
            self.proc.kill()
        except Exception:
            pass


def test_mcp_stdio_remember_recall(base_url, run_id):
    ns = sit_ns(run_id, "mcp")
    token = make_token("mcp")
    with StdioMCP(base_url) as mcp:
        tools = mcp._send("tools/list")
        names = [t["name"] for t in tools["result"]["tools"]]
        assert "remember" in names and "recall" in names, f"missing tools: {names}"

        mcp.call("remember", {"namespace": ns, "tier": "episodic",
                              "content": f"SIT MCP sentinel {token} via stdio tool path"})
        out = mcp.call("recall", {"q": token, "namespace": ns})
        texts = [b.get("text", "") for b in out.get("content", [])]
        assert any(token in t for t in texts), f"MCP recall missed token: {str(texts)[:300]}"


@pytest.mark.skip(reason="server /mcp HTTP mount 500s on dev — tracked separately, see module docstring")
def test_mcp_http_mount(client):
    raise NotImplementedError
