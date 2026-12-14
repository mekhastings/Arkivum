"""Phase 4: POST /api/digest auto-capture + negative-feedback correction capture.

Hermetic by construction: the LLM choke point (ark_memory.llm_client.complete)
and the write-time embed probe (ark_memory.app.embed_texts) are monkeypatched,
so no test ever contacts a live endpoint. Requests run against the per-test
isolated shared-memory DB (tests/conftest.py closes the keeper after each
test, so every test starts from an empty store).

Plan criteria covered (docs/remediation-plan-phases-1-5.md 4.3):
1. one decision claim extracted -> exactly 1 working-tier row, TTL + metadata;
   chit-chat absent. Also: tail truncation before prompting.
2. LLM down (complete -> None) -> {"captured": 0, "reason": "llm_unavailable"}.
3. Garbage / wrong-shape reply -> {"captured": 0}, zero rows (never partial-guess);
   fenced-but-valid JSON still parses (fences stripped).
4. Six claims -> only max_claims (5) retained, sharing one digest_id.
5. Negative feedback with correction -> episodic claim_type=correction row at
   importance >= 0.8 + nudge unchanged; positive feedback never captures;
   dedup-suppressed re-vote skips the correction too (same-event scope).
"""

import json

import pytest
from httpx import ASGITransport, AsyncClient

import ark_memory.app as appmod
from ark_memory import llm_client
from ark_memory.app import app

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _hermetic_env(monkeypatch):
    """Isolate from the ambient dev stack: open-mode API (no key -> tests are
    unauthenticated) and shared-mem DB only (never a real ARK_DB file)."""
    monkeypatch.delenv("ARK_API_KEY", raising=False)
    monkeypatch.delenv("ARK_DB", raising=False)


@pytest.fixture
def no_embeds(monkeypatch):
    """Neutralize the near-dupe embed probe (None -> probe skipped).

    Keeps the capture tests independent of whether a live embedder happens to
    be reachable; the probe itself is covered by the Phase 2 suite."""

    async def _no_vectors(texts, leg="query"):
        return None

    monkeypatch.setattr(appmod, "embed_texts", _no_vectors)


@pytest.fixture
def llm_stub(monkeypatch):
    """Replace ark_memory.llm_client.complete; returns the stub object.

    Set ``stub.reply`` to control the response (None = LLM down). app.py calls
    it as ``llm_client.complete(...)`` (attribute call), so the patch takes
    effect per request. ``stub.calls`` records every invocation."""
    calls: list = []

    class _Stub:
        def __init__(self):
            self.reply = None

        def __call__(self, messages, max_tokens=512):
            calls.append({"messages": messages, "max_tokens": max_tokens})
            return self.reply

    stub = _Stub()
    stub.calls = calls
    monkeypatch.setattr(llm_client, "complete", stub)
    return stub


def _digest_body(**overrides):
    body = {
        "namespace": "coding",
        "agent": "test-agent",
        "transcript": "user: hi there\nassistant: hello! what are we working on?\n"
        "user: we decided to switch the memory DB to WAL mode.\n",
        "harness": "opencode",
    }
    body.update(overrides)
    return body


async def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _all_rows(ac):
    r = await ac.get("/export")  # full snapshot of the memories table
    assert r.status_code == 200
    return r.json()


async def _seed(ac, content):
    r = await ac.post("/api/retain", json={"namespace": "coding", "content": content})
    assert r.status_code == 201
    return r.json()["id"]


# --- criterion 1: decision claim captured, chit-chat absent ----------------


