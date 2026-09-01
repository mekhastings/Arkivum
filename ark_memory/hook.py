"""Universal pre-prompt hook - all agents share same memory-server WAL.

Replicable: single file, no agent-specific code. Any agent just sets
ARK_MEMORY_URL=http://127.0.0.1:8765 and calls:

  python -m ark_memory.hook --prompt "user question" --namespace world --limit 5

Or as opencode hook: command ["python","-m","ark_memory.hook","--prompt","{prompt}"]
The hook does targeted BM25 recall (AND) via HTTP to memory-server and prints:

  Relevant memories (world):
  - [core] world: content ...

All agents on 192.168.68.x share same DB at /opt/ark-memory/memory.db
via 127.0.0.1:8765 (single writer, many readers, WAL).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from typing import Optional


def _base_url() -> str:
    return (os.getenv("ARK_MEMORY_URL") or os.getenv("ARK_MEM_URL") or "http://127.0.0.1:8765").rstrip("/")


def _headers():
    h = {}
    k = os.getenv("ARK_API_KEY")
    if k:
        h["X-API-Key"] = k
    return h


def recall(q: str, namespace: Optional[str] = None, tier: Optional[str] = None, limit: int = 5) -> list:
    """Targeted recall via memory-server REST - shared memory."""
    if not q or not q.strip():
        return []
    # keep q as-is, server does AND sanitization
    params = {"q": q.strip()[:500], "limit": str(limit)}
    if namespace:
        params["namespace"] = namespace
    if tier:
        params["tier"] = tier
    url = f"{_base_url()}/api/recall?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=_headers())
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            data = json.loads(r.read().decode())
            return data.get("results", [])
    except Exception:
        return []


def boot(namespace: Optional[str] = None, limit: int = 10) -> list:
    """Boot recent memories for session start."""
    url = f"{_base_url()}/export?format=json"
    if namespace:
        url += "&" + urllib.parse.urlencode({"namespace": namespace})
    req = urllib.request.Request(url, headers=_headers())
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            data = json.loads(r.read().decode())
            # data is list[mem], sort by created_at desc
            data = sorted(data, key=lambda x: x.get("created_at", 0), reverse=True)[:limit]
            return data
    except Exception:
        return []


def format_memories(mems: list, header: str = "Relevant memories") -> str:
    if not mems:
        return ""
    lines = [f"{header}:"]
    for m in mems:
        ns = m.get("namespace", "?")
        tier = m.get("tier", "?")
        content = (m.get("content") or "").strip().replace("\n", " ")[:280]
        lines.append(f"- [{tier}] {ns}: {content}")
    return "\n".join(lines)


def inject_for_prompt(prompt: str, namespaces: list[str] | None = None, limit_per_ns: int = 3) -> str:
    """Main hook: recall for prompt across namespaces, return injection text."""
    if not prompt or len(prompt.strip()) < 3:
        return ""
    # default namespaces: world + coding, plus project:slug if in env
    if namespaces is None:
        namespaces = ["world", "coding"]
        proj = os.getenv("ARK_PROJECT") or os.getenv("PROJECT_SLUG")
        if proj:
            namespaces.append(f"project:{proj}")
        # if prompt mentions music/art etc., add them
        low = prompt.lower()
        for kw, ns in [("music", "music"), ("lyric", "music"), ("art", "art"), ("visual", "visual-media"), ("plan", "planning")]:
            if kw in low and ns not in namespaces:
                namespaces.append(ns)

    all_mems = []
    seen = set()
    for ns in namespaces:
        mems = recall(prompt, namespace=ns, limit=limit_per_ns)
        for m in mems:
            mid = m.get("id")
            if mid not in seen:
                seen.add(mid)
                all_mems.append(m)
        if len(all_mems) >= 5:
            break

    # fallback: if no namespace hit, try broad (no ns) for 2
    if not all_mems:
        mems = recall(prompt, namespace=None, limit=3)
        all_mems = mems[:3]

    if not all_mems:
        return ""
    return format_memories(all_mems)


def main():
    p = argparse.ArgumentParser(description="Ark Memory hook - auto-recall for any agent, all share memory-server")
    p.add_argument("--prompt", required=False, default="", help="user prompt to recall for")
    p.add_argument("--namespace", default=None, help="force namespace, else auto world+coding")
    p.add_argument("--limit", type=int, default=3, help="per-namespace limit")
    p.add_argument("--boot", action="store_true", help="boot mode: recent memories, not recall")
    p.add_argument("--stdin", action="store_true", help="read prompt from stdin")
    args = p.parse_args()

    prompt = args.prompt
    if args.stdin:
        prompt = sys.stdin.read()

    if args.boot:
        mems = boot(namespace=args.namespace, limit=args.limit)
        out = format_memories(mems, header=f"Boot memories ({args.namespace or 'all'})")
        if out:
            print(out)
        return

    if args.namespace:
        mems = recall(prompt, namespace=args.namespace, limit=args.limit)
        out = format_memories(mems, header=f"Relevant memories ({args.namespace})")
    else:
        out = inject_for_prompt(prompt, limit_per_ns=args.limit)

    if out:
        # opencode hooks expect stdout to be injected as context
        print(out)


if __name__ == "__main__":
    main()
