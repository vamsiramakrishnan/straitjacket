"""Tests for typed semantic tabular JSON/JSONL projection (Unit 5)."""

from __future__ import annotations

import json

import pytest

from conftest import make_store, make_ws
from ctx.digest import digest_output, render_run_digest
from ctx.retrieval import Selector, get


def _ci_records(count: int = 50, *, include_secret: bool = False) -> list[dict]:
    records: list[dict] = []
    for i in range(count):
        status = "passed"
        msg = "all checks completed cleanly"
        if i == 17:
            status = "failed"
            msg = "billing webhook timeout after 30s"
        elif i == 33:
            status = "failed"
            msg = f"token invalid ghp_{'Z' * 36}" if include_secret else "OOM killed worker-33"
        elif i == 48:
            status = "failed"
            msg = "schema validation error on payload"
        records.append({
            "id": 1000 + i,
            "job": f"build-{i:02d}",
            "status": status,
            "message": msg,
            "duration_ms": 120 + i,
            "org": "acme",
            "repo": "acme/core",
            "html_url": f"https://ci.example.com/acme/core/runs/{1000 + i}",
            "api_url": f"https://api.example.com/repos/acme/core/runs/{1000 + i}",
            "diff_url": f"https://ci.example.com/acme/core/runs/{1000 + i}.diff",
            "avatar_url": f"https://avatars.example.com/u/{i}",
            "node_id": f"MDQ6VXNlcjEwMDA{i:04d}==",
        })
    return records


@pytest.mark.usefixtures("full_digest_layout")
def test_wide_noisy_anomalous_json_renders_compact_table_with_exact_pointers(
    state_home, workspace_dir
) -> None:
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    records = _ci_records(50, include_secret=True)
    raw = json.dumps({"jobs": records})

    dig, rid = digest_output(store, ws, "Bash", raw, argv=["gh", "api", "/runs"])
    assert "profile=json/v1" in dig
    assert "records (head):" not in dig
    assert len(dig.encode("utf-8")) * 3 < len(raw.encode("utf-8"))

    # Constants hoisted once, noise demoted, distribution computed.
    assert "constant:" in dig
    assert "org=acme" in dig and "repo=acme/core" in dig
    assert "columns omitted (noise):" in dig
    for noise_col in ("html_url", "api_url", "diff_url", "avatar_url", "node_id"):
        assert noise_col in dig
    assert "distribution:" in dig
    assert "passed" in dig and "failed" in dig

    # Failing rows buried past index 5 surface at the top with exact JSON pointers.
    assert "/jobs/17" in dig
    assert "/jobs/33" in dig
    assert "/jobs/48" in dig
    assert ("ghp_" + ("Z" * 36)) not in dig

    # Pointer actually retrieves the exact failed record.
    got = get(store, ws, f"run:{rid}#stdout", Selector(json_pointer="/jobs/17"))
    rec17 = json.loads(got[got.index("{") :])
    assert rec17["id"] == 1017 and rec17["status"] == "failed"


def test_json_focus_promotes_matching_rows_and_un_demotes_focused_noise_col(
    state_home, workspace_dir
) -> None:
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    records = _ci_records(50)
    records[42]["message"] = "invoice ledger reconciliation retry"
    raw = json.dumps(records)
    _, rid = digest_output(store, ws, "Bash", raw, argv=["curl", "https://api.test"])
    manifest = store.get_manifest(rid)

    dig, _ = render_run_digest(store, ws, manifest, focus="invoice reconciliation html_url")
    assert "42 |" in dig or "| 42 |" in dig
    assert "--json-pointer /42" in dig
    # html_url was mentioned in focus, so it stays promoted into the table header instead of noise!
    header_line = next(ln for ln in dig.splitlines() if "idx |" in ln)
    assert "html_url" in header_line


def test_jsonl_uses_tabular_projection_with_line_addresses(state_home, workspace_dir) -> None:
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    records = _ci_records(25)
    raw = "\n".join(json.dumps(r) for r in records) + "\n"

    from ctx.digest import evidence_map

    dig, _ = digest_output(store, ws, "Bash", raw, argv=["cat", "events.jsonl"])
    assert "profile=jsonl/v1" in dig
    assert "constant:" in dig
    assert "columns omitted (noise):" in dig
    # Rows are 1-indexed lines for JSONL: index 17 -> line 18!
    assert "--lines 18:18" in dig
    assert evidence_map.map_supported(dig)


def test_simple_uniform_3_col_json_preserves_head_rendering(state_home, workspace_dir) -> None:
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    simple = json.dumps([{"a": i, "b": f"val_{i}", "z": i % 3} for i in range(15)])
    dig, _ = digest_output(store, ws, "Bash", simple, argv=["echo", "json"])
    assert "records (head):" in dig


def test_full_array_exact_distribution_and_zero_omitted_flagged_proof(
    state_home, workspace_dir
) -> None:
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    records = _ci_records(800)
    # Reset anomalies to only two buried past index 500 -> both must appear in exact distribution!
    for idx, rec in enumerate(records):
        rec["status"] = "passed"
        rec["message"] = "all checks completed cleanly"
        if idx in (387, 694):
            rec["status"] = "failed"
            rec["message"] = f"critical fault at {idx}"
    raw = json.dumps({"jobs": records})
    dig, _ = digest_output(store, ws, "Bash", raw, argv=["python3", "audit.py"])
    assert "passed:798" in dig
    assert "failed:2" in dig
    assert "(exact, all 800 rows)" in dig
    assert "flagged (exact): 2/2 matching/anomalous rows shown, 0 omitted" in dig
    # _ci_records demotes URL/node_id noise columns, so complete-fields claim must NOT appear.
    assert "(all fields complete in table)" not in dig

    # Compact records with every field fitting unclipped in the table DO emit the complete-fields proof.
    compact = [
        {
            "index": i,
            "package": "nimbus-crypto" if i == 387 else ("zephyr-xml" if i == 694 else f"pkg-{i:04d}"),
            "severity": "critical" if i in (387, 694) else "ok",
            "cve_id": f"CVE-{i}" if i in (387, 694) else None,
            "remediation_version": "4.12.3" if i in (387, 694) else None,
        }
        for i in range(800)
    ]
    dig_complete, _ = digest_output(
        store, ws, "Bash", json.dumps({"packages": compact}), argv=["python3", "audit.py"]
    )
    assert "flagged (exact): 2/2 matching/anomalous rows shown, 0 omitted (all fields complete in table)" in dig_complete

    # If a flagged row has a clipped cell value, the complete-fields claim must NOT appear.
    records_clipped = [
        {"index": i, "status": "failed" if i == 15 else "passed", "message": "X" * 80 if i == 15 else "ok"}
        for i in range(30)
    ]
    dig_clipped, _ = digest_output(
        store, ws, "Bash", json.dumps({"jobs": records_clipped}), argv=["python3", "audit.py"]
    )
    assert "flagged (exact): 1/1 matching/anomalous rows shown, 0 omitted" in dig_clipped
    assert "(all fields complete in table)" not in dig_clipped


def test_flagged_completeness_reports_omitted_count_above_table_cap(
    state_home, workspace_dir
) -> None:
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    records = _ci_records(60)
    for idx in range(12):
        records[20 + idx]["status"] = "failed"
        records[20 + idx]["message"] = f"failure-{idx}"
    raw = json.dumps({"jobs": records})
    dig, _ = digest_output(store, ws, "Bash", raw, argv=["python3", "audit.py"])
    assert "flagged (exact): 8/15 matching/anomalous rows shown (7 omitted)" in dig
    assert "(all fields complete in table)" not in dig
