"""WP-D3 (local-embed build): the boot path must stay embedding-free.

Invariant note (WP-D3):
    boot must not import embed_local's fastembed/onnxruntime deps; lazy-load
    invariant from WP-E: _get_model() is called only from request/drain paths,
    never from lifespan success gate or boot.

Contract details:
    - ``ark_memory.embed_local`` IS imported by ``ark_memory.app`` at module
      level (app.py line 26) and that is fine and expected: embed_local's
      module level is stdlib-only (``os``, ``threading``). fastembed/onnxruntime
      are lazy-loaded inside ``embed_local._get_model()`` only. The assertions
      here target ``fastembed``/``onnxruntime`` specifically.
    - ``ark_memory.hook`` is stdlib-only by contract (copied to arbitrary
      clients, no third-party deps allowed).
    - ``ark_memory.embed_local`` module level must stay light: DIM == 768,
      model_id() == 'nomic-ai/nomic-embed-text-v1.5-Q', no heavy imports.

Enforcement strategy: every test runs its import in an ISOLATED SUBPROCESS
(``sys.executable -c ...`` with cwd=repo root). In-process checks would be
unreliable because other tests in the session may already have polluted
``sys.modules`` with fastembed/onnxruntime; a fresh interpreter proves what a
clean boot actually pulls in.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# Import ark_memory.app (= the /api/boot endpoint module) and prove the heavy
# embedding deps never enter sys.modules during import.
BOOT_CODE = (
    "import ark_memory.app, sys; "
    "assert 'fastembed' not in sys.modules, 'fastembed pulled in at import'; "
    "assert 'onnxruntime' not in sys.modules, 'onnxruntime pulled in at import'; "
    "print('boot clean')"
)

# ark_memory.hook is stdlib-only by contract; same two assertions apply.
HOOK_CODE = (
    "import ark_memory.hook, sys; "
    "assert 'fastembed' not in sys.modules, 'fastembed pulled in at import'; "
    "assert 'onnxruntime' not in sys.modules, 'onnxruntime pulled in at import'; "
    "print('hook clean')"
)

# Module-level singleton contract: light stdlib module, DIM + model_id fixed,
# no fastembed until _get_model() is actually called (request/drain paths only).
LIGHT_CODE = (
    "import ark_memory.embed_local as m, sys; "
    "assert 'fastembed' not in sys.modules, 'fastembed pulled in at module level'; "
    "assert m.DIM == 768, f'DIM changed: {m.DIM}'; "
    "assert m.model_id() == 'nomic-ai/nomic-embed-text-v1.5-Q', "
    "f'model_id changed: {m.model_id()!r}'; "
    "print('light ok')"
)


def _run_isolated(code: str) -> subprocess.CompletedProcess:
    """Run *code* in a fresh interpreter rooted at the repo root."""
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )


def test_boot_import_no_fastembed() -> None:
    """Importing ark_memory.app (the boot module) must not pull in fastembed/onnxruntime."""
    proc = _run_isolated(BOOT_CODE)
    assert proc.returncode == 0, (
        f"boot import failed (rc={proc.returncode})\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    assert "boot clean" in proc.stdout


def test_hook_stdlib_only() -> None:
    """ark_memory.hook is stdlib-only by contract; no fastembed/onnxruntime on import."""
    proc = _run_isolated(HOOK_CODE)
    assert proc.returncode == 0, (
        f"hook import failed (rc={proc.returncode})\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    assert "hook clean" in proc.stdout


def test_embed_local_module_is_light() -> None:
    """embed_local module level is stdlib-only; DIM/model_id contract pinned."""
    proc = _run_isolated(LIGHT_CODE)
    assert proc.returncode == 0, (
        f"embed_local import failed (rc={proc.returncode})\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    assert "light ok" in proc.stdout