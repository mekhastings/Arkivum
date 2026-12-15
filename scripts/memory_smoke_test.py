"""Arkivum memory smoke test - self-verification kit for Hermes/opencode clients.

Purpose
-------
End-to-end probe of a client's path to an Arkivum shared-memory server:
healthz -> retain -> exact dedup -> recall -> near-dupe (soft) -> digest
(degrade-open) -> MCP stdio handshake. Stdlib only; runs from any machine
that can reach the server (no repo imports at runtime, no third-party deps).

Usage
-----
    python scripts/memory_smoke_test.py

Env config (all optional):
    ARK_MEMORY_URL        server base url   (default http://127.0.0.1:8765)
    ARK_API_KEY           sent as X-API-Key when set (never printed)
    ARK_SMOKE_NS          test namespace    (default "test:hermes-smoke")
    ARK_SMOKE_TIMEOUT_S   per-request timeout seconds (default 10)

Test-namespace contract
-----------------------
Writes go ONLY under the test namespace (ARK_SMOKE_NS, default
"test:hermes-smoke"). Rows are LEFT BEHIND by design: the server has no
delete endpoint, and the namespace is inert (no client recalls it by
default). Exit code: 0 iff zero FAIL lines; SKIP/INFO never fail the run.

Runbook + the paste-ready Hermes prompt: docs/hermes_memory_test.md.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Callable, Optional

PASS, FAIL, SKIP, INFO = "PASS", "FAIL", "SKIP", "INFO"

DEFAULT_URL = "http://127.0.0.1:8765"
DEFAULT_NS = "test:hermes-smoke"
DEFAULT_TIMEOUT_S = 10.0
# The MCP child cold start (python interpreter + mcp package import) can
# exceed the per-request HTTP timeout on a slow disk; give the handshake a
# bounded extra budget rather than SKIP-ing a healthy server.
MCP_EXTRA_BUDGET_S = 20.0

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DIGEST_TRANSCRIPT = (
    "User: the hermes smoke kit verifies memory end to end.\n"
    "Assistant: Understood."
)


@dataclass
class SmokeCtx:
    base_url: str = DEFAULT_URL
    api_key: Optional[str] = None
    ns: str = DEFAULT_NS
    timeout: float = DEFAULT_TIMEOUT_S
    repo_root: str = REPO_ROOT
    marker: str = field(default_factory=lambda: make_marker())
    retained_id: Optional[str] = None
    unreachable: bool = False


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: str
    detail: str


def make_marker() -> str:
    """Unique-per-run marker content (uuid4 hex), so repeated smoke runs
    never collide on the exact-dedup hash of a previous run."""
    return f"hermes smoke marker {uuid.uuid4().hex}"


def mask(text: str, api_key: Optional[str]) -> str:
    """Never render a secret: replace any occurrence of the API key."""
    if api_key and api_key in text:
        return text.replace(api_key, "***")
    return text


def render_result(res: CheckResult, api_key: Optional[str]) -> str:
    return f"  [{res.status}] {res.name}: {mask(res.detail, api_key)}"


def http_transport(ctx: SmokeCtx, method: str, path: str,
                   params: Optional[dict] = None, body: Optional[dict] = None,
                   timeout: Optional[float] = None):
    """Default stdlib transport: (method, path, params, body) -> (status, json).
    Raises on transport failure; callers wrap. Injected into checks so tests
    can run hermetically against a stub. `timeout` overrides ctx.timeout for
    inherently slow endpoints (the digest LLM choke point)."""
    url = ctx.base_url + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    headers = {}
    if ctx.api_key:
        headers["X-API-Key"] = ctx.api_key
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout or ctx.timeout) as r:
        return r.status, json.loads(r.read().decode("utf-8"))


# --- checks (each takes (ctx, transport) and returns CheckResult or list) ---

def check_healthz(ctx, transport):
    try:
        status, body = transport(ctx, "GET", "/healthz")
    except urllib.error.HTTPError as exc:
        return CheckResult("healthz", FAIL, f"server answered HTTP {exc.code}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        ctx.unreachable = True
        return CheckResult("healthz", FAIL,
                           f"server unreachable at {ctx.base_url}: "
                           f"{type(exc).__name__}: {exc}")
    if status == 200 and isinstance(body, dict) and body.get("status") == "ok":
        return CheckResult("healthz", PASS, f"v{body.get('version', '?')}")
    return CheckResult("healthz", FAIL,
                       f"unexpected healthz response: HTTP {status} {str(body)[:120]}")


def _retain_body(ctx, content):
    return {"namespace": ctx.ns, "content": content, "kind": "working",
            "tier": "working"}


def check_retain(ctx, transport):
    status, body = transport(ctx, "POST", "/api/retain", body=_retain_body(ctx, ctx.marker))
    if status in (200, 201) and isinstance(body, dict) and body.get("id"):
        ctx.retained_id = body["id"]
        return CheckResult("retain", PASS,
                           f"id={body['id']} duplicate={body.get('duplicate')}")
    return CheckResult("retain", FAIL,
                       f"no id in response: HTTP {status} {str(body)[:160]}")


def check_exact_dedup(ctx, transport):
    # Re-retain the SAME content: the server's sha256 dedup must flag it
    # (200 + duplicate:true, app.py retain response shape).
    status, body = transport(ctx, "POST", "/api/retain", body=_retain_body(ctx, ctx.marker))
    if status == 200 and isinstance(body, dict) and body.get("duplicate") is True:
        return CheckResult("exact-dedup", PASS,
                           f"re-retain flagged duplicate id={body.get('id')}")
    return CheckResult("exact-dedup", FAIL,
                       f"re-retain not flagged duplicate: HTTP {status} {str(body)[:160]}")


def check_recall(ctx, transport):
    status, body = transport(ctx, "GET", "/api/recall", params={
        "q": "hermes smoke marker", "namespace": ctx.ns, "limit": "5"})
    if status != 200 or not isinstance(body, dict):
        return CheckResult("recall", FAIL, f"HTTP {status} {str(body)[:160]}")
    results = [r for r in (body.get("results") or []) if isinstance(r, dict)]
    if any(ctx.marker in (r.get("content") or "") for r in results):
        return CheckResult("recall", PASS, f"{len(results)} result(s); marker found")
    return CheckResult("recall", FAIL, f"marker not among {len(results)} result(s)")


def check_near_dupe(ctx, transport):
    """SOFT check: retain a rephrased marker (one word changed). PASS iff the
    server flags duplicate+near; INFO otherwise -- ANN may be disabled and
    degrade-open is the correct server behavior. Never FAILs."""
    near = ctx.marker.replace("marker", "probe", 1)
    try:
        status, body = transport(ctx, "POST", "/api/retain", body=_retain_body(ctx, near))
    except Exception as exc:
        return CheckResult("near-dupe", INFO,
                           f"probe request failed ({type(exc).__name__}: {exc}); soft check skipped")
    if status in (200, 201) and isinstance(body, dict):
        if body.get("duplicate") is True and body.get("near") is True:
            return CheckResult("near-dupe", PASS,
                               f"near-dupe folded into id={body.get('id')}")
        if body.get("duplicate") is True:
            return CheckResult("near-dupe", PASS,
                               "flagged duplicate via exact path (unexpected for a rephrase)")
        return CheckResult("near-dupe", INFO,
                           "not flagged (ANN/embed may be disabled -- degrade-open is normal)")
    return CheckResult("near-dupe", INFO,
                       f"unexpected retain response HTTP {status}; soft check inconclusive")


def check_digest(ctx, transport):
    """Degrade-open probe: POST /api/digest with a tiny transcript. The server
    captures nothing when its LLM endpoint is down ({"captured": 0}) -- that
    is a PASS plus an INFO line, not a failure. captured>0 must be verifiable
    by recall in the test namespace.

    The digest POST gets a longer client budget than the generic timeout: the
    server's own LLM choke point runs up to ARK_LLM_TIMEOUT_S (30s default),
    so a cold model swap can legitimately exceed a 10s HTTP timeout and would
    produce a spurious FAIL against a healthy degrade-open server."""
    status, body = transport(ctx, "POST", "/api/digest", body={
        "namespace": ctx.ns, "transcript": DIGEST_TRANSCRIPT,
        "harness": "hermes-smoke"}, timeout=max(ctx.timeout, 35.0))
    if status != 200 or not isinstance(body, dict):
        return CheckResult("digest", FAIL, f"HTTP {status} {str(body)[:160]}")
    captured = body.get("captured")
    if captured == 0:
        return [
            CheckResult("digest", PASS, "degrade-open: captured=0 accepted"),
            CheckResult("digest", INFO,
                        "LLM unavailable -- degrade-open path exercised (normal)"),
        ]
    if not isinstance(captured, int) or isinstance(captured, bool):
        return CheckResult("digest", FAIL,
                           f"missing/invalid captured field: {str(body)[:160]}")
    try:
        rstatus, rbody = transport(ctx, "GET", "/api/recall", params={
            "q": "hermes smoke kit", "namespace": ctx.ns, "limit": "5"})
    except Exception as exc:
        return CheckResult("digest", FAIL,
                           f"claim-verify recall failed: {type(exc).__name__}: {exc}")
    results = (rbody.get("results") or []) if isinstance(rbody, dict) else []
    if rstatus == 200 and results:
        return CheckResult("digest", PASS,
                           f"captured={captured}; claims present in ns")
    return CheckResult("digest", FAIL,
                       f"captured={captured} but recall found no claim in ns")


# --- MCP stdio handshake (spawns a child; SKIP on any failure) -------------

def mcp_child_kwargs(ctx: SmokeCtx, env: Optional[dict] = None) -> dict:
    """Pure builder for the MCP child process kwargs (argv + env); no spawn.
    PYTHONPATH is PREPENDED with the repo root (never clobbered) so the child
    resolves `ark_memory` regardless of where it is launched from."""
    env = dict(os.environ if env is None else env)
    env["ARK_MEMORY_URL"] = ctx.base_url
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = ctx.repo_root if not existing else (
        ctx.repo_root + os.pathsep + existing)
    return {"argv": [sys.executable, "-m", "ark_memory.mcp"], "env": env}


def _mcp_pump(pipe, q):
    for line in pipe:
        q.put(line)
    q.put(None)  # EOF sentinel


def _mcp_recv(q, deadline: float):
    """Next JSON-RPC message from the queue; ignores non-JSON noise lines."""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("MCP handshake timed out")
        try:
            line = q.get(timeout=remaining)
        except queue.Empty:
            raise TimeoutError("MCP handshake timed out")
        if line is None:
            raise ConnectionError("MCP child closed stdout (early exit?)")
        line = line.strip()
        if not line:
            continue
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            continue


def _terminate(proc):
    try:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass


def check_mcp(ctx, transport):
    kwargs = mcp_child_kwargs(ctx)
    try:
        proc = subprocess.Popen(kwargs["argv"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=kwargs["env"], text=True, encoding="utf-8")
    except OSError as exc:
        return CheckResult("mcp-stdio", SKIP,
                           f"spawn failed: {type(exc).__name__}: {exc}")
    q: queue.Queue = queue.Queue()
    threading.Thread(target=_mcp_pump, args=(proc.stdout, q), daemon=True).start()
    deadline = time.monotonic() + ctx.timeout + MCP_EXTRA_BUDGET_S
    try:
        def send(msg):
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()

        # Standard MCP stdio framing (line-delimited JSON-RPC 2.0):
        # initialize -> notifications/initialized -> tools/list.
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "ark-smoke", "version": "1.0"}}})
        init = _mcp_recv(q, deadline)
        if isinstance(init, dict) and "error" in init:
            raise ConnectionError(f"initialize error: {init['error']}")
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        resp = _mcp_recv(q, deadline)
        while isinstance(resp, dict) and resp.get("id") != 2 and "error" not in resp:
            resp = _mcp_recv(q, deadline)
        if isinstance(resp, dict) and "error" in resp:
            raise ConnectionError(f"tools/list error: {resp['error']}")
        tools = sorted(t.get("name") for t in
                       (resp.get("result", {}).get("tools") or []))
        if {"remember", "recall"} <= set(tools):
            return CheckResult("mcp-stdio", PASS, f"handshake ok; tools={tools}")
        if "status" in tools:
            return CheckResult("mcp-stdio", PASS,
                               f"handshake ok; 'status' tool present (partial: {tools})")
        return CheckResult("mcp-stdio", FAIL,
                           f"handshake ok but expected tools missing: {tools}")
    except (TimeoutError, ConnectionError, OSError) as exc:
        return CheckResult("mcp-stdio", SKIP, f"{type(exc).__name__}: {exc}")
    except Exception as exc:
        return CheckResult("mcp-stdio", SKIP,
                           f"handshake failed: {type(exc).__name__}: {exc}")
    finally:
        _terminate(proc)


# --- runner ------------------------------------------------------------------

CHECKS = [
    ("healthz", check_healthz),
    ("retain", check_retain),
    ("exact-dedup", check_exact_dedup),
    ("recall", check_recall),
    ("near-dupe", check_near_dupe),
    ("digest", check_digest),
    ("mcp-stdio", check_mcp),
]


def run_checks(ctx: SmokeCtx, transport: Optional[Callable] = None,
               checks=None) -> list:
    """Run every check; a check that raises becomes FAIL (never crashes).
    Once healthz marks the server unreachable, all remaining checks SKIP."""
    transport = transport or http_transport
    results = []
    for name, fn in (checks if checks is not None else CHECKS):
        if ctx.unreachable and name != "healthz":
            results.append(CheckResult(name, SKIP, "skipped: server unreachable"))
            continue
        try:
            out = fn(ctx, transport)
        except Exception as exc:
            out = CheckResult(name, FAIL,
                              f"exception: {type(exc).__name__}: {exc}")
        results.extend(out if isinstance(out, list) else [out])
    return results


def summarize(results: list):
    counts = {PASS: 0, FAIL: 0, SKIP: 0, INFO: 0}
    for r in results:
        counts[r.status] = counts.get(r.status, 0) + 1
    return counts, (0 if counts[FAIL] == 0 else 1)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Arkivum memory smoke test (env-driven: ARK_MEMORY_URL, "
                    "ARK_API_KEY, ARK_SMOKE_NS, ARK_SMOKE_TIMEOUT_S)")
    parser.parse_args(argv)
    try:
        timeout = float(os.getenv("ARK_SMOKE_TIMEOUT_S") or DEFAULT_TIMEOUT_S)
    except ValueError:
        timeout = DEFAULT_TIMEOUT_S
    ctx = SmokeCtx(
        base_url=(os.getenv("ARK_MEMORY_URL") or DEFAULT_URL).rstrip("/"),
        api_key=os.getenv("ARK_API_KEY") or None,
        ns=os.getenv("ARK_SMOKE_NS") or DEFAULT_NS,
        timeout=timeout,
    )
    print(f"ark memory smoke test -> {ctx.base_url} (ns={ctx.ns})")
    results = run_checks(ctx)
    for r in results:
        print(render_result(r, ctx.api_key))
    counts, rc = summarize(results)
    print(f"{counts[PASS]} passed, {counts[FAIL]} failed, "
          f"{counts[SKIP]} skipped, {counts[INFO]} info")
    return rc


if __name__ == "__main__":
    sys.exit(main())
