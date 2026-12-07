"""Phase 4: contradiction band of the async dedup scan.

Contract under test (ark_memory/app.py `_dedup_scan` / `_fts_pair_overlap`):
  * cosine >= _MERGE_SIM_THRESHOLD, same namespace, both live  -> kind='dup';
  * _MERGE_SIM_FLOOR <= cosine < threshold, BOTH contents >=
    _CONTRA_MIN_CONTENT chars, and ZERO non-stopword FTS overlap between the
    pair -> kind='contradiction';
  * in-band pairs WITH lexical overlap, or with any short (< 40 char) side,
    produce no suggestion at all;
  * rescan is idempotent (INSERT OR IGNORE + UNIQUE(old_id, new_id));
  * legacy 5-column merge_suggestions rows default to kind='dup' (v5);
  * _fts_pair_overlap is tri-state: None (not False) when FTS evidence is
    unavailable, and callers suppress suggestions on None.

Skipped wholesale when sqlite-vec is not installed -- the KNN narrowing path
needs the extension, mirroring tests/test_vec_layer.py.
"""
import asyncio
import math

import pytest

pytest.importorskip("sqlite_vec")

import aiosqlite

from ark_memory import app as appmod
from ark_memory.app import (
    _CONTRA_MIN_CONTENT,
    _EMBED_DIM,
    _MERGE_SIM_FLOOR,
    _MERGE_SIM_THRESHOLD,
    _dedup_scan,
    _fts_pair_overlap,
    _sync_vec_table,
    _vec_to_blob,
)
from ark_memory.db import init_db, now_ts
from ark_memory.schema_migration import apply_schema_migration


# ---------------------------------------------------------------------------
# Vector helpers: each fixture pair lives in its OWN 2-D axis subspace, so
# cross-pair cosine is exactly 0 (never a scan candidate) and the partner
# pair is always the nearest neighbour of each row (well inside _MERGE_SCAN_K).
# ---------------------------------------------------------------------------


def _unit_vec(dim_index: int) -> list:
    v = [0.0] * _EMBED_DIM
    v[dim_index] = 1.0
    return v


def _partner_vec(c: float, axis_a: int, axis_b: int) -> list:
    """Unit vector at cosine c from the e_{axis_a} axis, rotated sqrt(1-c^2)
    onto e_{axis_b} (already normalized: c^2 + (sqrt(1-c^2))^2 == 1)."""
    v = [0.0] * _EMBED_DIM
    v[axis_a] = c
    v[axis_b] = math.sqrt(1.0 - c * c)
    return v


# ---------------------------------------------------------------------------
# Fixture corpus (namespace "eval"; 8 rows -- small enough that the top-k
# KNN narrowing always sees the partner pair).
# ---------------------------------------------------------------------------

DUP_A = (
    "SQLite WAL mode with synchronous NORMAL keeps readers non-blocking "
    "on the single-writer memory service"
)
DUP_B = (
    "SQLite WAL mode with synchronous NORMAL leaves readers non-blocking "
    "on the single-writer memory service"
)

# >= 40 chars each, ZERO shared non-stopword tokens (verified: empty set
# intersection under _STOPWORDS filtering).
CONTRA_A = "Nightly backup snapshot cron fires at 03:15 UTC on the storage array"
CONTRA_B = (
    "Quarterly disaster-recovery drill scheduled for the second Sunday "
    "of each month"
)

# In the contradiction band but shares >= 1 non-stopword token
# (postgres, replication, streaming, lag, alerts, ...): must NOT be flagged.
BAND_A = (
    "Postgres streaming replication lag alerts fire when the replica "
    "falls behind by ninety seconds"
)
BAND_B = (
    "Postgres streaming replication lag alerts fire when the standby "
    "falls behind ninety seconds"
)

# In the band, cosine ~0.90, but SHORT_A is < _CONTRA_MIN_CONTENT chars:
# the lexical test is meaningless below the floor, so no row may appear.
SHORT_A = "Disk almost full"
SHORT_B = "Disk utilization crossed ninety percent on the storage array this morning"

