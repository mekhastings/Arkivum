"""Phase 1 (privacy at ingest): secret scrim + never_persist contract tests.

Fixture secrets are synthetic (obviously fake) -- safe to commit.
"""
import json

import pytest
from httpx import AsyncClient, ASGITransport

from ark_memory.app import app
from ark_memory import redaction

# --- synthetic fixtures (one per pinned pattern type) ----------------------
PEM = "-----BEGIN RSA PRIVATE KEY-----\nMIIEfakefakefakefake\n-----END RSA PRIVATE KEY-----"
PEM_NOEND = "-----BEGIN OPENSSH PRIVATE KEY-----\nMIIEorphaned\ntrailing text"
AWS = "AKIAIOSFODNN7EXAMPLE"
GHP = "ghp_" + "aB3" * 12  # ghp_ + 36 alnum
GHPAT = "github_pat_" + "x" * 22
SK = "sk-" + "T1m2" * 6  # sk- + 24 chars
BEARER = "Bearer eyJhbGciOiJIUzI1NiJ9.abcdef.signature"
HEX = "a1b2c3d4e5" * 5  # 50 hex chars


@pytest.mark.unit
def test_scrim_pinned_patterns():
    text = f"key {AWS} token {GHP} pat {GHPAT} openai {SK} auth {BEARER} digest {HEX}"
    out, types = redaction.scrim_content(text)
    assert AWS not in out and GHP not in out and GHPAT not in out
    assert SK not in out and "eyJhbGciOiJIUzI1NiJ9" not in out and HEX not in out
    for t in ("AWS_ACCESS_KEY", "GITHUB_TOKEN", "API_KEY", "BEARER_TOKEN", "HEX_SECRET"):
        assert t in types
    assert "[REDACTED:AWS_ACCESS_KEY]" in out


@pytest.mark.unit
def test_scrim_pem_block_and_orphan():
    out, types = redaction.scrim_content(f"before\n{PEM}\nafter")
    assert "MIIEfakefakefakefake" not in out
    assert "[REDACTED:PEM_KEY]" in out
    assert "before" in out and "after" in out
    assert "PEM_KEY" in types

    out2, types2 = redaction.scrim_content(PEM_NOEND)
    assert "MIIEorphaned" not in out2 and "trailing text" not in out2
    assert types2 == ["PEM_KEY"]


@pytest.mark.unit
def test_scrim_no_false_positive_on_ordinary_content():
    text = "deploy FastAPI with SQLite WAL on the memory server, see /opt/ark-memory/memory.db, commit d34fe69"
    out, types = redaction.scrim_content(text)
    assert out == text and types == []
    # paths are NOT scrimmed at ingest (plan decision)
    assert "/opt/ark-memory/memory.db" in out


@pytest.mark.unit
def test_scrim_idempotent():
    once, _ = redaction.scrim_content(f"key {AWS}")
    twice, _ = redaction.scrim_content(once)
    assert once == twice


@pytest.mark.unit
def test_scrim_idempotent_full_inventory():
    # PEM_NOEND (orphan) scrims to end-of-string, so it goes last
    text = f"{AWS} {GHP} {GHPAT} {SK} {BEARER} {HEX}\n{PEM}\n{PEM_NOEND}"
    once, types = redaction.scrim_content(text)
    twice, types2 = redaction.scrim_content(once)
    assert once == twice          # text idempotent
    assert types2 == []           # re-scrim finds nothing left to scrim
    assert len(types) == 6        # every pinned type matched at least once


@pytest.mark.unit
def test_scrim_adversarial_input_is_fast():
    """ReDoS smoke: pathological near-miss inputs must not blow up the
    write path (pinned patterns have no nested quantifiers; 10k cap in
    models.py bounds the API path, this checks the function directly)."""
    import time
    attacks = [
        "-----BEGIN PRIVATE KEY-----" + "A" * 10000,
        "Bearer " + "a" * 10000,
        "sk-" + "a" * 10000,
        "a" * 10000 + "!",
        "ghp_" + "a" * 9995,
    ]
    for s in attacks:
        t0 = time.perf_counter()
        redaction.scrim_content(s)
        assert time.perf_counter() - t0 < 1.0, "scrim too slow on adversarial input"


