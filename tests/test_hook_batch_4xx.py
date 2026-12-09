"""Post-hardening finding 7: batch-wide 4xx posture in _spool_flush.

- HTTP 403 / 422 on a retain_batch POST are PERMANENT batch-wide refusals:
  the chunk is dropped (spool emptied/removed) with a one-line warning.
- HTTP 401 (misconfigured key, fixable later), 500 and transport failures
  keep the whole chunk for the next flush (regression pin: 401 must NOT
  regress into the permanent path -- exact-dedup makes re-sends idempotent).

Mocking mirrors tests/test_hook_spool.py (urlopen monkeypatched, no network).
"""
import io
import json
import urllib.error
import urllib.request

import pytest

from ark_memory import hook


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


def _flush_raising(spool, monkeypatch, exc_factory):
    def boom(req, timeout=None):
        raise exc_factory(req.full_url)

    monkeypatch.setattr(urllib.request, "urlopen", boom)


@pytest.mark.parametrize("code,msg", [(403, "Forbidden"), (422, "Unprocessable Entity")])
def test_flush_permanent_4xx_drops_chunk_and_warns(spool, monkeypatch, capsys, code, msg):
    _seed(spool, [_payload(0), _payload(1)])
    _flush_raising(spool, monkeypatch, lambda url: _http_error(url, code, msg))
    assert hook._spool_flush() == 0
    assert not spool.exists()  # chunk dropped, not retained
    err = capsys.readouterr().err
    assert "batch rejected by server" in err
    assert f"HTTP {code}" in err
    assert "dropping chunk of 2 item(s)" in err


def test_flush_401_keeps_chunk(spool, monkeypatch):
    # a misconfigured key can be fixed later; the chunk must survive
    _seed(spool, [_payload(0), _payload(1)])
    _flush_raising(spool, monkeypatch, lambda url: _http_error(url, 401, "Unauthorized"))
    assert hook._spool_flush() == 0
    remaining = [json.loads(ln) for ln in spool.read_text(encoding="utf-8").splitlines()]
    assert [p["content"] for p in remaining] == ["memory 0", "memory 1"]


def test_flush_500_keeps_chunk(spool, monkeypatch):
    _seed(spool, [_payload(0), _payload(1)])
    _flush_raising(spool, monkeypatch, lambda url: _http_error(url, 500, "Server Error"))
    assert hook._spool_flush() == 0
    assert len(spool.read_text(encoding="utf-8").splitlines()) == 2


def test_flush_transport_failure_keeps_chunk(spool, monkeypatch):
    # regression pin: raw transport errors must never take the permanent path
    _seed(spool, [_payload(0), _payload(1)])
    _flush_raising(spool, monkeypatch, lambda url: OSError("batch unreachable"))
    assert hook._spool_flush() == 0
    assert len(spool.read_text(encoding="utf-8").splitlines()) == 2


def test_post_retain_batch_returns_sentinel_on_permanent(monkeypatch):
    monkeypatch.setattr(
        urllib.request, "urlopen",
        lambda req, timeout=None: (_ for _ in ()).throw(
            _http_error(req.full_url, 403, "Forbidden")
        ),
    )
    result = hook._post_retain_batch([_payload(0)])
    assert result == {"__batch_rejected__": True, "code": 403}