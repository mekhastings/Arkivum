"""SIT: retain -> recall round-trip over the wire."""
from __future__ import annotations

from .conftest import make_token, recall, retain, sit_ns


def test_retain_recall_round_trip(client, run_id):
    ns = sit_ns(run_id, "roundtrip")
    token = make_token("roundtrip")
    content = f"SIT roundtrip sentinel {token} verifying deployed dev recall works end to end"
    mid = retain(client, ns, content, importance=0.9)
    results = recall(client, token, namespace=ns)
    ids = [m["id"] for m in results]
    assert mid in ids, f"retained id missing from recall: {ids[:5]}"
    hit = next(m for m in results if m["id"] == mid)
    assert hit["namespace"] == ns
    assert token in hit["content"]
