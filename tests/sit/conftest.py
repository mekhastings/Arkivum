"""SIT conftest — over-the-wire against the DEV instance only.

Target: http://127.0.0.1:8766 (override with ARK_SIT_URL).
NEVER prod :8765 — the guard below fails the whole session on a prod URL.
Dev must be up: if /healthz is unreachable the session exits, no fake green.
"""
from __future__ import annotations

import os
import time
import uuid

import httpx
import pytest

BASE_URL = os.getenv("ARK_SIT_URL", "http://127.0.0.1:8766").rstrip("/")

if ":8765" in BASE_URL:
    raise RuntimeError(f"SIT refusing prod target: {BASE_URL}")

RUN_ID = time.strftime("%Y%m%d%H%M%S")


def sit_ns(run_id: str, name: str) -> str:
    return f"sit-{run_id}-{name}"


def make_token(prefix: str = "tok") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def retain(client: httpx.Client, namespace: str, content: str, **kw) -> str:
    body = {"namespace": namespace, "content": content, "tier": "episodic"}
    body.update(kw)
    r = client.post("/api/retain", json=body)
    assert r.status_code == 200, f"retain failed: {r.status_code} {r.text[:300]}"
    return r.json()["id"]


def recall(client: httpx.Client, q: str, **params):
    r = client.get("/api/recall", params={"q": q, **params})
    assert r.status_code == 200, f"recall failed: {r.status_code} {r.text[:300]}"
    return r.json()["results"]


@pytest.fixture(scope="session")
def base_url() -> str:
    try:
        r = httpx.get(f"{BASE_URL}/healthz", timeout=10)
        ok = r.status_code == 200 and r.json().get("status") == "ok"
        assert ok, f"unexpected healthz: {r.status_code} {r.text[:200]}"
    except Exception as e:
        pytest.exit(f"dev instance not up at {BASE_URL}: {e}", returncode=1)
    return BASE_URL


@pytest.fixture(scope="session")
def run_id() -> str:
    return RUN_ID


@pytest.fixture()
def client(base_url: str):
    with httpx.Client(base_url=base_url, timeout=15.0, follow_redirects=True) as c:
        yield c
