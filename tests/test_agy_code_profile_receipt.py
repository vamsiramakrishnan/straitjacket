"""The ctx-agy code-profile receipt replays from its committed record.

evals/agy_code_profile.py regenerates the fixture, re-grades every recorded
answer and recounts the scripts; the README's evidence paragraph cites these
numbers, so a drift between the record and the page fails here. No model.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_receipt_replays_without_a_mismatch():
    spec = importlib.util.spec_from_file_location("agy_code_profile", ROOT / "evals/agy_code_profile.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    summary, problems = module.replay()
    assert problems == []
    assert summary["finished_answers_exact"] == "10 of 10"
    assert summary["timed_out"] == ["codemode-t2-r2", "default-t2-r2"]
    receipt = " ".join((ROOT / "evals/agy-code-profile-2026-12-18.md").read_text().split())
    for claim in ("10 of 10 finished answers", "4 of 4 runs", "5 of its 31 scripts", "22 of the 31",
                  "builds 42 Python files", "14 sites", "10 variables, 4 of them", "all 110 model requests"):
        assert claim in receipt, claim