assert len(SHORT_A) < _CONTRA_MIN_CONTENT
assert all(len(s) >= _CONTRA_MIN_CONTENT for s in (DUP_A, DUP_B, CONTRA_A, CONTRA_B, BAND_A, BAND_B, SHORT_B))


async def _insert_mem(db, mid: str, content: str, vec, created_at: int, importance: float = 0.5):
    """Direct row insert; the schema triggers auto-mirror content into
    memories_fts (rowids mirror memories rowids)."""
    await db.execute(
        "INSERT INTO memories(id, tier, namespace, agent, kind, content, metadata_json,"
        " importance, created_at, updated_at, vec)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            mid, "episodic", "eval", "test", "note", content, None,
            importance, created_at, created_at,
            _vec_to_blob(vec) if vec is not None else None,
        ),
    )
    await db.commit()


async def _seed_corpus(db):
    """The four pairs from the module docstring; vectors at cosine
    0.99 (dup) / 0.90 (contradiction, in-band lexical, short)."""
    ts = now_ts()
    rows = [
        ("dup-a", DUP_A, _unit_vec(0), 0.99, ts - 8 * 86400),
        ("dup-b", DUP_B, _partner_vec(0.99, 0, 1), 0.99, ts - 7 * 86400),
        ("con-a", CONTRA_A, _unit_vec(2), 0.90, ts - 6 * 86400),
        ("con-b", CONTRA_B, _partner_vec(0.90, 2, 3), 0.90, ts - 5 * 86400),
        ("band-a", BAND_A, _unit_vec(4), 0.90, ts - 4 * 86400),
        ("band-b", BAND_B, _partner_vec(0.90, 4, 5), 0.90, ts - 3 * 86400),
        ("short-a", SHORT_A, _unit_vec(6), 0.90, ts - 2 * 86400),
        ("short-b", SHORT_B, _partner_vec(0.90, 6, 7), 0.90, ts - 1 * 86400),
    ]
    for mid, content, vec, imp, ca in rows:
        await _insert_mem(db, mid, content, vec, ca, importance=imp)
    # Populate vec0 from memories.vec ground truth so KNN narrowing works.
    assert await _sync_vec_table(db) == 8


@pytest.fixture
async def corpus(tmp_path, monkeypatch):
    """Temp FILE DB through the production migration path (init_db +
    apply_schema_migration -> user_version 5, merge_suggestions.kind exists).

    ARK_DB is read per call by get_db_path (verified: no import-time cache),
    so monkeypatch.setenv isolates every _dedup_scan run. The scan watermark
    is reset so each test scans the whole corpus independently."""
    db_path = str(tmp_path / "contradiction_test.db")
    db = await init_db(db_path)
    await db.close()
    await asyncio.to_thread(apply_schema_migration, db_path)
    monkeypatch.setenv("ARK_DB", db_path)
    monkeypatch.setattr(appmod, "_dedup_watermark", 0.0)
    db = await aiosqlite.connect(db_path)
    db.row_factory = aiosqlite.Row
    try:
        yield db, db_path
    finally:
        await db.close()


async def _suggestions(db) -> list:
    cur = await db.execute(
        "SELECT old_id, new_id, namespace, similarity, kind FROM merge_suggestions"
    )
    return [dict(r) for r in await cur.fetchall()]


def _row_for(rows, *ids) -> dict | None:
    wanted = set(ids)
    for r in rows:
        if {r["old_id"], r["new_id"]} == wanted:
            return r
    return None


# ---------------------------------------------------------------------------
# Scan-level tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
async def test_dup_pair_yields_dup_kind(corpus):
    db, _ = corpus
    await _seed_corpus(db)
    await _dedup_scan()
    rows = await _suggestions(db)
    row = _row_for(rows, "dup-a", "dup-b")
    assert row is not None, "near-dup pair above threshold must be suggested"
    assert row["kind"] == "dup"
    assert row["similarity"] >= _MERGE_SIM_THRESHOLD
    assert row["namespace"] == "eval"


