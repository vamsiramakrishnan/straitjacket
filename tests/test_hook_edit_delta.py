"""End-to-end acceptance tests for hook-wired edit deltas, 1-hop caller impact,
and post-edit diff-since-last-read deduplication across Claude Code, Codex, and
Antigravity hook dialects."""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

from ctx import hook, lsp
from ctx.store import Store
from ctx.workspace import resolve_workspace


def _run_hook(stage: str, payload: dict, flavor: str = "claude-code") -> dict:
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
    assert len(lines) == 1, out
    return json.loads(lines[0])


def _read_tr(path: Path, text: str, *, start: int = 1, total: int | None = None) -> dict:
    lines = text.splitlines()
    return {
        "type": "text",
        "file": {
            "filePath": str(path),
            "content": text,
            "numLines": max(1, len(lines)),
            "startLine": start,
            "totalLines": total if total is not None else max(1, len(lines)),
        },
    }


@pytest.fixture
def ws(tmp_path, state_home, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    monkeypatch.setenv("CTX_LSP", "off")
    monkeypatch.delenv("CTX_POST_EDIT_DIAGNOSTICS", raising=False)
    monkeypatch.delenv("CTX_READ_DIFF_DEDUP", raising=False)
    return root


def test_clean_native_edit_emits_zero_bytes_and_no_output_override(ws):
    target = ws / "app.py"
    target.write_text("def greet(name: str) -> str:\n    return f'hi {name}'\n", encoding="utf-8")

    pre = _run_hook(
        "pre",
        {
            "tool_name": "Edit",
            "cwd": str(ws),
            "session_id": "s-clean",
            "tool_input": {"file_path": str(target), "old_string": "hi", "new_string": "hello"},
        },
    )
    assert pre == {} or pre.get("hookSpecificOutput", {}).get("permissionDecision") != "deny"

    target.write_text("def greet(name: str) -> str:\n    return f'hello {name}'\n", encoding="utf-8")
    post = _run_hook(
        "post",
        {
            "tool_name": "Edit",
            "cwd": str(ws),
            "session_id": "s-clean",
            "tool_input": {"file_path": str(target), "old_string": "hi", "new_string": "hello"},
            "tool_response": {"filePath": str(target), "oldString": "hi", "newString": "hello"},
        },
    )
    assert post == {}
    assert "updatedToolOutput" not in post.get("hookSpecificOutput", {})


def test_broken_native_edit_injects_syntax_delta_and_fix_reports_resolved(ws):
    target = ws / "calc.py"
    target.write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")

    # Edit 1: introduces a syntax error
    _run_hook(
        "pre",
        {
            "tool_name": "Edit",
            "cwd": str(ws),
            "session_id": "s-err",
            "tool_input": {"file_path": str(target)},
        },
    )
    target.write_text("def add(a: int, b: int) -> int:\n    return a +\n", encoding="utf-8")
    post_bad = _run_hook(
        "post",
        {
            "tool_name": "Edit",
            "cwd": str(ws),
            "session_id": "s-err",
            "tool_input": {"file_path": str(target)},
            "tool_response": {"filePath": str(target)},
        },
    )
    hso = post_bad.get("hookSpecificOutput", {})
    assert "updatedToolOutput" not in hso
    ctx_note = hso.get("additionalContext", "")
    assert "calc.py" in ctx_note
    assert "+1" in ctx_note or "syntax" in ctx_note.lower()

    # Edit 2: fixes the syntax error -> reports resolved
    _run_hook(
        "pre",
        {
            "tool_name": "Edit",
            "cwd": str(ws),
            "session_id": "s-err",
            "tool_input": {"file_path": str(target)},
        },
    )
    target.write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    post_fix = _run_hook(
        "post",
        {
            "tool_name": "Edit",
            "cwd": str(ws),
            "session_id": "s-err",
            "tool_input": {"file_path": str(target)},
            "tool_response": {"filePath": str(target)},
        },
    )
    ctx_fixed = post_fix.get("hookSpecificOutput", {}).get("additionalContext", "")
    assert "calc.py" in ctx_fixed
    assert "-1" in ctx_fixed or "fixed" in ctx_fixed.lower()


def test_warm_lsp_native_edit_reports_diagnostic_delta_and_1hop_broken_caller(
    ws, monkeypatch, tmp_path
):
    fake = Path(__file__).with_name("fake_lsp_server.py")
    monkeypatch.delenv("CTX_LSP", raising=False)
    monkeypatch.delenv("CTX_LSP_REUSE", raising=False)
    monkeypatch.setenv("CTX_LSP_SERVERS", json.dumps({"python": [[sys.executable, str(fake)]]}))
    monkeypatch.setenv("CTX_LSP_SETTLE_S", "0")
    monkeypatch.setenv("CTX_LSP_IDLE_S", "2")
    monkeypatch.setenv("CTX_TEST_LSP_BREAK_CALLERS", "1")

    mod = ws / "mod.py"
    caller = ws / "other.py"
    mod.write_text("def hello(x: int) -> int:\n    return x\n", encoding="utf-8")
    caller.write_text("from mod import hello\nprint(hello(1))\n", encoding="utf-8")

    # Warm the broker via a normal lookup first (so warm_only=True hits live warm broker).
    warm = lsp.semantic_request(ws, "mod.py", "diagnostics", timeout=3)
    assert warm is not None and warm["answer"]["fresh"] is True

    # PreToolUse captures baseline (signature: def hello(x: int) -> int)
    _run_hook(
        "pre",
        {
            "tool_name": "Edit",
            "cwd": str(ws),
            "session_id": "s-lsp",
            "tool_input": {"file_path": str(mod)},
        },
    )

    # Signature change + caller breaks (fake server marks caller BROKEN when CTX_TEST_LSP_BREAK_CALLERS=1)
    mod.write_text("def hello(x: int, y: int) -> int:\n    return x + y\n", encoding="utf-8")
    caller.write_text("from mod import hello\nBROKEN = hello(1)\n", encoding="utf-8")

    post = _run_hook(
        "post",
        {
            "tool_name": "Edit",
            "cwd": str(ws),
            "session_id": "s-lsp",
            "tool_input": {"file_path": str(mod)},
            "tool_response": {"filePath": str(mod)},
        },
    )
    note = post.get("hookSpecificOutput", {}).get("additionalContext", "")
    assert "other.py" in note
    assert "BROKEN" in note


def test_codex_apply_patch_emits_diagnostic_delta_in_additional_context(ws):
    target = ws / "worker.py"
    target.write_text("def run():\n    return 1\n", encoding="utf-8")
    patch = (
        "*** Begin Patch\n"
        "*** Update File: worker.py\n"
        "@@\n"
        "-    return 1\n"
        "+    return (\n"
        "*** End Patch\n"
    )
    _run_hook(
        "pre",
        {
            "tool_name": "apply_patch",
            "cwd": str(ws),
            "session_id": "s-codex",
            "tool_input": {"patch": patch},
        },
        flavor="codex",
    )
    target.write_text("def run():\n    return (\n", encoding="utf-8")
    post = _run_hook(
        "post",
        {
            "tool_name": "apply_patch",
            "cwd": str(ws),
            "session_id": "s-codex",
            "tool_input": {"patch": patch},
            "tool_response": "Success. Updated worker.py",
        },
        flavor="codex",
    )
    assert "decision" not in post
    note = post.get("hookSpecificOutput", {}).get("additionalContext", "")
    assert "worker.py" in note
    assert "syntax" in note.lower() or "+1" in note


def test_antigravity_post_edit_keeps_empty_contract_while_updating_ledger(ws):
    target = ws / "agy.py"
    target.write_text("def broken(:\n", encoding="utf-8")
    post = _run_hook(
        "post",
        {
            "tool_name": "replace_file_content",
            "cwd": str(ws),
            "session_id": "s-agy",
            "tool_input": {"TargetFile": str(target)},
            "tool_response": "ok",
        },
        flavor="antigravity",
    )
    assert post == {}


def test_read_edit_reread_returns_diff_since_last_read_with_lossless_blob(ws):
    target = ws / "module.py"
    lines = [f"def fn_{i}(x: int) -> int:\n    return x + {i}\n" for i in range(60)]
    before_text = "".join(lines)
    target.write_text(before_text, encoding="utf-8")

    # 1. First Read: passes through verbatim and records in SessionReadLedger.
    out1 = _run_hook(
        "post",
        {
            "tool_name": "Read",
            "cwd": str(ws),
            "session_id": "s-diff",
            "tool_input": {"file_path": str(target)},
            "tool_response": _read_tr(target, before_text),
        },
    )
    assert "updatedToolOutput" not in out1.get("hookSpecificOutput", {})

    # 2. Native Edit modifies 1 line in the middle.
    _run_hook(
        "pre",
        {
            "tool_name": "Edit",
            "cwd": str(ws),
            "session_id": "s-diff",
            "tool_input": {"file_path": str(target)},
        },
    )
    after_lines = list(lines)
    after_lines[30] = "def fn_30(x: int) -> int:\n    return x + 3000\n"
    after_text = "".join(after_lines)
    target.write_text(after_text, encoding="utf-8")
    _run_hook(
        "post",
        {
            "tool_name": "Edit",
            "cwd": str(ws),
            "session_id": "s-diff",
            "tool_input": {"file_path": str(target)},
            "tool_response": {"filePath": str(target)},
        },
    )

    # 3. Re-Read of the same file returns compact diff-since-last-read shaped as Claude Read.
    out2 = _run_hook(
        "post",
        {
            "tool_name": "Read",
            "cwd": str(ws),
            "session_id": "s-diff",
            "tool_input": {"file_path": str(target)},
            "tool_response": _read_tr(target, after_text),
        },
    )
    uto = out2["hookSpecificOutput"]["updatedToolOutput"]
    assert uto["type"] == "text"
    rendered = uto["file"]["content"]
    assert "[ctx read-delta repo:module.py " in rendered
    assert "diff since last read" in rendered
    assert "+    return x + 3000" in rendered
    assert "ctx get blob:" in rendered
    assert len(rendered.encode("utf-8")) < len(after_text.encode("utf-8")) * 0.3

    # Verify the cited blob handle recovers the exact full post-edit bytes losslessly.
    blob_token = [tok for tok in rendered.split() if tok.startswith("blob:")][0]
    wobj = resolve_workspace(str(ws))
    store = Store(wobj.workspace_id, workspace_root=wobj.root)
    try:
        full_id = store.resolve_id(blob_token.removeprefix("blob:"), kinds=("blob",))
        assert store.get_blob(full_id).decode("utf-8") == after_text
    finally:
        store.close()


def test_duplicate_large_read_returns_unchanged_pointer_and_different_session_reads_raw(ws):
    target = ws / "big.py"
    text = "".join(f"VALUE_{i} = {i} * 2  # constant line padding\n" for i in range(90))
    target.write_text(text, encoding="utf-8")

    # First read in session s1 -> raw pass-through
    out1 = _run_hook(
        "post",
        {
            "tool_name": "Read",
            "cwd": str(ws),
            "session_id": "s1",
            "tool_input": {"file_path": str(target)},
            "tool_response": _read_tr(target, text),
        },
    )
    assert "updatedToolOutput" not in out1.get("hookSpecificOutput", {})

    # Duplicate read in s1 -> compact unchanged pointer
    out2 = _run_hook(
        "post",
        {
            "tool_name": "Read",
            "cwd": str(ws),
            "session_id": "s1",
            "tool_input": {"file_path": str(target)},
            "tool_response": _read_tr(target, text),
        },
    )
    rendered = out2["hookSpecificOutput"]["updatedToolOutput"]["file"]["content"]
    assert "unchanged since last read" in rendered
    assert "ctx get blob:" in rendered

    # First read in a DIFFERENT session s2 -> raw pass-through
    out3 = _run_hook(
        "post",
        {
            "tool_name": "Read",
            "cwd": str(ws),
            "session_id": "s2",
            "tool_input": {"file_path": str(target)},
            "tool_response": _read_tr(target, text),
        },
    )
    assert "updatedToolOutput" not in out3.get("hookSpecificOutput", {})


def test_secret_path_never_captured_in_edit_baseline_or_read_ledger(ws):
    secret = ws / ".env"
    secret.write_text("API_KEY=supersecretvalue1234567890\n" * 100, encoding="utf-8")
    _run_hook(
        "pre",
        {
            "tool_name": "Edit",
            "cwd": str(ws),
            "session_id": "s-sec",
            "tool_input": {"file_path": str(secret)},
        },
    )
    _run_hook(
        "post",
        {
            "tool_name": "Edit",
            "cwd": str(ws),
            "session_id": "s-sec",
            "tool_input": {"file_path": str(secret)},
            "tool_response": {"filePath": str(secret)},
        },
    )
    baselines_dir = ws / ".ctx-session-reads" / "edit-baselines"
    if baselines_dir.exists():
        for f in baselines_dir.rglob("*"):
            if f.is_file():
                assert "supersecretvalue" not in f.read_text(encoding="utf-8", errors="ignore")


def test_policy_and_env_disable_knobs_turn_off_both_features(ws, monkeypatch):
    (ws / "ctx.toml").write_text(
        "version = 1\n[guard]\npost_edit_diagnostics = false\nread_diff_dedup = false\n",
        encoding="utf-8",
    )
    target = ws / "off.py"
    text = "".join(f"x_{i} = {i}  # padding text for size\n" for i in range(90))
    target.write_text(text, encoding="utf-8")

    # Broken edit stays silent when post_edit_diagnostics = false
    target.write_text("def broken(:\n", encoding="utf-8")
    post_edit = _run_hook(
        "post",
        {
            "tool_name": "Edit",
            "cwd": str(ws),
            "session_id": "s-off",
            "tool_input": {"file_path": str(target)},
            "tool_response": {"filePath": str(target)},
        },
    )
    assert post_edit == {}

    # Repeated read stays raw when read_diff_dedup = false
    target.write_text(text, encoding="utf-8")
    for _ in range(2):
        out = _run_hook(
            "post",
            {
                "tool_name": "Read",
                "cwd": str(ws),
                "session_id": "s-off",
                "tool_input": {"file_path": str(target)},
                "tool_response": _read_tr(target, text),
            },
        )
        assert "updatedToolOutput" not in out.get("hookSpecificOutput", {})


def test_over_budget_paginated_read_after_edit_never_withholds_unseen_page2(ws):
    """Regression (interrogate #1): over-budget Read 1..240 cut by _fit_read_window
    must NEVER record unseen lines 95..240 as seen, even after an edit."""
    (ws / "ctx.toml").write_text(
        "version = 1\n"
        "[budgets]\n"
        "max_inline_bytes = 2000\n"
        "max_inline_lines = 240\n"
        "max_tool_output_bytes = 5000\n",
        encoding="utf-8",
    )
    target = ws / "big.py"
    lines = [f"line_{i:03d} = '" + "x" * 35 + "'" for i in range(1, 241)]
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _slice_tr(st: int, n: int) -> dict:
        cur = target.read_text(encoding="utf-8").splitlines()
        return _read_tr(target, "\n".join(cur[st - 1 : st - 1 + n]) + "\n", start=st, total=len(cur))

    # 1. Over-budget Read 1..240 -> cut to 1..k (k < 240)
    out1 = _run_hook(
        "post",
        {
            "tool_name": "Read",
            "cwd": str(ws),
            "session_id": "pag-edit",
            "tool_input": {"file_path": str(target), "offset": 1, "limit": 240},
            "tool_response": _slice_tr(1, 240),
        },
    )
    k1 = out1["hookSpecificOutput"]["updatedToolOutput"]["file"]["numLines"]
    assert k1 < 200

    # 2. Edit line 5
    _run_hook(
        "pre",
        {"tool_name": "Edit", "cwd": str(ws), "session_id": "pag-edit", "tool_input": {"file_path": str(target)}},
    )
    lines[4] = "line_005 = '" + "Y" * 35 + "'"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _run_hook(
        "post",
        {
            "tool_name": "Edit",
            "cwd": str(ws),
            "session_id": "pag-edit",
            "tool_input": {"file_path": str(target)},
            "tool_response": {"filePath": str(target)},
        },
    )

    # 3. Re-read 1..240 (still over budget, lines k1+1..240 were NEVER seen)
    out3 = _run_hook(
        "post",
        {
            "tool_name": "Read",
            "cwd": str(ws),
            "session_id": "pag-edit",
            "tool_input": {"file_path": str(target), "offset": 1, "limit": 240},
            "tool_response": _slice_tr(1, 240),
        },
    )
    k3 = out3["hookSpecificOutput"]["updatedToolOutput"]["file"]["numLines"]
    assert k3 < 200

    # 4. Reading unseen page 2 (k3+1 .. k3+60) must NOT be withheld as unchanged!
    out4 = _run_hook(
        "post",
        {
            "tool_name": "Read",
            "cwd": str(ws),
            "session_id": "pag-edit",
            "tool_input": {"file_path": str(target), "offset": k3 + 1, "limit": 60},
            "tool_response": _slice_tr(k3 + 1, 60),
        },
    )
    uto4 = out4.get("hookSpecificOutput", {}).get("updatedToolOutput")
    if uto4 is not None:
        assert "unchanged since last read" not in uto4["file"]["content"]


def test_read_diff_dedup_still_works_when_post_edit_diagnostics_is_false(ws):
    """Regression (interrogate #8): disabling post_edit_diagnostics must not
    silently break read_diff_dedup."""
    (ws / "ctx.toml").write_text(
        "version = 1\n[guard]\npost_edit_diagnostics = false\nread_diff_dedup = true\n",
        encoding="utf-8",
    )
    target = ws / "decoupled.py"
    chunks = [f"def fn_{i}(x: int) -> int:\n    return x + {i}\n" for i in range(60)]
    before_text = "".join(chunks)
    target.write_text(before_text, encoding="utf-8")

    # 1. Read
    _run_hook(
        "post",
        {
            "tool_name": "Read",
            "cwd": str(ws),
            "session_id": "s-decoupled",
            "tool_input": {"file_path": str(target)},
            "tool_response": _read_tr(target, before_text),
        },
    )

    # 2. Edit (even with a syntax break, post_edit_diagnostics=false keeps edit output silent)
    _run_hook(
        "pre",
        {"tool_name": "Edit", "cwd": str(ws), "session_id": "s-decoupled", "tool_input": {"file_path": str(target)}},
    )
    after_chunks = list(chunks)
    after_chunks[25] = "def fn_25(x: int) -> int:\n    return x + 2500\n"
    after_text = "".join(after_chunks)
    target.write_text(after_text, encoding="utf-8")
    post_edit = _run_hook(
        "post",
        {
            "tool_name": "Edit",
            "cwd": str(ws),
            "session_id": "s-decoupled",
            "tool_input": {"file_path": str(target)},
            "tool_response": {"filePath": str(target)},
        },
    )
    assert post_edit == {}

    # 3. Re-read STILL returns diff-since-last-read!
    out2 = _run_hook(
        "post",
        {
            "tool_name": "Read",
            "cwd": str(ws),
            "session_id": "s-decoupled",
            "tool_input": {"file_path": str(target)},
            "tool_response": _read_tr(target, after_text),
        },
    )
    rendered = out2["hookSpecificOutput"]["updatedToolOutput"]["file"]["content"]
    assert "diff since last read" in rendered
    assert "+    return x + 2500" in rendered


def test_budget_rejected_read_delta_does_not_mark_unseen_lines_as_read(ws):
    """Regression (Codex #1): when a read-delta passes maybe_diff_read savings
    thresholds but is rejected by the hook's output budget, falling back to
    _fit_read_window must record ONLY the delivered prefix so unseen lines
    outside that prefix are never later withheld as 'unchanged since last read'."""
    target = ws / "scattered.py"
    lines = [f"item_{i:03d} = '" + ("a" * 32) + f"_{i:03d}'" for i in range(1, 301)]
    before_text = "\n".join(lines) + "\n"
    target.write_text(before_text, encoding="utf-8")

    # 1. Start with generous budget so the entire 300-line file is seen.
    (ws / "ctx.toml").write_text(
        "version = 1\n"
        "[budgets]\n"
        "max_inline_bytes = 64000\n"
        "max_inline_lines = 400\n"
        "max_tool_output_bytes = 64000\n",
        encoding="utf-8",
    )
    out1 = _run_hook(
        "post",
        {
            "tool_name": "Read",
            "cwd": str(ws),
            "session_id": "s-budget-reject",
            "tool_input": {"file_path": str(target), "offset": 1, "limit": 300},
            "tool_response": _read_tr(target, before_text, start=1, total=300),
        },
    )
    assert "updatedToolOutput" not in out1.get("hookSpecificOutput", {})

    # 2. Make 10 scattered edits across the file (diff ~3.5 KB << 14 KB raw,
    #    so maybe_diff_read produces a diff hit, yet > 1,200 byte tight budget!).
    _run_hook(
        "pre",
        {
            "tool_name": "Edit",
            "cwd": str(ws),
            "session_id": "s-budget-reject",
            "tool_input": {"file_path": str(target)},
        },
    )
    after_lines = list(lines)
    for idx in range(15, 300, 30):
        after_lines[idx] = f"item_{idx + 1:03d} = '" + ("B" * 32) + f"_{idx + 1:03d}'"
    after_text = "\n".join(after_lines) + "\n"
    target.write_text(after_text, encoding="utf-8")
    _run_hook(
        "post",
        {
            "tool_name": "Edit",
            "cwd": str(ws),
            "session_id": "s-budget-reject",
            "tool_input": {"file_path": str(target)},
            "tool_response": {"filePath": str(target)},
        },
    )

    # 3. Tighten output budget so the rendered diff exceeds `budget` and falls
    #    back to `_fit_read_window` delivering only a short prefix 1..K.
    (ws / "ctx.toml").write_text(
        "version = 1\n"
        "[budgets]\n"
        "max_inline_bytes = 1200\n"
        "max_inline_lines = 300\n"
        "max_tool_output_bytes = 1200\n",
        encoding="utf-8",
    )
    out2 = _run_hook(
        "post",
        {
            "tool_name": "Read",
            "cwd": str(ws),
            "session_id": "s-budget-reject",
            "tool_input": {"file_path": str(target), "offset": 1, "limit": 300},
            "tool_response": _read_tr(target, after_text, start=1, total=300),
        },
    )
    uto2 = out2["hookSpecificOutput"]["updatedToolOutput"]
    assert "diff since last read" not in uto2["file"]["content"]
    delivered_prefix = uto2["file"]["numLines"]
    assert 1 <= delivered_prefix < 100

    # 4. Now read unseen edited lines AFTER the delivered prefix (e.g. lines 200..280)
    #    with enough budget to see them — they MUST NOT be withheld as unchanged!
    (ws / "ctx.toml").write_text(
        "version = 1\n"
        "[budgets]\n"
        "max_inline_bytes = 64000\n"
        "max_inline_lines = 400\n"
        "max_tool_output_bytes = 64000\n",
        encoding="utf-8",
    )
    tail_slice = "\n".join(after_lines[199:280]) + "\n"
    out3 = _run_hook(
        "post",
        {
            "tool_name": "Read",
            "cwd": str(ws),
            "session_id": "s-budget-reject",
            "tool_input": {"file_path": str(target), "offset": 200, "limit": 81},
            "tool_response": _read_tr(target, tail_slice, start=200, total=300),
        },
    )
    uto3 = out3.get("hookSpecificOutput", {}).get("updatedToolOutput")
    if uto3 is not None:
        assert "unchanged since last read" not in uto3["file"]["content"]
        assert "B" * 32 in uto3["file"]["content"]