@pytest.mark.unit
def test_scrim_custom_patterns_via_env(tmp_path, monkeypatch):
    cfg = tmp_path / "custom.json"
    cfg.write_text(json.dumps([
        {"name": "SLACK_TOKEN", "regex": r"xox[baprs]-[A-Za-z0-9-]+"},
        {"name": "BROKEN", "regex": "(["},  # invalid regex: skipped, logged
    ]))
    monkeypatch.setenv("ARK_REDACT_PATTERNS", str(cfg))
    redaction.reset_cache()
    try:
        out, types = redaction.scrim_content("slack xoxb-1234567890-abcdef ok")
        assert "xoxb-" not in out
        assert "[REDACTED:SLACK_TOKEN]" in out and "SLACK_TOKEN" in types
        assert redaction.PATTERN_SET_VERSION == "v1"
    finally:
        redaction.reset_cache()


@pytest.mark.unit
def test_scrim_pgp_block():
    pgp = "-----BEGIN PGP PRIVATE KEY BLOCK-----\nlsBWT2SE...fakearmor...\n=AbCd\n-----END PGP PRIVATE KEY BLOCK-----"
    out, types = redaction.scrim_content(f"x\n{pgp}\ny")
    assert "fakearmor" not in out
    assert "[REDACTED:PEM_KEY]" in out and "PEM_KEY" in types
    assert out.startswith("x\n") and out.endswith("\ny")


@pytest.mark.unit
def test_scrim_malformed_custom_config_is_safe(tmp_path, monkeypatch):
    """Non-list top level and non-dict entries must warn+skip, never 500
    the write path (and never poison every later request)."""
    cfg = tmp_path / "bad.json"
    cfg.write_text(json.dumps(["just-a-string", 42]))  # list of non-dicts
    monkeypatch.setenv("ARK_REDACT_PATTERNS", str(cfg))
    redaction.reset_cache()
    try:
        out, types = redaction.scrim_content(f"plain {AWS}")
        assert "[REDACTED:AWS_ACCESS_KEY]" in out  # pinned patterns still work
    finally:
        redaction.reset_cache()

    cfg2 = tmp_path / "bad2.json"
    cfg2.write_text(json.dumps({"name": "oops", "regex": "x"}))  # top-level object
    monkeypatch.setenv("ARK_REDACT_PATTERNS", str(cfg2))
    redaction.reset_cache()
    try:
        out, _ = redaction.scrim_content("nothing special here")
        assert out == "nothing special here"
    finally:
        redaction.reset_cache()


def _mcp_text(result) -> str:
    """Unwrap an mcp CallToolResult (or legacy list) to its text payload."""
    content = getattr(result, "content", result)
    if isinstance(content, (list, tuple)):
        return "".join(getattr(c, "text", str(c)) for c in content)
    return str(content)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_mcp_direct_path_scrims_and_honors_never_persist(monkeypatch, tmp_path):
    """HIGH review finding: the MCP direct-DB remember path (writer host +
    embedded /mcp mode) must mirror /api/retain: scrim before dedup hash,
    never_persist refusal, additive redacted flag."""
    pytest.importorskip("mcp")
    import ark_memory.mcp as mcpmod
    from ark_memory.db import init_db

    monkeypatch.delenv("ARK_MEMORY_URL", raising=False)
    db_path = str(tmp_path / "mcp_direct.db")
    monkeypatch.setenv("ARK_DB", db_path)
    monkeypatch.setattr(mcpmod, "_use_http_proxy", lambda: None)  # force direct DB
    db = await init_db(db_path)
    await db.close()

    server = mcpmod.create_mcp_server()
    out = await server.call_tool("remember", {"content": f"direct key {AWS} stored here", "namespace": "coding"})
    payload = json.loads(_mcp_text(out))
    assert payload["duplicate"] is False
    assert payload["redacted"] is True

    out2 = await server.call_tool("recall", {"q": "direct key stored", "namespace": "coding"})
    text2 = _mcp_text(out2)
    assert AWS not in text2
    assert "[REDACTED:AWS_ACCESS_KEY]" in text2

    # never_persist refusal on the direct path
    out3 = await server.call_tool("remember", {
        "content": "must not persist gamma", "namespace": "coding",
        "metadata": {"never_persist": True},
    })
    text3 = _mcp_text(out3)
    assert "never_persist" in text3
    out4 = await server.call_tool("recall", {"q": "must persist gamma", "namespace": "coding"})
    text4 = _mcp_text(out4)
    assert "must not persist gamma" not in text4


