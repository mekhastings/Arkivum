"""Hermetic tests for scripts/memory_smoke_test.py (NO network, NO server,
NO fastembed). The script is a plain sync-stdlib module; it is loaded directly
via importlib from its file path, same approach as
tests/test_nightly_promotion.py. Contract under test:

  * summarize/exit-code logic: exit 0 iff zero FAIL; SKIP/INFO never fail;
  * healthz unreachable -> all remaining checks SKIP, exit 1;
  * the run marker is unique per run (uuid4 hex);
  * masking: rendered detail lines never contain the API key;
  * the MCP check's child-process kwargs builder (argv + PYTHONPATH prepend)
    is pure -- no spawn; and a spawn failure degrades to SKIP, never a crash;
  * per-check semantics (retain id capture, exact-dedup flag, recall marker,
    near-dupe soft INFO, digest degrade-open vs verify-FAIL) via a stub
    transport.
"""
import importlib.util
import os
import sys
import urllib.error
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_smoke_module():
    spec = importlib.util.spec_from_file_location(
        "memory_smoke_test", REPO_ROOT / "scripts" / "memory_smoke_test.py"
    )
    mod = importlib.util.module_from_spec(spec)
    # Register BEFORE exec: the script uses @dataclass with postponed
    # annotations, which resolves via sys.modules[cls.__module__].
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def smoke():
    return _load_smoke_module()


def make_ctx(smoke, **over):
    kwargs = dict(base_url="http://smoke.invalid:1", api_key=None,
                  ns="test:hermes-smoke", timeout=1.0)
    kwargs.update(over)
    return smoke.SmokeCtx(**kwargs)


