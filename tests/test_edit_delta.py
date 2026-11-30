"""Tests for line-shift-aware diagnostic deltas, edit_delta, transaction & MCP wiring."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from conftest import make_store, make_ws
from ctx import anchors, lsp
from ctx.edit_delta import (
    MAX_BASELINES,
    capture_pre_edit,
    consume_post_edit,
    diff_public_signatures,
    extract_public_symbols,
)
from ctx.edit_transactions import (
    REQUEST_SCHEMA,
    apply_edit_plan,
    create_edit_plan,
    replace_span,
)
from ctx.edit_verification import Check, validate_verification, verify_edit
from ctx.mcp_edits import dispatch as mcp_dispatch
from ctx.post_edit_diagnostics import (
    Diagnostic,
    DiagnosticBaseline,
    DiagnosticSnapshot,
    capture_baseline,
    compute_diagnostic_delta,
    compute_line_map,
    format_diagnostic_delta,
    load_receipt,
    verify_post_edit,
)
from ctx.read_delta import SessionReadLedger


# ------------------------------------------------------------------ DiagnosticDelta
def test_line_shift_suppresses_preexisting_diagnostics_on_insertion_and_deletion():
    before = "\n".join([f"x_{i} = {i}" for i in range(1, 21)]) + "\n"
    inserted = "# header 1\n# header 2\n# header 3\n" + before
    deleted = "\n".join(before.splitlines()[4:]) + "\n"

    # Pre-existing error at old line 12 shifts to 15 on insertion, 8 on deletion.
    pre_diag = Diagnostic(
        message="incompatible type int vs str",
        severity="error",
        line=12,
        column=1,
        code="E001",
    )
    baseline = DiagnosticBaseline(
        path="mod.py",
        document_digest="abc",
        diagnostics=(pre_diag,),
        baseline_available=True,
        before_text_lines=tuple(before.splitlines()),
    )

    after_ins = DiagnosticSnapshot(
        source="lsp:pyright",
        diagnostics=(
            Diagnostic(
                message="incompatible type int vs str",
                severity="error",
                line=15,
                column=1,
                code="E001",
            ),
        ),
    )
    delta_ins = compute_diagnostic_delta(
        after_ins, baseline, before_text=before, after_text=inserted
    )
    assert delta_ins.baseline_available is True
    assert delta_ins.introduced == ()
    assert delta_ins.resolved == ()
    assert len(delta_ins.pre_existing) == 1
    assert delta_ins.pre_existing[0].line == 15
    assert delta_ins.is_clean is True
    assert format_diagnostic_delta(delta_ins) == ""

    after_del = DiagnosticSnapshot(
        source="lsp:pyright",
        diagnostics=(
            Diagnostic(
                message="incompatible type int vs str",
                severity="error",
                line=8,
                column=1,
                code="E001",
            ),
        ),
    )
    delta_del = compute_diagnostic_delta(
        after_del, baseline, before_text=before, after_text=deleted
    )
    assert delta_del.introduced == ()
    assert delta_del.resolved == ()
    assert len(delta_del.pre_existing) == 1
    assert format_diagnostic_delta(delta_del) == ""


def test_diagnostic_delta_classifies_introduced_resolved_and_duplicates():
    before = "a = 1\nb = bad()\nc = 3\n"
    after = "# comment\na = 1\nb = bad()\nc = broken()\n"

    dup = Diagnostic("bad call", severity="error", line=2, code="E2")
    gone = Diagnostic("old issue", severity="warning", line=3, code="W1")
    baseline = DiagnosticBaseline(
        path="m.py",
        document_digest="before",
        diagnostics=(dup, dup, gone),
        baseline_available=True,
    )
    after_snap = DiagnosticSnapshot(
        source="lsp:fake",
        diagnostics=(
            Diagnostic("bad call", severity="error", line=3, code="E2"),
            Diagnostic("unknown symbol broken", severity="error", line=4, code="E9"),
        ),
    )
    delta = compute_diagnostic_delta(
        after_snap, baseline, before_text=before, after_text=after
    )
    assert len(delta.pre_existing) == 1
    assert len(delta.resolved) == 2  # one copy of dup + gone
    assert len(delta.introduced) == 1
    assert delta.introduced[0].code == "E9"

    rendered = format_diagnostic_delta(delta)
    assert "+1 introduced" in rendered
    assert "-2 resolved" in rendered
    assert "1 pre-existing suppressed" in rendered
    assert "unknown symbol broken" in rendered


def test_diagnostic_delta_without_baseline_discloses_honestly():
    baseline = DiagnosticBaseline(
        path="m.py",
        document_digest="before",
        diagnostics=(),
        baseline_available=False,
    )
    after_snap = DiagnosticSnapshot(
        source="lsp:fake",
        diagnostics=(
            Diagnostic("unused import", severity="warning", line=1, code="W1"),
            Diagnostic("type mismatch", severity="error", line=5, code="E5"),
        ),
    )
    delta = compute_diagnostic_delta(after_snap, baseline)
    assert delta.baseline_available is False
    assert delta.introduced == ()
    assert delta.resolved == ()
    assert len(delta.reported) == 1
    assert delta.reported[0].code == "E5"
    doc = delta.to_dict()
    assert doc["baselineAvailable"] is False
    assert doc["introducedCount"] == 0
    assert doc["reportedCount"] == 1
    text = format_diagnostic_delta(delta)
    assert "[no baseline]" in text
    assert "type mismatch" in text

    # Warnings-only with no baseline stay silent.
    warn_only = DiagnosticSnapshot(
        source="lsp:fake",
        diagnostics=(Diagnostic("unused import", severity="warning", line=1),),
    )
    warn_delta = compute_diagnostic_delta(warn_only, baseline)
    assert warn_delta.reported == ()
    assert format_diagnostic_delta(warn_delta) == ""


def test_format_diagnostic_delta_respects_max_bytes_with_declared_omission():
    baseline = DiagnosticBaseline(
        path="m.py", document_digest="a", diagnostics=(), baseline_available=True
    )
    after = DiagnosticSnapshot(
        source="lsp:fake",
        diagnostics=tuple(
            Diagnostic(f"problem number {i} with detailed context", line=i + 1, code=f"E{i}")
            for i in range(15)
        ),
    )
    delta = compute_diagnostic_delta(after, baseline)
    budget = 260
    rendered = format_diagnostic_delta(delta, max_items=10, max_bytes=budget)
    assert len(rendered.encode("utf-8")) <= budget
    assert "omitted" in rendered


def test_compute_line_map_is_exact_on_large_files():
    # Regression guard: SequenceMatcher autojunk=True breaks on >200 repeated lines.
    before = ["pass"] * 250 + ["TARGET_LINE"]
    after = ["# top"] * 3 + before
    lmap = compute_line_map(before, after)
    assert lmap[251] == 254


def test_verify_post_edit_backward_compat_receipt_id(state_home, workspace_dir):
    target = workspace_dir / "mod.py"
    target.write_text("x = 1\n", encoding="utf-8")
    b1 = capture_baseline(workspace_dir, target)
    b2 = capture_baseline(workspace_dir, target, before_text="x = 1\n")
    target.write_text("x = 2\n", encoding="utf-8")
    r1 = verify_post_edit(workspace_dir, target, b1)
    r2 = verify_post_edit(workspace_dir, target, b2)
    assert r1 == r2
    assert load_receipt(workspace_dir, r1["receiptId"]) == r1


# --------------------------------------------------------- symbol signature diff
def test_python_public_signature_diffing_ignores_bodies_and_privates():
    v1 = (
        "def _private(a: int) -> int:\n"
        "    return a\n\n"
        "def public_fn(\n"
        "    x: int,\n"
        "    y: str = 'a',\n"
        ") -> int:\n"
        "    return x + 1\n\n"
        "class Service:\n"
        "    def run(self, item: str) -> bool:\n"
        "        return bool(item)\n"
    )
    # Body + private signature edit only -> no public signature changes.
    v2 = (
        "def _private(a: int, extra: str) -> int:\n"
        "    return a + len(extra)\n\n"
        "def public_fn(\n"
        "    x: int,\n"
        "    y: str = 'a',\n"
        ") -> int:\n"
        "    return x + 2\n\n"
        "class Service:\n"
        "    def run(self, item: str) -> bool:\n"
        "        return len(item) > 0\n"
    )
    assert diff_public_signatures(
        extract_public_symbols(v1, "svc.py"),
        extract_public_symbols(v2, "svc.py"),
    ) == []

    # Multiline public signature edit -> detected with exact coordinates.
    v3 = v1.replace("y: str = 'a',", "y: int,")
    changes = diff_public_signatures(
        extract_public_symbols(v1, "svc.py"),
        extract_public_symbols(v3, "svc.py"),
    )
    assert len(changes) == 1
    assert changes[0]["id"] == "public_fn"
    assert changes[0]["change"] == "signature_changed"
    assert changes[0]["afterPos"] == [4, 5]


def test_python_dunder_all_export_removal_keeps_after_position():
    v1 = '__all__ = ["keep", "drop"]\n\ndef keep():\n    return 1\n\ndef drop():\n    return 2\n'
    v2 = '__all__ = ["keep"]\n\ndef keep():\n    return 1\n\ndef drop():\n    return 2\n'
    changes = diff_public_signatures(
        extract_public_symbols(v1, "api.py"),
        extract_public_symbols(v2, "api.py"),
    )
    assert len(changes) == 1
    assert changes[0]["id"] == "drop"
    assert changes[0]["change"] == "removed"
    assert changes[0]["afterPos"] == [6, 5]


@pytest.mark.parametrize(
    "rel,before,after,expected_id",
    [
        (
            "api.ts",
            "function helper(x: number) { return x; }\nexport function greet(name: string): string { return name; }\n",
            "function helper(x: number, y: number) { return x + y; }\nexport function greet(name: string, loud: boolean): string { return name; }\n",
            "greet",
        ),
        (
            "api.go",
            "package api\nfunc helper(x int) int { return x }\nfunc Compute(x int) int { return x }\n",
            "package api\nfunc helper(x int, y int) int { return x }\nfunc Compute(x int, y int) int { return x + y }\n",
            "Compute",
        ),
        (
            "lib.rs",
            "fn helper(x: i32) -> i32 { x }\npub fn process(x: i32) -> i32 { x }\n",
            "fn helper(x: i32, y: i32) -> i32 { x }\npub fn process(x: i32, y: i32) -> i32 { x + y }\n",
            "process",
        ),
    ],
)
def test_non_python_signature_diff_works_in_minimal_ast_mode(
    monkeypatch, rel, before, after, expected_id
):
    monkeypatch.setenv("CTX_CODE_ENGINE", "ast")
    changes = diff_public_signatures(
        extract_public_symbols(before, rel),
        extract_public_symbols(after, rel),
    )
    assert [c["id"] for c in changes] == [expected_id]
    assert changes[0]["afterPos"] is not None


# --------------------------------------------------------- capture / consume
def test_clean_edit_emits_zero_bytes_additional_context(state_home, workspace_dir):
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    target = workspace_dir / "app.py"
    target.write_text("def alpha():\n    return 1\n", encoding="utf-8")

    baseline = capture_pre_edit(ws.root, "app.py", session_id="s1", store=store, ws=ws)
    assert baseline is not None
    assert baseline.exists is True

    target.write_text("def alpha():\n    return 2\n", encoding="utf-8")
    result = consume_post_edit(ws.root, "app.py", session_id="s1", store=store, ws=ws)
    assert result is not None
    assert result.changed is True
    assert result.additional_context is None
    assert result.diagnostic_delta.is_clean is True
    assert result.diff_summary == {"linesAdded": 1, "linesRemoved": 1, "hunks": 1}


def test_builtin_syntax_error_introduced_and_resolved_without_lsp(
    state_home, workspace_dir, monkeypatch
):
    monkeypatch.setenv("CTX_LSP", "off")
    ws = make_ws(workspace_dir)
    target = workspace_dir / "calc.py"
    target.write_text("x = 1\n", encoding="utf-8")

    capture_pre_edit(ws.root, "calc.py", session_id="s-syn", ws=ws)
    target.write_text("def broken(:\n", encoding="utf-8")
    bad = consume_post_edit(ws.root, "calc.py", session_id="s-syn", ws=ws)
    assert bad is not None
    assert bad.additional_context is not None
    assert "+1 introduced" in bad.additional_context
    assert "syntax-error" in bad.additional_context
    assert str(workspace_dir) not in bad.additional_context
    assert "\x1b" not in bad.additional_context

    # Deterministic on identical inputs.
    baseline_fix = capture_pre_edit(ws.root, "calc.py", session_id="s-syn", ws=ws)
    target.write_text("x = 2\n", encoding="utf-8")
    fixed_a = consume_post_edit(
        ws.root, "calc.py", session_id="s-syn", ws=ws, baseline=baseline_fix
    )
    fixed_b = consume_post_edit(
        ws.root, "calc.py", session_id="s-syn", ws=ws, baseline=baseline_fix
    )
    assert fixed_a is not None and fixed_b is not None
    assert fixed_a.additional_context == fixed_b.additional_context
    assert fixed_a.additional_context is not None
    assert "-1 resolved" in fixed_a.additional_context


def test_warm_lsp_shift_suppression_and_cold_background_warming(
    state_home, workspace_dir, monkeypatch
):
    ws = make_ws(workspace_dir)
    target = workspace_dir / "typed.py"
    before = "def keep():\n    return 1\n\nx: int = 'bad'\n"
    after = "# line 1\n# line 2\ndef keep():\n    return 2\n\nx: int = 'bad'\n"
    target.write_text(before, encoding="utf-8")

    calls: list[tuple[str, dict]] = []

    def fake_cached(root, rel, *, timeout=0.25):
        calls.append(("cached", {"rel": rel, "timeout": timeout}))
        return DiagnosticSnapshot(
            source="lsp:pyright",
            document_digest=hashlib.sha256(before.encode()).hexdigest(),
            diagnostics=(
                Diagnostic(
                    message="Type 'str' is not assignable to 'int'",
                    severity="error",
                    line=4,
                    column=10,
                    code="reportAssignmentType",
                ),
            ),
        )

    def fake_sr(root, rel, operation, **kwargs):
        calls.append((operation, kwargs))
        if operation == "diagnostics":
            return {
                "server": "pyright",
                "answer": {
                    "fresh": True,
                    "digest": hashlib.sha256(after.encode()).hexdigest(),
                    "items": [
                        {
                            "severity": 1,
                            "range": {"start": {"line": 5, "character": 9}},
                            "code": "reportAssignmentType",
                            "message": "Type 'str' is not assignable to 'int'",
                        }
                    ],
                },
            }
        raise AssertionError(f"unexpected operation: {operation}")

    monkeypatch.setattr(lsp, "cached_diagnostic_snapshot", fake_cached, raising=False)
    monkeypatch.setattr(lsp, "semantic_request", fake_sr)
    monkeypatch.delenv("CTX_LSP", raising=False)

    capture_pre_edit(ws.root, "typed.py", session_id="s-warm", ws=ws)
    target.write_text(after, encoding="utf-8")
    res = consume_post_edit(ws.root, "typed.py", session_id="s-warm", ws=ws)
    assert res is not None
    # Shifted pre-existing error is suppressed -> clean edit = 0 bytes!
    assert res.additional_context is None
    assert len(res.diagnostic_delta.pre_existing) == 1
    assert res.diagnostic_delta.introduced == ()
    # Body-only edit never queried caller_diagnostics.
    assert [op for op, _ in calls] == ["cached", "diagnostics"]
    assert calls[1][1]["warm_only"] is True
    assert calls[1][1]["warm_background"] is True

    # Cold LSP: returns None without blocking, still passes warm_background=True.
    cold_calls: list[dict] = []

    def cold_cached(root, rel, *, timeout=0.25):
        return None

    def cold_sr(root, rel, operation, **kwargs):
        cold_calls.append({"op": operation, **kwargs})
        return None

    monkeypatch.setattr(lsp, "cached_diagnostic_snapshot", cold_cached, raising=False)
    monkeypatch.setattr(lsp, "semantic_request", cold_sr)
    capture_pre_edit(ws.root, "typed.py", session_id="s-cold", ws=ws)
    target.write_text(after + "# ok\n", encoding="utf-8")
    cold_res = consume_post_edit(ws.root, "typed.py", session_id="s-cold", ws=ws)
    assert cold_res is not None
    assert cold_res.additional_context is None
    assert cold_calls and cold_calls[0]["warm_only"] is True
    assert cold_calls[0]["warm_background"] is True


def test_caller_impact_triggers_only_on_public_signature_changes(
    state_home, workspace_dir, monkeypatch
):
    ws = make_ws(workspace_dir)
    mod = workspace_dir / "mod.py"
    caller = workspace_dir / "caller.py"
    clean_caller = workspace_dir / "clean_caller.py"
    mod.write_text("def greet(name: str) -> str:\n    return name\n", encoding="utf-8")
    caller.write_text("from mod import greet\ngreet('world')\n", encoding="utf-8")
    clean_caller.write_text("from mod import greet\ngreet('world', True)\n", encoding="utf-8")

    caller_queries: list[dict] = []

    def fake_cached(root, rel, *, timeout=0.25):
        return DiagnosticSnapshot(
            source="lsp:pyright",
            document_digest=hashlib.sha256((root / rel).read_bytes()).hexdigest(),
            diagnostics=(),
        )

    def fake_sr(root, rel, operation, **kwargs):
        if operation == "diagnostics":
            return {
                "server": "pyright",
                "answer": {
                    "fresh": True,
                    "digest": hashlib.sha256((root / rel).read_bytes()).hexdigest(),
                    "items": [],
                },
            }
        if operation == "caller_diagnostics":
            caller_queries.append({"rel": rel, **kwargs})
            return {
                "server": "pyright",
                "answer": {
                    "callers": [
                        {
                            "path": "caller.py",
                            "sites": [2],
                            "before": {"fresh": True, "items": []},
                            "after": {
                                "fresh": True,
                                "items": [
                                    {
                                        "severity": 1,
                                        "range": {"start": {"line": 1, "character": 0}},
                                        "code": "reportCallIssue",
                                        "message": "Missing argument for 'excited'",
                                    }
                                ],
                            },
                        },
                        {
                            "path": "clean_caller.py",
                            "sites": [2],
                            "before": {"fresh": True, "items": []},
                            "after": {"fresh": True, "items": []},
                        },
                        # Unsafe/secret paths from LSP must be filtered out!
                        {
                            "path": "../outside.py",
                            "sites": [1],
                            "before": {"fresh": True, "items": []},
                            "after": {
                                "fresh": True,
                                "items": [{"severity": 1, "message": "should drop"}],
                            },
                        },
                        {
                            "path": ".env",
                            "sites": [1],
                            "before": {"fresh": True, "items": []},
                            "after": {
                                "fresh": True,
                                "items": [{"severity": 1, "message": "should drop"}],
                            },
                        },
                    ]
                },
            }
        raise AssertionError(f"unexpected op {operation}")

    monkeypatch.setattr(lsp, "cached_diagnostic_snapshot", fake_cached, raising=False)
    monkeypatch.setattr(lsp, "semantic_request", fake_sr)
    monkeypatch.delenv("CTX_LSP", raising=False)

    # 1. Body-only edit -> no caller_diagnostics call.
    capture_pre_edit(ws.root, "mod.py", session_id="s-ci", ws=ws)
    mod.write_text("def greet(name: str) -> str:\n    return name.upper()\n", encoding="utf-8")
    body_res = consume_post_edit(ws.root, "mod.py", session_id="s-ci", ws=ws)
    assert body_res is not None
    assert caller_queries == []
    assert body_res.caller_impact == ()
    assert body_res.additional_context is None

    # 2. Public signature change -> caller_diagnostics called; only broken caller shown.
    capture_pre_edit(ws.root, "mod.py", session_id="s-ci", ws=ws)
    mod.write_text(
        "def greet(name: str, excited: bool) -> str:\n    return name\n",
        encoding="utf-8",
    )
    sig_res = consume_post_edit(ws.root, "mod.py", session_id="s-ci", ws=ws)
    assert sig_res is not None
    assert len(caller_queries) == 1
    assert caller_queries[0]["positions"] == [[1, 5]]
    assert len(sig_res.caller_impact) == 1
    assert sig_res.caller_impact[0]["path"] == "caller.py"
    assert sig_res.additional_context is not None
    assert "caller impact (1 file(s))" in sig_res.additional_context
    assert "Missing argument for 'excited'" in sig_res.additional_context
    assert "clean_caller.py" not in sig_res.additional_context
    assert "outside.py" not in sig_res.additional_context
    assert ".env" not in sig_res.additional_context


def test_secret_ignored_and_escaped_paths_are_refused(state_home, workspace_dir, tmp_path):
    ws = make_ws(workspace_dir)
    outside = tmp_path / "outside.py"
    outside.write_text("SECRET = 1\n", encoding="utf-8")
    (workspace_dir / "escape.py").symlink_to(outside)
    (workspace_dir / ".env").write_text("API_KEY=supersecret\n", encoding="utf-8")
    (workspace_dir / "alias.txt").symlink_to(workspace_dir / ".env")
    (workspace_dir / ".npmrc").write_text("//registry/:_authToken=tok\n", encoding="utf-8")
    (workspace_dir / "secrets").mkdir()
    (workspace_dir / "secrets" / "keys.py").write_text("K = 1\n", encoding="utf-8")
    (workspace_dir / "private.pem").write_text("KEY\n", encoding="utf-8")

    for forbidden in (
        str(outside),
        "../outside.py",
        "escape.py",
        ".env",
        "alias.txt",
        ".npmrc",
        "secrets/keys.py",
        "private.pem",
        ".git/config",
        ".ctx-session-reads/x.json",
    ):
        assert capture_pre_edit(ws.root, forbidden, session_id="sec", ws=ws) is None
        assert consume_post_edit(ws.root, forbidden, session_id="sec", ws=ws) is None


def test_baseline_lru_cap_and_session_id_confinement(state_home, workspace_dir):
    ws = make_ws(workspace_dir)
    sid = "../../traversal/session"
    for i in range(MAX_BASELINES + 8):
        rel = f"f_{i:02d}.py"
        (workspace_dir / rel).write_text(f"v = {i}\n", encoding="utf-8")
        b = capture_pre_edit(ws.root, rel, session_id=sid, ws=ws)
        assert b is not None

    base_dir = workspace_dir / ".ctx-session-reads" / "edit-baselines"
    idx_files = list(base_dir.glob("*.json"))
    assert len(idx_files) == 1
    assert idx_files[0].parent == base_dir
    data = json.loads(idx_files[0].read_text(encoding="utf-8"))
    assert len(data["entries"]) == MAX_BASELINES
    # Oldest files evicted, newest kept.
    assert "f_00.py" not in data["entries"]
    assert f"f_{MAX_BASELINES + 7:02d}.py" in data["entries"]
    # Orphan snapshot blobs pruned to match retained entries.
    blobs = list((base_dir / "blobs").glob("*.bin"))
    assert len(blobs) <= MAX_BASELINES


# ---------------------------------------------- edit_transactions & mcp_edits
def test_apply_edit_plan_wires_delta_caller_impact_and_stays_verification_compat(
    state_home, workspace_dir, monkeypatch
):
    mod = workspace_dir / "mod.py"
    caller = workspace_dir / "caller.py"
    before_mod = "def greet(name: str) -> str:\n    return name\n\nx: int = 'pre'\n"
    mod.write_text(before_mod, encoding="utf-8")
    caller.write_text("from mod import greet\ngreet('hi')\n", encoding="utf-8")

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    seen_changed_paths: list[list[str]] = []

    def fake_cached(root, rel, *, timeout=0.25):
        if rel == "mod.py":
            return DiagnosticSnapshot(
                source="lsp:fake",
                document_digest=hashlib.sha256(before_mod.encode()).hexdigest(),
                diagnostics=(
                    Diagnostic("pre-existing err", severity="error", line=4, code="E0"),
                ),
            )
        return None

    def fake_dp(root, *, timeout=5, changed_paths=None, warm_only=False, warm_background=False):
        seen_changed_paths.append(list(changed_paths or []))

        def collect(path, baseline):
            raw = path.read_bytes()
            return DiagnosticSnapshot(
                source="lsp:fake",
                document_digest=hashlib.sha256(raw).hexdigest(),
                # Pre-existing error shifted from line 4 to line 5 -> clean!
                diagnostics=(
                    Diagnostic("pre-existing err", severity="error", line=5, code="E0"),
                ),
            )

        return collect

    def fake_sr(root, rel, operation, **kwargs):
        if operation == "caller_diagnostics":
            return {
                "server": "fake",
                "answer": {
                    "callers": [
                        {
                            "path": "caller.py",
                            "sites": [2],
                            "before": {"fresh": True, "items": []},
                            "after": {
                                "fresh": True,
                                "items": [
                                    {
                                        "severity": 1,
                                        "range": {"start": {"line": 1, "character": 0}},
                                        "code": "E-ARG",
                                        "message": "missing arg 'loud'",
                                    }
                                ],
                            },
                        }
                    ]
                },
            }
        raise AssertionError(f"unexpected op {operation}")

    monkeypatch.setattr(lsp, "server_for", lambda lang: ["fake-lsp"] if lang == "python" else None)
    monkeypatch.setattr(lsp, "cached_diagnostic_snapshot", fake_cached, raising=False)
    monkeypatch.setattr(lsp, "diagnostic_provider", fake_dp)
    monkeypatch.setattr(lsp, "semantic_request", fake_sr)
    monkeypatch.delenv("CTX_LSP", raising=False)

    # Record prior read in SessionReadLedger so apply_edit_plan notes the edit.
    ledger = SessionReadLedger(ws.root, session_id="default", ws=ws)
    ledger.record_read(
        "mod.py",
        sha256=hashlib.sha256(before_mod.encode()).hexdigest(),
        blob_ref="blob:" + store.put_blob(before_mod.encode()),
        total_lines=4,
        start_line=1,
        end_line=4,
    )

    lines = before_mod.splitlines()
    span = anchors.format_span(1, 1, anchors.anchor(lines[0:1]))
    plan = create_edit_plan(
        ws,
        store,
        {
            "schema": REQUEST_SCHEMA,
            "edits": [
                {
                    "path": "mod.py",
                    "span": span,
                    "replacement": "# added line\ndef greet(name: str, loud: bool) -> str:\n",
                }
            ],
        },
    )
    receipt = apply_edit_plan(ws, plan)
    assert receipt["outcome"] == "applied"
    assert seen_changed_paths == [["mod.py"]]
    assert receipt["diffSummary"]["linesAdded"] == 2
    assert receipt["diffSummary"]["linesRemoved"] == 1
    assert receipt["delta"]["baselineAvailable"] is True
    assert receipt["delta"]["introducedCount"] == 0
    assert receipt["delta"]["preExistingCount"] == 1
    assert len(receipt["callerImpact"]) == 1
    assert receipt["callerImpact"][0]["path"] == "caller.py"
    assert receipt["patch"].startswith("blob:")

    # Ledger was notified of the edit.
    entry = ledger.get_entry("mod.py")
    assert entry is not None and entry["editCountSinceRead"] == 1

    # Also verify a clean apply (no LSP errors) passes edit_verification 100%!
    clean_file = workspace_dir / "clean.py"
    clean_file.write_text("val = 1\n", encoding="utf-8")
    monkeypatch.setenv("CTX_LSP", "off")
    clean_span = anchors.format_span(1, 1, anchors.anchor(["val = 1"]))
    clean_receipt = replace_span(ws, store, "clean.py", clean_span, "val = 2\n", apply=True)
    proof = verify_edit(
        ws,
        store,
        clean_receipt["receiptRef"],
        [Check("behavior", ("python3", "-c", "exec(open('clean.py').read()); assert val == 2"))],
    )
    assert validate_verification(ws, store, proof["verificationRef"])["outcome"] == "passed"


def test_mcp_edit_emits_concise_diff_delta_and_receipt_within_4kib(
    state_home, workspace_dir, monkeypatch
):
    monkeypatch.setenv("CTX_LSP", "off")
    target = workspace_dir / "small.py"
    target.write_text("x = 1\ny = 2\n", encoding="utf-8")
    span = anchors.format_span(1, 1, anchors.anchor(["x = 1"]))

    out_raw = mcp_dispatch(
        {
            "op": "replace",
            "ref": "repo:small.py",
            "span": span,
            "replacement": "x = 42\n",
            "apply": True,
        },
        str(workspace_dir),
    )
    assert len(out_raw.encode("utf-8")) <= 4096
    doc = json.loads(out_raw)
    assert doc["outcome"] == "applied"
    assert doc["receiptRef"].startswith("blob:")
    assert "delta" in doc and doc["delta"]["introducedCount"] == 0
    assert "diffSummary" in doc
    assert "diff" in doc and "+x = 42" in doc["diff"] and "-x = 1" in doc["diff"]

    # receiptRef from MCP still passes edit_verification!
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    proof = verify_edit(
        ws,
        store,
        doc["receiptRef"],
        [Check("behavior", ("python3", "-c", "exec(open('small.py').read()); assert x == 42"))],
    )
    assert validate_verification(ws, store, proof["verificationRef"])["outcome"] == "passed"


def test_mcp_edit_large_multifile_stays_strictly_under_4kib_with_delta_and_diff(
    state_home, workspace_dir, monkeypatch
):
    monkeypatch.setenv("CTX_LSP", "off")
    edits = []
    for i in range(25):
        rel = f"mod_{i:02d}.py"
        text = f"value_{i} = {i}\n" + "\n".join(f"line_{j} = {j}" for j in range(10)) + "\n"
        (workspace_dir / rel).write_text(text, encoding="utf-8")
        span = anchors.format_span(1, 1, anchors.anchor([f"value_{i} = {i}"]))
        replacement = f"value_{i} = {i + 100}\n" + "".join(
            f"added_{i}_{j} = 'payload_{j:03d}_abcdefghij'\n" for j in range(8)
        )
        edits.append({"path": rel, "span": span, "replacement": replacement})

    planned_raw = mcp_dispatch(
        {"op": "plan", "request": {"schema": REQUEST_SCHEMA, "edits": edits}},
        str(workspace_dir),
    )
    assert len(planned_raw.encode("utf-8")) <= 4096
    planned = json.loads(planned_raw)
    assert planned["planRef"].startswith("blob:")

    applied_raw = mcp_dispatch(
        {"op": "apply", "planRef": planned["planRef"]},
        str(workspace_dir),
    )
    assert len(applied_raw.encode("utf-8")) <= 4096
    applied = json.loads(applied_raw)
    assert applied["outcome"] == "applied"
    assert applied["receiptRef"].startswith("blob:")
    assert applied["diffSummary"]["files"] == 25
    assert "delta" in applied
    assert "omittedBytes" in applied
    assert "next" in applied and applied["next"].startswith("ctx get blob:")
    assert "diff" in applied and "omitted" in applied["diff"]


def test_live_slice1_fake_lsp_warm_delta_and_cold_nonblocking(
    state_home, workspace_dir, monkeypatch, tmp_path
):
    import sys

    fake = Path(__file__).with_name("fake_lsp_server.py")
    if not fake.is_file():
        pytest.skip("fake_lsp_server.py not present")
    monkeypatch.setenv("CTX_LSP_SERVERS", json.dumps({"python": [[sys.executable, str(fake)]]}))
    monkeypatch.setenv("CTX_LSP_SETTLE_S", "0")
    monkeypatch.setenv("CTX_LSP_IDLE_S", "2")
    monkeypatch.setenv("CTX_TEST_LSP_LOG", str(tmp_path / "lsp.jsonl"))
    monkeypatch.delenv("CTX_LSP", raising=False)
    monkeypatch.delenv("CTX_LSP_REUSE", raising=False)

    ws = make_ws(workspace_dir)
    mod = workspace_dir / "mod.py"
    mod.write_text("def hello():\n    return 1\n", encoding="utf-8")

    # 1. Cold broker: capture_pre_edit MUST NOT cold-spawn.
    cold_base = capture_pre_edit(ws.root, "mod.py", session_id="s-live", ws=ws)
    assert cold_base is not None
    assert cold_base.lsp_snapshot is None
    assert not (tmp_path / "lsp.jsonl").exists()

    # 2. Warm the broker via Slice 1 semantic_request, then capture + edit + consume.
    warm = lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=3)
    assert warm is not None and warm["answer"]["fresh"] is True

    warm_base = capture_pre_edit(ws.root, "mod.py", session_id="s-live", ws=ws)
    assert warm_base is not None
    assert warm_base.lsp_snapshot is not None
    assert warm_base.lsp_snapshot.diagnostics == ()

    # Clean edit on warm broker -> 0 bytes additionalContext.
    mod.write_text("def hello():\n    return 2\n", encoding="utf-8")
    clean_res = consume_post_edit(ws.root, "mod.py", session_id="s-live", ws=ws)
    assert clean_res is not None
    assert clean_res.additional_context is None

    # Introduce an error that fake_lsp_server flags ("BROKEN") -> reported as +1 introduced!
    warm_base2 = capture_pre_edit(ws.root, "mod.py", session_id="s-live", ws=ws)
    assert warm_base2 is not None and warm_base2.lsp_snapshot is not None
    mod.write_text("BROKEN = 1\n", encoding="utf-8")
    err_res = consume_post_edit(ws.root, "mod.py", session_id="s-live", ws=ws)
    assert err_res is not None
    assert err_res.diagnostic_delta.baseline_available is True
    assert len(err_res.diagnostic_delta.introduced) == 1
    assert err_res.additional_context is not None
    assert "+1 introduced" in err_res.additional_context


def test_merge_diagnostic_deltas_preserves_suppression_resolved_and_no_baseline_honesty():
    from ctx.edit_delta import merge_diagnostic_deltas
    from ctx.post_edit_diagnostics import DiagnosticDelta

    # 1. No-baseline builtin error on line 5 already suppressed in lsp.pre_existing -> stays clean!
    lsp_suppressed = DiagnosticDelta(
        path="m.py",
        baseline_available=True,
        introduced=(),
        resolved=(),
        pre_existing=(Diagnostic("syntax error", severity="error", line=5),),
        source="lsp:pyright",
    )
    builtin_no_base_same_line = DiagnosticDelta(
        path="m.py",
        baseline_available=False,
        reported=(Diagnostic("invalid syntax", severity="error", line=5, code="syntax-error"),),
        source="python-compile",
    )
    m1 = merge_diagnostic_deltas(builtin_no_base_same_line, lsp_suppressed)
    assert m1.baseline_available is True
    assert m1.introduced == ()
    assert m1.reported == ()
    assert m1.is_clean is True
    assert format_diagnostic_delta(m1) == ""

    # 2. Unmatched no-baseline builtin error MUST NOT be promoted into `introduced`!
    builtin_no_base_other_line = DiagnosticDelta(
        path="m.py",
        baseline_available=False,
        reported=(Diagnostic("invalid syntax", severity="error", line=9, code="syntax-error"),),
        source="python-compile",
    )
    m2 = merge_diagnostic_deltas(builtin_no_base_other_line, lsp_suppressed)
    assert m2.introduced == ()
    assert len(m2.reported) == 1
    assert m2.reported[0].line == 9
    assert m2.has_errors is True
    d2 = m2.to_dict()
    assert d2["introducedCount"] == 0
    assert d2["reportedCount"] == 1
    assert "no baseline" in format_diagnostic_delta(m2)

    # 3. No-baseline LSP + baselined builtin with `resolved` -> MUST NOT drop `resolved`!
    lsp_no_base = DiagnosticDelta(
        path="m.py",
        baseline_available=False,
        reported=(Diagnostic("type mismatch", severity="error", line=2, code="E2"),),
        source="lsp:pyright",
    )
    builtin_resolved = DiagnosticDelta(
        path="m.py",
        baseline_available=True,
        introduced=(),
        resolved=(Diagnostic("invalid syntax", severity="error", line=1, code="syntax-error"),),
        source="python-compile",
    )
    m3 = merge_diagnostic_deltas(builtin_resolved, lsp_no_base)
    assert m3.baseline_available is False
    assert len(m3.reported) == 1
    assert len(m3.resolved) == 1
    d3 = m3.to_dict()
    assert d3["reportedCount"] == 1
    assert d3["resolvedCount"] == 1
    assert len(d3["resolved"]) == 1
    rendered3 = format_diagnostic_delta(m3)
    assert "-1 resolved" in rendered3
    assert "type mismatch" in rendered3
    assert "invalid syntax" in rendered3


def test_diagnostic_doc_and_format_additional_context_redact_interior_secrets_by_default(
    state_home, workspace_dir
):
    from ctx.edit_delta import format_additional_context, format_caller_impact
    from ctx.post_edit_diagnostics import DiagnosticDelta

    gh_tok = "ghp_1234567890abcdef1234567890abcdef1234"
    aws_key = "AKIAIOSFODNN7EXAMPLE"
    secret_diag = Diagnostic(
        message=f"unexpected literal {gh_tok} near {aws_key}",
        severity="error",
        line=3,
        code="E99",
    )
    delta = DiagnosticDelta(
        path="mod.py",
        baseline_available=True,
        introduced=(secret_diag,),
        source="lsp:fake",
    )

    # 1. to_dict() and verify_post_edit persisted receipt redact interior secrets!
    doc_json = json.dumps(delta.to_dict())
    assert gh_tok not in doc_json
    assert aws_key not in doc_json

    target = workspace_dir / "mod.py"
    target.write_text("x = 1\n", encoding="utf-8")
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    receipt = verify_post_edit(
        workspace_dir,
        target,
        capture_baseline(workspace_dir, target),
        providers=[
            lambda path, base: DiagnosticSnapshot(
                source="lsp:fake",
                document_digest=digest,
                diagnostics=(secret_diag,),
            )
        ],
        run_builtin=False,
    )
    loaded = load_receipt(workspace_dir, receipt["receiptId"])
    assert gh_tok not in json.dumps(loaded)
    assert aws_key not in json.dumps(loaded)

    # 2. format_additional_context(..., redaction=None) redacts by default!
    caller_with_secret = [
        {
            "path": "caller.py",
            "sites": [4],
            "baselineAvailable": True,
            "introducedCount": 1,
            "diagnostics": [
                {"severity": "error", "line": 4, "message": f"leaked {gh_tok} and {aws_key}"}
            ],
        }
    ]
    ctx_str = format_additional_context("mod.py", delta, caller_with_secret, redaction=None)
    assert ctx_str is not None
    assert gh_tok not in ctx_str
    assert aws_key not in ctx_str

    # 3. Zero-byte bounds never widen to 1.
    assert format_diagnostic_delta(delta, max_bytes=0) == ""
    assert format_caller_impact(caller_with_secret, max_bytes=0) == ""
    assert format_additional_context("mod.py", delta, caller_with_secret, max_bytes=0) is None


def test_warm_lsp_caller_impact_survives_didchange_push_and_symbol_removal(
    state_home, workspace_dir, monkeypatch
):
    """End-to-end regression for Codex #2 (caller baseline preserved across
    didChange push) and Codex #4 (removing/renaming a public symbol still
    triggers 1-hop caller impact in both consume_post_edit and apply_edit_plan)."""
    import sys
    from ctx import lsp

    fake = Path(__file__).parent / "fake_lsp_server.py"
    monkeypatch.setenv("CTX_LSP_SERVERS", json.dumps({"python": [[sys.executable, str(fake)]]}))
    monkeypatch.setenv("CTX_LSP_SETTLE_S", "0")
    monkeypatch.setenv("CTX_LSP_IDLE_S", "2")
    monkeypatch.setenv("CTX_TEST_LSP_BREAK_CALLERS", "1")
    monkeypatch.delenv("CTX_LSP", raising=False)
    monkeypatch.delenv("CTX_LSP_REUSE", raising=False)

    mod = workspace_dir / "mod.py"
    other = workspace_dir / "other.py"
    initial_mod = "def hello():\n    return 1\n"
    mod.write_text(initial_mod, encoding="utf-8")
    other.write_text("from mod import hello\nhello()\n", encoding="utf-8")

    ws = make_ws(workspace_dir)
    store = make_store(ws)

    # Warm BOTH mod.py and other.py cleanly in the reused broker.
    assert lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2)["answer"]["items"] == []
    assert lsp.semantic_request(ws.root, "other.py", "diagnostics", timeout=2)["answer"]["items"] == []

    # Part A (Codex #2): signature change via capture_pre_edit -> consume_post_edit.
    # Step 2 pushes broken diagnostics to open other.py on didChange, yet Step 3
    # must NOT suppress it as pre-existing.
    capture_pre_edit(ws.root, "mod.py", session_id="s-c2", store=store, ws=ws)
    mod.write_text("def hello(required_arg):\n    return required_arg  # BREAK_CALLERS\n", encoding="utf-8")
    res_sig = consume_post_edit(ws.root, "mod.py", session_id="s-c2", store=store, ws=ws)
    assert res_sig is not None
    assert len(res_sig.caller_impact) == 1
    assert res_sig.caller_impact[0]["path"] == "other.py"
    assert res_sig.caller_impact[0]["baselineAvailable"] is True
    assert res_sig.caller_impact[0]["introducedCount"] == 1
    assert res_sig.additional_context is not None
    assert "caller impact (1 file(s))" in res_sig.additional_context

    # Restore clean state for Part B.
    mod.write_text(initial_mod, encoding="utf-8")
    assert lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2, changed_paths=["mod.py"])["answer"]["items"] == []
    assert lsp.semantic_request(ws.root, "other.py", "diagnostics", timeout=2)["answer"]["items"] == []

    # Part B (Codex #4 - consume_post_edit): delete/rename `def hello()` -> `def greet()`
    # so `afterPos` is None; caller impact on `other.py` must STILL be detected!
    capture_pre_edit(
        ws.root,
        "mod.py",
        session_id="s-c4",
        store=store,
        ws=ws,
        old_text="def hello():",
        new_text="def greet():",
    )
    mod.write_text("def greet():\n    return 1  # BREAK_CALLERS\n", encoding="utf-8")
    res_ren = consume_post_edit(ws.root, "mod.py", session_id="s-c4", store=store, ws=ws)
    assert res_ren is not None
    assert any(ch["change"] == "removed" and ch["afterPos"] is None for ch in res_ren.signature_changes)
    assert len(res_ren.caller_impact) == 1
    assert res_ren.caller_impact[0]["path"] == "other.py"
    assert res_ren.caller_impact[0]["introducedCount"] == 1

    # Restore clean state for Part C (also test consume_post_edit WITHOUT old/new hints!).
    mod.write_text(initial_mod, encoding="utf-8")
    assert lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2, changed_paths=["mod.py"])["answer"]["items"] == []
    assert lsp.semantic_request(ws.root, "other.py", "diagnostics", timeout=2)["answer"]["items"] == []

    capture_pre_edit(ws.root, "mod.py", session_id="s-c4-nohint", store=store, ws=ws)
    mod.write_text("# BREAK_CALLERS\ndef completely_different():\n    return 2\n", encoding="utf-8")
    res_del = consume_post_edit(ws.root, "mod.py", session_id="s-c4-nohint", store=store, ws=ws)
    assert res_del is not None
    assert len(res_del.caller_impact) == 1
    assert res_del.caller_impact[0]["path"] == "other.py"
    assert res_del.caller_impact[0]["introducedCount"] == 1

    # Restore clean state for Part D (Codex #4 - edit_transactions.apply_edit_plan).
    mod.write_text(initial_mod, encoding="utf-8")
    assert lsp.semantic_request(ws.root, "mod.py", "diagnostics", timeout=2, changed_paths=["mod.py"])["answer"]["items"] == []
    assert lsp.semantic_request(ws.root, "other.py", "diagnostics", timeout=2)["answer"]["items"] == []

    mod_lines = initial_mod.splitlines()
    span = anchors.format_span(1, 2, anchors.anchor(mod_lines[0:2]))
    plan = create_edit_plan(
        ws,
        store,
        {
            "schema": REQUEST_SCHEMA,
            "edits": [
                {
                    "path": "mod.py",
                    "span": span,
                    "replacement": "def renamed_fn():\n    return 1  # BREAK_CALLERS\n",
                }
            ],
        },
    )
    receipt = apply_edit_plan(ws, plan)
    assert receipt["outcome"] == "applied"
    assert len(receipt["callerImpact"]) == 1
    assert receipt["callerImpact"][0]["path"] == "other.py"
    assert receipt["callerImpact"][0]["introducedCount"] == 1


def test_captured_semantic_callers_preserved_ahead_of_textual_fallback(
    state_home, workspace_dir, monkeypatch
):
    """Regression (Codex PR #77 #1): captured semantic caller `z_caller.py` must
    never be evicted by lexicographically earlier unrelated `a0.py`..`a7.py` matches."""
    from ctx.edit_delta import merge_removed_symbol_callers

    monkeypatch.delenv("CTX_LSP", raising=False)
    (workspace_dir / "mod.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
    (workspace_dir / "z_caller.py").write_text("from mod import hello\nhello()\n", encoding="utf-8")
    for i in range(8):
        (workspace_dir / f"a{i}.py").write_text(f"# unrelated hello mention {i}\n", encoding="utf-8")

    ws = make_ws(workspace_dir)
    merged = merge_removed_symbol_callers(
        ws,
        "mod.py",
        [{"id": "hello", "change": "removed", "afterPos": None}],
        captured_callers=[{"path": "z_caller.py", "sites": [2]}],
        max_files=8,
    )
    paths = [row["path"] for row in merged]
    assert len(paths) == 8
    assert paths[0] == "z_caller.py"
    assert "z_caller.py" in paths


def test_fallback_scan_prunes_ignored_directories_and_skips_when_lsp_disabled(
    state_home, workspace_dir, monkeypatch
):
    """Regression (Codex PR #77 #2): fallback scan prunes gitignored directories
    before descending and never runs when CTX_LSP=off."""
    import os
    from ctx import edit_delta

    (workspace_dir / ".gitignore").write_text("generated/\n", encoding="utf-8")
    (workspace_dir / ".ctxignore").write_text("vendor_gen/\n", encoding="utf-8")
    (workspace_dir / "mod.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
    for root_ignored in ("generated", "vendor_gen"):
        ign_dir = workspace_dir / root_ignored
        ign_dir.mkdir()
        for i in range(20):
            sub = ign_dir / f"pkg_{i:02d}"
            sub.mkdir()
            (sub / "gen.py").write_text("hello()\n", encoding="utf-8")
    (workspace_dir / "z_real.py").write_text("from mod import hello\nhello()\n", encoding="utf-8")

    ws = make_ws(workspace_dir)
    visited_dirs: list[str] = []
    real_walk = os.walk

    def spy_walk(top, *args, **kwargs):
        for dirpath, dirnames, filenames in real_walk(top, *args, **kwargs):
            visited_dirs.append(Path(dirpath).name)
            yield dirpath, dirnames, filenames

    monkeypatch.setattr(os, "walk", spy_walk)
    found = edit_delta.find_removed_symbol_callers(ws, "mod.py", ["hello"], max_files=8)
    assert [row["path"] for row in found] == ["z_real.py"]
    assert "generated" not in visited_dirs
    assert "vendor_gen" not in visited_dirs
    assert not any(name.startswith("pkg_") for name in visited_dirs)

    # When CTX_LSP=off, consume_post_edit must never call find_removed_symbol_callers.
    monkeypatch.setenv("CTX_LSP", "off")
    called = False

    def fail_if_called(*args, **kwargs):
        nonlocal called
        called = True
        return []

    monkeypatch.setattr(edit_delta, "find_removed_symbol_callers", fail_if_called)
    capture_pre_edit(ws.root, "mod.py", session_id="s-lsp-off", ws=ws)
    (workspace_dir / "mod.py").write_text("def greet():\n    return 1\n", encoding="utf-8")
    res = consume_post_edit(ws.root, "mod.py", session_id="s-lsp-off", ws=ws)
    assert res is not None
    assert called is False




