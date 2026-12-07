"""Phase 5 follow-up: hook retain/spool semantics (no network; urlopen mocked).

- 422 (never_persist) is permanent: not spooled on the direct path, dropped
  from the spool on flush -- poison items must never be retried forever.
- Flush uses POST /api/retain_batch with the admin_guide client contract:
  created/duplicate -> delivered + dropped, rejected -> dropped,
  error/unknown -> re-sent on the next flush.
- A batch transport failure keeps the whole chunk (dedup makes retries
  idempotent, nothing is lost).
- Legacy response shape preserved: remember() still returns a bool.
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


def _http_422():
    return urllib.error.HTTPError(
        "http://fake/api/retain", 422, "Unprocessable Entity", {}, io.BytesIO(b"{}")
    )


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


def test_remember_ok_returns_true_and_spools_nothing(spool, monkeypatch):
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda req, timeout=None: _FakeResp({"id": "x"})
    )
    assert hook.remember("a real memory") is True
    assert not spool.exists()


def test_remember_422_is_permanent_and_not_spooled(spool, monkeypatch):
    def boom(req, timeout=None):
        raise _http_422()

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert hook.remember("secret token stuff") is False
    assert not spool.exists()  # poison item dropped, not queued


def test_remember_transport_failure_spools(spool, monkeypatch):
    def boom(req, timeout=None):
        raise OSError("network down")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert hook.remember("offline memory") is False
    lines = spool.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["content"] == "offline memory"


def test_flush_honors_per_item_contract(spool, monkeypatch):
    _seed(spool, [_payload(i) for i in range(4)])
    seen = {}

    def fake(req, timeout=None):
        seen["url"] = req.full_url
        seen["items"] = json.loads(req.data.decode())["items"]
        return _FakeResp(
            {
                "results": [
                    {"index": 0, "status": "created"},
                    {"index": 1, "status": "duplicate"},
                    {"index": 2, "status": "rejected"},
                    {"index": 3, "status": "error", "error": "disk full"},
                ]
            }
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    delivered = hook._spool_flush()
    assert delivered == 2
    assert seen["url"].endswith("/api/retain_batch")
    assert len(seen["items"]) == 4
    remaining = [json.loads(ln) for ln in spool.read_text(encoding="utf-8").splitlines()]
    assert [p["content"] for p in remaining] == ["memory 3"]  # only 'error' kept


def test_flush_transport_failure_keeps_chunk(spool, monkeypatch):
    _seed(spool, [_payload(i) for i in range(2)])

    def boom(req, timeout=None):
        raise OSError("batch unreachable")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert hook._spool_flush() == 0
    assert len(spool.read_text(encoding="utf-8").splitlines()) == 2


def test_flush_chunks_at_100_and_clears(spool, monkeypatch):
    _seed(spool, [_payload(i) for i in range(150)])
    sizes = []

    def fake(req, timeout=None):
        items = json.loads(req.data.decode())["items"]
        sizes.append(len(items))
        return _FakeResp(
            {"results": [{"index": i, "status": "created"} for i in range(len(items))]}
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert hook._spool_flush() == 150
    assert sizes == [100, 50]
    assert not spool.exists()


def test_flush_drops_corrupt_lines(spool, monkeypatch):
    spool.write_text('not json\n{"content": "valid one"}\n', encoding="utf-8")
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=None: _FakeResp(
            {"results": [{"index": 0, "status": "created"}]}
        ),
    )
    assert hook._spool_flush() == 1
    assert not spool.exists()


def test_remember_500_is_retryable_and_spooled(spool, monkeypatch):
    def boom(req, timeout=None):
        raise urllib.error.HTTPError(
            "http://fake/api/retain", 500, "Internal Server Error", {}, io.BytesIO(b"{}")
        )

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert hook.remember("transient server pain") is False
    lines = spool.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1  # 5xx is retryable, unlike 422


def test_flush_keeps_item_when_server_under_reports(spool, monkeypatch):
    _seed(spool, [_payload(0), _payload(1)])
    # server reports only index 0; the unreported item must be kept, not lost
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=None: _FakeResp(
            {"results": [{"index": 0, "status": "created"}]}
        ),
    )
    assert hook._spool_flush() == 1
    remaining = [json.loads(ln) for ln in spool.read_text(encoding="utf-8").splitlines()]
    assert [p["content"] for p in remaining] == ["memory 1"]