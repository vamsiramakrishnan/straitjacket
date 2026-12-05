"""Acceptance: the universal emission gate (ctx.hook._emission_gate).

An over-budget PostToolUse tool result is replaced by a bounded digest carrying
a WORKING `ctx get` retrieval ref; under-budget results pass through
byte-identically. Claude-code flavor only. Fail-open throughout.
"""

import io
import json
import subprocess
import sys

import pytest
from ctx.sessiondir import session_reads_path

pytestmark = pytest.mark.sj_canary


@pytest.fixture()
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("CTX_STATE_HOME", str(tmp_path / "state"))
    d = tmp_path / "proj"
    d.mkdir()
    (d / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "."], cwd=d, check=True)
    return d


def _run_post(payload: dict, flavor: str = "claude-code") -> dict:
    from ctx import hook

    stdin, stdout = sys.stdin, sys.stdout
    sys.stdin = io.StringIO(json.dumps(payload))
    sys.stdout = io.StringIO()
    try:
        hook.main_post_tool_use(flavor)
        out = sys.stdout.getvalue()
    finally:
        sys.stdin, sys.stdout = stdin, stdout
    return json.loads(out)


def _big_json(n=60) -> str:
    return json.dumps([{"sha": f"c{i:04d}", "msg": "x" * 400, "n": i} for i in range(n)])


def _mcp_payload(ws, text, tool="mcp__github__list_commits") -> dict:
    return {"tool_name": tool, "cwd": str(ws), "tool_response": [{"type": "text", "text": text}]}


def test_under_threshold_passes_through(ws):
    d = _run_post({"tool_name": "Bash", "cwd": str(ws),
                   "tool_response": {"stdout": "small ok", "stderr": ""}})
    assert d == {}  # byte-identical no-op


@pytest.mark.parametrize("reported_error", [False, True])
def test_codex_containment_distinguishes_tool_error_and_preserves_retrieval(ws, reported_error):
    import re
    from ctx.retrieval import Selector, get
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    text = _big_json()
    payload = {"tool_name": "webrun", "cwd": str(ws),
               "tool_response": {"isError": reported_error,
                                 "content": [{"type": "text", "text": text}]}}
    result = _run_post(payload, flavor="codex")
    assert result["decision"] == "block"
    reason = result["reason"]
    assert reason.startswith("[ctx output-contained] capture=stored;")
    expected = "reported_error" if reported_error else "not_reported"
    assert f"tool_error={expected}" in reason
    assert "before retrying" in reason
    assert "check which later calls ran" in reason
    ref = re.search(r"run:([0-9a-f]{12})", reason)
    assert ref
    workspace = resolve_workspace(str(ws))
    recovered = get(Store(workspace.workspace_id), workspace,
                    f"run:{ref[1]}#stdout", Selector(json_pointer="/0"))
    assert json.loads(recovered[recovered.index("{"):])["sha"] == "c0000"
    # ctx's own contained output is not re-gated when ctx is what ran; the
    # header alone (which any tool could print) no longer earns that trust.
    rerun = {"tool_name": "Bash", "cwd": str(ws), "tool_input": {"command": f"ctx get run:{ref[1]}"},
             "tool_response": reason + "x" * 40000}
    assert _run_post(rerun, flavor="codex") == {}
    assert _run_post(_mcp_payload(ws, reason + "x" * 40000), flavor="codex")["decision"] == "block"


def test_codex_gate_failure_is_not_reported_as_stored(ws, monkeypatch):
    from ctx import hook

    def fail(*args):
        raise RuntimeError("capture unavailable")

    monkeypatch.setattr(hook, "_emission_gate", fail)
    result = _run_post(_mcp_payload(ws, _big_json()), flavor="codex")
    assert "gate-failed" in result["reason"]
    assert "capture=stored" not in result["reason"]


