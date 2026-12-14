# WP-D1: leg split — embed_texts gains an additive `leg` param; the local leg
# dispatches to embed_local.embed_passages (ingest/backfill) vs
# embed_local.embed_queries (recall, default). embed_local remains the SOLE
# owner of nomic prefixes ("search_document: "/"search_query: ", trailing
# space) + L2 normalization; app.py passes RAW text and adds no prefix and no
# normalize() call anywhere.
#
# pytest asyncio_mode=auto (pyproject) — async tests need no decorators.
# The functional backfill test is SYNC + asyncio.run on purpose (mirrors
# tests/test_backfill_pacing.py: asyncio.run fails inside a running loop).
import asyncio
import math
import pathlib
import sys
import threading
import time
import types

import aiosqlite
import pytest

import ark_memory.app as app_module
import ark_memory.embed_local as embed_local_module
from ark_memory.db import init_db
from ark_memory.schema_migration import apply_schema_migration


@pytest.fixture
def reset_embed_state(monkeypatch):
    """Fresh breaker/client state per test — module globals leak otherwise
    (same pattern as tests/test_embed_breaker.py)."""
    monkeypatch.setattr(app_module, "_embed_state", {"failures": 0, "open_until": 0.0})
    monkeypatch.setattr(app_module, "_embed_client", None)
    monkeypatch.setattr(app_module, "MODE", "auto")
    monkeypatch.setattr(app_module, "LOCAL_TIMEOUT_S", 10.0)
    return app_module


def _reset_singleton(monkeypatch):
    """Fresh embed_local lazy singleton (pattern: tests/test_embed_local.py)."""
    monkeypatch.setattr(embed_local_module, "_MODEL", None)
    monkeypatch.setattr(embed_local_module, "_LOCK", threading.Lock())
    return embed_local_module


def _install_fake_fastembed(monkeypatch, *, embed_fn=None):
    """Inject a fake fastembed module so no model download/network can happen
    (pattern: tests/test_embed_local.py)."""

    class TextEmbedding:
        def __init__(self, model_name=None, cache_dir=None):
            pass

        def embed(self, texts):
            if embed_fn is not None:
                return embed_fn(list(texts))
            return [[0.0] * 3 for _ in texts]

    fake = types.ModuleType("fastembed")
    fake.TextEmbedding = TextEmbedding
    monkeypatch.setitem(sys.modules, "fastembed", fake)
    return TextEmbedding


# --- 1. leg split: passage vs query dispatch inside embed_texts ---------------

async def test_leg_split(reset_embed_state, monkeypatch):
    app = reset_embed_state
    p_seen, q_seen = [], []

    def passage_stub(texts):
        p_seen.append(list(texts))
        return [[0.1, 0.2]]

    def query_stub(texts):
        q_seen.append(list(texts))
        return [[0.3, 0.4]]

    monkeypatch.setattr(embed_local_module, "embed_passages", passage_stub)
    monkeypatch.setattr(embed_local_module, "embed_queries", query_stub)

    assert await app.embed_texts(["x"], leg="passage") == [[0.1, 0.2]]
    # RAW text reached the stub — app never adds prefixes (embed_local owns them).
    assert p_seen == [["x"]]
    assert q_seen == []

    # Default leg = query (recall path contract).
    assert await app.embed_texts(["x"]) == [[0.3, 0.4]]
    assert q_seen == [["x"]]


# --- 2. backfill uses the passage leg (source-level + functional) -------------

