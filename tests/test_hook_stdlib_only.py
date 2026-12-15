"""Phase 4 criterion 7: hook.py import-lint guard (AST scan).

hook.py is the single replicable stdlib-only client for the memory server.
This test walks the module AST -- including function-local imports -- and
asserts every imported top-level module name is in sys.stdlib_module_names
(Python 3.10+ builtin list). Relative imports are first-party by definition
and must not appear; there are no first-party imports to allow.
"""
import ast
import sys
from pathlib import Path

HOOK_PATH = Path(__file__).resolve().parents[1] / "ark_memory" / "hook.py"
DISPATCHER_PATH = (
    Path(__file__).resolve().parents[1] / "scripts" / "harness_session_end.py"
)


def _scan_imports(source: str):
    """Return (top_level_names, relative_import_lines) from source AST."""
    tree = ast.parse(source)
    names: set = set()
    relative: list = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # relative import: first-party by definition
                relative.append(node.lineno)
            elif node.module:
                names.add(node.module.split(".")[0])
    return names, relative


def test_hook_imports_are_stdlib_only():
    source = HOOK_PATH.read_text(encoding="utf-8")
    names, relative = _scan_imports(source)
    assert names, "no imports found -- AST scan is broken"
    assert not relative, f"relative imports (first-party) in hook.py: lines {relative}"
    offenders = sorted(n for n in names if n not in sys.stdlib_module_names)
    assert not offenders, (
        f"hook.py must stay stdlib-only, but imports non-stdlib: {offenders}"
    )


def test_dispatcher_imports_are_stdlib_only():
    # WP-H: the harness SessionEnd dispatcher must stay stdlib-only too --
    # it runs on bare harness machines with no repo deps installed.
    source = DISPATCHER_PATH.read_text(encoding="utf-8")
    names, relative = _scan_imports(source)
    assert names, "no imports found -- AST scan is broken"
    assert not relative, f"relative imports in dispatcher: lines {relative}"
    offenders = sorted(n for n in names if n not in sys.stdlib_module_names)
    assert not offenders, (
        f"harness_session_end.py must stay stdlib-only, "
        f"but imports non-stdlib: {offenders}"
    )


def test_scan_catches_third_party_import():
    # sanity: the scanner itself must flag a third-party import
    names, relative = _scan_imports("import httpx\nfrom fastapi import FastAPI\n")
    assert names == {"httpx", "fastapi"}
    assert not relative
    offenders = sorted(n for n in names if n not in sys.stdlib_module_names)
    assert offenders == ["fastapi", "httpx"]


def test_scan_flags_relative_imports():
    names, relative = _scan_imports("from . import util\nfrom ..pkg.mod import x\n")
    assert relative == [1, 2]
    assert names == set()
