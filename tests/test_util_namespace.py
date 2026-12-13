"""Unified namespace derivation ladder: util.resolve_namespace / util.provision_ark_project
and the inlined hook._resolve_namespace mirror.

Ladder (all steps produce a FULL namespace string):
1. explicit argument -> as-is
2. .ark-project via bounded upward walk (stops at first dir with .ark-project OR .git)
3. ARK_PROJECT env -> as-is
4. git origin remote -> project:<slug>
5. manifest name (package.json / pyproject.toml / Cargo.toml / go.mod) -> project:<slug>
6. basename of walk-stop dir -> project:<slug>
7. else "world"

Git origin is read by parsing .git/config directly (regex under [remote "origin"]),
so these tests need no git binary. hook.py mirrors the same ladder inlined.
"""
import json
import os

import pytest

from ark_memory import hook
from ark_memory.util import provision_ark_project, resolve_namespace

GIT_CONFIG_ORIGIN = """\
[core]
\trepositoryformatversion = 0
\tfilemode = false
[remote "origin"]
\turl = {url}
\tfetch = +refs/heads/*:refs/remotes/origin/*
"""


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    # ARK_PROJECT must not leak in from the ambient environment
    monkeypatch.delenv("ARK_PROJECT", raising=False)


def _write(path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _make_repo(root, url: str):
    (root / ".git").mkdir(parents=True, exist_ok=True)
    _write(root / ".git" / "config", GIT_CONFIG_ORIGIN.format(url=url))
    return root


# --- step 1: explicit ------------------------------------------------------------


def test_explicit_arg_wins(tmp_path):
    assert resolve_namespace("world", start=tmp_path) == "world"
    assert resolve_namespace("  custom:ns  ", start=tmp_path) == "custom:ns"


# --- step 2: .ark-project walk ----------------------------------------------------


def test_ark_project_resolved_from_subdirectory(tmp_path):
    root = tmp_path / "proj"
    _write(root / ".ark-project", json.dumps({"namespace": "project:walked", "version": 1}))
    deep = root / "a" / "b" / "c"
    deep.mkdir(parents=True)
    assert resolve_namespace(None, start=deep) == "project:walked"
    # default start (cwd) still works via the backward-compatible one-arg call
    assert resolve_namespace() != ""


def test_malformed_ark_project_stops_walk_and_falls_through(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    _write(root / ".ark-project", json.dumps({"namespace": "project:parent", "version": 1}))
    child = root / "sub"
    child.mkdir()
    _write(child / ".ark-project", "{not valid json")
    monkeypatch.setenv("ARK_PROJECT", "envns")
    # walk stops at the malformed file in child: parent namespace NOT used, env wins
    assert resolve_namespace(None, start=child) == "envns"


# --- step 3: ARK_PROJECT env ------------------------------------------------------


def test_env_fallback_when_no_ark_project(tmp_path, monkeypatch):
    start = tmp_path / "plain"
    start.mkdir()
    monkeypatch.setenv("ARK_PROJECT", "envns")
    assert resolve_namespace(None, start=start) == "envns"


# --- step 4: git remote derivation ------------------------------------------------


def test_git_remote_https_url_derives_project_slug(tmp_path):
    repo = _make_repo(tmp_path / "repo", "https://github.com/someone/My_Repo.git")
    assert resolve_namespace(None, start=repo) == "project:my-repo"


def test_git_remote_scp_url_derives_project_slug(tmp_path):
    repo = _make_repo(tmp_path / "repo2", "git@github.com:acme/Cool_Tool.git")
    assert resolve_namespace(None, start=repo) == "project:cool-tool"


def test_git_remote_found_by_upward_walk(tmp_path):
    repo = _make_repo(tmp_path / "repo", "https://github.com/someone/My_Repo.git")
    deep = repo / "pkg" / "inner"
    deep.mkdir(parents=True)
    assert resolve_namespace(None, start=deep) == "project:my-repo"


# --- step 5: manifest fallback ----------------------------------------------------


def test_pyproject_manifest_name(tmp_path):
    d = tmp_path / "pyproj"
    d.mkdir()
    _write(d / "pyproject.toml", '[project]\nname = "Cool-Thing"\nversion = "0.1.0"\n')
    assert resolve_namespace(None, start=d) == "project:cool-thing"


def test_package_json_scope_stripped(tmp_path):
    d = tmp_path / "nodepkg"
    d.mkdir()
    _write(d / "package.json", json.dumps({"name": "@scope/pkg", "version": "1.0.0"}))
    assert resolve_namespace(None, start=d) == "project:pkg"


# --- step 6/7: basename + world ---------------------------------------------------


def test_basename_fallback(tmp_path):
    d = tmp_path / "MyFolder"
    d.mkdir()
    assert resolve_namespace(None, start=d) == "project:myfolder"


def test_world_fallback_when_slug_empty(tmp_path):
    # "!!!" slugifies to nothing -> no derivation -> "world"
    d = tmp_path / "!!!"
    d.mkdir()
    assert resolve_namespace(None, start=d) == "world"


# --- provision_ark_project --------------------------------------------------------


def test_provision_creates_ark_project_idempotently(tmp_path):
    start = tmp_path / "fresh"
    start.mkdir()
    ns = provision_ark_project(start)
    assert ns == "project:fresh"
    f = start / ".ark-project"
    assert f.is_file()
    assert json.loads(f.read_text(encoding="utf-8")) == {"namespace": "project:fresh", "version": 1}
    assert f.read_text(encoding="utf-8").endswith("\n")
    first = f.read_text(encoding="utf-8")
    # idempotent: same namespace, file untouched
    assert provision_ark_project(start) == "project:fresh"
    assert f.read_text(encoding="utf-8") == first


def test_provision_returns_existing_namespace_without_rewrite(tmp_path):
    root = tmp_path / "existing"
    _write(root / ".ark-project", json.dumps({"namespace": "project:existing", "version": 1}))
    assert provision_ark_project(root) == "project:existing"
    assert json.loads((root / ".ark-project").read_text(encoding="utf-8")) == {
        "namespace": "project:existing",
        "version": 1,
    }


def test_provision_uses_git_remote_and_writes_at_repo_root(tmp_path):
    repo = _make_repo(tmp_path / "repo", "https://github.com/someone/My_Repo.git")
    deep = repo / "pkg"
    deep.mkdir()
    assert provision_ark_project(deep) == "project:my-repo"
    assert json.loads((repo / ".ark-project").read_text(encoding="utf-8")) == {
        "namespace": "project:my-repo",
        "version": 1,
    }


def test_provision_writes_nothing_when_derivation_empty(tmp_path):
    d = tmp_path / "!!!"
    d.mkdir()
    assert provision_ark_project(d) is None
    assert not (d / ".ark-project").exists()


# --- hook mirror ------------------------------------------------------------------


def test_hook_explicit_arg_wins():
    assert hook._resolve_namespace("hook:ns") == "hook:ns"


def test_hook_ark_project_walk(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    _write(root / ".ark-project", json.dumps({"namespace": "project:walked", "version": 1}))
    sub = root / "a"
    sub.mkdir()
    monkeypatch.chdir(sub)
    assert hook._resolve_namespace() == "project:walked"


def test_hook_env_fallback(tmp_path, monkeypatch):
    d = tmp_path / "plain"
    d.mkdir()
    monkeypatch.chdir(d)
    monkeypatch.setenv("ARK_PROJECT", "envns")
    assert hook._resolve_namespace() == "envns"


def test_hook_git_remote_derivation(tmp_path, monkeypatch):
    repo = _make_repo(tmp_path / "repo", "https://github.com/someone/My_Repo.git")
    deep = repo / "pkg"
    deep.mkdir()
    monkeypatch.chdir(deep)
    assert hook._resolve_namespace() == "project:my-repo"


def test_hook_manifest_and_basename(tmp_path, monkeypatch):
    d = tmp_path / "pyproj"
    d.mkdir()
    _write(d / "pyproject.toml", '[project]\nname = "Cool-Thing"\n')
    monkeypatch.chdir(d)
    assert hook._resolve_namespace() == "project:cool-thing"
    plain = tmp_path / "MyFolder"
    plain.mkdir()
    monkeypatch.chdir(plain)
    assert hook._resolve_namespace() == "project:myfolder"