# --- server contract --------------------------------------------------------

@pytest.mark.unit
@pytest.mark.asyncio
async def test_retain_scrims_secrets_and_recall_returns_scrirmed():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/api/retain", json={
            "namespace": "coding",
            "content": f"prod deploy uses {AWS} and {GHP} for CI",
        })
        assert r.status_code == 201
        assert r.json()["redacted"] is True
        mid = r.json()["id"]

        # recall returns the scrirmed text; the raw secret is stored nowhere
        r2 = await ac.get("/api/recall", params={"q": "prod deploy", "namespace": "coding"})
        assert r2.status_code == 200
        results = [x for x in r2.json()["results"] if x["id"] == mid]
        assert len(results) == 1
        assert AWS not in results[0]["content"] and GHP not in results[0]["content"]
        assert "[REDACTED:AWS_ACCESS_KEY]" in results[0]["content"]
        assert "[REDACTED:GITHUB_TOKEN]" in results[0]["content"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_retain_clean_content_unredacted():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/api/retain", json={"namespace": "coding", "content": "plain memory about wal checkpoints"})
        assert r.status_code == 201
        assert r.json()["redacted"] is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_dedup_operates_on_scrimed_text():
    """Plan step 4: scrim runs BEFORE content_hash, so two different secrets
    of the SAME type in otherwise identical memories dedup to one row (the
    secret is not stored twice under two hashes). Different types scrim to
    different type-tagged tokens by design and do not collide.

    Uses a migrated FILE DB: raw-SCHEMA unit DBs skip hash-dedup by design
    (see test_contract.py note), so the dedup path needs the user_version=3
    migration applied."""
    import os
    import tempfile

    from ark_memory.db import init_db
    from ark_memory.schema_migration import apply_schema_migration

    ghp2 = "ghp_" + "zZ9" * 12  # different token, same type
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
        path = tf.name
    os.environ["ARK_DB"] = path
    try:
        db = await init_db(path)  # canonical SCHEMA first...
        await db.close()
        apply_schema_migration(path)  # ...then the user_version=3 migration (hash_sha256)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            r1 = await ac.post("/api/retain", json={"namespace": "coding", "content": f"backup bucket {GHP} region eu"})
            assert r1.status_code == 201 and r1.json()["duplicate"] is False
            r2 = await ac.post("/api/retain", json={"namespace": "coding", "content": f"backup bucket {ghp2} region eu"})
            assert r2.status_code == 200
            assert r2.json()["duplicate"] is True
            assert r2.json()["id"] == r1.json()["id"]
            assert r2.json()["redacted"] is True  # additive flag on the dup path too
    finally:
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(path + suffix)
            except OSError:
                pass
        os.environ.pop("ARK_DB", None)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_never_persist_returns_422_and_stores_nothing():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.post("/api/retain", json={
            "namespace": "coding",
            "content": "transient scratch that must not persist omega",
            "metadata": {"never_persist": True},
        })
        assert r.status_code == 422
        assert "never_persist" in r.json()["detail"]
        # nothing stored: recall finds nothing
        r2 = await ac.get("/api/recall", params={"q": "transient scratch omega", "namespace": "coding"})
        assert r2.status_code == 200
        assert len(r2.json()["results"]) == 0
        # and never_persist=false is NOT the marker (normal retain works)
        r3 = await ac.post("/api/retain", json={
            "namespace": "coding",
            "content": "normal memory with flag false psi",
            "metadata": {"never_persist": False},
        })
        assert r3.status_code == 201