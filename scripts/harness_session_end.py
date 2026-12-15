"""Harness-agnostic SessionEnd dispatcher (WP-H).

Wires Claude Code + Codex CLI session-end capture into the Arkivum memory
server. Both harnesses fire a native `SessionEnd` hook with ONE JSON object
on stdin: {session_id, transcript_path, cwd, hook_event_name, reason}.
This script validates that payload and DETACH-SPAWNS the real capture:

    python -m ark_memory.hook --session-end <transcript_path>

WHY THE DETACH EXISTS (verified external contracts): Codex CLI's
SessionEnd hook has a 1s default timeout, a HARD MAX of 3s, and is ALWAYS
synchronous (async:true is ignored). The memory server's /api/digest path
may call an LLM, so a direct in-hook HTTP POST would routinely blow the 3s
budget and get the hook killed. Spawning a background process and exiting
immediately keeps capture well inside the cap on both harnesses. Claude
Code's SessionEnd (v1.0.85+) has no such cap, but one dispatcher serves
both and detaching costs nothing there either.

FAIL-OPEN CONTRACT: this script is best-effort capture glue. Every step
fails open -- parse errors, kill switch, missing transcript, spawn
failures all exit 0 (at most one short stdout line, on success only). It
never raises, never blocks the harness, and never prevents session end.
Crash-path sessions (interrupted/killed) do not fire SessionEnd on either
harness -- a documented coverage gap this script cannot fix.

Kill switch: ARK_SESSION_CAPTURE=false disables capture here; hook.py
itself does NOT check it (the plugin-side check lives in
plugins/ark-recall-hook), so the dispatcher is the enforcement point for
external harnesses.

Stdlib only (json, os, subprocess, sys, pathlib) -- guarded by
tests/test_hook_stdlib_only.py.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


def _repo_root() -> Path:
    """Repo root = parent of scripts/ (this file lives in scripts/)."""
    return Path(__file__).resolve().parent.parent


def _capture_disabled() -> bool:
    """ARK_SESSION_CAPTURE=false (case-insensitive) kills capture here."""
    return os.environ.get("ARK_SESSION_CAPTURE", "").strip().lower() == "false"


def _child_env() -> dict:
    """os.environ with the repo root PREPENDED to PYTHONPATH. An existing
    PYTHONPATH is kept after the root, never clobbered."""
    env = dict(os.environ)
    root = str(_repo_root())
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = root + os.pathsep + existing if existing else root
    return env


def _spawn_kwargs() -> dict:
    """Detach so the child outlives the (3s-capped, synchronous) hook."""
    if os.name == "nt":
        return {
            "creationflags": subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP,
        }
    return {"start_new_session": True}


def dispatch(payload: dict) -> bool:
    """Validate one SessionEnd payload and detach-spawn the capture child.
    Returns True iff a child was spawned. Never raises (fail-open)."""
    try:
        if _capture_disabled():
            return False
        if not isinstance(payload, dict):
            return False
        transcript = payload.get("transcript_path")
        if not isinstance(transcript, str) or not transcript:
            return False
        path = Path(transcript)
        if not path.is_file():
            return False
        argv = [sys.executable, "-m", "ark_memory.hook", "--session-end", str(path)]
        subprocess.Popen(
            argv,
            env=_child_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **_spawn_kwargs(),
        )
        return True
    except Exception:
        return False


def main() -> int:
    """Read one SessionEnd JSON object from stdin; always return 0."""
    try:
        if _capture_disabled():
            return 0
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if dispatch(payload):
            name = str(payload.get("transcript_path", "") or "")
            print(f"ark: session-end dispatched ({Path(name).name})")
    except Exception:
        pass  # fail-open: never raise, never block the harness
    return 0


if __name__ == "__main__":
    sys.exit(main())
