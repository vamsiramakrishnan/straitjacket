"""`ctx search runs:`: one search across every saved output."""

from __future__ import annotations

import pytest

from conftest import make_store, make_ws
from ctx.digest import digest_output
from ctx.retrieval import RetrievalError, search


@pytest.fixture()
def env(state_home, workspace_dir):
    ws = make_ws(workspace_dir)
    store = make_store(ws)

    def save(argv, text, **kw):
        return digest_output(store, ws, argv[0], text, argv=argv, **kw)[1]

    return ws, store, save


def test_finds_the_run_and_the_line(env):
    ws, store, save = env
    save(["make"], "all fine\n")
    rid = save(["pytest", "-q"], "ok\nTimeoutError: db\n", is_error=True)
    out = search(store, ws, "runs:", ["Timeout"])
    assert f"run:{rid} · exit 1 · pytest -q\n  L2: TimeoutError: db" in out
    assert "1 matches in 1 of 2 runs searched" in out


def test_filters_select_runs_and_can_stand_alone(env):
    ws, store, save = env
    a = save(["pytest"], "boom\n", is_error=True)
    b = save(["make"], "boom\n\n", is_error=False)
    assert f"run:{a}" in (o := search(store, ws, "runs:", ["cmd:pytest"])) and f"run:{b}" not in o
    assert f"run:{b}" in (o := search(store, ws, "runs:", ["exit:0", "boom"])) and f"run:{a}" not in o
    assert f"run:{a}" in (o := search(store, ws, "runs:", ["exit:fail"])) and f"run:{b}" not in o
    with pytest.raises(RetrievalError):
        search(store, ws, "runs:", ["exit:maybe"])


def test_same_output_is_one_block_and_totals_are_stated(env):
    ws, store, save = env
    for i in range(3):
        save(["cat", f"f{i}"], "needle\n" * 5)
    out = search(store, ws, "runs:", ["needle"])
    assert out.count("\nrun:") == 1 and "same output in 2 more" in out and "5 matches" in out
    for i in range(12):
        save(["job", str(i)], f"needle {i}\n" * 4)
    out = search(store, ws, "runs:", ["needle"])
    assert out.count("\n  L") == 8 and "matches in 13 of 15 runs searched · 5 matching runs not shown" in out


def test_secrets_stay_hidden(env):
    ws, store, save = env
    save(["env"], "x\ntoken ghp_" + "a1B2" * 10 + "\n-----BEGIN RSA PRIVATE KEY-----\nMIIabc123\n-----END RSA PRIVATE KEY-----\n")
    out = search(store, ws, "runs:", ["token", "MII"])
    assert "a1B2a1B2" not in out and "MIIabc123" not in out


def test_what_was_not_read_is_counted(env, monkeypatch):
    from ctx._retrieval import runs

    ws, store, save = env
    for i in range(3):
        save(["c", str(i)], f"needle {i}\n" + "x" * 100)
    monkeypatch.setattr(runs, "SCAN_MAX_BYTES", 150)
    assert "1 of 1 runs searched · 2 older runs not read" in search(store, ws, "runs:", ["needle"])


def test_the_hook_treats_it_as_reading_the_store():
    from ctx import hook

    assert hook._printed_read("search", ["runs:", "x"]) == ("store", [])
    assert hook._printed_read("search", ["runs:", "x", "--glob", "a"])[0] == "path"
