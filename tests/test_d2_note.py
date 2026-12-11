"""WP-D2: note-only guard — D2 comment present, numeric thresholds byte-identical."""

from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "ark_memory" / "app.py"


def _source() -> str:
    return SOURCE.read_text(encoding="utf-8")


def test_d2_note_present():
    source = _source()
    assert source.count("D2 NOTE") == 1


def test_thresholds_unchanged():
    source = _source()
    assert "alpha: float = Query(default=0.5" in source
    assert "min_sim: float = Query(default=0.3" in source
    assert "_MERGE_SIM_THRESHOLD = 0.97" in source
    assert "_MERGE_SIM_FLOOR = 0.85" in source
    assert "_MERGE_SCAN_K = 4" in source
    assert "_CONTRA_MIN_CONTENT = 40" in source
