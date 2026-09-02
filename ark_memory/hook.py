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


def _clean_content(s: str) -> str:
    """Strip file paths, SHA256, SETUP noise for clean inject."""
    import re as _re
    # remove Windows file paths C:\..., /srv/..., SHA256:...
    s = _re.sub(r"[A-Z]:\\[^\s]*", "", s)
    s = _re.sub(r"/srv/[^\s]*", "", s)
    s = _re.sub(r"SHA256:[^\s]*", "", s)
    s = _re.sub(r"ssh-ed25519\s+\S+", "", s)
    s = _re.sub(r"\s+", " ", s).strip()
    # remove SETUP noise
    s = s.replace("SETUP_memory-server.md", "").replace("deploy/ark-memory.service", "").strip()
    return s[:280]


def format_memories(mems: list, header: str = "Relevant memories") -> str:
    if not mems:
        return ""
    # filter: importance >=0.5, dedupe, strip file noise, limit 2, no extra stuff
    cleaned = []
    seen_content = set()
    for m in mems:
        if m.get("importance", 0.5) < 0.4:
            continue
        raw = (m.get("content") or "").strip()
        # skip raw file-path memories
        if raw.startswith("C:\\") or "bench-readonly-ed25519.pub:1" in raw or "SHA256:" in raw:
            continue
        content = _clean_content(raw)
        if not content or content in seen_content:
            continue
        # skip very short or noisy
        if len(content) < 15:
            continue
        seen_content.add(content)
        cleaned.append({**m, "content": content})
        if len(cleaned) >= 2:
            break
    if not cleaned:
        return ""
    lines = [f"{header}:"]
    for m in cleaned:
        ns = m.get("namespace", "?")
        tier = m.get("tier", "?")
        content = m.get("content", "")
        lines.append(f"- [{tier}] {ns}: {content}")
    return "\n".join(lines)


_STOPWORDS = {"what","is","are","who","how","to","on","my","a","an","the","in","for","of","and","or","do","does","did","be","am","you","your","me","us","we"}

def _keywords(q: str) -> str:
    """Extract keywords for targeted recall: remove stopwords, keep nouns/verbs."""
    toks = [t for t in q.lower().split() if t not in _STOPWORDS]
    # keep at least 1-2 keywords, fallback to original if all stopwords
    return " ".join(toks) if toks else q

def _slugify(s: str) -> str:
    import re as _re
    s = s.strip().lower().replace("_", "-")
    s = _re.sub(r"[^a-z0-9\-]+", "-", s)
    s = _re.sub(r"-+", "-", s).strip("-")
    return s[:64]


def _detect_project() -> str | None:
    """Auto-detect project slug from env or cwd git. Scoped: only project:slug when in that project dir."""
    # explicit env wins
    env = os.getenv("ARK_PROJECT") or os.getenv("PROJECT_SLUG")
    if env and env.strip():
        slug = _slugify(env.strip())
        return slug if slug else None
    # try git remote origin -> repo name
    try:
        import subprocess

        # find git root
        root = None
        cwd = os.getcwd()
        # walk up 4 levels looking for .git
        for base in [cwd] + [os.path.join(cwd, *[".."] * i) for i in range(1, 5)]:
            cand = os.path.join(os.path.abspath(base), ".git")
            if os.path.exists(cand):
                root = os.path.abspath(base)
                break
        if root:
            # parse remote url
            proc = subprocess.run(["git", "config", "--get", "remote.origin.url"], cwd=root, capture_output=True, text=True, timeout=1)
            url = (proc.stdout or "").strip()
            if url:
                # handle https://github.com/owner/repo.git , git@github.com:owner/repo.git , /path/to/repo
                tail = url.rstrip("/").split("/")[-1].removesuffix(".git").split(":")[-1]
                slug = _slugify(tail)
                if slug:
                    return slug
            # fallback to directory name of git root
            slug = _slugify(os.path.basename(root))
            if slug and slug not in {"src", "repo", "ark", "ark-memory", "ark-mem"}:
                return slug
    except Exception:
        pass
    # fallback to cwd basename (project dir) if not generic
    try:
        base = _slugify(os.path.basename(os.getcwd()))
        if base and base not in {"home", "service-user", "src", "repo", "projects", "work", "code", "tmp", "ark", "ark-memory"}:
            return base
    except Exception:
        pass
    return None


def inject_for_prompt(prompt: str, namespaces: list[str] | None = None, limit_per_ns: int = 2) -> str:
    """Main hook: recall for prompt across namespaces, return injection text. Filtered, deduped, no extra stuff.
    World/coding always span projects; project:slug is scoped via auto-detect (cwd git) or ARK_PROJECT env.
    """
    if not prompt or len(prompt.strip()) < 3:
        return ""
    # use keywords for recall, not full prompt with stopwords
    q = _keywords(prompt)
    if namespaces is None:
        namespaces = ["world", "coding"]
        proj = _detect_project()
        if proj:
            namespaces.append(f"project:{proj}")
        low = prompt.lower()
        for kw, ns in [("music", "music"), ("lyric", "music"), ("art", "art"), ("visual", "visual-media"), ("plan", "planning")]:
            if kw in low and ns not in namespaces:
                namespaces.append(ns)

    all_mems = []
    seen = set()
    for ns in namespaces:
        # fetch 5 to allow filtering file-path noise down to 2 clean, use keywords not full prompt
        mems = recall(q, namespace=ns, limit=5)
        for m in mems:
            mid = m.get("id")
            if mid not in seen:
                seen.add(mid)
                all_mems.append(m)
        if len(all_mems) >= 5:
            break

    if not all_mems:
        # fallback: search all but keep scoping - only global namespaces + detected project:slug
        # prevents project:other leaking into world queries
        proj_fb = _detect_project()
        mems = recall(q, namespace=None, limit=10)
        filtered = []
        for m in mems:
            ns = (m.get("namespace") or "").strip()
            if ns.startswith("project:"):
                if proj_fb and ns == f"project:{proj_fb}":
                    filtered.append(m)
            else:
                # global categories always allowed (world etc spans projects)
                filtered.append(m)
            if len(filtered) >= 5:
                break
        all_mems = filtered[:5]

    if not all_mems:
        return ""
    # format_memories will filter to 2 clean, importance>=0.4, no file paths
    return format_memories(all_mems)


def main():
    p = argparse.ArgumentParser(description="Ark Memory hook - auto-recall for any agent, all share memory-server")
    p.add_argument("--prompt", required=False, default="", help="user prompt to recall for")
    p.add_argument("--namespace", default=None, help="force namespace, else auto world+coding")
    p.add_argument("--limit", type=int, default=2, help="per-namespace limit (clean, filtered to 2)")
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
        # use keywords for targeted recall even with explicit namespace
        q = _keywords(prompt) if prompt else prompt
        mems = recall(q, namespace=args.namespace, limit=args.limit)
        # fallback to prompt if keywords yields nothing and prompt different
        if not mems and q != prompt:
            mems = recall(prompt, namespace=args.namespace, limit=args.limit)
        out = format_memories(mems, header=f"Relevant memories ({args.namespace})")
    else:
        out = inject_for_prompt(prompt, limit_per_ns=args.limit)

    if out:
        # opencode hooks expect stdout to be injected as context
        print(out)


if __name__ == "__main__":
    main()