class StubTransport:
    """Callable transport mirroring http_transport's signature.

    routes maps (method, path) -> (status, body) or an Exception instance, or
    a LIST of those for repeated calls (popped in order)."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, ctx, method, path, params=None, body=None, timeout=None):
        self.calls.append((method, path, params, body))
        key = (method, path)
        if key not in self.routes:
            raise AssertionError(f"unexpected transport call: {method} {path}")
        val = self.routes[key]
        if isinstance(val, list):
            if not val:
                raise AssertionError(f"no queued response for {key}")
            val = val.pop(0)
        if isinstance(val, Exception):
            raise val
        return val


def rest_only_checks(smoke):
    return [c for c in smoke.CHECKS if c[0] != "mcp-stdio"]


def happy_routes(smoke, ctx, *, retained_id="m1"):
    return {
        ("GET", "/healthz"): (200, {"status": "ok", "version": "0.1.115"}),
        ("POST", "/api/retain"): [
            (201, {"id": retained_id, "duplicate": False}),
            (200, {"id": retained_id, "duplicate": True}),
            (201, {"id": "m2", "duplicate": False}),
        ],
        ("GET", "/api/recall"): (200, {"results": [{"content": ctx.marker}]}),
        ("POST", "/api/digest"): (200, {"captured": 0, "reason": "llm_unavailable"}),
    }


# --- summary / exit-code logic ----------------------------------------------

def test_summarize_exit_logic(smoke):
    R = smoke.CheckResult
    counts, rc = smoke.summarize([R("a", smoke.PASS, ""), R("b", smoke.SKIP, ""),
                                  R("c", smoke.INFO, "")])
    assert rc == 0 and counts[smoke.PASS] == 1
    counts, rc = smoke.summarize([R("a", smoke.PASS, ""), R("b", smoke.FAIL, "")])
    assert rc == 1 and counts[smoke.FAIL] == 1


def test_all_pass_end_to_end_exit_zero(smoke):
    ctx = make_ctx(smoke)
    transport = StubTransport(happy_routes(smoke, ctx))
    results = smoke.run_checks(ctx, transport, rest_only_checks(smoke))
    counts, rc = smoke.summarize(results)
    assert rc == 0 and counts[smoke.FAIL] == 0
    # near-dupe not flagged (no ANN in the stub) + digest captured=0
    # (degrade-open) -> two INFO lines, never FAIL
    assert counts[smoke.INFO] == 2
    assert [r.name for r in results] == [
        "healthz", "retain", "exact-dedup", "recall", "near-dupe",
        "digest", "digest"]  # digest emits PASS + INFO (degrade-open)


def test_healthz_unreachable_skips_rest_exit_one(smoke):
    ctx = make_ctx(smoke)
    refused = urllib.error.URLError(ConnectionRefusedError("refused"))
    transport = StubTransport({("GET", "/healthz"): refused})
    results = smoke.run_checks(ctx, transport, rest_only_checks(smoke))
    counts, rc = smoke.summarize(results)
    assert rc == 1
    assert results[0].status == smoke.FAIL
    assert "unreachable" in results[0].detail
    assert all(r.status == smoke.SKIP for r in results[1:])
    # only healthz was ever called
    assert len(transport.calls) == 1


# --- marker uniqueness / masking ---------------------------------------------

def test_marker_unique_per_run(smoke):
    a, b = smoke.make_marker(), smoke.make_marker()
    assert a != b
    assert a.startswith("hermes smoke marker ") and b.startswith("hermes smoke marker ")


def test_masking_never_renders_api_key(smoke):
    secret = "sup3r-s3cret-key"
    res = smoke.CheckResult("retain", smoke.FAIL, f"body echoed key={secret}")
    line = smoke.render_result(res, secret)
    assert secret not in line
    assert "***" in line
    # no key configured: detail passes through untouched
    assert smoke.mask("plain detail", None) == "plain detail"


# --- MCP child-process builder (no spawn) ------------------------------------

def test_mcp_child_kwargs_builder(smoke):
    ctx = make_ctx(smoke, base_url="http://mem:8765", repo_root=r"D:\repo")
    kwargs = smoke.mcp_child_kwargs(ctx, env={"PYTHONPATH": r"C:\other",
                                              "KEEP": "me"})
    assert kwargs["argv"] == [sys.executable, "-m", "ark_memory.mcp"]
    env = kwargs["env"]
    assert env["ARK_MEMORY_URL"] == "http://mem:8765"
    # repo root PREPENDED, existing entry preserved, unrelated env untouched
    assert env["PYTHONPATH"] == r"D:\repo" + os.pathsep + r"C:\other"
    assert env["KEEP"] == "me"
    # empty PYTHONPATH -> repo root alone
    kwargs2 = smoke.mcp_child_kwargs(ctx, env={})
    assert kwargs2["env"]["PYTHONPATH"] == r"D:\repo"


def test_mcp_check_skips_when_spawn_fails(smoke, monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError("no python")
    monkeypatch.setattr(smoke.subprocess, "Popen", boom)
    ctx = make_ctx(smoke)
    res = smoke.check_mcp(ctx, lambda *a, **k: (200, {}))
    assert res.status == smoke.SKIP
    assert "FileNotFoundError" in res.detail


# --- per-check semantics ------------------------------------------------------

def test_retain_captures_id(smoke):
    ctx = make_ctx(smoke)
    transport = StubTransport({("POST", "/api/retain"): (201, {"id": "xyz", "duplicate": False})})
    res = smoke.check_retain(ctx, transport)
    assert res.status == smoke.PASS and ctx.retained_id == "xyz"
    body = transport.calls[0][3]
    assert body["namespace"] == ctx.ns and body["content"] == ctx.marker


def test_exact_dedup_pass_and_fail(smoke):
    ctx = make_ctx(smoke)
    ok = StubTransport({("POST", "/api/retain"): (200, {"id": "xyz", "duplicate": True})})
    assert smoke.check_exact_dedup(ctx, ok).status == smoke.PASS
    bad = StubTransport({("POST", "/api/retain"): (201, {"id": "xyz", "duplicate": False})})
    assert smoke.check_exact_dedup(ctx, bad).status == smoke.FAIL


def test_recall_marker_found_and_missing(smoke):
    ctx = make_ctx(smoke)
    found = StubTransport({("GET", "/api/recall"): (200, {"results": [{"content": ctx.marker}]})})
    assert smoke.check_recall(ctx, found).status == smoke.PASS
    missing = StubTransport({("GET", "/api/recall"): (200, {"results": [{"content": "other"}]})})
    assert smoke.check_recall(ctx, missing).status == smoke.FAIL


def test_near_dupe_soft_never_fails(smoke):
    ctx = make_ctx(smoke)
    flagged = StubTransport({("POST", "/api/retain"): (200, {"id": "m1", "duplicate": True, "near": True})})
    assert smoke.check_near_dupe(ctx, flagged).status == smoke.PASS
    unflagged = StubTransport({("POST", "/api/retain"): (201, {"id": "m9", "duplicate": False})})
    assert smoke.check_near_dupe(ctx, unflagged).status == smoke.INFO
    broken = StubTransport({("POST", "/api/retain"): urllib.error.URLError("down")})
    assert smoke.check_near_dupe(ctx, broken).status == smoke.INFO


def test_digest_captured_zero_and_verify_fail(smoke):
    ctx = make_ctx(smoke)
    # captured=0 (LLM down): PASS + INFO degrade-open lines
    down = StubTransport({("POST", "/api/digest"): (200, {"captured": 0, "reason": "llm_unavailable"})})
    out = smoke.check_digest(ctx, down)
    assert [r.status for r in out] == [smoke.PASS, smoke.INFO]
    # captured>0 but no claim in ns: FAIL
    phantom = StubTransport({
        ("POST", "/api/digest"): (200, {"captured": 1, "digest_id": "d"}),
        ("GET", "/api/recall"): (200, {"results": []}),
    })
    assert smoke.check_digest(ctx, phantom).status == smoke.FAIL
    # captured>0 and claim present: PASS
    real = StubTransport({
        ("POST", "/api/digest"): (200, {"captured": 1, "digest_id": "d"}),
        ("GET", "/api/recall"): (200, {"results": [{"content": "the hermes smoke kit"}]}),
    })
    assert smoke.check_digest(ctx, real).status == smoke.PASS


def test_run_checks_wraps_exceptions(smoke):
    ctx = make_ctx(smoke)
    routes = happy_routes(smoke, ctx)
    routes[("POST", "/api/retain")] = ValueError("boom")
    transport = StubTransport(routes)
    results = smoke.run_checks(ctx, transport, rest_only_checks(smoke))
    retain = next(r for r in results if r.name == "retain")
    assert retain.status == smoke.FAIL and "ValueError" in retain.detail
