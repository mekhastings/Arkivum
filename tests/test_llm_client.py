"""Unit tests for ark_memory.llm_client (remediation plan case 3, line 114).

Criterion: ``llm_client.complete`` -- timeout, refused connection, malformed
JSON body -> all return None, never raise. Plus happy path (request shape
pinned), empty/missing content, and a stdlib-only AST guard.

Hermetic: every test runs against localhost-only sockets started in this
process (no external network, no real LLM endpoint).
"""

from __future__ import annotations

import ast
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from ark_memory import llm_client

REPO_ROOT = Path(__file__).resolve().parent.parent
CLIENT_PATH = REPO_ROOT / "ark_memory" / "llm_client.py"

MSGS = [{"role": "user", "content": "synthesize these claims"}]


def _dead_port() -> int:
    """Bind an ephemeral port and release it; connecting there gets refused."""
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _StubServer:
    """ThreadingHTTPServer on port 0 with a programmable handler."""

    def __init__(self, handler_factory):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler_factory)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def shutdown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def _chat_completion(content: str) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": content}}]}


# ---------------------------------------------------------------------------
# Criterion 3 (line 114): refused connection -> None, never raise
# ---------------------------------------------------------------------------


def test_refused_connection_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARK_LLM_URL", f"http://127.0.0.1:{_dead_port()}")
    assert llm_client.complete(MSGS) is None


# ---------------------------------------------------------------------------
# Criterion 3 (line 114): malformed JSON body -> None, never raise
# ---------------------------------------------------------------------------


def test_malformed_json_body_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"not json{{{")

        def log_message(self, *args) -> None:  # silence test output
            pass

    stub = _StubServer(Handler)
    try:
        monkeypatch.setenv("ARK_LLM_URL", stub.url)
        assert llm_client.complete(MSGS) is None
    finally:
        stub.shutdown()


# ---------------------------------------------------------------------------
# Criterion 3 (line 114): HTTP 500 -> None, never raise
# ---------------------------------------------------------------------------


def test_http_500_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.send_error(500, "stub failure")

        def log_message(self, *args) -> None:
            pass

    stub = _StubServer(Handler)
    try:
        monkeypatch.setenv("ARK_LLM_URL", stub.url)
        assert llm_client.complete(MSGS) is None
    finally:
        stub.shutdown()


# ---------------------------------------------------------------------------
# Criterion 3 (line 114): timeout -> None (socket.timeout is OSError subclass)
# ---------------------------------------------------------------------------


def test_timeout_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            import time

            time.sleep(2.0)  # longer than ARK_LLM_TIMEOUT_S
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"choices":[]}')

        def log_message(self, *args) -> None:
            pass

    stub = _StubServer(Handler)
    try:
        monkeypatch.setenv("ARK_LLM_URL", stub.url)
        monkeypatch.setenv("ARK_LLM_TIMEOUT_S", "0.2")
        assert llm_client.complete(MSGS) is None
    finally:
        stub.shutdown()


def test_timeout_env_read_at_call_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """No env set -> documented default 30.0; module has no cached value."""
    assert llm_client._timeout_s() == llm_client._DEFAULT_TIMEOUT_S
    monkeypatch.setenv("ARK_LLM_TIMEOUT_S", "1.5")
    assert llm_client._timeout_s() == 1.5
    monkeypatch.setenv("ARK_LLM_TIMEOUT_S", "garbage")
    assert llm_client._timeout_s() == llm_client._DEFAULT_TIMEOUT_S
    monkeypatch.setenv("ARK_LLM_TIMEOUT_S", "-3")
    assert llm_client._timeout_s() == llm_client._DEFAULT_TIMEOUT_S


# ---------------------------------------------------------------------------
# Happy path: valid OpenAI chat-completion JSON returns content; request shape pinned
# ---------------------------------------------------------------------------


def test_happy_path_returns_content_and_sends_correct_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            captured["path"] = self.path
            captured["content_type"] = self.headers.get("Content-Type")
            captured["body"] = json.loads(self.rfile.read(length).decode("utf-8"))
            payload = json.dumps(_chat_completion("SUMMARY: three claims merge")).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args) -> None:
            pass

    stub = _StubServer(Handler)
    try:
        monkeypatch.setenv("ARK_LLM_URL", stub.url)
        monkeypatch.setenv("ARK_LLM_MODEL", "stub-model")
        result = llm_client.complete(MSGS, max_tokens=256)
    finally:
        stub.shutdown()

    assert result == "SUMMARY: three claims merge"
    assert captured["path"] == "/v1/chat/completions"
    assert captured["content_type"] == "application/json"
    assert captured["body"] == {
        "model": "stub-model",
        "messages": MSGS,
        "max_tokens": 256,
    }


def test_trailing_slash_in_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """ARK_LLM_URL with a trailing slash must not double the slash."""
    captured: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            captured["path"] = self.path
            payload = json.dumps(_chat_completion("ok")).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args) -> None:
            pass

    stub = _StubServer(Handler)
    try:
        monkeypatch.setenv("ARK_LLM_URL", stub.url + "/")
        assert llm_client.complete(MSGS) == "ok"
        assert captured["path"] == "/v1/chat/completions"
    finally:
        stub.shutdown()


# ---------------------------------------------------------------------------
# Empty / missing / wrong-typed content -> None
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {"choices": [{"message": {"content": ""}}]},  # empty string
        {"choices": [{"message": {}}]},  # missing content key
        {"choices": [{"message": {"content": None}}]},  # null content
        {"choices": [{"message": {"content": 42}}]},  # wrong type
        {"choices": []},  # missing choices entry
        {},  # missing top-level key
    ],
)
def test_empty_or_malformed_payload_returns_none(
    monkeypatch: pytest.MonkeyPatch, payload: dict
) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:
            pass

    stub = _StubServer(Handler)
    try:
        monkeypatch.setenv("ARK_LLM_URL", stub.url)
        assert llm_client.complete(MSGS) is None
    finally:
        stub.shutdown()


# ---------------------------------------------------------------------------
# stdlib-only guard (AST scan of ark_memory/llm_client.py imports)
# ---------------------------------------------------------------------------


def test_llm_client_stdlib_only_imports() -> None:
    """llm_client imports only stdlib modules (urllib.request, json, os, logging, time...)."""
    tree = ast.parse(CLIENT_PATH.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                continue  # relative import -> in-package, skip
            if node.module:
                imported.add(node.module.split(".")[0])
    allowed = set(sys.stdlib_module_names)
    non_stdlib = imported - allowed
    assert not non_stdlib, f"llm_client.py imports non-stdlib modules: {sorted(non_stdlib)}"
    # Contract modules must actually be used.
    assert {"urllib", "json", "os", "logging"} <= imported
