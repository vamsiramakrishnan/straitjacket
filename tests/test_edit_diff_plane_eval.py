"""Regression test pinning the deterministic edit-diff plane replay eval."""
from __future__ import annotations

from evals.edit_diff_plane import run_eval


def test_edit_diff_plane_replay_passes_and_meets_floors():
    report = run_eval()
    assert report["passed"] is True
    assert report["source_unchanged"] is True
    assert report["agent_turns"] is None
    assert report["provider_cost"] is None

    m1 = report["measurements"]["m1_lsp_and_hunks"]
    assert m1["incremental_did_change"]["reconstructed_sha256_exact"] is True
    assert m1["incremental_did_change"]["reduction_pct"] >= 95.0
    assert m1["minimal_hunk_rename_plan"]["reduction_pct"] >= 95.0

    m2 = report["measurements"]["m2_diagnostic_delta"]
    assert m2["false_positives_from_shift"] == 0
    assert m2["reduction_pct"] >= 85.0

    m3 = report["measurements"]["m3_read_diff_dedup"]
    assert m3["lossless_blob_verified"] is True
    assert m3["reduction_pct"] >= 85.0

    m4 = report["measurements"]["m4_epoch_edit_compaction"]
    assert m4["prefix_stable_across_growth"] is True
    assert m4["reduction_pct"] >= 65.0