@pytest.mark.unit
async def test_contradiction_pair_yields_contradiction_kind(corpus):
    db, _ = corpus
    await _seed_corpus(db)
    await _dedup_scan()
    rows = await _suggestions(db)
    row = _row_for(rows, "con-a", "con-b")
    assert row is not None, "high-cosine / zero-lexical-overlap pair must be flagged"
    assert row["kind"] == "contradiction"
    assert _MERGE_SIM_FLOOR <= row["similarity"] < _MERGE_SIM_THRESHOLD


@pytest.mark.unit
async def test_band_pair_with_lexical_overlap_not_flagged(corpus):
    db, _ = corpus
    await _seed_corpus(db)
    await _dedup_scan()
    rows = await _suggestions(db)
    assert _row_for(rows, "band-a", "band-b") is None, (
        "in-band pair sharing non-stopword tokens is not a contradiction"
    )


@pytest.mark.unit
async def test_short_contents_not_flagged(corpus):
    db, _ = corpus
    await _seed_corpus(db)
    await _dedup_scan()
    rows = await _suggestions(db)
    assert _row_for(rows, "short-a", "short-b") is None, (
        "pairs with a side below _CONTRA_MIN_CONTENT must never be flagged"
    )


@pytest.mark.unit
async def test_contradiction_suppressed_when_fts_unavailable(corpus):
    db, _ = corpus
    # Seed ONLY the contradiction pair: in-band cosine, zero lexical overlap.
    ts = now_ts()
    await _insert_mem(db, "con-a", CONTRA_A, _unit_vec(2), ts - 86400)
    await _insert_mem(db, "con-b", CONTRA_B, _partner_vec(0.90, 2, 3), ts)
    assert await _sync_vec_table(db) == 2
    # Simulate an FTS outage: the mirror table is gone, so the overlap probe
    # has no evidence to return. (Dropping the table also drops its triggers.)
    await db.execute("DROP TABLE IF EXISTS memories_fts")
    await db.commit()
    await _dedup_scan()
    rows = await _suggestions(db)
    assert rows == [], "an FTS outage must never manufacture suggestions"


@pytest.mark.unit
async def test_band_upper_edge_flags(corpus):
    db, _ = corpus
    # Cosine 0.969: just under the 0.97 dup threshold, comfortably above the
    # 0.85 floor -- a contradiction candidate. Own axis subspace (8, 9) per
    # the file's per-pair convention; zero-overlap content like the con pair.
    ts = now_ts()
    await _insert_mem(db, "hi-a", CONTRA_A, _unit_vec(8), ts - 86400)
    await _insert_mem(db, "hi-b", CONTRA_B, _partner_vec(0.969, 8, 9), ts)
    assert await _sync_vec_table(db) == 2
    await _dedup_scan()
    rows = await _suggestions(db)
    assert len(rows) == 1
    row = _row_for(rows, "hi-a", "hi-b")
    assert row is not None, "just-below-threshold pair must be flagged"
    assert row["kind"] == "contradiction"
    assert _MERGE_SIM_FLOOR <= row["similarity"] < _MERGE_SIM_THRESHOLD


@pytest.mark.unit
async def test_band_lower_edge_not_flagged(corpus):
    db, _ = corpus
    # Cosine 0.849: one tick below the 0.85 floor -- not even a candidate.
    # Own axis subspace (10, 11); float construction error is ~1e-15, so the
    # side of the boundary is unambiguous.
    ts = now_ts()
    await _insert_mem(db, "lo-a", CONTRA_A, _unit_vec(10), ts - 86400)
    await _insert_mem(db, "lo-b", CONTRA_B, _partner_vec(0.849, 10, 11), ts)
    assert await _sync_vec_table(db) == 2
    await _dedup_scan()
    rows = await _suggestions(db)
    assert rows == [], "below-floor pairs must produce no suggestion"


