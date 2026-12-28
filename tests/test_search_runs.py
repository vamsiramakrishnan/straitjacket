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


def test_a_capture_that_lost_its_middle_is_named_even_without_a_match(state_home, workspace_dir):
    import sys

    from ctx.execution import run_capture

    (workspace_dir / "ctx.toml").write_text("version = 1\n[store]\nmax_capture_bytes = 65536\n", encoding="utf-8")
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    run_capture(ws, [sys.executable, "-c", "for i in range(20000): print('line %05d value' % i)"], store=store)
    for tokens in (["line 10000"], ["line 10000", "line 00002"]):
        out = search(store, ws, "runs:", tokens, mode_all=len(tokens) > 1)
        assert "0 matches" in out and "1 searched only in part" in out and "not stored: run:" in out
    out = search(store, ws, "runs:", ["line 19998"])
    assert "L19999: line 19998 value" in out and "1 searched only in part" in out


def test_a_run_whose_bytes_are_gone_is_not_counted_as_searched(env):
    ws, store, save = env
    save(["make"], "needle\n")
    rid = save(["gone"], "needle too\n")
    blob = store.get_manifest(store.resolve_id(rid, kinds=("run",)))["streams"]["stdout"]["blob"]
    store.blob_path(blob.removeprefix("sha256:")).unlink()
    out = search(store, ws, "runs:", ["needle"])
    assert "1 matches in 1 of 1 runs searched · 1 runs no longer readable" in out


def test_many_matches_on_one_long_line_stay_fast():
    import re
    import time

    from ctx._retrieval.runs import _hit_lines

    text = "a\n" + "x" * 2_000_000 + "\nx"   # looking back from each match takes ~30 s
    started = time.perf_counter()
    assert _hit_lines(text, [re.compile("x")]) == [0 + 2, len(text) - 1]
    assert time.perf_counter() - started < 5
