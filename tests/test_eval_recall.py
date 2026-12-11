"""Phase 7 (WP-F) hermetic tests for scripts/eval_recall.py.

fastembed is NOT required and must not be touched: dataset lint, the judge
unit, and the CLI refusal all run on the global interpreter's plain deps.
The eval script is loaded via importlib (scripts/ is not a package).
"""
import importlib.util
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
_SCRIPT = _REPO / "scripts" / "eval_recall.py"
_DATASET = _REPO / "scripts" / "eval" / "data" / "recall_qa.jsonl"


def _load_eval_module():
    spec = importlib.util.spec_from_file_location("eval_recall_under_test", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def er():
    return _load_eval_module()


# ---------------------------------------------------------------------------
# 1) Dataset lint: parse, 4 keys, type whitelist, non-empty expected_ids,
#    counts 40/10/10, N == 60. Checked directly here AND via load_dataset.
# ---------------------------------------------------------------------------

def test_dataset_lines_parse_and_have_required_shape():
    raw = [ln for ln in _DATASET.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(raw) == 60, f"expected 60 JSONL lines, got {len(raw)}"
    counts: Counter = Counter()
    for i, ln in enumerate(raw, 1):
        obj = json.loads(ln)  # every line must parse
        assert {"q", "expected_ids", "type", "notes"} <= set(obj), f"line {i}: missing keys"
        assert isinstance(obj["q"], str) and obj["q"].strip(), f"line {i}: empty q"
        assert obj["type"] in {"paraphrase", "contradiction", "multisession"}, f"line {i}: bad type"
        exp = obj["expected_ids"]
        assert isinstance(exp, list) and len(exp) > 0, f"line {i}: empty expected_ids"
        assert all(isinstance(e, str) and e for e in exp), f"line {i}: non-str expected id"
        assert isinstance(obj["notes"], str), f"line {i}: notes not a string"
        counts[obj["type"]] += 1
    assert counts == Counter({"paraphrase": 40, "contradiction": 10, "multisession": 10})


def test_dataset_loads_via_module_linter(er):
    # load_dataset enforces the same contract plus type-count equality.
    qa = er.load_dataset(_DATASET)
    assert len(qa) == 60
    assert Counter(l["type"] for l in qa) == Counter(
        {"paraphrase": 40, "contradiction": 10, "multisession": 10}
    )


# ---------------------------------------------------------------------------
# 2) judge unit: 3 cases (full hit, miss, multisession partial hit)
# ---------------------------------------------------------------------------

def test_judge_three_cases(er):
    assert er.judge(["ev-0009", "ev-0001"], ["ev-0009"]) == 1   # hit
    assert er.judge(["ev-0008", "ev-0002"], ["ev-0009"]) == 0   # miss
    assert er.judge(["ev-0015", "ev-0020"], ["ev-0010", "ev-0015"]) == 1  # either-of-two


# ---------------------------------------------------------------------------
# 3) CLI refusal: bogus --mode must exit nonzero (argparse choices)
# ---------------------------------------------------------------------------

def test_cli_refuses_bogus_mode():
    proc = subprocess.run(
        [sys.executable, str(_SCRIPT), "--mode", "bogus"],
        capture_output=True, text=True, timeout=120, cwd=str(_REPO),
    )
    assert proc.returncode != 0
    assert "invalid choice" in (proc.stderr + proc.stdout).lower()