def test_backfill_uses_passage_leg(tmp_path, monkeypatch):
    # Source level: every leg="passage" call site accounted for exactly --
    # two inside _drain_and_backfill (ingest/backfill) plus the Phase 2
    # write-time near-dupe probe inside _retain_one; the recall call
    # embed_texts([q]) stays leg-free.
    src = pathlib.Path(app_module.__file__).read_text(encoding="utf-8")
    assert src.count('leg="passage"') == 3

    start = src.index("async def _drain_and_backfill")
    rest = src[start:]
    # Column-0 boundary: "\nasync def " (no indent) only matches top-level defs.
    nxt = rest.find("\nasync def ", 1)
    assert nxt != -1
    region = rest[:nxt]
    assert region.count('leg="passage"') == 2  # both inside _drain_and_backfill

    # Third-site attribution: the Phase 2 probe contributes exactly one
    # passage-leg embed, inside _retain_one (same column-0 region pattern).
    start = src.index("async def _retain_one")
    rest = src[start:]
    nxt = rest.find("\nasync def ", 1)
    assert nxt != -1
    region = rest[:nxt]
    assert region.count('leg="passage"') == 1  # the near-dupe probe itself

    recall_lines = [ln for ln in src.splitlines() if "embed_texts([q])" in ln]
    assert len(recall_lines) == 1
    assert "leg=" not in recall_lines[0]  # recall stays on the default query leg

    # Functional: temp FILE db through the production path (pattern:
    # tests/test_backfill_pacing.py) — 3 pending rows; every embed_texts call
    # during _drain_and_backfill must carry leg="passage".
    db_path = str(tmp_path / "embed_legs.db")

    async def _setup() -> None:
        db = await init_db(db_path)
        await db.close()
        apply_schema_migration(db_path)  # sync sqlite3; adds vec + ann_index_pending
        db = await aiosqlite.connect(db_path)
        try:
            ts = int(time.time())
            for i in range(3):
                mid = f"mem-{i:05d}"
                await db.execute(
                    "INSERT INTO memories (id, tier, namespace, kind, content,"
                    " importance, created_at, updated_at)"
                    " VALUES (?, 'episodic', 'world', 'note', ?, 0.5, ?, ?)",
                    (mid, f"embed legs fixture row {i}", ts + i, ts + i),
                )
                await db.execute(
                    "INSERT INTO ann_index_pending (id, created_at) VALUES (?, ?)",
                    (mid, ts + i),
                )
            await db.commit()
        finally:
            await db.close()

    asyncio.run(_setup())
    monkeypatch.setenv("ARK_DB", db_path)

    recorded = []  # (texts, leg) per embed_texts call; recorder MUST accept leg

    async def recorder(texts, leg="query"):
        recorded.append((list(texts), leg))
        return [[0.6, 0.8] for _ in texts]

    async def fake_sleep(s):
        pass

    monkeypatch.setattr(app_module, "embed_texts", recorder)
    monkeypatch.setattr(app_module, "_backfill_sleep", fake_sleep)

    wrote = asyncio.run(app_module._drain_and_backfill())
    assert wrote is True
    assert len(recorded) >= 1
    seen_texts = []
    for texts, leg in recorded:
        assert leg == "passage"  # every backfill embed uses the passage leg
        seen_texts.extend(texts)
    assert sorted(seen_texts) == sorted(f"embed legs fixture row {i}" for i in range(3))

    # All three rows now carry vectors.
    async def _missing_vecs():
        db = await aiosqlite.connect(db_path)
        try:
            cur = await db.execute("SELECT COUNT(*) FROM memories WHERE vec IS NULL")
            return (await cur.fetchone())[0]
        finally:
            await db.close()

    assert asyncio.run(_missing_vecs()) == 0


# --- 3. no double normalization: exactly one L2 pass, app-side ops idempotent -

def test_no_double_norm(monkeypatch):
    el = _reset_singleton(monkeypatch)
    calls = {"n": 0}
    orig_normalize = el._l2_normalize

    def counting_normalize(vecs):
        calls["n"] += 1
        return orig_normalize(vecs)

    monkeypatch.setattr(el, "_l2_normalize", counting_normalize)
    # Non-unit raw vectors so normalization is observable.
    _install_fake_fastembed(monkeypatch, embed_fn=lambda texts: [[3.0, 4.0] for _ in texts])

    v = el.embed_passages(["x"])[0]
    assert calls["n"] == 1  # exactly ONE normalization pass per embed
    assert abs(math.sqrt(sum(x * x for x in v)) - 1.0) < 1e-9  # unit output

    # App-side cosine/normalize on already-unit vectors are idempotent no-ops
    # (kept for the remote leg; must not drift unit vectors).
    assert abs(app_module._cosine(v, v) - 1.0) < 1e-9
    again = app_module._normalize(v)
    assert len(again) == len(v)
    assert all(abs(a - b) < 1e-9 for a, b in zip(again, v))


# --- 4. prefix recall: distinct vectors + exact prefixed model inputs ---------

def test_prefix_recall(monkeypatch):
    el = _reset_singleton(monkeypatch)
    recorded = []

    def embed_fn(texts):
        recorded.append(list(texts))
        # DISTINCT vectors per prefix: passage leg vs query leg.
        if texts[0].startswith("search_document: "):
            return [[1.0, 0.0]]
        return [[0.0, 1.0]]

    _install_fake_fastembed(monkeypatch, embed_fn=embed_fn)

    p = el.embed_passages(["foo"])
    q = el.embed_queries(["foo"])
    assert p != q  # different legs -> different vectors for the same raw text
    assert p == [[1.0, 0.0]]
    assert q == [[0.0, 1.0]]
    # Trailing space is significant: exact prefixed strings reach the model.
    assert recorded == [["search_document: foo"], ["search_query: foo"]]