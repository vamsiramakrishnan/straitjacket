"""Acceptance, unit, and adversarial tests for automatic warm-LSP exploration enrichment."""
from __future__ import annotations

import io
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from ctx import explore_lsp, hook, lsp, task_context
from ctx.sessiondir import session_reads_dir

FAKE = Path(__file__).resolve().with_name("fake_lsp_server.py")


def _run_hook(stage: str, payload: dict, flavor: str = "claude-code") -> dict:
    if stage == "pre_invocation":
        out = hook._run_session_start(flavor, json.dumps(payload))
        return json.loads(out)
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


def _wait_warm(ws: Path, rel: str, *, timeout_s: float = 4.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        res = lsp.semantic_request(ws, rel, "cached_diagnostics", timeout=0.5, warm_only=True)
        if res is not None:
            return
        time.sleep(0.05)
    raise AssertionError(f"warm LSP broker did not become ready within {timeout_s}s for {rel}")


@pytest.fixture()
def fake_env(monkeypatch):
    monkeypatch.setenv("CTX_LSP_SERVERS", json.dumps({"python": [[sys.executable, str(FAKE)]]}))
    monkeypatch.setenv("CTX_LSP_SETTLE_S", "0")
    monkeypatch.setenv("CTX_LSP_IDLE_S", "2")
    monkeypatch.delenv("CTX_LSP", raising=False)
    monkeypatch.delenv("CTX_LSP_REUSE", raising=False)
    monkeypatch.delenv("CTX_EXPLORATION_LSP", raising=False)
    monkeypatch.delenv("CTX_EXPLORE_LSP_BUDGET_MS", raising=False)


@pytest.fixture()
def ws(tmp_path, state_home, fake_env):
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)
    (root / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    (root / "src" / "mod.py").write_text(
        "def hello(name):\n    return name\n\nprint(hello('x'))\n",
        encoding="utf-8",
    )
    (root / "src" / "other.py").write_text(
        "from mod import hello\nhello('caller')\n",
        encoding="utf-8",
    )
    return root


def test_explore_symbol_single_roundtrip_and_skips_settle_wait(ws, monkeypatch):
    monkeypatch.setenv("CTX_LSP_SETTLE_S", "2")
    t0 = time.monotonic()
    res = lsp.explore_symbol(
        ws,
        "src/mod.py",
        1,
        5,
        timeout=2.0,
        max_refs=4,
        warm_only=False,
        warm_background=False,
    )
    dt = time.monotonic() - t0
    assert res is not None
    assert dt < 1.5, f"explore_symbol should skip wait_settle (took {dt:.3f}s)"
    ans = res["answer"]
    assert ans["definitions"] == [["src/mod.py", 1, "def hello(name):"]]
    assert "def hello(name: str) -> str" in ans["hover"]
    # Outside file in fake_lsp_server must be stripped by workspace confinement.
    assert all(not r[0].startswith("/") for r in ans["refs"])
    assert ans["total_refs"] >= 2
    assert ans["ref_files"] >= 1
    assert ans["partial"] is False


def test_explore_symbol_excludes_symlinks_and_ignored_files(ws, monkeypatch, tmp_path):
    outside = tmp_path / "outside.py"
    outside.write_text("hello('outside')\n", encoding="utf-8")
    (ws / "link.py").symlink_to(outside)
    (ws / ".ctxignore").write_text("ignored.py\n", encoding="utf-8")
    (ws / "ignored.py").write_text("hello('ignored')\n", encoding="utf-8")
    monkeypatch.setenv(
        "CTX_TEST_LSP_REFS_JSON",
        json.dumps([
            {"rel": "src/other.py", "line": 1, "col": 0},
            {"rel": "link.py", "line": 0, "col": 0},
            {"rel": "ignored.py", "line": 0, "col": 0},
        ]),
    )
    res = lsp.explore_symbol(
        ws, "src/mod.py", 1, 5, timeout=2.0, warm_only=False, warm_background=False
    )
    assert res is not None
    ref_paths = [row[0] for row in res["answer"]["refs"]]
    assert "src/other.py" in ref_paths
    assert "link.py" not in ref_paths
    assert "ignored.py" not in ref_paths


def test_cold_read_triggers_nonblocking_warmup_and_emits_zero_bytes(ws):
    target = ws / "src" / "mod.py"
    text = target.read_text(encoding="utf-8")

    t0 = time.monotonic()
    post = _run_hook(
        "post",
        {
            "tool_name": "Read",
            "cwd": str(ws),
            "session_id": "s-warm",
            "tool_input": {"file_path": str(target)},
            "tool_response": _read_tr(target, text),
        },
    )
    elapsed = time.monotonic() - t0
    assert post == {}
    assert elapsed < 0.5

    # Broker was started asynchronously by Read -> subsequent Grep sees it warm.
    _wait_warm(ws, "src/mod.py")
    grep_post = _run_hook(
        "post",
        {
            "tool_name": "Grep",
            "cwd": str(ws),
            "session_id": "s-warm",
            "tool_input": {"pattern": "hello", "path": str(ws / "src")},
            "tool_response": {
                "mode": "content",
                "filenames": ["src/mod.py"],
                "content": "src/mod.py:1:def hello(name):\nsrc/other.py:2:hello('caller')\n",
            },
        },
    )
    note = grep_post.get("hookSpecificOutput", {}).get("additionalContext", "")
    assert "[ctx lsp:" in note and "hello" in note
    assert "def: src/mod.py:1" in note
    assert "refs:" in note and "semantic" in note
    assert len(note.encode("utf-8")) <= explore_lsp.MAX_CARD_BYTES


def test_grep_content_files_with_matches_and_bash_rg_enrich_with_lsp(ws, monkeypatch):
    monkeypatch.setenv(
        "CTX_TEST_LSP_REFS_JSON",
        json.dumps([
            {"rel": "src/other.py", "line": 1, "col": 0},
            {"rel": "src/mod.py", "line": 3, "col": 6},
        ]),
    )
    # Pre-warm once
    assert lsp.explore_symbol(ws, "src/mod.py", 1, 5, timeout=2.0, warm_only=False) is not None

    # 1. Claude Code Grep content mode
    out_content = _run_hook(
        "post",
        {
            "tool_name": "Grep",
            "cwd": str(ws),
            "session_id": "s-c1",
            "tool_input": {"pattern": "hello"},
            "tool_response": {
                "mode": "content",
                "filenames": [],
                "content": "src/mod.py:1:def hello(name):\n",
            },
        },
    )
    hso1 = out_content["hookSpecificOutput"]
    assert "updatedToolOutput" not in hso1
    assert "def hello(name: str) -> str" in hso1["additionalContext"]
    assert "refs: 2 semantic (2 files)" in hso1["additionalContext"]

    # 2. Claude Code Grep files_with_matches mode
    out_files = _run_hook(
        "post",
        {
            "tool_name": "Grep",
            "cwd": str(ws),
            "session_id": "s-c2",
            "tool_input": {"pattern": "hello"},
            "tool_response": {"mode": "files_with_matches", "filenames": ["src/mod.py"]},
        },
    )
    assert "[ctx lsp:" in out_files["hookSpecificOutput"]["additionalContext"]

    # 3. Bash rg -n (single-file path extracted from command)
    out_rg = _run_hook(
        "post",
        {
            "tool_name": "Bash",
            "cwd": str(ws),
            "session_id": "s-c3",
            "tool_input": {"command": "rg -n hello src/mod.py"},
            "tool_response": {"stdout": "1:def hello(name):\n4:print(hello('x'))\n", "stderr": ""},
        },
    )
    assert "[ctx lsp:" in out_rg["hookSpecificOutput"]["additionalContext"]

    # 4. Codex dialect
    out_codex = _run_hook(
        "post",
        {
            "tool_name": "Grep",
            "cwd": str(ws),
            "session_id": "s-codex",
            "tool_input": {"pattern": "hello"},
            "tool_response": {"mode": "files_with_matches", "filenames": ["src/mod.py"]},
        },
        flavor="codex",
    )
    assert "decision" not in out_codex
    assert "[ctx lsp:" in out_codex["hookSpecificOutput"]["additionalContext"]


def test_grep_non_identifier_emits_zero_bytes(ws):
    assert lsp.explore_symbol(ws, "src/mod.py", 1, 5, timeout=2.0, warm_only=False) is not None
    for pat in (r"def\s+hello", "hello world", "foo.bar"):
        out = _run_hook(
            "post",
            {
                "tool_name": "Grep",
                "cwd": str(ws),
                "session_id": "s-nonident",
                "tool_input": {"pattern": pat},
                "tool_response": {"mode": "files_with_matches", "filenames": ["src/mod.py"]},
            },
        )
        assert out == {}


def test_grep_ranking_prefers_def_over_comment_and_test_and_utf16_col(ws):
    from ctx.workspace import resolve_workspace

    (ws / "tests" / "test_mod.py").write_text("def test_x():\n    return greet(1)\n", encoding="utf-8")
    emoji_line = "tag = '🚀'; def greet(x: int) -> int:"
    (ws / "src" / "greet_mod.py").write_text(
        "# greet comment in production\n" + emoji_line + "\n    return x\n",
        encoding="utf-8",
    )
    content = (
        "tests/test_mod.py:2:    return greet(1)\n"
        "src/greet_mod.py:1:# greet comment in production\n"
        f"src/greet_mod.py:2:{emoji_line}\n"
    )
    hit = explore_lsp.extract_best_grep_hit(
        resolve_workspace(str(ws)),
        "greet",
        {"pattern": "greet"},
        {"mode": "content", "filenames": [], "content": content},
        content,
    )
    assert hit is not None
    assert hit.rel == "src/greet_mod.py"
    assert hit.line == 2
    assert hit.is_def_like is True
    # '🚀' takes 2 UTF-16 code units vs 1 str char -> col = len(prefix_utf16) + 1 = 17
    expected_col = 1 + len(emoji_line.split("greet")[0].encode("utf-16-le")) // 2
    assert hit.col == expected_col


def test_session_dedup_suppresses_repeat_and_edit_epoch_invalidates(ws):
    assert lsp.explore_symbol(ws, "src/mod.py", 1, 5, timeout=2.0, warm_only=False) is not None
    grep_payload = {
        "tool_name": "Grep",
        "cwd": str(ws),
        "session_id": "s-dedup",
        "tool_input": {"pattern": "hello"},
        "tool_response": {"mode": "files_with_matches", "filenames": ["src/mod.py"]},
    }
    first = _run_hook("post", grep_payload)
    assert "[ctx lsp:" in first["hookSpecificOutput"]["additionalContext"]

    # Repeat before any edit -> 0 bytes
    second = _run_hook("post", grep_payload)
    assert second == {}

    # Native Edit bumps edit_epoch (clean edit -> no edit_delta noise)
    mod_path = ws / "src" / "mod.py"
    edit_payload = {
        "tool_name": "Edit",
        "cwd": str(ws),
        "session_id": "s-dedup",
        "tool_input": {"file_path": str(mod_path), "old_string": "name", "new_string": "who"},
        "tool_response": {"filePath": str(mod_path)},
    }
    _run_hook("post", edit_payload)

    # Same grep after edit -> fresh enrichment emitted again
    third = _run_hook("post", grep_payload)
    assert "[ctx lsp:" in third["hookSpecificOutput"]["additionalContext"]


def test_read_clean_zero_bytes_cached_diag_in_range_and_stale_rejection(ws):
    clean = ws / "src" / "mod.py"
    bad = ws / "src" / "bad.py"
    bad_lines = ["BROKEN = 1"] + [f"v_{i} = {i}" for i in range(1, 20)]
    bad.write_text("\n".join(bad_lines) + "\n", encoding="utf-8")

    # Warm broker and populate cached diagnostics for clean and bad files
    assert lsp.semantic_request(ws, "src/mod.py", "diagnostics", timeout=3.0) is not None
    diag_res = lsp.semantic_request(ws, "src/bad.py", "diagnostics", timeout=3.0)
    assert diag_res is not None and diag_res["answer"]["items"]

    # 1. Clean file read -> 0 bytes
    clean_text = clean.read_text(encoding="utf-8")
    assert _run_hook(
        "post",
        {
            "tool_name": "Read",
            "cwd": str(ws),
            "session_id": "s-read",
            "tool_input": {"file_path": str(clean)},
            "tool_response": _read_tr(clean, clean_text),
        },
    ) == {}

    # 2. Bad file read outside line 1 (lines 10..15) -> 0 bytes
    slice_late = "\n".join(bad_lines[9:15]) + "\n"
    assert _run_hook(
        "post",
        {
            "tool_name": "Read",
            "cwd": str(ws),
            "session_id": "s-read",
            "tool_input": {"file_path": str(bad), "offset": 10, "limit": 6},
            "tool_response": _read_tr(bad, slice_late, start=10, total=len(bad_lines)),
        },
    ) == {}

    # 3. Bad file read covering line 1 -> emits compact diagnostic card
    slice_head = "\n".join(bad_lines[:5]) + "\n"
    out_bad = _run_hook(
        "post",
        {
            "tool_name": "Read",
            "cwd": str(ws),
            "session_id": "s-read",
            "tool_input": {"file_path": str(bad), "offset": 1, "limit": 5},
            "tool_response": _read_tr(bad, slice_head, start=1, total=len(bad_lines)),
        },
    )
    note = out_bad["hookSpecificOutput"]["additionalContext"]
    assert "L1 err: unknown name BROKEN" in note
    assert "src/bad.py" in note

    # 4. Re-reading same diagnostic slice -> deduped (0 bytes)
    assert _run_hook(
        "post",
        {
            "tool_name": "Read",
            "cwd": str(ws),
            "session_id": "s-read",
            "tool_input": {"file_path": str(bad), "offset": 1, "limit": 5},
            "tool_response": _read_tr(bad, slice_head, start=1, total=len(bad_lines)),
        },
    ) == {}

    # 5. Out-of-band file change -> digest mismatch rejects stale cached diagnostics
    bad_lines[0] = "FIXED = 1"
    new_head = "\n".join(bad_lines[:5]) + "\n"
    bad.write_text("\n".join(bad_lines) + "\n", encoding="utf-8")
    assert _run_hook(
        "post",
        {
            "tool_name": "Read",
            "cwd": str(ws),
            "session_id": "s-read-fresh",
            "tool_input": {"file_path": str(bad), "offset": 1, "limit": 5},
            "tool_response": _read_tr(bad, new_head, start=1, total=len(bad_lines)),
        },
    ) == {}


def test_read_focused_symbol_from_working_set_enriches_once(ws):
    assert lsp.semantic_request(ws, "src/mod.py", "diagnostics", timeout=3.0) is not None
    task_context.note_working_set(str(ws), symbols=("hello",))
    target = ws / "src" / "mod.py"
    text = target.read_text(encoding="utf-8")

    payload = {
        "tool_name": "Read",
        "cwd": str(ws),
        "session_id": "s-focus",
        "tool_input": {"file_path": str(target)},
        "tool_response": _read_tr(target, text),
    }
    first = _run_hook("post", payload)
    note = first["hookSpecificOutput"]["additionalContext"]
    assert "[ctx lsp:" in note and "hello" in note
    assert "def: src/mod.py:1" in note

    # Repeat Read -> deduped (0 bytes)
    assert _run_hook("post", payload) == {}


def test_antigravity_post_tool_use_stages_and_pre_invocation_drains_once(ws):
    assert lsp.explore_symbol(ws, "src/mod.py", 1, 5, timeout=2.0, warm_only=False) is not None
    grep_res = _run_hook(
        "post",
        {
            "tool_name": "grep_search",
            "cwd": str(ws),
            "conversationId": "agy-s1",
            "tool_input": {"Query": "hello", "SearchPath": str(ws / "src")},
            "tool_response": "src/mod.py:1:def hello(name):\n",
        },
        flavor="antigravity",
    )
    assert grep_res == {}

    pre_inv_1 = _run_hook(
        "pre_invocation",
        {
            "hookEventName": "PreInvocation",
            "cwd": str(ws),
            "conversationId": "agy-s1",
            "workspacePaths": [str(ws)],
        },
        flavor="antigravity",
    )
    steps = pre_inv_1.get("injectSteps", [])
    assert len(steps) == 1
    assert "[ctx lsp:" in steps[0]["ephemeralMessage"]
    assert "hello" in steps[0]["ephemeralMessage"]

    # Drained once -> second PreInvocation emits nothing
    pre_inv_2 = _run_hook(
        "pre_invocation",
        {
            "hookEventName": "PreInvocation",
            "cwd": str(ws),
            "conversationId": "agy-s1",
            "workspacePaths": [str(ws)],
        },
        flavor="antigravity",
    )
    assert pre_inv_2 == {}


def test_toggles_private_ledger_hygiene_and_redaction(ws, state_home, monkeypatch):
    assert lsp.explore_symbol(ws, "src/mod.py", 1, 5, timeout=2.0, warm_only=False) is not None

    # 1. Config & env toggles
    monkeypatch.setenv("CTX_EXPLORATION_LSP", "0")
    assert _run_hook(
        "post",
        {
            "tool_name": "Grep",
            "cwd": str(ws),
            "session_id": "s-tog1",
            "tool_input": {"pattern": "hello"},
            "tool_response": {"mode": "files_with_matches", "filenames": ["src/mod.py"]},
        },
    ) == {}
    monkeypatch.delenv("CTX_EXPLORATION_LSP")

    monkeypatch.setenv("CTX_LSP", "off")
    assert explore_lsp.enrich_grep(
        str(ws),
        "hello",
        tool_input={"pattern": "hello"},
        tool_response={"mode": "files_with_matches", "filenames": ["src/mod.py"]},
        stdout="",
        session_id="s-tog2",
    ) is None
    monkeypatch.delenv("CTX_LSP")

    (ws / "ctx.toml").write_text("version = 1\n[guard]\nexploration_lsp = false\n", encoding="utf-8")
    assert _run_hook(
        "post",
        {
            "tool_name": "Grep",
            "cwd": str(ws),
            "session_id": "s-tog3",
            "tool_input": {"pattern": "hello"},
            "tool_response": {"mode": "files_with_matches", "filenames": ["src/mod.py"]},
        },
    ) == {}

    # Restore enabled and emit once to verify private ledger placement
    (ws / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    out = _run_hook(
        "post",
        {
            "tool_name": "Grep",
            "cwd": str(ws),
            "session_id": "s-priv",
            "tool_input": {"pattern": "hello"},
            "tool_response": {"mode": "files_with_matches", "filenames": ["src/mod.py"]},
        },
    )
    assert "[ctx lsp:" in out["hookSpecificOutput"]["additionalContext"]
    ledger_path = Path(session_reads_dir(str(ws), explore_lsp.LEDGER_FILENAME))
    assert ledger_path.is_file()
    assert state_home in ledger_path.parents
    assert not (ws / ".ctx-session-reads" / explore_lsp.LEDGER_FILENAME).exists()

    # 2. Secret redaction inside hover text
    hit = explore_lsp.GrepHit(
        rel="src/mod.py", line=1, col=5, text="def hello(name):",
        is_def_like=True, is_test=False, is_comment=False,
    )
    card = explore_lsp._format_symbol_card(
        "pyright",
        "hello",
        hit,
        {
            "definitions": [("src/mod.py", 1, "def hello(name):")],
            "hover": "def hello(token='ghp_1234567890abcdef1234567890abcdef1234')",
            "refs": [],
            "total_refs": 0,
            "ref_files": 0,
        },
    )
    assert card is not None
    assert "ghp_1234567890" not in card


def test_navigation_nudge_suppressed_with_lsp_and_preserved_when_off(ws, monkeypatch):
    assert lsp.explore_symbol(ws, "src/mod.py", 1, 5, timeout=2.0, warm_only=False) is not None

    # 3 distinct symbol greps: third replaces CTX_NAV_GOVERNOR with warm LSP card.
    for sym in ("alpha", "beta"):
        _run_hook(
            "post",
            {
                "tool_name": "Grep",
                "cwd": str(ws),
                "session_id": "s-nav",
                "tool_input": {"pattern": sym},
                "tool_response": {"mode": "files_with_matches", "filenames": []},
            },
        )
    third = _run_hook(
        "post",
        {
            "tool_name": "Grep",
            "cwd": str(ws),
            "session_id": "s-nav",
            "tool_input": {"pattern": "hello"},
            "tool_response": {"mode": "files_with_matches", "filenames": ["src/mod.py"]},
        },
    )
    ctx_note = third["hookSpecificOutput"]["additionalContext"]
    assert "[ctx lsp:" in ctx_note
    assert "CTX_NAV_GOVERNOR" not in ctx_note

    # When exploration LSP is disabled, CTX_NAV_GOVERNOR still fires on 3rd symbol.
    monkeypatch.setenv("CTX_EXPLORATION_LSP", "0")
    ws2 = ws.parent / "proj2"
    (ws2 / "src").mkdir(parents=True)
    (ws2 / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    for sym in ("alpha", "beta"):
        _run_hook(
            "post",
            {
                "tool_name": "Grep",
                "cwd": str(ws2),
                "session_id": "s-nav2",
                "tool_input": {"pattern": sym},
                "tool_response": {"mode": "files_with_matches", "filenames": []},
            },
        )
    third_off = _run_hook(
        "post",
        {
            "tool_name": "Grep",
            "cwd": str(ws2),
            "session_id": "s-nav2",
            "tool_input": {"pattern": "hello"},
            "tool_response": {"mode": "files_with_matches", "filenames": []},
        },
    )
    assert "CTX_NAV_GOVERNOR" in third_off["hookSpecificOutput"]["additionalContext"]


def test_over_budget_grep_preserves_canonical_digest_determinism_and_budget(ws, monkeypatch):
    assert lsp.explore_symbol(ws, "src/mod.py", 1, 5, timeout=2.0, warm_only=False) is not None
    lines = ["src/mod.py:1:def hello(name):"] + [f"src/other.py:2:# pad {i:04d} {'x' * 70}" for i in range(400)]
    big_stdout = "\n".join(lines) + "\n"
    payload = {
        "tool_name": "Bash",
        "cwd": str(ws),
        "session_id": "s-big",
        "tool_input": {"command": "rg -n hello src/"},
        "tool_response": {"stdout": big_stdout, "stderr": "", "interrupted": False},
    }

    monkeypatch.setenv("CTX_EXPLORATION_LSP", "0")
    out_off = _run_hook("post", payload)
    digest_off = out_off["hookSpecificOutput"]["updatedToolOutput"]["stdout"]

    monkeypatch.setenv("CTX_EXPLORATION_LSP", "1")
    out_on = _run_hook("post", payload)
    hso_on = out_on["hookSpecificOutput"]
    digest_on = hso_on["updatedToolOutput"]["stdout"]

    assert digest_on == digest_off
    assert "[ctx lsp:" in hso_on["additionalContext"]
    total_emitted = (
        len(json.dumps(hso_on["updatedToolOutput"], ensure_ascii=False).encode("utf-8"))
        + len(hso_on["additionalContext"].encode("utf-8"))
    )
    assert total_emitted <= 16384


def test_adversarial_binary_symlink_escape_and_concurrent_threads(ws, tmp_path):
    assert lsp.explore_symbol(ws, "src/mod.py", 1, 5, timeout=2.0, warm_only=False) is not None
    from ctx.workspace import resolve_workspace

    # 1. Binary / invalid UTF-8 inputs do not crash
    assert explore_lsp.enrich_read(
        str(ws), "src/mod.py", start_line=1, end_line=10, content="abc\x00def", session_id="bin"
    ) is None

    bin_py = ws / "src" / "binfile.py"
    bin_py.write_bytes(b"\xff\xfe\x00binary")
    assert explore_lsp.enrich_read(
        str(ws), "src/binfile.py", start_line=1, end_line=10, content="", session_id="bin2"
    ) is None

    # 2. Symlink escape in grep output is rejected
    outside = tmp_path / "secret_target.py"
    outside.write_text("def hello(): pass\n", encoding="utf-8")
    (ws / "src" / "escape.py").symlink_to(outside)
    assert explore_lsp.extract_best_grep_hit(
        resolve_workspace(str(ws)),
        "hello",
        {"pattern": "hello"},
        {"mode": "content", "filenames": [], "content": "src/escape.py:1:def hello(): pass\n"},
        "src/escape.py:1:def hello(): pass\n",
    ) is None

    # 3. Concurrent threads hammering enrich_grep / enrich_read / bump_edit_epoch
    def _worker(idx: int) -> None:
        if idx % 3 == 0:
            explore_lsp.bump_edit_epoch(str(ws), f"t-{idx}")
        elif idx % 3 == 1:
            explore_lsp.enrich_grep(
                str(ws),
                "hello",
                tool_input={"pattern": "hello"},
                tool_response={"mode": "files_with_matches", "filenames": ["src/mod.py"]},
                stdout="",
                session_id=f"t-{idx % 2}",
            )
        else:
            explore_lsp.enrich_read(
                str(ws),
                "src/mod.py",
                start_line=1,
                end_line=5,
                content=(ws / "src" / "mod.py").read_text(encoding="utf-8"),
                session_id=f"t-{idx % 2}",
            )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_worker, range(32)))

    ledger_path = Path(session_reads_dir(str(ws), explore_lsp.LEDGER_FILENAME))
    doc = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert isinstance(doc.get("edit_epoch"), int) and doc["edit_epoch"] >= 1


def test_compact_hover_multiline_pyright_signature_and_self_def_exclusion():
    raw_hover = (
        "```python\n"
        "(function) def add_scaled(\n"
        "    a: int,\n"
        "    b: int,\n"
        "    factor: int = 2\n"
        ") -> int\n"
        "```\n\n"
        "Scale sum of integers."
    )
    assert explore_lsp._compact_hover(raw_hover) == (
        "(function) def add_scaled(a: int, b: int, factor: int = 2) -> int"
    )
    hit = explore_lsp.GrepHit(
        rel="pkg/caller.py", line=2, col=7, text="RES = add_scaled(3, 4)",
        is_def_like=False, is_test=False, is_comment=False,
    )
    card = explore_lsp._format_symbol_card(
        "pyright-langserver",
        "add_scaled",
        hit,
        {
            "definitions": [("pkg/mathops.py", 1, "def add_scaled(a: int, b: int, factor: int = 2) -> int:")],
            "hover": raw_hover,
            "refs": [
                ("pkg/mathops.py", 1, "def add_scaled(a: int, b: int, factor: int = 2) -> int:"),
                ("pkg/caller.py", 2, "RES = add_scaled(3, 4)"),
            ],
            "total_refs": 2,
            "ref_files": 2,
        },
    )
    assert card is not None
    assert "(function) def add_scaled(a: int, b: int, factor: int = 2) -> int" in card
    assert "refs: 1 semantic (1 files): pkg/caller.py:2" in card
    assert "pkg/mathops.py:1\nrefs" not in card and "pkg/caller.py:2, pkg/mathops.py:1" not in card
    assert "  pkg/caller.py:2: RES = add_scaled(3, 4)" in card


def test_session_start_triggers_nonblocking_lsp_warmup_with_zero_bloat(ws):
    res = _run_hook(
        "pre_invocation",
        {"cwd": str(ws), "session_id": "s-session-warm"},
        flavor="claude-code",
    )
    assert res == {"continue": True}
    _wait_warm(ws, "src/mod.py")


def test_symbol_card_prioritizes_non_import_call_sites_and_snippets():
    hit = explore_lsp.GrepHit(
        rel="pkg/api.py", line=1, col=5, text="def compute_fee(amount: int) -> int:",
        is_def_like=True, is_test=False, is_comment=False,
    )
    card = explore_lsp._format_symbol_card(
        "pyright-langserver",
        "compute_fee",
        hit,
        {
            "definitions": [("pkg/api.py", 1, "def compute_fee(amount: int) -> int:")],
            "hover": "(function) def compute_fee(amount: int) -> int",
            "refs": [
                ("pkg/a.py", 1, "from pkg.api import compute_fee"),
                ("pkg/a.py", 9, "return compute_fee(total)"),
                ("pkg/b.py", 1, "from pkg.api import compute_fee"),
                ("pkg/b.py", 12, "fee = compute_fee(subtotal)"),
                ("pkg/c.py", 1, "from pkg.api import compute_fee"),
                ("pkg/c.py", 8, "out = compute_fee(500)"),
            ],
            "total_refs": 6,
            "ref_files": 3,
        },
    )
    assert card is not None
    assert len(card.encode("utf-8")) <= explore_lsp.MAX_CARD_BYTES
    assert "refs: 6 semantic (3 files): pkg/a.py:9, pkg/b.py:12, pkg/c.py:8" in card
    assert "  pkg/a.py:9: return compute_fee(total)" in card
    assert "  pkg/b.py:12: fee = compute_fee(subtotal)" in card
    assert "  pkg/c.py:8: out = compute_fee(500)" in card


def test_warm_workspace_prefers_nonempty_code_over_empty_init(tmp_path, monkeypatch):
    monkeypatch.setenv("CTX_LSP", "1")
    monkeypatch.delenv("CTX_EXPLORATION_LSP", raising=False)
    monkeypatch.delenv("CTX_LSP_REUSE", raising=False)

    ws_a = tmp_path / "with_code"
    (ws_a / "src" / "pkg").mkdir(parents=True)
    (ws_a / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    (ws_a / "src" / "__init__.py").write_text("", encoding="utf-8")
    (ws_a / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (ws_a / "src" / "pkg" / "core.py").write_text("def f() -> int:\n    return 1\n", encoding="utf-8")

    ws_b = tmp_path / "only_init"
    (ws_b / "src").mkdir(parents=True)
    (ws_b / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    (ws_b / "src" / "__init__.py").write_text("", encoding="utf-8")

    seeded: list[tuple[Path, str]] = []
    monkeypatch.setattr(explore_lsp.lsp, "server_for", lambda lang: ["fake-lsp"] if lang == "python" else None)
    monkeypatch.setattr(explore_lsp.lsp, "warm_for_file", lambda root, rel: seeded.append((Path(root), rel)) or True)

    assert explore_lsp.warm_workspace(ws_a) is True
    assert explore_lsp.warm_workspace(ws_b) is True
    assert seeded == [(ws_a.resolve(), "src/pkg/core.py"), (ws_b.resolve(), "src/__init__.py")]


def test_symbol_card_includes_five_distinct_callers_and_fast_skips_non_code(ws, monkeypatch):
    hit = explore_lsp.GrepHit(
        rel="pkg/api.py", line=1, col=5, text="def price_item(x: int) -> int:",
        is_def_like=True, is_test=False, is_comment=False,
    )
    refs = []
    for mod in ("a", "b", "c", "d", "e"):
        refs.append((f"pkg/{mod}.py", 1, "from pkg.api import price_item"))
        refs.append((f"pkg/{mod}.py", 8, "return price_item(subtotal)"))
    card = explore_lsp._format_symbol_card(
        "pyright-langserver",
        "price_item",
        hit,
        {
            "definitions": [("pkg/api.py", 1, "def price_item(x: int) -> int:")],
            "hover": "(function) def price_item(x: int) -> int",
            "refs": refs,
            "total_refs": len(refs),
            "ref_files": 5,
        },
    )
    assert card is not None
    assert len(card.encode("utf-8")) <= explore_lsp.MAX_CARD_BYTES
    for mod in ("a", "b", "c", "d", "e"):
        assert f"pkg/{mod}.py:8" in card

    from ctx.workspace import resolve_workspace

    workspace = resolve_workspace(str(ws))
    rel_calls: list[str] = []

    monkeypatch.setattr(explore_lsp, "safe_workspace_rel", lambda root, raw_path, ws=None: rel_calls.append(raw_path))
    assert explore_lsp._safe_code_rel(workspace, "notes/audit_00.md") is None
    assert rel_calls == []
