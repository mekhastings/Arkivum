# WP-B2: breaker accounting inside embed_texts for the local-first leg.
# Normative truth table (plan v4):
#   row1 local ok            -> vectors, breaker heals (reset failures/open_until)
#   row2 local fail          -> +1 (all modes), fall through to remote (auto)
#   row3 remote fail         -> +1 more (total +2 in auto; +1 remote-only) -> None
#   row4 breaker open        -> None with ZERO I/O (no model load, no network)
#   row5 texts == []         -> [] passthrough, no counting
# pytest asyncio_mode=auto (pyproject) — no decorators needed.
import time

import pytest

import ark_memory.app as app_module
import ark_memory.embed_local as embed_local_module


@pytest.fixture
def reset_embed_state(monkeypatch):
    """Fresh breaker/client state per test — module globals leak otherwise."""
    monkeypatch.setattr(app_module, "_embed_state", {"failures": 0, "open_until": 0.0})
    monkeypatch.setattr(app_module, "_embed_client", None)
    monkeypatch.setattr(app_module, "MODE", "auto")
    monkeypatch.setattr(app_module, "LOCAL_TIMEOUT_S", 10.0)
    return app_module


class _FakeResponse:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return {"data": self._data}


class _FakeRemote:
    """Stands in for httpx.AsyncClient on the remote leg; records every call."""

    def __init__(self, data=None, exc=None):
        self._data = data if data is not None else [
            {"index": 0, "embedding": [0.1, 0.2]}
        ]
        self._exc = exc
        self.calls = []

    async def post(self, url, json=None):
        self.calls.append((url, json))
        if self._exc is not None:
            raise self._exc
        return _FakeResponse(self._data)


def _tripwire_local(monkeypatch):
    """Local stub that fails the test outright if the breaker let it run."""

    def boom(texts):
        raise AssertionError("embed_local.embed_queries must not run (breaker open)")

    monkeypatch.setattr(embed_local_module, "embed_queries", boom)


# --- row 1: local ok ---------------------------------------------------------

async def test_row1_local_ok_returns_vectors_no_remote(reset_embed_state, monkeypatch):
    app = reset_embed_state
    vecs = [[0.5] * 4]

    def fake_embed(texts):
        return vecs

    monkeypatch.setattr(embed_local_module, "embed_queries", fake_embed)
    app.MODE = "auto"
    result = await app.embed_texts(["x"])
    assert result == vecs
    assert app._embed_client is None  # remote leg never created -> never touched
    assert app._embed_state["failures"] == 0
    assert app._embed_state["open_until"] == 0.0


async def test_row1_local_ok_heals_prior_failures(reset_embed_state, monkeypatch):
    """Recorded deviation: plan row 1 says '+0'; heal-to-zero is parity with
    the remote success reset — assert it explicitly."""
    app = reset_embed_state
    app._embed_state["failures"] = 3  # pre-existing damage from earlier fails

    monkeypatch.setattr(embed_local_module, "embed_queries", lambda texts: [[0.1] * 4])
    app.MODE = "auto"
    result = await app.embed_texts(["x"])
    assert result == [[0.1] * 4]
    assert app._embed_state["failures"] == 0
    assert app._embed_state["open_until"] == 0.0


# --- row 2: local fail -> remote succeeds ------------------------------------

async def test_row2_local_fail_falls_through_to_remote(reset_embed_state, monkeypatch):
    """Local fail counts ONE; remote success then HEALS it back to 0, so the
    literal '+1' is transient — what is observable here is: remote was tried
    exactly once and its vectors win. The durable +2 accounting (local fail +
    remote fail) is asserted in test_row3."""
    app = reset_embed_state

    def boom(texts):
        raise RuntimeError("boom")

    monkeypatch.setattr(embed_local_module, "embed_queries", boom)
    fake = _FakeRemote()
    monkeypatch.setattr(app_module, "_embed_client", fake)
    app.MODE = "auto"

    result = await app.embed_texts(["x"])
    assert result == [[0.1, 0.2]]
    assert len(fake.calls) == 1  # remote-tried exactly once
    assert app._embed_state["failures"] == 0  # healed by the remote success


# --- row 3: remote fail after local fail (and remote-only) -------------------

async def test_row3_auto_local_fail_plus_remote_fail_counts_two(reset_embed_state, monkeypatch):
    app = reset_embed_state

    def boom(texts):
        raise RuntimeError("boom")

    monkeypatch.setattr(embed_local_module, "embed_queries", boom)
    fake = _FakeRemote(exc=RuntimeError("remote down"))
    monkeypatch.setattr(app_module, "_embed_client", fake)
    app.MODE = "auto"

    result = await app.embed_texts(["x"])
    assert result is None
    assert len(fake.calls) == 1
    assert app._embed_state["failures"] == 2  # local +1, remote +1


async def test_row3_remote_only_fail_counts_one(reset_embed_state, monkeypatch):
    app = reset_embed_state
    _tripwire_local(monkeypatch)  # remote mode must never reach the local leg

    fake = _FakeRemote(exc=RuntimeError("remote down"))
    monkeypatch.setattr(app_module, "_embed_client", fake)
    app.MODE = "remote"

    result = await app.embed_texts(["x"])
    assert result is None
    assert len(fake.calls) == 1
    assert app._embed_state["failures"] == 1


# --- row 4: breaker open -> zero I/O -----------------------------------------

async def test_row4_breaker_open_no_io(reset_embed_state, monkeypatch):
    app = reset_embed_state
    app._embed_state["failures"] = app._BREAKER_THRESHOLD  # == 5
    app._embed_state["open_until"] = time.monotonic() + 60.0

    _tripwire_local(monkeypatch)
    fake = _FakeRemote()
    monkeypatch.setattr(app_module, "_embed_client", fake)
    app.MODE = "auto"

    result = await app.embed_texts(["x"])
    assert result is None
    assert fake.calls == []  # no network I/O
    assert app._embed_state["failures"] == app._BREAKER_THRESHOLD  # +0 counted


# --- row 5: empty input passthrough ------------------------------------------

async def test_row5_empty_texts_passthrough(reset_embed_state, monkeypatch):
    app = reset_embed_state
    app._embed_state["failures"] = 2  # must stay untouched

    def recorder(texts):
        raise AssertionError("embed_local.embed_queries must not run for empty input")

    monkeypatch.setattr(embed_local_module, "embed_queries", recorder)
    fake = _FakeRemote()
    monkeypatch.setattr(app_module, "_embed_client", fake)
    app.MODE = "auto"

    assert await app.embed_texts([]) == []
    assert fake.calls == []
    assert app._embed_state["failures"] == 2  # no counting on passthrough


# --- row 2 variant: timeout-as-fail -------------------------------------------

async def test_row2_local_timeout_falls_through_to_remote(reset_embed_state, monkeypatch):
    app = reset_embed_state

    def slow_embed(texts):
        time.sleep(0.3)  # sync sleep inside the to_thread worker
        return [[9.9] * 4]

    monkeypatch.setattr(embed_local_module, "embed_queries", slow_embed)
    fake = _FakeRemote()
    monkeypatch.setattr(app_module, "_embed_client", fake)
    app.MODE = "auto"
    app.LOCAL_TIMEOUT_S = 0.05  # 0.3s worker >> 0.05s guard -> TimeoutError

    result = await app.embed_texts(["x"])
    # Timeout counts ONE toward the breaker, then remote success heals it.
    assert result == [[0.1, 0.2]]
    assert len(fake.calls) == 1
    assert app._embed_state["failures"] == 0