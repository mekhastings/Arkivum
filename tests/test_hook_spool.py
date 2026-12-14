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
import sys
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


# --- Phase 4: --session-end auto-capture (posts to /api/digest) -------------
#
# Client contract: 200 {"captured": N} -> ok; 422 -> terminal 'rejected',
# never spooled (same contract as retain); transport error / 5xx -> retryable,
# spooled with an '_endpoint' marker so _spool_flush routes it back to
# /api/digest. Legacy (unmarked) spool entries must still flush to the
# retain batch path unchanged.


def test_session_end_server_down_spools_with_endpoint_marker(
    spool, monkeypatch, capsys
):
    # chdir out of the repo: the repo-root .ark-project outranks ARK_PROJECT
    # in the resolution ladder, so isolate cwd like test_hook_digest does.
    monkeypatch.chdir(spool.parent)
    monkeypatch.setenv("ARK_PROJECT", "proj-x")

    def boom(req, timeout=None):
        raise urllib.error.URLError("network down")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert hook.session_end("first line\nsecond line", turns=20) is False
    out = capsys.readouterr().out
    assert "session-end spooled (will retry on next success)" in out
    lines = spool.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["_endpoint"] == "/api/digest"
    assert payload["transcript"] == "first line\nsecond line"
    assert payload["namespace"] == "proj-x"
    assert payload["harness"] == "opencode"
    assert payload["agent"] is None


def test_session_end_200_posts_to_digest_and_spools_nothing(
    spool, monkeypatch, capsys
):
    seen = {}

    def fake(req, timeout=None):
        seen["url"] = req.full_url
        seen["body"] = json.loads(req.data.decode())
        return _FakeResp({"captured": 2})

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert hook.session_end("a\nb", namespace="world") is True
    assert seen["url"].endswith("/api/digest")
    assert seen["body"]["transcript"] == "a\nb"
    assert seen["body"]["harness"] == "opencode"
    assert not spool.exists()
    out = capsys.readouterr().out
    assert "session-end captured 2 claim(s)" in out
    assert "spooled" not in out


def test_session_end_422_is_terminal_and_not_spooled(spool, monkeypatch, capsys):
    def boom(req, timeout=None):
        raise urllib.error.HTTPError(
            "http://fake/api/digest", 422, "Unprocessable Entity", {}, io.BytesIO(b"{}")
        )

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert hook.session_end("poison transcript", namespace="world") is False
    assert not spool.exists()  # terminal drop, never queued
    out = capsys.readouterr().out
    assert "session-end rejected (server 422) -- dropped" in out
    assert "spooled" not in out


def test_flush_routes_marked_digest_and_legacy_entries(spool, monkeypatch):
    # backward compat: one legacy (unmarked) retain entry + one marked
    # session-digest entry in the same spool file.
    marked = {**_payload(1), "transcript": "session tail", "_endpoint": "/api/digest"}
    _seed(spool, [_payload(0), marked])
    bodies = {}

    def fake(req, timeout=None):
        if req.full_url.endswith("/api/digest"):
            bodies["digest"] = json.loads(req.data.decode())
            return _FakeResp({"captured": 1})
        bodies["batch"] = json.loads(req.data.decode())["items"]
        return _FakeResp({"results": [{"index": 0, "status": "created"}]})

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert hook._spool_flush() == 2
    # marker stripped at POST time -- the server never sees it
    assert "_endpoint" not in bodies["digest"]
    assert bodies["digest"]["transcript"] == "session tail"
    # legacy entry went through the unchanged batch path
    assert [p["content"] for p in bodies["batch"]] == ["memory 0"]
    assert "_endpoint" not in bodies["batch"][0]
    assert not spool.exists()


def test_session_end_bounds_to_last_n_lines(spool, monkeypatch):
    seen = {}

    def fake(req, timeout=None):
        seen["body"] = json.loads(req.data.decode())
        return _FakeResp({"captured": 1})

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    text = "\n".join(f"line {i}" for i in range(50))
    assert hook.session_end(text, namespace="world", turns=20) is True
    assert seen["body"]["transcript"].splitlines() == [
        f"line {i}" for i in range(30, 50)
    ]


def test_session_end_nonpositive_turns_falls_back_to_20(spool, monkeypatch):
    seen = {}

    def fake(req, timeout=None):
        seen["body"] = json.loads(req.data.decode())
        return _FakeResp({"captured": 1})

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    text = "\n".join(f"line {i}" for i in range(50))
    assert hook.session_end(text, namespace="world", turns=0) is True
    assert seen["body"]["transcript"].splitlines() == [
        f"line {i}" for i in range(30, 50)
    ]


def test_session_end_cli_file_path(spool, monkeypatch, tmp_path, capsys):
    transcript = tmp_path / "session.txt"
    transcript.write_text("decision: use WAL\nchit chat\n", encoding="utf-8")
    seen = {}

    def fake(req, timeout=None):
        seen["body"] = json.loads(req.data.decode())
        return _FakeResp({"captured": 1})

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    monkeypatch.setattr(
        "sys.argv",
        ["hook", "--session-end", str(transcript), "--namespace", "world"],
    )
    hook.main()
    assert seen["body"]["transcript"] == "decision: use WAL\nchit chat"
    assert seen["body"]["namespace"] == "world"
    out = capsys.readouterr().out
    assert "session-end captured 1 claim(s)" in out


def test_session_end_cli_stdin(spool, monkeypatch, capsys):
    seen = {}

    def fake(req, timeout=None):
        seen["body"] = json.loads(req.data.decode())
        return _FakeResp({"captured": 1})

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    monkeypatch.setattr(sys, "stdin", io.StringIO("from stdin tail\n"))
    monkeypatch.setattr(
        "sys.argv", ["hook", "--session-end", "--namespace", "world"]
    )
    hook.main()
    assert seen["body"]["transcript"] == "from stdin tail"
    out = capsys.readouterr().out
    assert "session-end captured 1 claim(s)" in out


def test_session_end_cli_empty_input_never_posts(spool, monkeypatch, capsys):
    def boom(req, timeout=None):
        raise AssertionError("urlopen must not be called for empty session-end")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    monkeypatch.setattr(sys, "stdin", io.StringIO("   \n"))
    monkeypatch.setattr("sys.argv", ["hook", "--session-end"])
    hook.main()
    out = capsys.readouterr().out
    assert "session-end empty -- nothing stored" in out
    assert not spool.exists()
