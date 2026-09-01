"""Minimal MCP adapter - exposes retain/recall/graph/ego as MCP tools via HTTP.

v1 uses FastMCP style over HTTP at /mcp - opencode can point mcpServers.http to it.
For stdio, run `python -m ark_memory.mcp --stdio` (not yet, HTTP first for memory-server).
"""
from __future__ import annotations

MCP_TOOLS = [
    {"name": "remember", "description": "retain memory", "inputSchema": {"type": "object", "properties": {"namespace": {"type": "string"}, "content": {"type": "string"}, "tier": {"type": "string"}, "ttl_seconds": {"type": ["integer","null"]}}, "required": ["content"]}},
    {"name": "recall", "description": "BM25 recall", "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}, "namespace": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["q"]}},
    {"name": "graph_ego", "description": "windowed graph BFS", "inputSchema": {"type": "object", "properties": {"center": {"type": "string"}, "hops": {"type": "integer"}, "limit": {"type": "integer"}}, "required": ["center"]}},
    {"name": "reflect", "description": "queue reflect synthesis (no LLM in v1, 202 pending)", "inputSchema": {"type": "object", "properties": {"namespace": {"type": "string"}, "goal": {"type": "string"}}, "required": []}},
]
