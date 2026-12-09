"""Post-hardening finding 7 + B1 blocker: batch-wide 4xx posture in _spool_flush.

- HTTP 403 on a retain_batch POST is a PERMANENT batch-wide refusal: the
  chunk is dropped (spool emptied/removed) with a one-line warning AND a
  _mark_degraded signal so operators see it.
- HTTP 422 (B1 blocker): FastAPI validates the ENTIRE RetainBatchRequest body
  before the endpoint runs, so ONE malformed item (content > 10000 chars or
  bad namespace charset) rejects the WHOLE batch. The flush must NOT destroy
  the chunk: it falls back to per-item singles, dropping only the item the
  server actually rejects (per-item 422 -> 'rejected') and delivering the rest.
- HTTP 401 (misconfigured key, fixable later), 408, 429, 500 and transport
  failures keep the whole chunk for the next flush (regression pin: none of
  these may regress into the permanent path -- exact-dedup makes re-sends
  idempotent). Every retryable code is parametrized (M8); every keep-chunk
  test pins that urlopen was invoked exactly once so a no-op _spool_flush
  cannot pass vacuously (N10).

Mocking mirrors tests/test_hook_spool.py (urlopen monkeypatched, no network;
named boom helpers per that file's convention).
"""
import io
import json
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


def _http_error(url: str, code: int, msg: str):
    return urllib.error.HTTPError(url, code, msg, {}, io.BytesIO(b"{}"))


@pytest.fixture
def spool(tmp_path, monkeypatch):
    path = tmp_path / "spool.jsonl"
    monkeypatch.setenv("ARK_SPOOL_PATH", str(path))
    monkeypatch.setenv("ARK_MEMORY_URL", "http://fake:1")
    return path


def _seed(spool, payloads):
    spool.write_text(
        "\n".join(json.dumps(p) for p in payloads) + "\n", encoding="utf-8"
    )


def _payload(i):
    return {"content": f"memory {i}", "namespace": "world"}


def _boom_factory(code: int, msg: str, calls: list):
    """Named boom helper (test_hook_spool.py convention): raise an HTTPError
    on every urlopen call and record the URL so tests can pin the exact call
    count (N10 -- a no-op _spool_flush must not pass vacuously)."""

    def boom(req, timeout=None):
        calls.append(req.full_url)
        raise _http_error(req.full_url, code, msg)

    return boom


def _transport_boom(calls: list):
    """Named boom helper for raw transport failures (same call-count pin)."""

    def boom(req, timeout=None):
        calls.append(req.full_url)
        raise OSError("batch unreachable")

    return boom


def test_flush_403_drops_chunk_marks_degraded_and_warns(spool, monkeypatch, capsys):
    code, msg = 403, "Forbidden"  # single case: no parametrize residue (R2-6)
    _seed(spool, [_payload(0), _payload(1)])
    calls = []
    monkeypatch.setattr(urllib.request, "urlopen", _boom_factory(code, msg, calls))
    degraded = []
    monkeypatch.setattr(hook, "_degraded", degraded)
    assert hook._spool_flush() == 0
    assert len(calls) == 1  # N10: the batch POST was attempted exactly once
    assert not spool.exists()  # chunk dropped, not retained
    # M6/403 posture: operators get a visible degraded signal before the drop
    assert any("spool_flush" in d and str(code) in d for d in degraded)
    err = capsys.readouterr().err
    assert "batch rejected by server" in err
    assert f"HTTP {code}" in err
    assert "dropping chunk of 2 item(s)" in err


