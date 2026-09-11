"""SIT: graph ego window — @mention entity from retain is the BFS center."""
from __future__ import annotations

from .conftest import make_token, retain, sit_ns


def test_graph_ego_round_trip(client, run_id):
    ns = sit_ns(run_id, "graph")
    anchor = f"G{run_id}Anchor".replace("-", "")
    token = make_token("graph")
    retain(client, ns, f"SIT graph sentinel {token} anchored at @{anchor} for ego window check")
    center = f"{ns}:{anchor.lower()}"

    r = client.get("/api/graph/ego", params={"center": center, "hops": 2, "limit": 80})
    assert r.status_code == 200, f"ego failed: {r.status_code} {r.text[:300]}"
    data = r.json()
    assert data["center"] == center
    assert any(n["id"] == center for n in data["nodes"]), "center missing from own ego window"


def test_graph_ego_missing_center_404(client, run_id):
    r = client.get("/api/graph/ego", params={"center": f"sit-{run_id}-no-such-entity"})
    assert r.status_code == 404