async def test_digest_captures_decision_and_skips_chit_chat(no_embeds, llm_stub):
    transcript = _digest_body()["transcript"]
    llm_stub.reply = json.dumps(
        [{"claim_type": "decision", "text": "memory DB uses WAL mode"}]
    )
    async with await _client() as ac:
        r = await ac.post("/api/digest", json=_digest_body(transcript=transcript))
        assert r.status_code == 200
        body = r.json()
        assert body["captured"] == 1
        digest_id = body["digest_id"]
        assert isinstance(digest_id, str) and digest_id

        rows = await _all_rows(ac)
        assert len(rows) == 1
        row = rows[0]
        assert row["tier"] == "working"
        assert row["kind"] == "digest-claim"
        assert row["content"] == "memory DB uses WAL mode"
        assert row["ttl_seconds"] == 7 * 86400
        assert row["agent"] == "test-agent"
        assert row["harness"] == "opencode"
        meta = json.loads(row["metadata_json"])
        assert meta["claim_type"] == "decision"
        assert meta["source_episode_id"] == digest_id
        # chit-chat turns are absent
        for x in rows:
            assert "hi there" not in x["content"].lower()
            assert "what are we working on" not in x["content"].lower()

    # the prompt went through the choke point: strict system prompt + transcript
    call = llm_stub.calls[0]
    assert call["messages"][0]["role"] == "system"
    assert "decision" in call["messages"][0]["content"]
    assert call["messages"][1]["content"] == transcript


async def test_digest_truncates_transcript_to_tail(no_embeds, llm_stub):
    budget = appmod.TRANSCRIPT_BUDGET_CHARS
    llm_stub.reply = "[]"  # nothing salient; we only inspect the prompt
    transcript = "HEAD-MARKER" + "z" * (budget + 100) + "TAIL-MARKER"
    async with await _client() as ac:
        r = await ac.post("/api/digest", json=_digest_body(transcript=transcript))
        assert r.status_code == 200
        assert r.json() == {"captured": 0}

    sent = llm_stub.calls[0]["messages"][1]["content"]
    assert len(sent) == budget
    assert sent == transcript[-budget:]  # the TAIL, not the head
    assert sent.endswith("TAIL-MARKER")
    assert "HEAD-MARKER" not in sent


# --- criterion 2: LLM down -> llm_unavailable, zero rows -------------------


async def test_digest_llm_down_captures_nothing(no_embeds, llm_stub):
    llm_stub.reply = None  # connection refused / timeout -> complete() returns None
    async with await _client() as ac:
        r = await ac.post("/api/digest", json=_digest_body())
        assert r.status_code == 200
        assert r.json() == {"captured": 0, "reason": "llm_unavailable"}
        assert await _all_rows(ac) == []


# --- criterion 3: unparseable / wrong-shape replies -> nothing captured ----


@pytest.mark.parametrize(
    "reply",
    [
        "not json",
        "```json\nnot json\n```",  # fenced junk
        '{"claim_type": "decision", "text": "x"}',  # non-list top level
        '[{"claim_type": "decision"}]',  # entry missing text
        '[{"text": "no type"}]',  # entry missing claim_type
        '[{"claim_type": "decision", "text": "  "}]',  # blank text
        "[1, 2, 3]",  # non-object entries
    ],
)
async def test_digest_unparseable_reply_captures_nothing(no_embeds, llm_stub, reply):
    llm_stub.reply = reply
    async with await _client() as ac:
        r = await ac.post("/api/digest", json=_digest_body())
        assert r.status_code == 200
        assert r.json() == {"captured": 0}
        assert await _all_rows(ac) == []


async def test_digest_strips_code_fences_and_captures(no_embeds, llm_stub):
    llm_stub.reply = '```json\n[{"claim_type": "decision", "text": "fenced decision claim"}]\n```'
    async with await _client() as ac:
        r = await ac.post("/api/digest", json=_digest_body())
        assert r.status_code == 200
        assert r.json()["captured"] == 1
        rows = await _all_rows(ac)
        assert len(rows) == 1
        assert rows[0]["content"] == "fenced decision claim"


async def test_digest_empty_array_captures_nothing(no_embeds, llm_stub):
    llm_stub.reply = "[]"  # model found nothing salient
    async with await _client() as ac:
        r = await ac.post("/api/digest", json=_digest_body())
        assert r.status_code == 200
        assert r.json() == {"captured": 0}
        assert await _all_rows(ac) == []


# --- criterion 4: cap at max_claims ----------------------------------------


