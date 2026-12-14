# WP-B1: local-first embedding routing in app.embed_texts.
# MODE/LOCAL_TIMEOUT_S are module constants (env is read at import), so tests
# control them via monkeypatch.setattr on the app module — not via env vars.
# pytest asyncio_mode=auto (pyproject) — no decorators needed.
import time

import pytest

import ark_memory.app as app_module
import ark_memory.embed_local as embed_local_module


@pytest.fixture
def reset_embed_state(monkeypatch):
    """Reset module-global breaker/client state — it leaks between tests."""
    monkeypatch.setattr(app_module, "_embed_state", {"failures": 0, "open_until": 0.0})
    monkeypatch.setattr(app_module, "_embed_client", None)
    monkeypatch.setattr(app_module, "MODE", "remote")
    monkeypatch.setattr(app_module, "LOCAL_TIMEOUT_S", 10.0)
    return app_module


class _FakeResponse:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return {"data": self._data}


class _FakeClient:
    """Stands in for httpx.AsyncClient on the remote leg."""

    def __init__(self, data):
        self._data = data
        self.calls = []

    async def post(self, url, json=None):
        self.calls.append((url, json))
        return _FakeResponse(self._data)


def _remote_data(n, dim=4):
    return [{"index": i, "embedding": [float(i) + 0.1] * dim} for i in range(n)]


async def test_auto_mode_local_ok_skips_remote(reset_embed_state, monkeypatch):
    """auto + working local: result comes from embed_local, remote untouched."""
    app = reset_embed_state
    vecs = [[0.1] * 4, [0.2] * 4]
    monkey_calls = []

    def fake_embed(texts):
        monkey_calls.append(list(texts))
        return vecs

    # monkeypatch the attribute on the shared embed_local module — app.
    # embed_local is the same module object (from ark_memory import embed_local).
    # Must use monkeypatch (not raw setattr/del) so the attribute is restored.
    monkeypatch.setattr(embed_local_module, "embed_queries", fake_embed)
    app_module.MODE = "auto"
    result = await app.embed_texts(["a", "b"])
    assert result == vecs
    assert monkey_calls == [["a", "b"]]
    # remote leg never exercised: client would have been created on any touch
    assert app_module._embed_client is None


async def test_remote_mode_never_calls_local(reset_embed_state, monkeypatch):
    """remote (default): local leg skipped entirely, legacy path exercised."""
    app = reset_embed_state

    def recorder(texts):
        raise AssertionError("embed_local.embed_queries must not run in remote mode")

    monkeypatch.setattr(embed_local_module, "embed_queries", recorder)

    remote_vecs = [[0.1] * 4, [1.1] * 4]  # matches _remote_data: embedding = index + 0.1
    fake = _FakeClient(_remote_data(2))
    monkeypatch.setattr(app_module, "_embed_client", fake)

    app_module.MODE = "remote"
    result = await app.embed_texts(["a", "b"])

    # pinned assertion: result equals the remote vectors (sorted by index)
    assert result == remote_vecs
    assert len(fake.calls) == 1
    assert fake.calls[0][0] == f"{app_module._EMBED_URL}/v1/embeddings"


async def test_local_mode_fail_returns_none_without_remote(reset_embed_state, monkeypatch):
    """local + failing local: None returned, remote never touched."""
    app = reset_embed_state

    def boom(texts):
        raise RuntimeError("model exploded")

    monkeypatch.setattr(embed_local_module, "embed_queries", boom)

    app_module.MODE = "local"
    result = await app.embed_texts(["a"])

    assert result is None
    assert app_module._embed_client is None  # remote leg never reached


async def test_auto_mode_timeout_falls_through_to_remote(reset_embed_state, monkeypatch):
    """auto + local timeout: wait_for fires, remote path delivers the result."""
    app = reset_embed_state

    def slow_embed(texts):
        time.sleep(0.3)  # sync sleep inside the to_thread worker
        return [[9.9] * 4]

    monkeypatch.setattr(embed_local_module, "embed_queries", slow_embed)

    remote_vecs = [[0.1] * 4, [1.1] * 4]  # matches _remote_data: embedding = index + 0.1
    fake = _FakeClient(_remote_data(2))
    monkeypatch.setattr(app_module, "_embed_client", fake)

    app_module.MODE = "auto"
    app_module.LOCAL_TIMEOUT_S = 0.05  # 0.3s worker >> 0.05s guard
    result = await app.embed_texts(["a", "b"])

    assert result == remote_vecs
    assert len(fake.calls) == 1


async def test_empty_texts_short_circuits(reset_embed_state, monkeypatch):
    """Guard parity: empty input returns [] before any routing."""
    app = reset_embed_state

    def recorder(texts):
        raise AssertionError("embed_queries must not run for empty input")

    monkeypatch.setattr(embed_local_module, "embed_queries", recorder)
    app_module.MODE = "auto"
    assert await app.embed_texts([]) == []
    assert app_module._embed_client is None


def test_mode_default_is_local_at_import(monkeypatch):
    """MODE reads ARK_EMBED_MODE at import time with default "local"
    (app.py:93). The shared module object is mutated by the routing tests
    above (and restored per-test by monkeypatch), so the import-time
    contract is pinned by re-executing the module source in an isolated
    namespace with the env var controlled -- no subprocess, no reliance on
    whatever ARK_EMBED_MODE happened to be set when the session imported."""
    import importlib.util
    import inspect

    monkeypatch.delenv("ARK_EMBED_MODE", raising=False)
    spec = importlib.util.spec_from_file_location(
        "ark_memory.app_import_default_probe", inspect.getfile(app_module)
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.MODE == "local"

    # the env var is honored at import when present (contract symmetry)
    monkeypatch.setenv("ARK_EMBED_MODE", "remote")
    spec2 = importlib.util.spec_from_file_location(
        "ark_memory.app_import_default_probe_env", inspect.getfile(app_module)
    )
    mod2 = importlib.util.module_from_spec(spec2)
    spec2.loader.exec_module(mod2)
    assert mod2.MODE == "remote"