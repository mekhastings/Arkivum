"""WP-H (per decision DG5): vector-only rows carry a provenance tag in the hook output.

The server sets a per-row ``source`` field in {"fts", "fts+vector", "vector"};
"vector" means the row came from the ANN leg only (low-confidence fill).
format_memories must render such rows with a trailing " [vec]" tag. All other
rows (source "fts", "fts+vector", or absent) render exactly as before.

- Empty inputs still return "" and the degraded path (recall() failure -> []
  plus an "ark: degraded" marker) is untouched: no tag, no crash.
- Recall-path cases mock urllib.request.urlopen (same style as
  test_hook_retry.py / test_hook_spool.py); no real network is used.
"""
import json
import urllib.error
import urllib.request

import pytest

from ark_memory import hook


class _FakeResp:
    def __init__(self, body: dict):
        self._body = json.dumps(body).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _row(i: int = 1, **over) -> dict:
    row = {
        "id": f"m{i}",
        "namespace": "world",
        "tier": "episodic",
        "content": f"memory body number {i} is long enough to survive filtering",
        "importance": 0.9,
    }
    row.update(over)
    return row


@pytest.fixture(autouse=True)
def reset_state():
    # locked fixture: reset module state before every case (mirrors test_hook_retry.py)
    hook._degraded.clear()
    hook._retry_spent = False
    yield
    hook._degraded.clear()
    hook._retry_spent = False


# --- format_memories rendering --------------------------------------------------


def test_vector_source_row_renders_with_vec_tag():
    row = _row(1, source="vector")
    out = hook.format_memories([row])
    assert out == f"Relevant memories:\n- [episodic] world: {row['content']} [vec]"


def test_fts_absent_and_combined_sources_render_unchanged():
    rows = [
        _row(1, source="fts"),
        _row(2),  # no source field at all
        _row(3, source="fts+vector"),
    ]
    out = hook.format_memories(rows)
    expected = ["Relevant memories:"] + [
        f"- [episodic] world: {r['content']}" for r in rows
    ]
    assert out == "\n".join(expected)
    assert "[vec]" not in out


def test_tag_is_per_row_not_global():
    rows = [_row(1, source="vector"), _row(2, source="fts"), _row(3, source="vector")]
    out = hook.format_memories(rows)
    tagged = [ln for ln in out.splitlines() if ln.endswith(" [vec]")]
    assert len(tagged) == 2  # only the two vector-only rows


# --- empty / degraded inputs ----------------------------------------------------


def test_empty_memories_return_empty_string():
    assert hook.format_memories([]) == ""


def test_degraded_recall_path_is_untouched(monkeypatch):
    def boom(req, timeout=None):
        raise urllib.error.URLError(ConnectionRefusedError("refused"))

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert hook.recall("deploy memory server") == []
    assert hook.format_memories([]) == ""  # nothing to render, no tag, no crash
    assert len(hook._degraded) == 1  # degraded marker path unchanged


# --- end-to-end through the mocked recall transport ------------------------------


def test_recall_vector_row_formats_with_tag(monkeypatch):
    rows = [
        {"id": "m1", "namespace": "world", "tier": "episodic",
         "content": "vector-only fill memory body long enough to pass",
         "importance": 0.8, "source": "vector"},
        # tier must be a real Tier value (ark_memory/models.py): working,
        # episodic, learned, core, procedural -- "semantic" never existed.
        {"id": "m2", "namespace": "world", "tier": "learned",
         "content": "fts-backed memory body also long enough to pass",
         "importance": 0.9, "source": "fts"},
    ]
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda req, timeout=None: _FakeResp({"results": rows})
    )
    out = hook.format_memories(hook.recall("vector fill"))
    assert out == (
        "Relevant memories:\n"
        "- [episodic] world: vector-only fill memory body long enough to pass [vec]\n"
        "- [learned] world: fts-backed memory body also long enough to pass"
    )
    assert hook._degraded == []
