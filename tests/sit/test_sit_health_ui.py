"""SIT: healthz + UI smoke — proves the deploy is up and serving the bundle."""
from __future__ import annotations


def test_healthz_ok(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_ui_serves_bundle(client):
    r = client.get("/ui/")
    assert r.status_code == 200
    assert "text/html" in r.headers.get("content-type", "")
    assert "ark-memory-browser" in r.text, "dist index missing component boot"


def test_ui_redirect_serves(client):
    r = client.get("/ui")  # follow_redirects=True in fixture
    assert r.status_code == 200
    assert "ark-memory-browser" in r.text


def test_hook_single_file_served(client):
    r = client.get("/hook.py")
    assert r.status_code == 200
    assert "def recall" in r.text


def test_openapi_has_core_routes(client):
    r = client.get("/openapi.json")
    assert r.status_code == 200
    paths = r.json()["paths"]
    for route in ("/api/retain", "/api/recall", "/api/graph/ego", "/healthz"):
        assert route in paths, f"missing route {route}"
