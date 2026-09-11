"""SIT: namespace + tier isolation — data in one lane must not leak into another."""
from __future__ import annotations

from .conftest import make_token, recall, retain, sit_ns


def test_namespace_isolation(client, run_id):
    ns_a = sit_ns(run_id, "iso-a")
    ns_b = sit_ns(run_id, "iso-b")
    token_a = make_token("isoA")
    token_b = make_token("isoB")
    retain(client, ns_a, f"SIT namespace isolation alpha sentinel {token_a} stays in lane A")
    retain(client, ns_b, f"SIT namespace isolation beta sentinel {token_b} stays in lane B")

    hits_a = recall(client, token_a, namespace=ns_a)
    assert any(m["namespace"] == ns_a for m in hits_a)

    leak_b = recall(client, token_a, namespace=ns_b)
    assert all(token_a not in m["content"] for m in leak_b), "lane A content leaked into lane B"

    leak_a = recall(client, token_b, namespace=ns_a)
    assert all(token_b not in m["content"] for m in leak_a), "lane B content leaked into lane A"


def test_tier_isolation(client, run_id):
    ns = sit_ns(run_id, "tier")
    token = make_token("tier")
    content = f"SIT tier isolation sentinel {token} stored in two tiers for filter check"
    id_working = retain(client, ns, content, tier="working")
    id_core = retain(client, ns, content, tier="core")

    w = recall(client, token, namespace=ns, tier="working")
    c = recall(client, token, namespace=ns, tier="core")
    assert id_working in [m["id"] for m in w]
    assert all(m["tier"] == "working" for m in w)
    assert id_core in [m["id"] for m in c]
    assert all(m["tier"] == "core" for m in c)
    assert id_core not in [m["id"] for m in w], "core memory leaked into working filter"
    assert id_working not in [m["id"] for m in c], "working memory leaked into core filter"
