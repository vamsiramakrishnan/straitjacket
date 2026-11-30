"""Deterministic model-free replay for the Smart LSP & Diff-Only Edit Plane.

Measures exact bytes, token estimates, diagnostic-delta precision, incremental
LSP wire payloads, post-edit diff-since-last-read reduction, and epoch-latched
tool_use/stale-Read compaction using real ctx modules and the local fake LSP
server. Makes zero model calls; live turns and provider cost stay null.

    PYTHONPATH=src python -m evals.edit_diff_plane --output evals/edit-diff-plane-2026-11-29.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from ctx import hook, lsp
from ctx.edit_transactions import apply_edit_plan, preview_edit_plan
from ctx.lsp_edits import propose
from ctx.post_edit_diagnostics import (
    Diagnostic,
    DiagnosticBaseline,
    DiagnosticSnapshot,
    compute_diagnostic_delta,
    format_diagnostic_delta,
)
from ctx.rescue import RescueState, compact_transcript_edits
from ctx.store import Store
from ctx.textutil import estimate_tokens
from ctx.workspace import resolve_workspace


def _tok(text: str) -> int:
    return estimate_tokens(len(text.encode("utf-8")))


def _measure_minimal_hunks_and_incremental_lsp(tmp: Path) -> dict[str, Any]:
    ws_dir = tmp / "lsp_hunk_ws"
    ws_dir.mkdir()
    (ws_dir / "ctx.toml").write_text("version = 1\n", encoding="utf-8")

    # Realistic 500-line Python module + caller
    body_lines = [f"CONST_{i} = {i} * 3  # workspace constant line\n" for i in range(490)]
    mod_before = (
        "def hello(x: int) -> int:\n"
        "    return x + 1\n\n"
        + "".join(body_lines)
        + "\ndef tail() -> int:\n"
        "    return hello(41)\n"
    )
    caller_before = "from mod import hello\n\nVALUE = hello(1)\n"
    (ws_dir / "mod.py").write_text(mod_before, encoding="utf-8")
    (ws_dir / "other.py").write_text(caller_before, encoding="utf-8")

    log_path = tmp / "lsp_wire.jsonl"
    fake = Path(__file__).resolve().parent.parent / "tests" / "fake_lsp_server.py"
    env_backup = {k: os.environ.get(k) for k in ("CTX_LSP_SERVERS", "CTX_LSP_SETTLE_S", "CTX_LSP_IDLE_S", "CTX_TEST_LSP_LOG", "CTX_LSP", "CTX_LSP_REUSE")}
    os.environ["CTX_LSP_SERVERS"] = json.dumps({"python": [[sys.executable, str(fake)]]})
    os.environ["CTX_LSP_SETTLE_S"] = "0"
    os.environ["CTX_LSP_IDLE_S"] = "2"
    os.environ["CTX_TEST_LSP_LOG"] = str(log_path)
    os.environ.pop("CTX_LSP", None)
    os.environ.pop("CTX_LSP_REUSE", None)

    try:
        ws = resolve_workspace(str(ws_dir))
        store = Store(ws.workspace_id, workspace_root=ws.root)
        try:
            # 1. Warm broker + incremental didChange measurement
            first_diag = lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=5)
            assert first_diag is not None and first_diag["answer"]["fresh"] is True

            mod_after_1line = mod_before.replace("return x + 1", "return x + 2", 1)
            (ws_dir / "mod.py").write_text(mod_after_1line, encoding="utf-8")
            second_diag = lsp.semantic_request(
                ws.root, "mod.py", "diagnostics", timeout=5, changed_paths=["mod.py"]
            )
            assert second_diag is not None and second_diag["pid"] == first_diag["pid"]

            did_changes = [
                json.loads(line)
                for line in log_path.read_text(encoding="utf-8").splitlines()
                if json.loads(line).get("method") == "textDocument/didChange"
            ]
            assert did_changes, "expected incremental didChange event"
            sent_changes = did_changes[-1]["contentChanges"]
            incr_bytes = len(json.dumps(sent_changes).encode("utf-8"))
            full_bytes = len(mod_after_1line.encode("utf-8"))
            reconstructed_ok = did_changes[-1]["text_sha256"] == hashlib.sha256(
                mod_after_1line.encode("utf-8")
            ).hexdigest()
            assert reconstructed_ok

            # 2. Minimal-hunk LSP rename plan vs whole-file replacement baseline
            (ws_dir / "mod.py").write_text(mod_before, encoding="utf-8")
            plan = propose(ws, store, "mod.py", "rename", line=1, col=5, new_name="greet")["plan"]
            preview = preview_edit_plan(ws, store, plan)
            assert preview["outcome"] == "ready"
            apply_res = apply_edit_plan(ws, plan)
            assert apply_res["outcome"] == "applied"
            assert "def greet(" in (ws_dir / "mod.py").read_text(encoding="utf-8")
            assert "from mod import greet" in (ws_dir / "other.py").read_text(encoding="utf-8")

            hunk_repl_bytes = sum(len(e["replacement"].encode("utf-8")) for e in plan["edits"])
            whole_file_repl_bytes = len(mod_before.encode("utf-8")) + len(caller_before.encode("utf-8"))
        finally:
            store.close()
    finally:
        for k, v in env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    return {
        "incremental_did_change": {
            "full_file_bytes": full_bytes,
            "incremental_wire_bytes": incr_bytes,
            "reduction_pct": round(100.0 * (1.0 - incr_bytes / full_bytes), 2),
            "reconstructed_sha256_exact": reconstructed_ok,
        },
        "minimal_hunk_rename_plan": {
            "whole_file_replacement_bytes": whole_file_repl_bytes,
            "minimal_hunk_replacement_bytes": hunk_repl_bytes,
            "whole_file_tokens_est": estimate_tokens(whole_file_repl_bytes),
            "minimal_hunk_tokens_est": estimate_tokens(hunk_repl_bytes),
            "reduction_pct": round(100.0 * (1.0 - hunk_repl_bytes / whole_file_repl_bytes), 2),
            "hunk_count": len(plan["edits"]),
        },
    }


def _measure_diagnostic_delta() -> dict[str, Any]:
    before_lines = [f"x_{i} = {i}" for i in range(1, 121)]
    # Insert 5 import lines at top (shifting lines 1..120 down by +5) + 1 bad line at end
    after_lines = [f"import mod_{k}" for k in range(5)] + before_lines + ["bad_call(None)"]
    before_text = "\n".join(before_lines) + "\n"
    after_text = "\n".join(after_lines) + "\n"

    pre_diags = tuple(
        Diagnostic(
            message=f"Type of 'x_{i}' is partially unknown",
            severity="warning",
            line=10 + i * 3,
            column=1,
            code="reportUnknownVariableType",
        )
        for i in range(30)
    )
    shifted_diags = tuple(
        Diagnostic(
            message=d.message,
            severity=d.severity,
            line=(d.line or 1) + 5,
            column=d.column,
            code=d.code,
        )
        for d in pre_diags
    )
    new_err = Diagnostic(
        message="Argument of type 'None' cannot be assigned to parameter 'x' of type 'int'",
        severity="error",
        line=len(after_lines),
        column=10,
        code="reportArgumentType",
    )
    after_snap = DiagnosticSnapshot(
        source="lsp:pyright",
        diagnostics=shifted_diags + (new_err,),
        document_digest=hashlib.sha256(after_text.encode("utf-8")).hexdigest(),
    )
    baseline = DiagnosticBaseline(
        path="src/service.py",
        document_digest=hashlib.sha256(before_text.encode("utf-8")).hexdigest(),
        diagnostics=pre_diags,
        baseline_available=True,
        before_text_lines=tuple(before_lines),
    )
    delta = compute_diagnostic_delta(
        after_snap, baseline, before_text=before_text, after_text=after_text, path="src/service.py"
    )
    assert len(delta.introduced) == 1
    assert len(delta.resolved) == 0
    assert len(delta.pre_existing) == 30

    full_dump = "\n".join(
        f"src/service.py:{d.line}:{d.column} [{d.severity}] {d.code}: {d.message}"
        for d in after_snap.diagnostics
    )
    rendered_delta = format_diagnostic_delta(delta)
    full_bytes = len(full_dump.encode("utf-8"))
    delta_bytes = len(rendered_delta.encode("utf-8"))
    return {
        "pre_existing_warnings": 30,
        "line_shift": 5,
        "false_positives_from_shift": len(delta.introduced) - 1 + len(delta.resolved),
        "full_dump_bytes": full_bytes,
        "delta_bytes": delta_bytes,
        "full_dump_tokens_est": estimate_tokens(full_bytes),
        "delta_tokens_est": estimate_tokens(delta_bytes),
        "reduction_pct": round(100.0 * (1.0 - delta_bytes / full_bytes), 2),
    }


def _call_hook(stage: str, payload: dict[str, Any], flavor: str = "claude-code") -> dict[str, Any]:
    import io

    fn = {"pre": hook.main_pre_tool_use, "post": hook.main_post_tool_use}[stage]
    old_in, old_out = sys.stdin, sys.stdout
    sys.stdin = io.StringIO(json.dumps(payload))
    sys.stdout = io.StringIO()
    try:
        fn(flavor)
        out = sys.stdout.getvalue()
    finally:
        sys.stdin, sys.stdout = old_in, old_out
    lines = [ln for ln in out.splitlines() if ln.strip()]
    return json.loads(lines[-1]) if lines else {}


def _measure_read_edit_reread(tmp: Path) -> dict[str, Any]:
    ws_dir = tmp / "read_diff_ws"
    ws_dir.mkdir()
    (ws_dir / "ctx.toml").write_text("version = 1\n", encoding="utf-8")

    target = ws_dir / "engine.py"
    chunks = [f"def step_{i}(value: int) -> int:\n    return value + {i}\n" for i in range(100)]
    before_text = "".join(chunks)
    target.write_text(before_text, encoding="utf-8")

    def _tr(text: str) -> dict[str, Any]:
        n = len(text.splitlines())
        return {
            "type": "text",
            "file": {"filePath": str(target), "content": text, "numLines": n, "startLine": 1, "totalLines": n},
        }

    old_lsp = os.environ.get("CTX_LSP")
    os.environ["CTX_LSP"] = "off"
    try:
        # 1. First read
        _call_hook(
            "post",
            {
                "tool_name": "Read", "cwd": str(ws_dir), "session_id": "eval-read",
                "tool_input": {"file_path": str(target)}, "tool_response": _tr(before_text),
            },
        )
        # 2. Edit 1 function
        _call_hook(
            "pre",
            {
                "tool_name": "Edit", "cwd": str(ws_dir), "session_id": "eval-read",
                "tool_input": {"file_path": str(target)},
            },
        )
        after_chunks = list(chunks)
        after_chunks[50] = "def step_50(value: int) -> int:\n    return (value + 50) * 2\n"
        after_text = "".join(after_chunks)
        target.write_text(after_text, encoding="utf-8")
        _call_hook(
            "post",
            {
                "tool_name": "Edit", "cwd": str(ws_dir), "session_id": "eval-read",
                "tool_input": {"file_path": str(target)}, "tool_response": {"filePath": str(target)},
            },
        )
        # 3. Post-edit re-read
        out = _call_hook(
            "post",
            {
                "tool_name": "Read", "cwd": str(ws_dir), "session_id": "eval-read",
                "tool_input": {"file_path": str(target)}, "tool_response": _tr(after_text),
            },
        )
        rendered = out["hookSpecificOutput"]["updatedToolOutput"]["file"]["content"]
        assert "diff since last read" in rendered

        raw_bytes = len(after_text.encode("utf-8"))
        rendered_bytes = len(rendered.encode("utf-8"))
        # Lossless blob check
        blob_tok = [t for t in rendered.split() if t.startswith("blob:")][0]
        ws = resolve_workspace(str(ws_dir))
        store = Store(ws.workspace_id, workspace_root=ws.root)
        try:
            full_id = store.resolve_id(blob_tok.removeprefix("blob:"), kinds=("blob",))
            lossless_ok = store.get_blob(full_id).decode("utf-8") == after_text
            assert lossless_ok
        finally:
            store.close()
    finally:
        if old_lsp is None:
            os.environ.pop("CTX_LSP", None)
        else:
            os.environ["CTX_LSP"] = old_lsp

    return {
        "file_lines": len(after_text.splitlines()),
        "raw_reread_bytes": raw_bytes,
        "diff_reread_bytes": rendered_bytes,
        "raw_reread_tokens_est": estimate_tokens(raw_bytes),
        "diff_reread_tokens_est": estimate_tokens(rendered_bytes),
        "reduction_pct": round(100.0 * (1.0 - rendered_bytes / raw_bytes), 2),
        "lossless_blob_verified": lossless_ok,
    }


def _measure_epoch_compaction(tmp: Path) -> dict[str, Any]:
    state_dir = tmp / "rescue_state"
    src_a = "\n".join(f"def service_{i}(x): return x + {i}" for i in range(100)) + "\n"
    src_b = "\n".join(f"def router_{i}(req): return req[{i}]" for i in range(80)) + "\n"
    old_a = "\n".join(f"def service_{i}(x): return x + {i}" for i in range(20, 65))
    new_a = old_a.replace("return x + 40", "return (x + 40) * 2")
    old_b = "\n".join(f"def router_{i}(req): return req[{i}]" for i in range(10, 45))
    new_b = old_b.replace("return req[25]", "return req.get(25)")
    written_c = "\n".join(f"HELPER_{i} = 'value_{i}'" for i in range(90)) + "\n"

    msgs = [
        {"role": "user", "content": "Refactor service, router, and add helper."},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "u1", "name": "Read", "input": {"file_path": "src/service.py"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "u1", "content": src_a}]},
        # Failed edit retry
        {"role": "assistant", "content": [{"type": "tool_use", "id": "u2", "name": "Edit", "input": {"file_path": "src/service.py", "old_string": old_a + "WRONG", "new_string": new_a}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "u2", "is_error": True, "content": "Error: old_string not found in src/service.py\n" + old_a}]},
        # Successful edit
        {"role": "assistant", "content": [{"type": "tool_use", "id": "u3", "name": "Edit", "input": {"file_path": "src/service.py", "old_string": old_a, "new_string": new_a}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "u3", "content": "Updated src/service.py"}]},
        # Read + Edit router
        {"role": "assistant", "content": [{"type": "tool_use", "id": "u4", "name": "Read", "input": {"file_path": "src/router.py"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "u4", "content": src_b}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "u5", "name": "Edit", "input": {"file_path": "src/router.py", "old_string": old_b, "new_string": new_b}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "u5", "content": "Updated src/router.py"}]},
        # Full-file Write + subsequent Edit
        {"role": "assistant", "content": [{"type": "tool_use", "id": "u6", "name": "Write", "input": {"file_path": "src/helper.py", "content": written_c}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "u6", "content": "Created src/helper.py"}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "u7", "name": "Edit", "input": {"file_path": "src/helper.py", "old_string": "HELPER_1 = 'value_1'", "new_string": "HELPER_1 = 'updated'"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "u7", "content": "Updated src/helper.py"}]},
        # Recent test run (kept intact)
        {"role": "assistant", "content": [{"type": "tool_use", "id": "u8", "name": "Bash", "input": {"command": "pytest -q"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "u8", "content": "12 passed in 0.4s"}]},
    ]

    compacted, stats = compact_transcript_edits(msgs, state_dir, keep_recent=2, min_block_bytes=1024)
    # Prefix stability proof using RescueState across transcript growth
    rs = RescueState(tmp / "epoch_state", threshold_pct=50.0, keep_recent=2, min_block_bytes=1024)
    out1, n1 = rs.maybe_rescue(json.dumps({"messages": msgs}).encode("utf-8"), 60.0)
    grown = msgs + [
        {"role": "assistant", "content": [{"type": "tool_use", "id": "u9", "name": "Bash", "input": {"command": "git status"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "u9", "content": "clean"}]},
    ]
    out2, n2 = rs.maybe_rescue(json.dumps({"messages": grown}).encode("utf-8"), 30.0)
    m1 = json.loads(out1)["messages"]
    m2 = json.loads(out2)["messages"]
    prefix_stable = (n1 == n2) and (json.dumps(m2[: len(m1)]) == json.dumps(m1))
    assert prefix_stable

    elided_files = list((state_dir / "elided").glob("*"))
    assert len(elided_files) >= stats["blocks_elided"]

    return {
        "bytes_before": stats["bytes_before"],
        "bytes_after": stats["bytes_after"],
        "tokens_before_est": estimate_tokens(stats["bytes_before"]),
        "tokens_after_est": estimate_tokens(stats["bytes_after"]),
        "reduction_pct": round(100.0 * (1.0 - stats["bytes_after"] / stats["bytes_before"]), 2),
        "tool_results_elided": stats["tool_results_elided"],
        "tool_uses_elided": stats["tool_uses_elided"],
        "prefix_stable_across_growth": prefix_stable,
        "verbatim_elided_files": len(elided_files),
    }


def run_eval() -> dict[str, Any]:
    src_dir = Path(lsp.__file__).parent
    tracked = (
        "lsp.py",
        "lsp_service.py",
        "lsp_edits.py",
        "edit_expansion.py",
        "post_edit_diagnostics.py",
        "edit_delta.py",
        "read_delta.py",
        "edit_transactions.py",
        "mcp_edits.py",
        "rescue.py",
        "checkpoint.py",
        "hook.py",
    )
    hashes = {name: hashlib.sha256((src_dir / name).read_bytes()).hexdigest() for name in tracked}
    old_state = os.environ.get("CTX_STATE_HOME")
    with tempfile.TemporaryDirectory(prefix="ctx-edit-diff-eval-") as td:
        tmp = Path(td)
        os.environ["CTX_STATE_HOME"] = str(tmp / "state")
        try:
            m1 = _measure_minimal_hunks_and_incremental_lsp(tmp)
            m2 = _measure_diagnostic_delta()
            m3 = _measure_read_edit_reread(tmp)
            m4 = _measure_epoch_compaction(tmp)
        finally:
            if old_state is None:
                os.environ.pop("CTX_STATE_HOME", None)
            else:
                os.environ["CTX_STATE_HOME"] = old_state
    unchanged = all(hashlib.sha256((src_dir / name).read_bytes()).hexdigest() == sha for name, sha in hashes.items())
    return {
        "schema": "ctx.edit-diff-plane-eval/v1",
        "scope": "deterministic local replay; no model calls, live agent turns, or provider billing",
        "agent_turns": None,
        "provider_cost": None,
        "source_sha256": hashes,
        "source_unchanged": unchanged,
        "measurements": {
            "m1_lsp_and_hunks": m1,
            "m2_diagnostic_delta": m2,
            "m3_read_diff_dedup": m3,
            "m4_epoch_edit_compaction": m4,
        },
        "passed": unchanged,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Optional JSON receipt output path")
    args = parser.parse_args()
    report = run_eval()
    rendered = json.dumps(report, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