def test_over_threshold_replaces_with_digest(ws):
    d = _run_post(_mcp_payload(ws, _big_json()))
    hso = d["hookSpecificOutput"]
    assert hso["hookEventName"] == "PostToolUse"
    uto = hso["updatedToolOutput"]
    assert "[ctx run:" in uto and "ctx get run:" in uto
    assert "records (head):" in uto  # json/v1 head-N fired
    assert len(uto.encode()) < len(_big_json().encode()) // 4  # real compression


def test_replacement_is_deterministic(ws):
    a = _run_post(_mcp_payload(ws, _big_json()))
    b = _run_post(_mcp_payload(ws, _big_json()))
    assert a == b  # content-addressed id is a pure function of (bytes, tool)


def test_retrieval_ref_resolves_to_original(ws):
    text = _big_json()
    d = _run_post(_mcp_payload(ws, text))
    uto = d["hookSpecificOutput"]["updatedToolOutput"]
    # pull run:<short> out of the digest header
    import re

    m = re.search(r"run:([0-9a-f]{12})", uto)
    assert m
    short = m.group(1)
    from ctx.retrieval import Selector, get
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    wsp = resolve_workspace(str(ws))
    store = Store(wsp.workspace_id)
    out = get(store, wsp, f"run:{short}#stdout", Selector(json_pointer="/0"))
    # retrieval prepends a 2-line header ([ctx get …] / selector: …)
    payload = out[out.index("{"):]
    rec0 = json.loads(payload)
    assert rec0["sha"] == json.loads(text)[0]["sha"]  # exact first record recovered


def test_idempotence_guard_skips_own_digest(ws):
    # A tool result that is already a ctx digest must not be re-digested.
    # Trusted because ctx is what ran, not because the output says so.
    d = _run_post({"tool_name": "Bash", "cwd": str(ws), "tool_input": {"command": "ctx run -- make"},
                   "tool_response": "[ctx run:abcdef012345 profile=json/v1]\n" + "y" * 40000})
    assert d == {}


def test_ctx_tools_are_never_digested(ws):
    d = _run_post({"tool_name": "mcp__ctx__ctx", "cwd": str(ws),
                   "tool_response": _big_json()})
    assert d == {}


def test_antigravity_flavor_never_replaces(ws):
    # Antigravity's published PostToolUse contract permits exactly one output,
    # `{}` — no replacement and no nudge. Over-threshold must still emit it.
    d = _run_post(_mcp_payload(ws, _big_json(), tool="grep_search"), flavor="antigravity")
    assert d == {}


def test_error_result_gets_larger_budget(ws):
    # A failing result is evidence: its digest budget is scaled up. Compare a
    # log-shaped payload digested as success vs error; error digest >= success.
    log = "\n".join(f"2026-07-18T00:00:{i:02d}Z ERROR something failed n={i}" for i in range(4000))
    ok = _run_post({"tool_name": "Bash", "cwd": str(ws),
                    "tool_response": {"stdout": log, "stderr": ""}})
    err = _run_post({"tool_name": "Bash", "cwd": str(ws), "is_error": True,
                     "tool_response": {"stdout": log, "stderr": ""}})
    # Bash's result is an object, so the digest is fitted into its stdout
    # (Claude Code ignores a replacement that does not match the tool's shape).
    ok_uto = ok["hookSpecificOutput"]["updatedToolOutput"]["stdout"]
    err_uto = err["hookSpecificOutput"]["updatedToolOutput"]["stdout"]
    assert len(err_uto) >= len(ok_uto)


def test_named_test_flood_is_typed_and_disables_next_speculation(ws):
    """PostToolUse closes the speculative-native loop with wire truth."""
    from ctx import reflex

    command = "pytest tests/test_api.py::test_health -q"
    failure = "\n".join(
        [
            "============================= test session starts =============================",
            "_______________________________ test_health ________________________________",
            "E   AssertionError: unhealthy",
            "tests/test_api.py:42: AssertionError",
            "=========================== short test summary info ===========================",
            "FAILED tests/test_api.py::test_health - AssertionError: unhealthy",
            "============================== 1 failed in 0.01s ==============================",
        ]
        + [f"diagnostic filler {i}: {'x' * 80}" for i in range(400)]
    )
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "cwd": str(ws),
        "is_error": True,
        "tool_response": {"stdout": failure, "stderr": ""},
    }
    d = _run_post(payload)
    rendered = d["hookSpecificOutput"]["updatedToolOutput"]["stdout"]
    assert "profile=pytest/" in rendered
    assert "test_api.py::test_health" in rendered
    assert reflex.steering_would_bypass(ws, command) is False


