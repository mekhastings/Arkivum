"""Server-side normalization + hashing helpers. stdlib-only so they can be
shared by the writer, backfill, and dedup workers without extra deps.

The hook stays a separate stdlib single-file client and never imports this;
normalization is a server concern (plan Phase 0 item 7).
"""
from __future__ import annotations

import hashlib
import json
import os
import unicodedata
from pathlib import Path

__all__ = ["normalize_text", "content_hash", "resolve_namespace"]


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


def resolve_namespace(explicit: str | None = None, cwd: str | os.PathLike | None = None) -> str:
    """Resolve the project namespace identically for hook and MCP (plan Phase 3 item 1).

    Priority: explicit argument > .ark-project file (upward walk from CWD)
    > ARK_PROJECT env > "world". The .ark-project file is JSON
    {"namespace": "<ns>", "version": 1}.
    """
    if explicit and explicit.strip():
        return explicit.strip()
    start = Path(cwd) if cwd else Path(os.getcwd())
    try:
        for base in [start, *start.parents]:
            cand = base / ".ark-project"
            if cand.is_file():
                data = json.loads(cand.read_text(encoding="utf-8"))
                ns = (data or {}).get("namespace")
                if isinstance(ns, str) and ns.strip():
                    return ns.strip()
                break  # malformed file: stop walking, fall through to env
    except Exception:
        pass  # unreadable/malformed .ark-project: fall through to env
    env = os.getenv("ARK_PROJECT")
    if env and env.strip():
        return env.strip()
    return "world"