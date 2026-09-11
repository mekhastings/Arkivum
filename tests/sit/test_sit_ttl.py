"""SIT: TTL expiry — short TTL (3s), poll until the memory disappears from recall."""
from __future__ import annotations

import time

from .conftest import make_token, recall, retain, sit_ns

TTL_SECONDS = 3
POLL_TIMEOUT = 25


def test_ttl_expiry(client, run_id):
    ns = sit_ns(run_id, "ttl")
    token = make_token("ttl")
    mid = retain(
        client, ns,
        f"SIT TTL sentinel {token} this memory must expire within seconds",
        tier="working", ttl_seconds=TTL_SECONDS,
    )
    assert mid in [m["id"] for m in recall(client, token, namespace=ns)], "not visible before expiry"

    deadline = time.time() + POLL_TIMEOUT
    while time.time() < deadline:
        if mid not in [m["id"] for m in recall(client, token, namespace=ns)]:
            return  # expired as required
        time.sleep(1)
    raise AssertionError(f"id {mid} still recalled {POLL_TIMEOUT}s after {TTL_SECONDS}s TTL")
