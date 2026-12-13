"""Server-side normalization + hashing helpers. stdlib-only so they can be
shared by the writer, backfill, and dedup workers without extra deps.

The hook stays a separate stdlib single-file client and never imports this;
normalization is a server concern (plan Phase 0 item 7).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from pathlib import Path

__all__ = ["normalize_text", "content_hash", "resolve_namespace", "provision_ark_project"]


def normalize_text(text: str) -> str:
    """Canonical form used for dedup hashing.

    NFC -> casefold -> collapse whitespace -> trim. Deterministic across
    clients so identical logical content hashes identically.
    """
    if not text:
        return ""
    t = unicodedata.normalize("NFC", text)
    t = t.casefold()
    # collapse any run of whitespace (incl. tabs/newlines) to a single space
    t = " ".join(t.split())
    return t.strip()


def content_hash(text: str) -> str:
    """SHA-256 hex of the normalized text. Exact-match dedup key."""
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def _slugify(s: str) -> str:
    """Slug form used for derived project namespaces. Mirrors hook._slugify
    (the hook never imports this module -- keep the two in sync)."""
    s = s.strip().lower().replace("_", "-")
    s = re.sub(r"[^a-z0-9\-]+", "-", s)
    s = re.sub(r"-+", "-", s).strip("-")
    return s[:64]


def _repo_tail(url: str) -> str:
    """Last path/colon segment of a git remote url, minus a trailing .git.
    Handles https://host/owner/repo.git, git@host:owner/repo.git, /path/to/repo."""
    return url.rstrip("/").split("/")[-1].removesuffix(".git").split(":")[-1]


def _git_origin_url(d: Path) -> str | None:
    """remote.origin.url read directly from .git/config (no git binary needed).
    Handles .git being a gitdir pointer file (worktrees/submodules). Never raises."""
    try:
        git = d / ".git"
        if git.is_dir():
            cfg = git / "config"
        elif git.is_file():
            target = None
            for line in git.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.strip().startswith("gitdir:"):
                    target = line.split(":", 1)[1].strip()
                    break
            if not target:
                return None
            cfg = Path(target)
            if not cfg.is_absolute():
                cfg = d / cfg
        else:
            return None
        text = cfg.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None
    m = re.search(r'\[\s*remote\s+"origin"\s*\]\s*\n(.*?)(?=\n\s*\[|\Z)', text, re.S)
    if not m:
        return None
    m2 = re.search(r"(?m)^\s*url\s*=\s*(.+?)\s*$", m.group(1))
    return m2.group(1) if m2 else None


def _manifest_name(d: Path) -> str | None:
    """First manifest name found in d: package.json ("@scope/pkg" -> "pkg"),
    pyproject.toml [project] name, Cargo.toml name, go.mod module last segment.
    Missing files / unparsable manifests are skipped. Never raises."""
    try:
        pj = d / "package.json"
        if pj.is_file():
            data = json.loads(pj.read_text(encoding="utf-8"))
            name = data.get("name") if isinstance(data, dict) else None
            if isinstance(name, str) and name.strip():
                name = name.strip()
                if name.startswith("@") and "/" in name:
                    name = name.split("/", 1)[1]
                return name
    except Exception:
        pass
    try:
        pp = d / "pyproject.toml"
        if pp.is_file():
            text = pp.read_text(encoding="utf-8", errors="replace")
            m = re.search(r"\[\s*project\s*\][^\[]*?\bname\s*=\s*[\"']([^\"']+)[\"']", text, re.S)
            if m and m.group(1).strip():
                return m.group(1).strip()
    except Exception:
        pass
    try:
        cg = d / "Cargo.toml"
        if cg.is_file():
            text = cg.read_text(encoding="utf-8", errors="replace")
            m = re.search(r"\[\s*package\s*\][^\[]*?\bname\s*=\s*[\"']([^\"']+)[\"']", text, re.S)
            if not m:
                m = re.search(r"(?m)^\s*name\s*=\s*[\"']([^\"']+)[\"']", text)
            if m and m.group(1).strip():
                return m.group(1).strip()
    except Exception:
        pass
    try:
        gm = d / "go.mod"
        if gm.is_file():
            text = gm.read_text(encoding="utf-8", errors="replace")
            m = re.search(r"(?m)^\s*module\s+(\S+)", text)
            if m and m.group(1).strip():
                return m.group(1).strip().rstrip("/").split("/")[-1]
    except Exception:
        pass
    return None