async def test_digest_caps_at_max_claims(no_embeds, llm_stub):
    claims = [
        {"claim_type": "decision", "text": "decision one: adopt sqlite WAL"},
        {"claim_type": "correction", "text": "correction two: the port is 8765"},
        {"claim_type": "preference", "text": "preference three: ruff over black"},
        {"claim_type": "root-cause", "text": "root-cause four: stale FTS triggers"},
        {"claim_type": "path-url", "text": "path-url five: docs/record_schema.md"},
        {"claim_type": "decision", "text": "decision six: capped out of this digest"},
    ]
    llm_stub.reply = json.dumps(claims)
    async with await _client() as ac:
        r = await ac.post("/api/digest", json=_digest_body())
        assert r.status_code == 200
        body = r.json()
        assert body["captured"] == 5
        rows = await _all_rows(ac)
        assert len(rows) == 5
        # one digest id shared by every claim's source_episode_id
        ids = {json.loads(x["metadata_json"])["source_episode_id"] for x in rows}
        assert ids == {body["digest_id"]}
        contents = {x["content"] for x in rows}
        assert all(c["text"] in contents for c in claims[:5])
        assert claims[5]["text"] not in contents


# --- criterion 5: negative-feedback correction capture ---------------------


async def test_feedback_negative_with_correction_captured(no_embeds):
    async with await _client() as ac:
        mid = await _seed(ac, "feedback correction target: deploy method")
        r = await ac.post(
            "/api/feedback",
            json={
                "memory_id": mid,
                "score": -1,
                "correction": "deploy actually uses docker compose",
            },
        )
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ok"
        assert body["memory_id"] == mid
        assert body["importance"] == pytest.approx(0.45)  # nudge unchanged
        assert body["correction_captured"] is True

        rows = await _all_rows(ac)
        assert len(rows) == 2
        target = next(x for x in rows if x["id"] == mid)
        assert target["importance"] == pytest.approx(0.45)
        corr = next(x for x in rows if x["kind"] == "correction")
        assert corr["tier"] == "episodic"
        assert corr["importance"] >= 0.8
        assert corr["importance"] == pytest.approx(0.85)
        assert corr["content"] == "deploy actually uses docker compose"
        assert corr["namespace"] == "coding"  # inherits the target's namespace
        meta = json.loads(corr["metadata_json"])
        assert meta["claim_type"] == "correction"
        assert meta["feedback_for"] == mid


async def test_feedback_positive_with_correction_not_captured(no_embeds):
    """Plan 4.1: only negative feedback captures corrections."""
    async with await _client() as ac:
        mid = await _seed(ac, "feedback positive target: deploy method")
        r = await ac.post(
            "/api/feedback",
            json={"memory_id": mid, "score": 1, "correction": "ignored on a thumbs-up"},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ok"
        assert body["importance"] == pytest.approx(0.55)
        assert body["correction_captured"] is False
        rows = await _all_rows(ac)
        assert len(rows) == 1
        assert all(x["kind"] != "correction" for x in rows)


async def test_feedback_negative_without_correction_unchanged(no_embeds):
    async with await _client() as ac:
        mid = await _seed(ac, "feedback bare target: deploy method")
        r = await ac.post("/api/feedback", json={"memory_id": mid, "score": -1})
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ok"
        assert body["importance"] == pytest.approx(0.45)
        assert body["correction_captured"] is False
        rows = await _all_rows(ac)
        assert len(rows) == 1
        assert rows[0]["kind"] == "fact"  # default kind; no correction row


async def test_feedback_dedup_suppressed_revote_skips_correction(no_embeds):
    """Scope choice: the correction rides the same event as the vote, so a
    dedup-suppressed re-vote captures nothing either."""
    async with await _client() as ac:
        mid = await _seed(ac, "feedback dedup target: deploy method")
        r1 = await ac.post(
            "/api/feedback",
            json={"memory_id": mid, "score": -1, "correction": "first correction text"},
        )
        assert r1.status_code == 200
        assert r1.json()["correction_captured"] is True

        r2 = await ac.post(
            "/api/feedback",
            json={"memory_id": mid, "score": -1, "correction": "second correction text"},
        )
        assert r2.status_code == 200
        assert r2.json()["status"] == "duplicate"

        rows = await _all_rows(ac)
        assert len(rows) == 2
        corr_texts = {x["content"] for x in rows if x["kind"] == "correction"}
        assert corr_texts == {"first correction text"}
        target = next(x for x in rows if x["id"] == mid)
        assert target["importance"] == pytest.approx(0.45)  # single nudge only