@pytest.mark.unit
async def test_scan_idempotent(corpus):
    db, _ = corpus
    await _seed_corpus(db)
    first = await _dedup_scan()
    n1 = len(await _suggestions(db))
    second = await _dedup_scan()
    n2 = len(await _suggestions(db))
    # Corpus yields exactly two rows (dup pair + contradiction pair);
    # the rescan inserts nothing (INSERT OR IGNORE + UNIQUE(old_id,new_id)).
    assert n1 == 2 and first == 2
    assert second == 0
    assert n2 == n1


@pytest.mark.unit
async def test_kind_defaults_for_legacy_rows(corpus):
    db, _ = corpus
    # Two live memories so the (unenforced-but-declared) FKs have targets.
    ts = now_ts()
    await _insert_mem(db, "leg-a", "legacy suggestion endpoint row one", None, ts)
    await _insert_mem(db, "leg-b", "legacy suggestion endpoint row two", None, ts)
    # Pre-v5 shape: 5-column INSERT without kind -> v5 DEFAULT 'dup'.
    await db.execute(
        "INSERT INTO merge_suggestions(old_id, new_id, namespace, similarity, created_at)"
        " VALUES (?,?,?,?,?)",
        ("leg-a", "leg-b", "eval", 0.98, ts),
    )
    await db.commit()
    cur = await db.execute("SELECT kind FROM merge_suggestions WHERE old_id = 'leg-a'")
    row = await cur.fetchone()
    assert row is not None and row[0] == "dup"


# ---------------------------------------------------------------------------
# _fts_pair_overlap unit tests
# ---------------------------------------------------------------------------


@pytest.fixture
async def fts_db(tmp_path, monkeypatch):
    db_path = str(tmp_path / "fts_unit.db")
    db = await init_db(db_path)
    await db.close()
    await asyncio.to_thread(apply_schema_migration, db_path)
    monkeypatch.setenv("ARK_DB", db_path)
    db = await aiosqlite.connect(db_path)
    db.row_factory = aiosqlite.Row
    try:
        yield db
    finally:
        await db.close()


async def _rowid_of(db, mid: str) -> int:
    cur = await db.execute("SELECT rowid FROM memories WHERE id = ?", (mid,))
    return (await cur.fetchone())[0]


@pytest.mark.unit
async def test_fts_pair_overlap_true_on_shared_non_stopword_token(fts_db):
    ts = now_ts()
    await _insert_mem(fts_db, "o1", CONTRA_A, None, ts)
    # "backup" and "cron" are non-stopword tokens present in the target row.
    assert await _fts_pair_overlap(fts_db, "the backup cron schedule", await _rowid_of(fts_db, "o1")) is True


@pytest.mark.unit
async def test_fts_pair_overlap_false_when_only_stopwords_present(fts_db):
    ts = now_ts()
    await _insert_mem(fts_db, "o2", CONTRA_A, None, ts)
    # Every token filtered as stopword -> no topic tokens to overlap on.
    assert await _fts_pair_overlap(fts_db, "the on at in by of", await _rowid_of(fts_db, "o2")) is False
    # Non-stopword tokens present but disjoint from the target row.
    assert await _fts_pair_overlap(fts_db, CONTRA_B, await _rowid_of(fts_db, "o2")) is False


@pytest.mark.unit
async def test_fts_pair_overlap_suppresses_without_fts_table(fts_db):
    ts = now_ts()
    await _insert_mem(fts_db, "o3", CONTRA_A, None, ts)
    rid = await _rowid_of(fts_db, "o3")
    await fts_db.execute("DROP TABLE memories_fts")
    await fts_db.commit()
    # Missing evidence == None (not False): callers suppress on None, so an
    # FTS outage can never manufacture suggestions even for a real token.
    assert await _fts_pair_overlap(fts_db, "the backup cron schedule", rid) is None
