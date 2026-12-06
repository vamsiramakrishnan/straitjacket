"""The working budget: output trimming follows absolute prompt tokens.

v1.3.0 read the real 1M window of Opus/Sonnet/Haiku 5.5, which moved every
trimming rule (guard budgets, ``ctx run`` inline cap, ``ctx get`` budget,
digest engagement, opt-in rescue) from about 140K prompt tokens to 700K. The
proxy now also writes ``budget_pct`` against ``min(window, 200K)``; trimming
reads that, while ``window_pct`` stays the real window for warnings."""

from __future__ import annotations

import json

import pytest

from ctx import proxywindow
from ctx.proxywindow import budget_pct, working_budget_cap, working_budget_tokens


@pytest.fixture(autouse=True)
def _no_override(monkeypatch):
    monkeypatch.delenv(proxywindow.WORKING_BUDGET_ENV, raising=False)
    monkeypatch.delenv("CTX_WINDOW_FILE", raising=False)


def test_default_budget_caps_a_1m_window_at_200k():
    assert working_budget_tokens(1_000_000) == 200_000
    assert working_budget_tokens(200_000) == 200_000
    assert working_budget_tokens(128_000) == 128_000  # never above the window


@pytest.mark.parametrize("raw,cap", [("window", None), ("0", None), ("400000", 400_000),
                                     ("400_000", 400_000), ("junk", 200_000), ("-5", 200_000)])
def test_override(monkeypatch, raw, cap):
    monkeypatch.setenv(proxywindow.WORKING_BUDGET_ENV, raw)
    assert working_budget_cap() == cap
    assert working_budget_tokens(1_000_000) == (1_000_000 if cap is None else cap)


def test_budget_pct_prefers_the_proxy_value_then_recomputes_then_falls_back():
    assert budget_pct({"budget_pct": 125.0, "window_pct": 25.0}) == 125.0
    # an older proxy or a gateway: recomputed from tokens and the limit
    assert budget_pct({"last_input_tokens": 250_000, "context_limit": 1_000_000,
                       "window_pct": 25.0}) == 125.0
    assert budget_pct({"window_pct": 42.0}) == 42.0  # nothing else to go on
    assert budget_pct({}) is None and budget_pct({"window_pct": "x"}) is None


def _observe(tmp_path, model, prompt_tokens):
    from ctx.proxy import _Observer

    tmp_path.mkdir(parents=True, exist_ok=True)
    obs = _Observer(tmp_path, "ws_test")
    obs._write_window({"model": model}, {"input_tokens": prompt_tokens}, False)
    return obs, json.loads((tmp_path / "window.json").read_text())


def test_proxy_writes_both_numbers_for_a_1m_model(tmp_path):
    obs, doc = _observe(tmp_path, "claude-sonnet-5-5", 250_000)
    assert doc["context_limit"] == 1_000_000 and doc["window_pct"] == 25.0
    assert doc["working_budget"] == 200_000 and doc["budget_pct"] == 125.0
    assert obs.last_budget_pct == 125.0 and obs.last_window_pct == 25.0


def test_proxy_numbers_agree_on_a_200k_model(tmp_path):
    _, doc = _observe(tmp_path, "claude-sonnet-4-5", 150_000)
    assert doc["window_pct"] == doc["budget_pct"] == 75.0


def _ws_with_window(tmp_path, doc):
    from ctx.proxywindow import PROXY_SUBDIR, WINDOW_FILENAME
    from ctx.sessiondir import session_reads_dir

    path = session_reads_dir(tmp_path, PROXY_SUBDIR, WINDOW_FILENAME)
    import os

    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh)
    return str(tmp_path)


def test_guard_tightens_on_budget_pressure_and_hints_on_the_real_window(tmp_path):
    from ctx import hook

    ws = _ws_with_window(tmp_path, {"window_pct": 25.0, "budget_pct": 125.0,
                                    "context_limit": 1_000_000, "last_input_tokens": 250_000})
    policy = {"window_pressure_pct": 70, "max_inline_bytes": 16384}
    tight = hook._apply_window_pressure(policy, ws)
    assert tight["max_inline_bytes"] == 4096  # floor: a quarter
    assert "working budget 125% full (window 25%)" in tight["_window_note"]
    assert "consider ctx checkpoint" not in tight["_window_note"]  # the window is 25% full


