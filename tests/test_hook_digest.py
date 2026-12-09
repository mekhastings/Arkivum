"""WP-J1: hook --digest capture (no network; urlopen mocked).

- digest mode posts kind=digest, tier=working, ttl_seconds (default 604800,
  ARK_DIGEST_TTL overrides), namespace via the existing resolution convention.
- transport failure spools the payload (same _post_retain machinery as
  remember()); 422 never spools.
- SKILL.md carries the write-criteria table and the citation-discipline line.
"""
import json
import urllib.request

import pytest

from ark_memory import hook


class _FakeResp:
    def read(self):
        return b'{"id": "x"}'

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Isolated spool + fake server; deterministic namespace resolution."""
    monkeypatch.setenv("ARK_SPOOL_PATH", str(tmp_path / "spool.jsonl"))
    monkeypatch.setenv("ARK_MEMORY_URL", "http://fake:1")
    monkeypatch.delenv("ARK_PROJECT", raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _capture(monkeypatch):
    """Replace urlopen with a recorder; returns dict populated on POST."""
    seen = {}

    def fake(req, timeout=None):
        seen["url"] = req.full_url
        seen["method"] = req.get_method()
        seen["body"] = json.loads(req.data.decode())
        return _FakeResp()

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    return seen


def test_digest_posts_correct_body(env, monkeypatch):
    seen = _capture(monkeypatch)
    monkeypatch.setattr(
        "sys.argv", ["hook", "--digest", "  shipped WP-J1  ", "--namespace", "world"]
    )
    hook.main()
    assert seen["url"].endswith("/api/retain")
    assert seen["method"] == "POST"
    body = seen["body"]
    assert body["kind"] == "digest"
    assert body["tier"] == "working"
    assert body["ttl_seconds"] == 604800  # 7-day default
    assert body["namespace"] == "world"
    assert body["content"] == "shipped WP-J1"  # stripped
    assert not (env / "spool.jsonl").exists()


def test_digest_ttl_env_override(env, monkeypatch):
    monkeypatch.setenv("ARK_DIGEST_TTL", "3600")
    seen = _capture(monkeypatch)
    monkeypatch.setattr("sys.argv", ["hook", "--digest", "short task", "--namespace", "world"])
    hook.main()
    assert seen["body"]["ttl_seconds"] == 3600


def test_digest_invalid_ttl_env_falls_back_to_default(env, monkeypatch):
    monkeypatch.setenv("ARK_DIGEST_TTL", "banana")
    seen = _capture(monkeypatch)
    monkeypatch.setattr("sys.argv", ["hook", "--digest", "task", "--namespace", "world"])
    hook.main()
    assert seen["body"]["ttl_seconds"] == 604800


def test_digest_honors_ark_project_namespace(env, monkeypatch):
    monkeypatch.setenv("ARK_PROJECT", "proj-x")
    seen = _capture(monkeypatch)
    monkeypatch.setattr("sys.argv", ["hook", "--digest", "task done"])
    hook.main()
    assert seen["body"]["namespace"] == "proj-x"


def test_digest_empty_text_never_posts(env, monkeypatch):
    def boom(req, timeout=None):
        raise AssertionError("urlopen must not be called for empty digest")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert hook.digest("   ") is False


def test_digest_transport_failure_spools(env, monkeypatch):
    monkeypatch.setenv("ARK_SPOOL_PATH", str(env / "spool.jsonl"))

    def boom(req, timeout=None):
        raise OSError("network down")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    monkeypatch.setattr("sys.argv", ["hook", "--digest", "offline task"])
    hook.main()
    lines = (env / "spool.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["kind"] == "digest"
    assert payload["tier"] == "working"
    assert payload["ttl_seconds"] == 604800
    assert payload["content"] == "offline task"


def test_digest_422_is_permanent_and_not_spooled(env, monkeypatch):
    import io
    import urllib.error

    def boom(req, timeout=None):
        raise urllib.error.HTTPError(
            "http://fake/api/retain", 422, "Unprocessable Entity", {}, io.BytesIO(b"{}")
        )

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert hook.digest("poison digest") is False
    assert not (env / "spool.jsonl").exists()


def test_skill_md_has_criteria_and_citation_discipline():
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / ".agents" / "skills" / "ark-memory" / "SKILL.md"
    text = path.read_text(encoding="utf-8")
    # criteria section
    assert "## What to write (criteria)" in text
    for token in ("`core`", "`learned`", "`procedural`", "`episodic`", "`digest`"):
        assert token in text
    assert "NEVER" in text
    assert "secrets" in text
    # digest instruction (correct CLI shape from hook.py entry point)
    assert "python -m ark_memory.hook --digest" in text
    # WP-K citation-discipline line
    assert "cite the memory id recalled" in text
