"""R2-1: spool races between two hook processes on one machine.

_spool_flush reads the whole spool file, does network I/O (worst case: a
per-item singles fallback after a batch-wide 422), then rewrites the file
from its snapshot. Two hook processes can interleave, which used to cause:

1. LOST UPDATE: an append landing mid-flush was silently overwritten by the
   flush's rewrite from its stale snapshot (no dead-letter). Fixed by
   merge-on-rewrite: the flush re-reads the spool just before rewriting and
   keeps every line not present verbatim in its original snapshot, AFTER the
   retry lines (order: retries first, then late-appends).
2. CORRUPT TMP: both writers used the SAME tmp filename (<spool>.tmp), so
   concurrent writers to one .tmp corrupted lines that were silently dropped
   on read. Fixed by per-process tmp names (<spool>.<pid>.tmp); os.replace
   stays atomic.

Deterministic by construction: the "second process" append is injected
synchronously inside the monkeypatched urlopen (the network I/O window), so
no threads are needed.
"""
import json
import os as real_os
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


_LATE = {"content": "late append", "namespace": "world"}


class _OSShim:
    """os-module stand-in for the hook: delegates to the real os, but pins
    os.getpid and spies os.replace.

    One test process cannot fork, so the second writer is simulated by
    feeding different pids: with [111, 222] the first getpid call belongs to
    the mid-flush _spool_append and the second to _spool_flush's rewrite.
    Every os.replace src is recorded so the test can assert the two writers
    used DIFFERENT tmp names (R2-1a)."""

    def __init__(self, pids, replaces):
        self._pids = list(pids)
        self._replaces = replaces

    def __getattr__(self, name):
        return getattr(real_os, name)

    def getpid(self):
        return self._pids.pop(0) if self._pids else real_os.getpid()

    def replace(self, src, dst):
        self._replaces.append(src)
        return real_os.replace(src, dst)


def _batch_with_mid_flush_hook(monkeypatch, results, on_batch=None):
    """Fake urlopen answering the retain_batch POST with `results`; before
    answering it runs `on_batch` (default: a second-process append via the
    real _spool_append) -- i.e. the append lands INSIDE the network I/O
    window, exactly the interleaving the fix must survive."""

    def fake(req, timeout=None):
        assert req.full_url.endswith("/api/retain_batch")
        if on_batch is not None:
            on_batch()
        else:
            hook._spool_append(dict(_LATE))
        return _FakeResp({"results": results})

    monkeypatch.setattr(urllib.request, "urlopen", fake)


def test_flush_merge_keeps_mid_flush_append_and_uses_unique_tmp(spool, monkeypatch):
    """The late line survives the rewrite (merge-on-rewrite), and the append
    writer and the flush writer do NOT share a tmp filename."""
    _seed(spool, [_payload(0)])
    replaced: list = []
    monkeypatch.setattr(hook, "os", _OSShim([111, 222], replaced))
    _batch_with_mid_flush_hook(monkeypatch, [{"index": 0, "status": "created"}])
    assert hook._spool_flush() == 1  # the seeded item shipped
    # merge-on-rewrite: the mid-flush append survived the rewrite ...
    assert spool.exists()
    remaining = [json.loads(ln) for ln in spool.read_text(encoding="utf-8").splitlines()]
    assert [p["content"] for p in remaining] == ["late append"]
    # ... and the two writers used DIFFERENT tmp names (append pid 111,
    # flush pid 222), both replaced atomically -- no leftover temp files.
    assert len(replaced) == 2
    assert len(set(replaced)) == 2
    assert all(str(src).endswith(".tmp") for src in replaced)
    assert list(spool.parent.glob("*.tmp")) == []


def test_flush_merge_orders_retries_before_late_appends(spool, monkeypatch):
    """Order contract: retry lines first, then the late-append."""
    _seed(spool, [_payload(0), _payload(1)])
    _batch_with_mid_flush_hook(
        monkeypatch,
        [
            {"index": 0, "status": "created"},
            {"index": 1, "status": "error", "error": "disk full"},
        ],
    )
    assert hook._spool_flush() == 1
    remaining = [json.loads(ln) for ln in spool.read_text(encoding="utf-8").splitlines()]
    assert [p["content"] for p in remaining] == ["memory 1", "late append"]


def test_flush_merge_tolerates_vanished_spool_file(spool, monkeypatch):
    """If the spool file disappears mid-flush (another process's flush may
    os.remove it when its retry list empties), the merge re-read must not
    crash: proceed with just the retry list."""
    _seed(spool, [_payload(0), _payload(1)])
    _batch_with_mid_flush_hook(
        monkeypatch,
        [
            {"index": 0, "status": "created"},
            {"index": 1, "status": "error", "error": "disk full"},
        ],
        on_batch=spool.unlink,
    )
    assert hook._spool_flush() == 1
    remaining = [json.loads(ln) for ln in spool.read_text(encoding="utf-8").splitlines()]
    assert [p["content"] for p in remaining] == ["memory 1"]