def test_guard_note_is_unchanged_when_the_window_is_the_budget(tmp_path):
    from ctx import hook

    ws = _ws_with_window(tmp_path, {"window_pct": 84.0, "budget_pct": 84.0})
    tight = hook._apply_window_pressure({"window_pressure_pct": 70}, ws)
    assert tight["_window_note"] == " (consider ctx checkpoint) [window 84% full — budgets tightened]"


def test_window_override_restores_full_window_trimming(tmp_path, monkeypatch):
    monkeypatch.setenv(proxywindow.WORKING_BUDGET_ENV, "window")
    _, doc = _observe(tmp_path, "claude-opus-5-5", 250_000)
    assert doc["budget_pct"] == doc["window_pct"] == 25.0


def test_rescue_runs_on_budget_pressure(tmp_path):
    from ctx.rescue import RescueState

    obs, _ = _observe(tmp_path / "p", "claude-opus-5-5", 150_000)
    rs = RescueState(tmp_path / "r", threshold_pct=70, keep_recent=1, min_block_bytes=1024)
    msgs = [{"role": "user", "content": "task"}]
    for i in range(3):
        msgs.append({"role": "assistant", "content": [
            {"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {}}]})
        msgs.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"t{i}", "content": "x" * 4000}]})
    body = json.dumps({"messages": msgs}).encode()
    assert obs.last_window_pct == 15.0  # the window alone would not open an epoch
    _, n = rs.maybe_rescue(body, obs.last_budget_pct)
    assert n == 2


# A gateway's own window_pct on a window no larger than the budget is what
# 1.3.0 trimmed on; recomputing from context_tokens overrode it (rounded, or
# counting more than context_tokens) and changed 200K-window sessions.
_GATEWAY_ROUNDED = {"window_pct": 70, "context_tokens": 139200, "context_limit": 200000}
_GATEWAY_COUNTS_MORE = {"window_pct": 84, "context_tokens": 100000, "context_limit": 200000}


def test_budget_pct_keeps_a_gateway_window_pct_when_the_window_is_the_budget():
    assert budget_pct(_GATEWAY_ROUNDED) == 70.0
    assert budget_pct(_GATEWAY_COUNTS_MORE) == 84.0
    # still recomputed when the window is larger than the budget
    assert budget_pct({"window_pct": 25, "context_tokens": 250_000,
                       "context_limit": 1_000_000}) == 125.0
    # and from tokens alone when there is no window_pct to keep
    assert budget_pct({"context_tokens": 139_200, "context_limit": 200_000}) == 69.6


def test_window_override_keeps_a_gateway_window_pct_on_a_1m_window(monkeypatch):
    # "window" restores 1.3.0: the gateway's number, not a recount
    monkeypatch.setenv(proxywindow.WORKING_BUDGET_ENV, "window")
    assert budget_pct({"window_pct": 26, "context_tokens": 250_000,
                       "context_limit": 1_000_000}) == 26.0


@pytest.mark.parametrize("doc,inline,note", [
    (_GATEWAY_ROUNDED, 16384, " [window 70% full — budgets tightened]"),
    (_GATEWAY_COUNTS_MORE, 11796,
     " (consider ctx checkpoint) [window 84% full — budgets tightened]"),
])
def test_guard_matches_1_3_0_on_gateway_docs_for_a_200k_window(tmp_path, doc, inline, note):
    from ctx import hook

    ws = _ws_with_window(tmp_path, doc)
    tight = hook._apply_window_pressure({"window_pressure_pct": 70, "max_inline_bytes": 16384}, ws)
    assert tight["max_inline_bytes"] == inline
    assert tight["_window_note"] == note


_HUGE = 10 ** 400  # too large for a float: float() raises OverflowError
_FIELDS = ("last_input_tokens", "context_tokens", "context_limit", "budget_pct", "window_pct")