def test_flush_422_falls_back_to_per_item_singles(spool, monkeypatch, capsys):
    """B1 blocker: a batch-wide 422 (FastAPI whole-body validation rejects
    the request because ONE item is malformed) must NOT destroy the chunk.
    The flush retries items individually: the malformed item gets its own 422
    ('rejected' -> permanent drop) and the good item is delivered."""
    good, bad = _payload(0), _payload(1)
    _seed(spool, [good, bad])
    calls = []
    degraded = []
    monkeypatch.setattr(hook, "_degraded", degraded)

    def fake(req, timeout=None):
        calls.append(req.full_url)
        if req.full_url.endswith("/api/retain_batch"):
            # whole-body validation failure: at least one item is malformed
            raise _http_error(req.full_url, 422, "Unprocessable Entity")
        # per-item singles fallback: the malformed item is rejected on its own
        item = json.loads(req.data.decode())
        if item["content"] == bad["content"]:
            raise _http_error(req.full_url, 422, "Unprocessable Entity")
        return _FakeResp({"id": "x"})

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    delivered = hook._spool_flush()
    assert delivered == 1  # the good item shipped via /api/retain
    # exactly 3 urlopen calls: 1 batch + 2 singles, batch first
    assert len(calls) == 3
    assert [u.endswith("/api/retain_batch") for u in calls] == [True, False, False]
    # the rejected item is gone from the spool; with nothing left to retry the
    # spool file is removed outright (equivalently: it holds no rejected item)
    if spool.exists():
        remaining = [json.loads(ln) for ln in spool.read_text(encoding="utf-8").splitlines()]
        assert all(p["content"] != bad["content"] for p in remaining)
    # M6: no degradation beyond what _post_retain itself does per item -- the
    # 422 item returns 'rejected' before marking and the good item succeeds,
    # so the fallback loop must not add any degraded entries.
    assert degraded == []
    err = capsys.readouterr().err
    assert "batch rejected (HTTP 422)" in err
    assert "retrying items individually" in err
    # R2-5: the per-item drop is no longer silent -- one tally line counts it
    assert "1 item(s) permanently rejected -- dropped" in err


def test_flush_422_fallback_transport_failure_marks_spool_flush(spool, monkeypatch):
    """Degraded-label fix: a transport failure inside the 422 singles
    fallback marks "spool_flush" (the batch-path label), not "remember",
    so operators grepping spool_flush find flush-context failures."""
    good, bad = _payload(0), _payload(1)
    _seed(spool, [good, bad])
    calls = []
    degraded = []
    monkeypatch.setattr(hook, "_degraded", degraded)

    def fake(req, timeout=None):
        calls.append(req.full_url)
        if req.full_url.endswith("/api/retain_batch"):
            # batch-wide 422 -> singles fallback
            raise _http_error(req.full_url, 422, "Unprocessable Entity")
        # transport failure mid-fallback (raw OSError, not HTTPError)
        raise OSError("singles unreachable")

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert hook._spool_flush() == 0  # nothing delivered
    assert len(calls) == 3  # 1 batch + 2 singles attempted
    # the degraded marks carry the flush-context label, not "remember"
    assert any("spool_flush" in d for d in degraded)
    assert not any(d.startswith("remember:") for d in degraded)
    # transport failure is retryable: both items stay in the spool
    remaining = [json.loads(ln) for ln in spool.read_text(encoding="utf-8").splitlines()]
    assert len(remaining) == 2


@pytest.mark.parametrize("code,msg", [
    (401, "Unauthorized"),
    (408, "Request Timeout"),
    (429, "Too Many Requests"),
    (500, "Internal Server Error"),
])
def test_flush_retryable_codes_keep_chunk(spool, monkeypatch, code, msg):
    # M8: every documented retryable code keeps the whole chunk -- a
    # misconfigured key (401) can be fixed later and the items are
    # idempotent via exact-dedup, so nothing is lost.
    _seed(spool, [_payload(0), _payload(1)])
    calls = []
    monkeypatch.setattr(urllib.request, "urlopen", _boom_factory(code, msg, calls))
    assert hook._spool_flush() == 0
    assert len(calls) == 1  # N10: attempted exactly once, chunk kept
    remaining = [json.loads(ln) for ln in spool.read_text(encoding="utf-8").splitlines()]
    assert [p["content"] for p in remaining] == ["memory 0", "memory 1"]


def test_flush_transport_failure_keeps_chunk(spool, monkeypatch):
    # regression pin: raw transport errors must never take the permanent path
    _seed(spool, [_payload(0), _payload(1)])
    calls = []
    monkeypatch.setattr(urllib.request, "urlopen", _transport_boom(calls))
    assert hook._spool_flush() == 0
    assert len(calls) == 1  # N10
    assert len(spool.read_text(encoding="utf-8").splitlines()) == 2


def test_post_retain_batch_returns_sentinel_on_permanent(monkeypatch):
    def boom(req, timeout=None):
        raise _http_error(req.full_url, 403, "Forbidden")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    result = hook._post_retain_batch([_payload(0)])
    assert result == {"__batch_rejected__": True, "code": 403}
