"""WP-H: harness SessionEnd dispatcher (scripts/harness_session_end.py).

The script is plain stdlib glue (no package wiring); it is loaded directly
via importlib from its file path, same approach as
tests/test_nightly_promotion.py. subprocess.Popen is ALWAYS monkeypatched
here: these tests must never spawn a real capture child. Contract under
test:

  * a valid payload with an existing transcript detach-spawns
    `python -m ark_memory.hook --session-end <path>` with the repo root
    PREPENDED to the child's PYTHONPATH (an existing PYTHONPATH is kept,
    never clobbered);
  * missing / absent transcript paths dispatch nothing;
  * a spawn failure degrades open (dispatch returns False, never raises);
  * malformed or empty stdin in main() exits 0 silently;
  * ARK_SESSION_CAPTURE=false kills capture before anything else runs
    (case-insensitive), including via main().
"""
import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "harness_session_end.py"


def _load_dispatcher():
    spec = importlib.util.spec_from_file_location(
        "harness_session_end", SCRIPT_PATH
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def disp():
    return _load_dispatcher()


class _SpawnRecorder:
    """Fake subprocess.Popen: records (argv, kwargs), never spawns."""

    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        return object()  # Popen handle placeholder


@pytest.fixture
def spawn(monkeypatch):
    rec = _SpawnRecorder()
    # the script does `import subprocess` -> same module object, so patching
    # the attribute here intercepts the dispatcher's Popen call.
    monkeypatch.setattr(subprocess, "Popen", rec)
    return rec


def _payload(transcript: Path) -> dict:
    return {
        "session_id": "sess-1",
        "transcript_path": str(transcript),
        "cwd": str(transcript.parent),
        "hook_event_name": "SessionEnd",
        "reason": "exit",
    }


def _transcript(tmp_path: Path, name: str = "t.txt") -> Path:
    p = tmp_path / name
    p.write_text("decision: use WAL\nchit chat\n", encoding="utf-8")
    return p


# --- dispatch(): happy path --------------------------------------------------


def test_valid_payload_detaches_hook_child(disp, spawn, tmp_path, monkeypatch):
    monkeypatch.delenv("ARK_SESSION_CAPTURE", raising=False)
    transcript = _transcript(tmp_path, "session.jsonl")

    assert disp.dispatch(_payload(transcript)) is True

    assert len(spawn.calls) == 1
    argv, kwargs = spawn.calls[0]
    assert argv == [
        sys.executable,
        "-m",
        "ark_memory.hook",
        "--session-end",
        str(transcript),
    ]
    env = kwargs["env"]
    # repo root is the FIRST PYTHONPATH entry (the child imports
    # ark_memory.hook via -m, so the repo root must be importable)
    assert env["PYTHONPATH"].split(os.pathsep)[0] == str(REPO_ROOT)
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stdout"] == subprocess.DEVNULL
    assert kwargs["stderr"] == subprocess.DEVNULL
    if os.name == "nt":
        flags = kwargs["creationflags"]
        assert flags & subprocess.DETACHED_PROCESS
        assert flags & subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        assert kwargs["start_new_session"] is True


def test_existing_pythonpath_is_prepended_not_clobbered(
    disp, spawn, tmp_path, monkeypatch
):
    monkeypatch.delenv("ARK_SESSION_CAPTURE", raising=False)
    other = str(tmp_path / "other")
    monkeypatch.setenv("PYTHONPATH", other)
    transcript = _transcript(tmp_path)

    assert disp.dispatch(_payload(transcript)) is True
    env = spawn.calls[0][1]["env"]
    assert env["PYTHONPATH"] == str(REPO_ROOT) + os.pathsep + other


# --- dispatch(): fail-open paths ---------------------------------------------


def test_missing_transcript_does_not_spawn(disp, spawn, tmp_path, monkeypatch):
    monkeypatch.delenv("ARK_SESSION_CAPTURE", raising=False)
    missing = tmp_path / "nope.jsonl"

    assert disp.dispatch(_payload(missing)) is False
    assert spawn.calls == []


def test_transcript_path_absent_does_not_spawn(disp, spawn, tmp_path):
    payload = _payload(tmp_path / "t.txt")
    del payload["transcript_path"]

    assert disp.dispatch(payload) is False
    assert spawn.calls == []


def test_spawn_failure_degrades_open(disp, monkeypatch, tmp_path):
    monkeypatch.delenv("ARK_SESSION_CAPTURE", raising=False)
    transcript = _transcript(tmp_path)

    def boom(argv, **kwargs):
        raise OSError("spawn refused")

    monkeypatch.setattr(subprocess, "Popen", boom)
    assert disp.dispatch(_payload(transcript)) is False  # never raises


# --- kill switch --------------------------------------------------------------


def test_kill_switch_blocks_dispatch(disp, spawn, tmp_path, monkeypatch):
    monkeypatch.setenv("ARK_SESSION_CAPTURE", "false")
    transcript = _transcript(tmp_path)

    assert disp.dispatch(_payload(transcript)) is False
    assert spawn.calls == []


def test_kill_switch_precedence_case_insensitive_via_main(
    disp, spawn, tmp_path, monkeypatch, capsys
):
    # Kill switch beats EVERYTHING: even a fully valid payload (existing
    # transcript) must not spawn, and main() stays silent + exit 0.
    monkeypatch.setenv("ARK_SESSION_CAPTURE", "FALSE")
    transcript = _transcript(tmp_path)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_payload(transcript))))

    assert disp.main() == 0
    assert spawn.calls == []
    assert capsys.readouterr().out == ""


# --- main(): stdin contract ----------------------------------------------------


def test_malformed_stdin_main_exits_zero(disp, spawn, monkeypatch, capsys):
    monkeypatch.delenv("ARK_SESSION_CAPTURE", raising=False)
    monkeypatch.setattr(sys, "stdin", io.StringIO("{not json at all"))

    assert disp.main() == 0
    assert spawn.calls == []
    assert "dispatched" not in capsys.readouterr().out


def test_empty_stdin_main_exits_zero(disp, spawn, monkeypatch):
    monkeypatch.delenv("ARK_SESSION_CAPTURE", raising=False)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))

    assert disp.main() == 0
    assert spawn.calls == []


def test_main_prints_dispatch_line(disp, spawn, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("ARK_SESSION_CAPTURE", raising=False)
    transcript = _transcript(tmp_path, "session.jsonl")
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(json.dumps(_payload(transcript)))
    )

    assert disp.main() == 0
    assert len(spawn.calls) == 1
    out = capsys.readouterr().out
    assert "ark: session-end dispatched (session.jsonl)" in out