def test_finite_number_rejects_an_int_too_large_for_a_float():
    assert proxywindow.finite_number(_HUGE) is None
    assert proxywindow.finite_number(-_HUGE) is None
    assert proxywindow.finite_number(10 ** 300) == 1e300


@pytest.mark.parametrize("doc", [{f: _HUGE} for f in _FIELDS] + [{f: _HUGE for f in _FIELDS}],
                         ids=list(_FIELDS) + ["all"])
def test_a_number_too_large_for_a_float_fails_open(tmp_path, doc):
    from ctx import hook

    assert budget_pct(doc) is None
    ws = _ws_with_window(tmp_path, doc)
    assert hook._window_pct(ws) is None
    assert hook._pressure_pcts(ws) == (None, None)
    policy = {"window_pressure_pct": 70, "max_inline_bytes": 16384}
    assert hook._apply_window_pressure(policy, ws) is policy
    # classify() runs the pressure loop unguarded; an exception there would
    # fall to the internal-error policy (allow by default) instead.
    big = tmp_path / "big.txt"
    big.write_text("x" * 20_000, encoding="utf-8")
    d = hook.classify({"tool_name": "Read", "tool_input": {"file_path": str(big)},
                       "workspacePaths": [ws], "session_id": "s-huge"})
    assert d["decision"] == "deny" and "budgets tightened" not in d["reason"]


def test_a_huge_window_number_in_a_gateway_file_is_ignored_by_stats_and_statusline(tmp_path, monkeypatch, capsys):
    """CONFIGURATION.md says such numbers fail open; the gateway readers of
    `ctx stats --session` and the status line must keep that promise."""
    from ctx import statusline
    from ctx.cli import main

    gateway = tmp_path / "gateway.json"
    gateway.write_text(json.dumps({"model": "claude-opus-5-5", "window_pct": _HUGE,
                                   "context_tokens": _HUGE, "context_limit": _HUGE}), encoding="utf-8")
    monkeypatch.setenv("CTX_WINDOW_FILE", str(gateway))
    ws = tmp_path / "ws"
    ws.mkdir()
    assert main(["--workspace", str(ws), "stats", "--session"]) == 0
    out = capsys.readouterr().out
    assert "model: claude-opus-5-5" in out and "window:" not in out and "context tokens" not in out
    line = statusline.render("claude-code", {"model": {"id": "claude-opus-5-5"}}, str(ws))
    assert "claude-opus-5-5" in line


def test_doctor_window_row_ignores_a_huge_window_number(tmp_path, monkeypatch):
    from ctx import installer
    from ctx.workspace import resolve_workspace

    gateway = tmp_path / "gateway.json"
    gateway.write_text(json.dumps({"window_pct": 50, "context_tokens": _HUGE, "context_limit": 1_000_000}),
                       encoding="utf-8")
    monkeypatch.setenv("CTX_WINDOW_FILE", str(gateway))
    ws = tmp_path / "ws"
    ws.mkdir()
    row = [c for c in installer.doctor_checks(resolve_workspace(str(ws))) if c[0] == "window telemetry"]
    assert row and "window=50%" in row[0][2] and "probe failed" not in row[0][2]


@pytest.mark.parametrize("threshold", [_HUGE, -_HUGE])
def test_a_huge_pressure_threshold_tightens_nothing_and_ladders_still_measure(tmp_path, threshold):
    from ctx import ladders
    from ctx.sessiondir import LEDGER_DIR_NAME, ledger_file

    assert proxywindow.pressure_factor(50.0, threshold) is None
    assert proxywindow.pressure_factor(_HUGE, 70) is None
    ws = _ws_with_window(tmp_path, {"window_pct": 50})
    cache = ledger_file(tmp_path / LEDGER_DIR_NAME, "guard-policy-cache.json")
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"policy": {"window_pressure_pct": threshold}}), encoding="utf-8")
    assert ladders._pressure_threshold(tmp_path) == 70  # the unusable value is skipped
    meas = ladders.measure(ws, ladders.BY_KEY["pressure"])
    assert meas["records"] == 1 and meas["rungs"]["calm"] == 1