def _derive_project_ns(start_dir: str | os.PathLike) -> str | None:
    """Ladder steps 4-6 at the dir where the upward walk stopped:
    git origin remote -> manifest name -> basename, slugified as "project:<slug>".
    Returns None when nothing derivable (empty slug). Never raises."""
    d = Path(start_dir)
    url = _git_origin_url(d)
    if url:
        slug = _slugify(_repo_tail(url))
        if slug:
            return f"project:{slug}"
    name = _manifest_name(d)
    if name:
        slug = _slugify(name)
        if slug:
            return f"project:{slug}"
    slug = _slugify(d.name)
    return f"project:{slug}" if slug else None


def _walk_namespace(start: Path) -> tuple[str | None, Path]:
    """Bounded upward walk (64 levels) from start. Stops at the first dir
    containing .ark-project OR .git (.ark-project wins within that dir).

    Returns (namespace, stop_dir): namespace is non-None only when a valid
    .ark-project was found; a malformed/namespace-less .ark-project stops the
    walk with None (fall-through), and stop_dir is where the walk ended."""
    base = start
    for _ in range(64):
        cand = base / ".ark-project"
        if cand.is_file():
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
                ns = (data or {}).get("namespace") if isinstance(data, dict) else None
                if isinstance(ns, str) and ns.strip():
                    return ns.strip(), base
            except Exception:
                pass
            return None, base  # malformed file: stop walking, fall through
        if (base / ".git").exists():
            return None, base
        parent = base.parent
        if parent == base:
            break
        base = parent
    return None, start


def resolve_namespace(explicit: str | None = None, start: str | os.PathLike | None = None) -> str:
    """Resolve the project namespace via the unified derivation ladder.

    1. explicit argument (non-empty after strip) as-is.
    2. .ark-project ({"namespace": "<ns>", "version": 1}) found by a bounded
       upward walk from ``start`` (default os.getcwd(), 64 levels); the walk
       stops at the first dir containing .ark-project OR .git (.ark-project
       wins within a dir; a malformed .ark-project stops the walk).
    3. ARK_PROJECT env as-is.
    4. git origin remote of the walk-stop dir -> "project:<slug>".
    5. manifest name (package.json / pyproject.toml / Cargo.toml / go.mod)
       at the walk-stop dir -> "project:<slug>".
    6. basename of the walk-stop dir -> "project:<slug>".
    7. else "world".
    """
    if explicit and explicit.strip():
        return explicit.strip()
    start_dir = Path(start) if start else Path(os.getcwd())
    ns, stop = _walk_namespace(start_dir)
    if ns:
        return ns
    env = os.getenv("ARK_PROJECT")
    if env and env.strip():
        return env.strip()
    derived = _derive_project_ns(stop)
    return derived if derived else "world"


def provision_ark_project(start: str | os.PathLike | None = None) -> str | None:
    """Idempotent provision-on-open primitive: ensure a .ark-project at the
    project root and return its namespace.

    Walks up (same bounded walk as resolve_namespace) for .ark-project or
    .git. If a valid .ark-project exists its namespace is returned unchanged.
    Otherwise the namespace is derived at the walk-stop dir (git remote ->
    manifest -> basename) and written there as {"namespace": "<ns>",
    "version": 1}. Never raises: returns None on failure, and writes nothing
    when derivation yields nothing (would-be "world")."""
    try:
        start_dir = Path(start) if start else Path(os.getcwd())
        ns, stop = _walk_namespace(start_dir)
        if ns:
            return ns
        derived = _derive_project_ns(stop)
        if not derived:
            return None
        payload = json.dumps({"namespace": derived, "version": 1}, indent=2) + "\n"
        (stop / ".ark-project").write_text(payload, encoding="utf-8")
        return derived
    except Exception:
        return None