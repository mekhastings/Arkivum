"""Offline unit tests for ark_memory.embed_local.

fastembed is NOT installed here; every test injects a fake ``fastembed``
module into ``sys.modules`` so no model download or network access can
happen. A fixture resets the lazy singleton (``_MODEL``/``_LOCK``) between
tests.
"""
import math
import pathlib
import sys
import threading
import types

import pytest

import ark_memory.embed_local as embed_local


def _reset(monkeypatch):
    """Fresh singleton state for one test (fastembed stubbed per-test)."""
    monkeypatch.setattr(embed_local, "_MODEL", None)
    monkeypatch.setattr(embed_local, "_LOCK", threading.Lock())
    return embed_local


def _install_fake_fastembed(monkeypatch, *, init_raises=False, embed_fn=None, counter=None):
    """Inject a fake fastembed module; counts TextEmbedding constructions."""

    class TextEmbedding:
        def __init__(self, model_name=None, cache_dir=None):
            if counter is not None:
                counter["constructions"] += 1
            if init_raises:
                raise RuntimeError("fake fastembed init failure")

        def embed(self, texts):
            if embed_fn is not None:
                return embed_fn(list(texts))
            return [[0.0] * 3 for _ in texts]

    fake = types.ModuleType("fastembed")
    fake.TextEmbedding = TextEmbedding
    monkeypatch.setitem(sys.modules, "fastembed", fake)
    return TextEmbedding


def test_singleton_identity(monkeypatch):
    el = _reset(monkeypatch)
    counter = {"constructions": 0}
    _install_fake_fastembed(monkeypatch, counter=counter)
    m1 = el._get_model()
    m2 = el._get_model()
    assert m1 is m2
    assert counter["constructions"] == 1


def test_prefix_branch(monkeypatch):
    el = _reset(monkeypatch)
    seen = []

    def record(texts):
        seen.append(list(texts))
        return [[1.0] for _ in texts]

    _install_fake_fastembed(monkeypatch, embed_fn=record)
    el.embed_passages(["x"])
    el.embed_queries(["x"])
    # Trailing space is significant: exact prefixed strings.
    assert seen[0] == ["search_document: x"]
    assert seen[1] == ["search_query: x"]
    assert seen[0][0].startswith("search_document: ")
    assert seen[1][0].startswith("search_query: ")


def test_unit_norm(monkeypatch):
    el = _reset(monkeypatch)
    _install_fake_fastembed(monkeypatch, embed_fn=lambda texts: [[3.0, 4.0] for _ in texts])
    vec = el.embed_passages(["x"])[0]
    assert abs(math.sqrt(sum(x * x for x in vec)) - 1.0) < 1e-3


def test_guard_no_network(monkeypatch, tmp_path):
    # Prove the guard path never needs the network.
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))

    el = _reset(monkeypatch)
    counter = {"constructions": 0}
    _install_fake_fastembed(monkeypatch, init_raises=True, counter=counter)

    # (b) empty input passthrough constructs no model at all
    assert el.embed_passages([]) == []
    assert el.embed_queries([]) == []
    assert counter["constructions"] == 0

    # (a) model construction failure -> is_available() is False
    assert el.is_available() is False


def test_import_rule():
    # grep-style guard: embed_local must never import app (ruff
    # forbidden-import plugin unavailable). Comments stripped so the
    # rule header comment itself does not trip the check.
    src = pathlib.Path(embed_local.__file__).read_text(encoding="utf-8")
    code_lines = []
    for line in src.splitlines():
        if line.strip().startswith("#"):
            continue
        code_lines.append(line.split("#", 1)[0])
    code = "\n".join(code_lines)
    for bad in ("import ark_memory.app", "from ark_memory.app", "from .app", "import app"):
        assert bad not in code
