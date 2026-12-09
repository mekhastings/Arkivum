"""WP-J1: hook --digest capture (no network; urlopen mocked).

- digest mode posts kind=digest, tier=working, ttl_seconds (default 604800,
  ARK_DIGEST_TTL overrides), namespace via the existing resolution convention.
- transport failure spools the payload (same _post_retain machinery as
  remember()); 422 never spools.
- the outcome message is differentiated per result (EGM NIT-1): 'spooled'
  prints ONLY when the payload actually hit the spool; 422 prints a
  'rejected (server 422) -- dropped' line; empty text prints an
  'empty -- nothing stored' line and never posts.
- non-positive ARK_DIGEST_TTL is clamped to 1 (EGM NIT-2).
- SKILL.md carries the write-criteria table (tier column = legal tier or
  omitted-per-convention, never a namespace) and the citation line.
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


def test_digest_posts_correct_body(env, monkeypatch, capsys):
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
    # EGM R2-2: the happy-path outcome message must be pinned too
    out = capsys.readouterr().out
    assert "digest retained" in out
    assert "spooled" not in out


def test_digest_ttl_env_override(env, monkeypatch):
    monkeypatch.setenv("ARK_DIGEST_TTL", "3600")
    seen = _capture(monkeypatch)
    monkeypatch.setattr("sys.argv", ["hook", "--digest", "short task", "--namespace", "world"])
    hook.main()
    assert seen["body"]["ttl_seconds"] == 3600


@pytest.mark.parametrize(
    "env_ttl, expected",
    [
        ("banana", 604800),  # unparsable -> default
        ("0", 1),            # EGM NIT-2: non-positive clamps to 1 (no expired-at-birth)
        ("-5", 1),           # negative would 422 (models.py ttl_seconds ge=0) -> clamp
    ],
)
def test_digest_ttl_env_invalid_or_nonpositive(env, monkeypatch, env_ttl, expected):
    monkeypatch.setenv("ARK_DIGEST_TTL", env_ttl)
    seen = _capture(monkeypatch)
    monkeypatch.setattr("sys.argv", ["hook", "--digest", "task", "--namespace", "world"])
    hook.main()
    assert seen["body"]["ttl_seconds"] == expected


def test_digest_honors_ark_project_namespace(env, monkeypatch):
    monkeypatch.setenv("ARK_PROJECT", "proj-x")
    seen = _capture(monkeypatch)
    monkeypatch.setattr("sys.argv", ["hook", "--digest", "task done"])
    hook.main()
    assert seen["body"]["namespace"] == "proj-x"


def test_digest_empty_text_never_posts(env, monkeypatch, capsys):
    def boom(req, timeout=None):
        raise AssertionError("urlopen must not be called for empty digest")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert hook.digest("   ") is False
    # EGM NIT-1: empty -> explicit no-post line, never a spool/retry claim
    out = capsys.readouterr().out
    assert "digest empty" in out and "nothing stored" in out
    assert "spooled" not in out


def test_digest_transport_failure_spools(env, monkeypatch, capsys):
    monkeypatch.setenv("ARK_SPOOL_PATH", str(env / "spool.jsonl"))

    def boom(req, timeout=None):
        raise OSError("network down")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    monkeypatch.setattr("sys.argv", ["hook", "--digest", "offline task"])
    hook.main()
    # EGM NIT-1: the spool message prints only when something was spooled
    out = capsys.readouterr().out
    assert "digest spooled (will retry on next success)" in out
    lines = (env / "spool.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["kind"] == "digest"
    assert payload["tier"] == "working"
    assert payload["ttl_seconds"] == 604800
    assert payload["content"] == "offline task"


def test_digest_422_is_permanent_and_not_spooled(env, monkeypatch, capsys):
    import io
    import urllib.error

    def boom(req, timeout=None):
        raise urllib.error.HTTPError(
            "http://fake/api/retain", 422, "Unprocessable Entity", {}, io.BytesIO(b"{}")
        )

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert hook.digest("poison digest") is False
    assert not (env / "spool.jsonl").exists()
    # EGM NIT-1: rejected message must not claim a pending retry
    out = capsys.readouterr().out
    assert "digest rejected (server 422) -- dropped" in out
    assert "spooled" not in out


def _skill_md_text():
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / ".agents" / "skills" / "ark-memory" / "SKILL.md"
    return path.read_text(encoding="utf-8")


def _parse_criteria_table(text):
    """Deterministically parse the SKILL.md criteria table.

    Returns (header, rows): each is a list of stripped cell strings, backticks
    preserved. Parses only the pipe-table immediately under the
    '## What to write (criteria)' heading (non-table prose between heading and
    table is skipped; parsing stops at the first non-table line after the
    table starts)."""
    lines = text.splitlines()
    start = next(
        i for i, ln in enumerate(lines)
        if ln.strip().startswith("## What to write (criteria)")
    )
    table = []
    started = False
    for ln in lines[start + 1:]:
        s = ln.strip()
        if s.startswith("|"):
            started = True
            cells = [c.strip() for c in s.strip("|").split("|")]
            if all(c and set(c) <= {"-", ":"} for c in cells):
                continue  # separator row
            table.append(cells)
        elif started:
            break
    assert table, "criteria table not found under the criteria heading"
    return table[0], table[1:]


def test_skill_md_has_criteria_and_citation_discipline():
    text = _skill_md_text()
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


def test_skill_md_criteria_table_tier_column_is_legal():
    """EGM MAJOR-1: the criteria table's tier column must hold tier values
    (or the omitted-per-convention marker), never namespaces -- an agent
    copying a namespace into tier gets a 422 and a silently dropped write."""
    text = _skill_md_text()
    header, rows = _parse_criteria_table(text)

    assert header[0].strip("`") == "kind"
    assert "tier" in header[1].lower()
    assert len(rows) >= 5  # core, learned, procedural, episodic, digest

    legal_tiers = {"working", "episodic", "core", "learned", "procedural", "any"}
    kinds = set()
    for row in rows:
        assert len(row) == len(header), f"ragged table row: {row}"
        kind = row[0].strip("`")
        kinds.add(kind)
        tier = row[1].strip().strip("`")
        # tier column: legal tier enum, 'any', or omitted-per-convention
        # (cells starting with 'omit' -- server gates core/procedural via
        # kind and learned is promotion-only, per D5 app.py retain)
        assert tier in legal_tiers or tier.startswith("omit"), \
            f"illegal tier cell {tier!r} for kind {kind!r}"
        # namespaces must NEVER appear in a tier column position
        assert "world" not in tier and "coding" not in tier, \
            f"namespace {tier!r} in tier column for kind {kind!r}"

    assert {"core", "learned", "procedural", "episodic", "digest"} <= kinds
    # the digest row must pin tier=working (matches hook.digest())
    digest_rows = [r for r in rows if r[0].strip("`") == "digest"]
    assert len(digest_rows) == 1
    assert digest_rows[0][1].strip().strip("`") == "working"
