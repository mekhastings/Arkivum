"""Phase 5: harness drift check (scripts/nightly_maintenance.py).

The nightly script probes the server-served copies of hook.py and skill.md
and sha256-compares them against the repo sources. Contract under test:

  * harness_drift_report(): empty list when every served file matches the
    repo byte-for-byte; one human-readable entry per mismatch; per-file
    "probe failed ..." entries when the network fails (never raises);
    "repo source missing ..." when the local repo file is absent.
  * main() still exits 0 and survives ANY probe outcome -- ok, drift, or
    exception -- without a traceback (the drift step is advisory).

No real network: urllib.request.urlopen is monkeypatched per test. The
module is loaded via importlib exactly like tests/test_nightly_archive.py.
"""
import importlib.util
import sqlite3
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_nightly_module():
    spec = importlib.util.spec_from_file_location(
        "nightly_maintenance_drift", REPO_ROOT / "scripts" / "nightly_maintenance.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def nm():
    return _load_nightly_module()


# --- helpers ---------------------------------------------------------------


class _FakeResponse:
    """Minimal urlopen() result: read() bytes + context-manager protocol."""

    def __init__(self, data: bytes):
        self._data = data

    def read(self) -> bytes:
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _repo_bytes(name: str) -> bytes:
    """Exact bytes of the repo-side source for a served harness file."""
    served_to_repo = {
        "hook.py": REPO_ROOT / "ark_memory" / "hook.py",
        "skill.md": REPO_ROOT / ".agents" / "skills" / "ark-memory" / "SKILL.md",
    }
    return served_to_repo[name].read_bytes()


def _serve(monkeypatch, nm, mapping):
    """Patch urlopen so each served file returns mapping[name] bytes."""

    def fake_urlopen(url, timeout=None):
        name = url.rsplit("/", 1)[-1]
        return _FakeResponse(mapping[name])

    monkeypatch.setattr(nm.urllib.request, "urlopen", fake_urlopen)


def _make_migrated_db(path: str):
    """Same production migration path as tests/test_nightly_archive.py."""
    import asyncio

    from ark_memory.db import init_db
    from ark_memory.schema_migration import apply_schema_migration

    async def _build():
        db = await init_db(path)
        await db.close()

    asyncio.run(_build())
    apply_schema_migration(path)


# --- 1. all match -----------------------------------------------------------


def test_drift_ok(nm, monkeypatch):
    _serve(monkeypatch, nm, {
        "hook.py": _repo_bytes("hook.py"),
        "skill.md": _repo_bytes("skill.md"),
    })
    assert nm.harness_drift_report("http://fake:1") == []


# --- 2. one file drifted ----------------------------------------------------


def test_drift_mismatch(nm, monkeypatch):
    _serve(monkeypatch, nm, {
        "hook.py": b"different",
        "skill.md": _repo_bytes("skill.md"),
    })
    report = nm.harness_drift_report("http://fake:1")
    assert len(report) == 1
    assert "hook.py" in report[0]
    assert "!=" in report[0]
    # skill.md matched -> no entry mentioning it
    assert not any("skill.md" in line for line in report)


# --- 3. server unreachable --------------------------------------------------


def test_drift_unreachable(nm, monkeypatch):
    def boom(url, timeout=None):
        raise OSError("connection refused")

    monkeypatch.setattr(nm.urllib.request, "urlopen", boom)
    report = nm.harness_drift_report("http://fake:1")
    assert len(report) == 2
    for name in ("hook.py", "skill.md"):
        entry = next(line for line in report if name in line)
        assert "probe failed" in entry
        assert "connection refused" in entry


# --- 4. repo source missing locally -----------------------------------------


def test_drift_missing_repo_source(nm, monkeypatch, tmp_path):
    missing = str(tmp_path / "no_such_hook.py")
    monkeypatch.setitem(nm.HARNESS_FILES, "hook.py", missing)
    _serve(monkeypatch, nm, {
        "hook.py": _repo_bytes("hook.py"),  # served side fine
        "skill.md": _repo_bytes("skill.md"),
    })
    report = nm.harness_drift_report("http://fake:1")
    assert len(report) == 1
    assert "hook.py" in report[0]
    assert "repo source missing" in report[0]
    assert missing in report[0]


# --- 5. main() survives a probe failure -------------------------------------


def _main_db(nm, monkeypatch, tmp_path):
    path = str(tmp_path / "drift_main.db")
    _make_migrated_db(path)
    monkeypatch.setattr(nm, "DB_PATH", path)  # module reads this at call time
    return path


def test_main_survives_probe_failure(nm, tmp_path, monkeypatch, capsys):
    _main_db(nm, monkeypatch, tmp_path)

    def boom(url, timeout=None):
        raise OSError("network down")

    monkeypatch.setattr(nm.urllib.request, "urlopen", boom)
    rc = nm.main()
    out = capsys.readouterr().out
    assert rc == 0
    assert "drift" in out
    assert "probe failed" in out
    assert "Traceback" not in out


def test_main_ok_probe_path(nm, tmp_path, monkeypatch, capsys):
    """Probe OK keeps main() at rc 0 -- ordering/commit logic untouched."""
    _main_db(nm, monkeypatch, tmp_path)
    _serve(monkeypatch, nm, {
        "hook.py": _repo_bytes("hook.py"),
        "skill.md": _repo_bytes("skill.md"),
    })
    rc = nm.main()
    out = capsys.readouterr().out
    assert rc == 0
    assert "harness drift: ok" in out
    assert "Traceback" not in out

    # DB still usable and consistent after the run
    conn = sqlite3.connect(_db_path_of(nm))
    try:
        conn.execute("SELECT COUNT(*) FROM memories").fetchone()
        conn.execute("PRAGMA integrity_check").fetchone()
    finally:
        conn.close()


def _db_path_of(nm):
    return nm.DB_PATH