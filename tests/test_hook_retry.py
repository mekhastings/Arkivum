"""Finding 1: cold-start retry semantics in recall()/boot() (no network; urlopen mocked).

- Timeout-shaped failures (raw TimeoutError, or URLError wrapping one) get
  exactly ONE retry per process at _RETRY_TIMEOUT=4.0, reusing the same
  urllib.request.Request object.
- Server answers (HTTPError, e.g. 401 after key rotation) degrade immediately
  and are NEVER retried -- HTTPError subclasses URLError, so it is caught first.
- URLError with any other reason (ConnectionRefusedError, DNS) is never
  retried: it fails fast.
- The one-retry budget is process-wide: once spent in recall(), boot() (or a
  later recall()) gets no retry either. Module state is reset before every
  case by the fixture below.
"""
import json
import socket
import urllib.error
import urllib.request

import pytest

from ark_memory import hook


class _FakeResp:
    def __init__(self, body: dict):
        self._body = json.dumps(body).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


PAYLOAD = {
    "results": [
        {"id": "m1", "namespace": "world", "content": "hi", "importance": 0.9}
    ]
}


@pytest.fixture(autouse=True)
def reset_retry_state():
    # locked fixture: reset module state before every case
    hook._degraded.clear()
    hook._retry_spent = False
    yield
    hook._degraded.clear()
    hook._retry_spent = False


# --- recall() ----------------------------------------------------------------


def test_recall_timeout_then_success_retries_once(monkeypatch):
    calls = []

    def fake(req, timeout=None):
        calls.append((req, timeout))
        if len(calls) == 1:
            raise TimeoutError("timed out")
        return _FakeResp(PAYLOAD)

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert hook.recall("hello") == PAYLOAD["results"]
    assert hook._degraded == []
    assert len(calls) == 2
    assert calls[0][1] == hook._TIMEOUT  # first call keeps the 0.5s cap
    assert calls[1][1] == 4.0  # retry uses the cold-start budget
    assert calls[1][0] is calls[0][0]  # same Request object reused


def test_recall_urlerror_timeout_reason_retries(monkeypatch):
    # urllib wraps connect-phase timeouts into URLError(reason=TimeoutError)
    calls = []

    def fake(req, timeout=None):
        calls.append((req, timeout))
        if len(calls) == 1:
            raise urllib.error.URLError(socket.timeout("timed out"))
        return _FakeResp(PAYLOAD)

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert hook.recall("hello") == PAYLOAD["results"]
    assert hook._degraded == []
    assert len(calls) == 2
    assert calls[1][1] == 4.0
    assert calls[1][0] is calls[0][0]


def test_recall_timeout_twice_degrades_with_last_exception(monkeypatch):
    calls = []

    def fake(req, timeout=None):
        calls.append(timeout)
        if len(calls) == 1:
            raise TimeoutError("first timeout")
        raise TimeoutError("second timeout")

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert hook.recall("hello") == []
    assert calls == [hook._TIMEOUT, 4.0]
    assert hook._degraded == ["recall: TimeoutError: second timeout"]


def test_recall_connection_refused_never_retries(monkeypatch):
    calls = []

    def fake(req, timeout=None):
        calls.append(timeout)
        raise urllib.error.URLError(ConnectionRefusedError("refused"))

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert hook.recall("hello") == []
    assert len(calls) == 1  # fails fast: no retry for non-timeout reasons
    assert len(hook._degraded) == 1
    assert hook._degraded[0].startswith("recall: URLError")


def test_recall_http_401_degrades_without_retry(monkeypatch):
    calls = []

    def fake(req, timeout=None):
        calls.append(timeout)
        raise urllib.error.HTTPError(
            "http://fake/api/recall", 401, "Unauthorized", {}, None
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    out = hook.recall("hello")  # no exception may escape
    assert out == []
    assert len(calls) == 1  # server answered: degrade at once, never retry
    assert len(hook._degraded) == 1
    assert hook._degraded[0].startswith("recall: HTTPError")


def test_recall_retry_budget_is_process_wide(monkeypatch):
    def timeout(req, timeout=None):
        raise TimeoutError("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", timeout)
    assert hook.recall("hello") == []  # spends the one retry
    assert hook._retry_spent is True

    calls = []

    def counted(req, timeout=None):
        calls.append(timeout)
        raise TimeoutError("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", counted)
    assert hook.recall("hello") == []
    assert len(calls) == 1  # budget spent: no second retry in this process
    assert len(hook._degraded) == 2


# --- boot() parity ------------------------------------------------------------


def test_boot_timeout_then_success_retries_once(monkeypatch):
    calls = []

    def fake(req, timeout=None):
        calls.append((req, timeout))
        if len(calls) == 1:
            raise TimeoutError("timed out")
        return _FakeResp(PAYLOAD)

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert hook.boot() == PAYLOAD["results"]
    assert hook._degraded == []
    assert len(calls) == 2
    assert calls[0][1] == hook._TIMEOUT
    assert calls[1][1] == 4.0
    assert calls[1][0] is calls[0][0]


def test_boot_urlerror_timeout_reason_retries(monkeypatch):
    calls = []

    def fake(req, timeout=None):
        calls.append((req, timeout))
        if len(calls) == 1:
            raise urllib.error.URLError(socket.timeout("timed out"))
        return _FakeResp(PAYLOAD)

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert hook.boot() == PAYLOAD["results"]
    assert hook._degraded == []
    assert len(calls) == 2
    assert calls[1][1] == 4.0
    assert calls[1][0] is calls[0][0]


def test_boot_timeout_twice_degrades_with_last_exception(monkeypatch):
    calls = []

    def fake(req, timeout=None):
        calls.append(timeout)
        if len(calls) == 1:
            raise TimeoutError("first timeout")
        raise TimeoutError("second timeout")

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert hook.boot() == []
    assert calls == [hook._TIMEOUT, 4.0]
    assert hook._degraded == ["boot: TimeoutError: second timeout"]


def test_boot_connection_refused_never_retries(monkeypatch):
    calls = []

    def fake(req, timeout=None):
        calls.append(timeout)
        raise urllib.error.URLError(ConnectionRefusedError("refused"))

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert hook.boot() == []
    assert len(calls) == 1
    assert len(hook._degraded) == 1
    assert hook._degraded[0].startswith("boot: URLError")


def test_boot_http_401_degrades_without_retry(monkeypatch):
    calls = []

    def fake(req, timeout=None):
        calls.append(timeout)
        raise urllib.error.HTTPError(
            "http://fake/api/boot", 401, "Unauthorized", {}, None
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    out = hook.boot()  # no exception may escape
    assert out == []
    assert len(calls) == 1
    assert len(hook._degraded) == 1
    assert hook._degraded[0].startswith("boot: HTTPError")


def test_boot_shares_process_retry_budget_with_recall(monkeypatch):
    def timeout(req, timeout=None):
        raise TimeoutError("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", timeout)
    assert hook.recall("hello") == []  # spends the one process-wide retry
    assert hook._retry_spent is True

    calls = []

    def counted(req, timeout=None):
        calls.append(timeout)
        raise TimeoutError("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", counted)
    assert hook.boot() == []
    assert len(calls) == 1  # shared flag: boot() gets no retry either
    assert hook._degraded[-1].startswith("boot:")
