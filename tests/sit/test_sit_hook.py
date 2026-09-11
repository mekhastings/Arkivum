"""SIT: hook path — the real stdlib hook subprocess against dev :8766.

Hook defaults to prod :8765, so ARK_MEMORY_URL is pinned explicitly here.
"""
from __future__ import annotations

import os
import subprocess
import sys

from .conftest import make_token, retain, sit_ns

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _hook_env(base_url: str) -> dict:
    env = dict(os.environ)
    env["ARK_MEMORY_URL"] = base_url
    env.pop("ARK_PROJECT", None)
    env.pop("ARK_MEM_URL", None)
    return env


def _run_hook(base_url: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "ark_memory.hook", *args],
        capture_output=True, text=True, timeout=30, cwd=REPO_ROOT, env=_hook_env(base_url),
    )


def test_hook_prompt_recall(client, base_url, run_id):
    ns = sit_ns(run_id, "hook")
    token = make_token("hook")
    retain(client, ns, f"SIT hook sentinel {token} must surface through the agent hook path", importance=0.9)
    p = _run_hook(base_url, "--prompt", token, "--namespace", ns, "--limit", "5")
    assert p.returncode == 0, f"hook failed: {p.stderr[:300]}"
    assert token in p.stdout, f"hook hid retained memory. stdout={p.stdout[:300]!r}"


def test_hook_boot(client, base_url, run_id):
    ns = sit_ns(run_id, "hookboot")
    token = make_token("hookboot")
    retain(client, ns, f"SIT hook boot sentinel {token} must appear in boot output", importance=0.9)
    p = _run_hook(base_url, "--boot", "--namespace", ns, "--limit", "10")
    assert p.returncode == 0, f"hook boot failed: {p.stderr[:300]}"
    assert token in p.stdout, f"boot hid recent memory. stdout={p.stdout[:300]!r}"