def test_small_named_test_result_remains_byte_identical(ws):
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "pytest tests/test_api.py::test_health -q"},
        "cwd": str(ws),
        "tool_response": {"stdout": "1 passed in 0.01s\n", "stderr": ""},
    }
    assert _run_post(payload) == {}
    rows = [
        json.loads(line)
        for line in (session_reads_path(ws, "steering-decisions.jsonl"))
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert rows[-1]["event"] == "steering_result"
    assert rows[-1]["gated"] is False
    assert rows[-1]["raw_bytes"] == len("1 passed in 0.01s\n".encode())


def test_mixed_content_blocks_persisted_losslessly(ws):
    # A mixed [big text + image] result must not silently drop the image:
    # the persisted artifact must contain it (lossless-on-disk). Regression
    # for the review-panel finding at hook.py:_normalize_tool_response.
    from ctx.hook import _normalize_tool_response

    img = "A" * 2000  # stand-in base64 blob
    tr = [{"type": "text", "text": "x" * 20000}, {"type": "image", "data": img}]
    stdout, _ = _normalize_tool_response(tr)
    assert img in stdout  # the image block survived into what gets persisted
    # all-text still takes the clean join path (no json wrapping)
    txt, _ = _normalize_tool_response([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}])
    assert txt == "a\nb"


def test_ctx_retrieval_output_not_redigested(ws):
    # A large `ctx get` slice run via Bash starts with "[ctx get …]"; the
    # recursion guard must let it pass through untouched (not re-digest it).
    for header in ("[ctx get run:abc123#stdout]", "[ctx search run:abc123]", "[ctx stats run:abc123]"):
        d = _run_post({"tool_name": "Bash", "cwd": str(ws),
                       "tool_input": {"command": "ctx get run:abc123#stdout --lines 1:4000"},
                       "tool_response": {"stdout": header + "\n" + "z" * 40000, "stderr": ""}})
        assert d == {}, header


def test_fail_open_on_garbage(ws):
    # Missing tool_response, non-dict, unresolvable — all yield {} not a crash.
    assert _run_post({"tool_name": "Bash", "cwd": str(ws)}) == {}
    assert _run_post({"cwd": str(ws), "tool_response": None}) == {}


def test_antigravity_captures_even_though_it_cannot_substitute(ws):
    """Antigravity's PostToolUse cannot replace a result, but the bytes are
    still worth storing: the flood reaches the transcript either way, and a
    stored artifact at least keeps an address so `ctx get` can resolve it
    afterwards. Telemetry must stay honest about that — no saving is booked,
    because none happened."""
    from ctx.retrieval import telemetry_summary
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    big = "NEEDLE-XYZ\n" + ("filler\n" * 20000)
    d = _run_post({"tool_name": "run_command", "cwd": str(ws),
                   "tool_response": {"stdout": big, "stderr": ""}},
                  flavor="antigravity")
    assert d == {}  # the only legal output on this host

    w = resolve_workspace(str(ws))
    store = Store(w.workspace_id, retention_days=w.config.store.retention_days)
    totals = telemetry_summary(store)
    assert totals["events"] >= 1
    assert totals["raw_bytes"] > 0
    # raw == emitted: the digest never replaced anything, so the ledger books
    # zero tokens avoided rather than crediting a containment that didn't occur.
    assert totals["emitted_bytes"] == totals["raw_bytes"]
    assert totals["est_tokens_avoided"] == 0
