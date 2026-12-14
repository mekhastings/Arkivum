"""Embed client protocol tests (llama-swap OpenAI /v1/embeddings).

The live embedder is llama-swap, which serves the OpenAI-compatible
/v1/embeddings and auto-loads the alias named in the model field. These tests
pin the URL, request shape, index-ordered parsing, and the None-on-failure
contract that recall's BM25-only fallback depends on. No network needed:
httpx.MockTransport intercepts at the transport layer.
"""
import json

import httpx
import pytest

from ark_memory import app as app_mod


@pytest.fixture(autouse=True)
def _remote_mode(monkeypatch):
    """Every test in this file pins the REMOTE httpx leg through
    MockTransport. Phase 2 flipped the ARK_EMBED_MODE default to "local",
    where the local fastembed leg succeeds first and the MockTransport
    handler never fires; pinning MODE="remote" keeps the tested contract
    (URL, request shape, index ordering, None-on-failure) on the remote
    path -- no real network, no ONNX."""
    monkeypatch.setattr(app_mod, "MODE", "remote")


def _patch(monkeypatch, handler):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(app_mod, "_embed_client", client)
    monkeypatch.setattr(app_mod, "_embed_state", {"failures": 0, "open_until": 0.0})


async def test_embed_texts_openai_protocol_and_ordering(monkeypatch):
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "embedding": [0.5, 0.5, 0.0]},
                    {"index": 0, "embedding": [1.0, 0.0, 0.0]},
                ]
            },
        )

    _patch(monkeypatch, handler)
    vecs = await app_mod.embed_texts(["first", "second"])
    assert seen["url"].endswith("/v1/embeddings")
    assert seen["body"]["model"] == app_mod._EMBED_MODEL
    assert seen["body"]["input"] == ["first", "second"]
    # Output order follows the response index, not arrival order.
    assert vecs == [[1.0, 0.0, 0.0], [0.5, 0.5, 0.0]]


async def test_embed_texts_single_input_uses_same_shape(monkeypatch):
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1, 0.9]}]})

    _patch(monkeypatch, handler)
    vecs = await app_mod.embed_texts(["solo"])
    assert seen["body"]["input"] == ["solo"]
    assert vecs == [[0.1, 0.9]]


async def test_embed_texts_http_error_returns_none(monkeypatch):
    def handler(request):
        return httpx.Response(500, text="boom")

    _patch(monkeypatch, handler)
    assert await app_mod.embed_texts(["a"]) is None


async def test_embed_texts_empty_short_circuits(monkeypatch):
    def handler(request):  # pragma: no cover - must never be called
        raise AssertionError("empty input must not hit the network")

    _patch(monkeypatch, handler)
    assert await app_mod.embed_texts([]) == []