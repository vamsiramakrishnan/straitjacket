"""The compact delivery layout: same facts as the stored digest, fewer words."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from conftest import make_store, make_ws
from ctx.digest import digest_output
from ctx.digest.compact import compact

LOGS = sorted((Path(__file__).parent / "fixtures" / "evidence_logs").glob("*.*l*"))
LOGS = [p for p in LOGS if p.name != "index.json"]


def _full(monkeypatch, ws, store, text, **kw):
    monkeypatch.setenv("CTX_DIGEST_LAYOUT", "full")
    out = digest_output(store, ws, "tool", text, **kw)[0]
    monkeypatch.delenv("CTX_DIGEST_LAYOUT")
    return out


@pytest.mark.parametrize("log", LOGS, ids=lambda p: p.name)
def test_every_quoted_line_address_and_count_survives(state_home, workspace_dir, monkeypatch, log):
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    full = _full(monkeypatch, ws, store, log.read_text())
    short = compact(full)
    assert len(short) < 0.92 * len(full)
    for line in re.findall(r"^    (L\d+: .*)$", full, re.M):
        no, _, said = line.partition(": ")
        assert re.search(rf"^  (?:×\S+ first )?{no}(?: last L\d+)?: {re.escape(said)}", short, re.M), line
    for count, first, last, text in re.findall(r"^    (×\d+)  first (\S+)  last (\S+)  (.*)$", full, re.M):
        assert f"{count} first {first} last {last}: {text}" in short
    for span in re.findall(r"--(?:span|lines|records) \S+", full):
        assert span in short
    total, distinct, unlisted = re.search(
        r"\): (\S+) error-like lines · (\S+) distinct .* (\S+) not listed", full).groups()
    assert f"error-like: {total} lines, {distinct} distinct messages" in short
    assert f"{unlisted} not listed:" in short
    omitted = re.search(r"omitted: (\S+) lines", full)[1]
    assert f"{omitted} lines omitted" in short.split("\n")[0]
    for span in re.findall(r"--span (\w+)", short):
        store.get_span(span)


def test_the_digest_is_delivered_short_by_default_and_full_on_request(state_home, workspace_dir, monkeypatch):
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    text = "\n".join(f"line {i}" for i in range(4000))
    monkeypatch.delenv("CTX_DIGEST_LAYOUT", raising=False)
    short, rid = digest_output(store, ws, "tool", text)
    assert short.startswith(f"[ctx run:{rid} profile=") and "coverage:" not in short
    full = _full(monkeypatch, ws, store, text)
    assert "coverage:" in full and compact(full) == short
    # one run either way: the layout is no part of what is stored
    assert f"run:{rid}" in full


def test_a_quoted_line_that_recurs_says_so_and_how_to_read_the_rest(state_home, workspace_dir, monkeypatch):
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    text = "".join(f"{'ERROR' if i % 23 == 0 else 'INFO'} job {i} code={i * 7919 % 99991}\n" for i in range(3000))
    out = compact(_full(monkeypatch, ws, store, text))
    row, fetch = re.search(r"^  (×131 first L1 last L2991: ERROR job 0 code=0.*)\n    (the other 130 are not all shown: .*)$", out, re.M).groups()
    assert "varies: 131 distinct values" in row
    ref, span = re.match(r"the other 130 are not all shown: ctx get (\S+) --span (\w+)", fetch).groups()
    from ctx.retrieval import Selector, get
    assert "ERROR job 2990" in get(store, ws, ref, Selector(span=span)) or "next" in get(store, ws, ref, Selector(span=span))


def test_a_line_quoted_from_stderr_says_so(state_home, workspace_dir, monkeypatch):
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    err = "\n".join(["fine"] * 300 + ["ERROR disk full"] + ["fine"] * 300)
    full = _full(monkeypatch, ws, store, "ok\n" * 300, stderr=err)
    assert re.search(r"^  stderr L\d+-L\d+", full, re.M)
    assert "  stderr:L301: ERROR disk full" in compact(full)


def test_unusual_facts_stay():
    head = ("[ctx run:abcdef123456 profile=text/v1]\ncwd: sub/dir\ncommand: make all\nexit: 2 · timed out\n"
            "stdout: 9 lines · 90 B · est 23 tokens\nstderr: 2 lines · 8 B\nsummary:\n  x\n")
    tail = "coverage:\n  parsed: 5/9 lines\n  shown: 1 spans · omitted: 8 lines\nredaction: applied [jwt]"
    out = compact(head + tail)
    assert "exit 2 · timed out" in out and "stderr: 2 lines · 8 B" in out and "cwd: sub/dir" in out
    assert "only 5 of 9 lines parsed" in out and out.endswith("redaction: applied [jwt]")
    assert "make all" not in out and "command: make all" in compact(head + tail, keep_command=True)


@pytest.mark.parametrize("text", [
    "", "plain words", "[ctx search run:abcdef123456]\npatterns: 'x'\ncoverage:\n  matches: 1",
    # a complete output: its own words may look like a digest's
    "[ctx run:abcdef123456 profile=text/v1]\ncommand: cat f\nexit 0 · output (complete):\nsummary:\ncoverage:\nnext:\n  a",
])
def test_anything_else_is_left_alone(text):
    assert compact(text) == text


def test_a_rerun_claims_everything_is_shown_only_when_it_is():
    from ctx.reflex import DENSIFY_HEADER, DENSIFY_PARTIAL_HEADER, densify_header

    assert densify_header("  shown: 1 span · omitted: 0 lines") == DENSIFY_HEADER
    assert densify_header("  shown: 1 span · omitted: 10 lines") == DENSIFY_PARTIAL_HEADER


def test_ten_unlisted_messages_are_not_zero():
    from ctx.gate_policy import verdict_coverage_complete

    digest = "[ctx run:PENDING profile=pytest/v1]\nexit: 0\n12 distinct messages · {} not listed\n  parsed: 40/40 lines"
    assert verdict_coverage_complete(digest.format("0"))
    assert not verdict_coverage_complete(digest.format("10"))
