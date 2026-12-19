"""Acceptance: ``ctx q`` — the M-H composition algebra (docs/ALGEBRA.md).

THE MECHANICAL REFEREE: the eval-collapse scenarios (S-B data-dependent
branch, S-A fan-out aggregate — lite) re-expressed as one-line q queries.
For each: (a) the answer is correct against independently seeded ground
truth, (b) the authored-query token count (len//4) is ≤ 1/4 of the
equivalent ``ctx py`` script's token count (scripts embedded verbatim
from evals/evalset_collapse.py as comparison constants), (c) the output
is bounded. Plus totality (9 stages rejected, unknown stage teaches,
kind mismatch teaches), registry late-binding, determinism (byte-identical
twice), row-cap declared omission, and --trace shape.
"""

from __future__ import annotations

import re
import subprocess

import pytest
from ctx.sessiondir import session_reads_path

# --------------------------------------------------------------- constants
# The eval-arm scripts, verbatim from evals/evalset_collapse.py — the token
# baseline the algebra must beat 4x (ALGEBRA.md M-H referee).
S_B_EVAL_SCRIPT = (
    "import pathlib, subprocess, sys\n"
    "files = sorted(str(p) for p in pathlib.Path('tests').glob('test_*.py')\n"
    "               if 'legacy_helper' in p.read_text())\n"
    "print('importers:', ' '.join(files))\n"
    "r = subprocess.run([sys.executable, '-m', 'pytest', '-q', *files],\n"
    "                   capture_output=True, text=True)\n"
    "tail = [l for l in r.stdout.splitlines() if l.strip()][-3:]\n"
    "print(*tail, sep='\\n')\n"
    "sys.exit(r.returncode)\n"
)
S_A_EVAL_SCRIPT = (
    "import json, pathlib\n"
    "tot = {}\n"
    "for p in sorted(pathlib.Path('runs').glob('*.jsonl')):\n"
    "    for line in p.read_text().splitlines():\n"
    "        r = json.loads(line)\n"
    "        n, ok = tot.get(r['module'], (0, 0))\n"
    "        tot[r['module']] = (n + 1, ok + (1 if r['ok'] else 0))\n"
    "for m, (n, ok) in sorted(tot.items()):\n"
    "    rate = ok / n\n"
    "    if rate < 0.8:\n"
    "        print(f'LOW {m} {rate:.4f} ({ok}/{n})')\n"
)

S_B_QUERY = "search legacy_helper --glob 'tests/*.py' | files"
S_A_QUERY = "search FAIL --glob 'logs/*.log' | group file | count"


def qtok(s: str) -> int:
    return len(s) // 4


# ---------------------------------------------------------------- fixture
@pytest.fixture()
def ws_store(tmp_path, monkeypatch, state_home):
    """Seeded eval-collapse S-B shape (pkg + 8 test files, importers
    {2, 5, 6} on the legacy path, test_05 the seeded failure) plus an
    S-A-lite log corpus with a known low performer."""
    monkeypatch.setenv("CTX_CODE_ENGINE", "ast")  # deterministic engine
    root = tmp_path / "proj"
    (root / "mod").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "logs").mkdir()
    (root / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    (root / "mod" / "__init__.py").write_text("", encoding="utf-8")
    (root / "mod" / "legacy_helper.py").write_text(
        "def fold(xs):\n    # legacy: drops the final element on odd lengths\n"
        "    return sum(xs[: len(xs) - len(xs) % 2])\n",
        encoding="utf-8",
    )
    (root / "mod" / "helper.py").write_text(
        "def fold(xs):\n    return sum(xs)\n", encoding="utf-8"
    )
    importers = {2, 5, 6}  # test files on the legacy path; test_05 fails
    for i in range(8):
        mod = "legacy_helper" if i in importers else "helper"
        expect = "6" if (mod == "helper" or i != 5) else "10"
        (root / "tests" / f"test_{i:02d}.py").write_text(
            f"from mod.{mod} import fold\n\n\n"
            f"def test_fold_{i}():\n    assert fold([1, 2, 3]) == {expect}\n",
            encoding="utf-8",
        )
    # S-A-lite: seeded per-file FAIL counts; gateway is the low performer.
    for name, fails in (("gateway", 12), ("quota", 7), ("auth", 2)):
        lines = [f"FAIL case-{i:03d}" for i in range(fails)]
        lines += [f"ok case-{i:03d}" for i in range(20)]
        (root / "logs" / f"{name}.log").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )
    subprocess.run(["git", "init", "-q", "."], cwd=root, check=True)

    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    ws = resolve_workspace(str(root))
    return ws, Store(ws.workspace_id)


def run_q(ws_store, query: str, **kw):
    from ctx.query import run_query

    ws, store = ws_store
    return run_query(ws, store, query, **kw)


def assert_bounded(ws_store, text: str) -> None:
    ws, _ = ws_store
    budget = ws.config.budgets.result_tokens
    assert len(text.encode("utf-8")) // 4 <= budget + 32, "output not bounded"


# ------------------------------------------------------- mechanical referee
def test_referee_s_b_branch_shape(ws_store):
    """S-B: 'which test files sit on the legacy path' as ONE line of q."""
    out, code = run_q(ws_store, S_B_QUERY)
    assert code == 0
    # (a) correct: exactly the 3 seeded importers, including the failing one.
    for f in ("tests/test_02.py", "tests/test_05.py", "tests/test_06.py"):
        assert f in out
    for f in ("tests/test_00.py", "tests/test_01.py", "tests/test_03.py",
              "tests/test_04.py", "tests/test_07.py"):
        assert f not in out
    assert "rows (census): 3" in out
    # (b) token referee: q intent ≤ 1/4 of the eval script's tokens.
    assert qtok(S_B_QUERY) * 4 <= qtok(S_B_EVAL_SCRIPT), (
        f"q={qtok(S_B_QUERY)} tok vs eval={qtok(S_B_EVAL_SCRIPT)} tok"
    )
    # (c) bounded.
    assert_bounded(ws_store, out)


def test_referee_s_a_lite_fanout(ws_store):
    """S-A-lite: per-file failure census + low performer, one line of q."""
    out, code = run_q(ws_store, S_A_QUERY)
    assert code == 0
    lines = out.splitlines()
    # (a) correct: exact per-file counts, low performer ranked first.
    recs = [ln for ln in lines if ln.startswith("group=")]
    assert recs == [
        "group=logs/gateway.log · n=12",
        "group=logs/quota.log · n=7",
        "group=logs/auth.log · n=2",
    ]
    # (b) token referee.
    assert qtok(S_A_QUERY) * 4 <= qtok(S_A_EVAL_SCRIPT), (
        f"q={qtok(S_A_QUERY)} tok vs eval={qtok(S_A_EVAL_SCRIPT)} tok"
    )
    # (c) bounded.
    assert_bounded(ws_store, out)


def test_flagship_pipeline_group_top_get(ws_store):
    """The ALGEBRA.md flagship shape: refs X | group file | top N | get."""
    out, code = run_q(ws_store, "refs fold | group file | top 2 | get --context 1")
    assert code == 0
    assert "· text ·" in out.splitlines()[0]
    assert "[ctx get repo:" in out and "L1:" in out
    assert_bounded(ws_store, out)
    # The group census renders while grouping is live on the final stream.
    out2, code2 = run_q(ws_store, "refs fold | group file | top 2")
    assert code2 == 0 and "groups (census):" in out2


# ----------------------------------------------------------------- totality
def test_totality_nine_stages_rejected(ws_store):
    q = "search x" + " | top 1" * 8  # 9 stages
    out, code = run_q(ws_store, q)
    assert code == 2
    assert "max 8" in out and "totality" in out


def test_unknown_stage_teaches(ws_store):
    out, code = run_q(ws_store, "frobnicate x | count")
    assert code == 2
    assert "unknown stage 'frobnicate'" in out
    for known in ("refs", "search", "group", "count"):
        assert known in out  # the teaching line lists the registry


def test_kind_mismatch_teaches(ws_store):
    out, code = run_q(ws_store, "search x | outline")
    assert code == 2
    assert "needs files, got sites" in out
    assert "valid:" in out and "outline(files→text)" in out


def test_source_must_open_pipeline(ws_store):
    out, code = run_q(ws_store, "search x | refs y")
    assert code == 2
    assert "source stage" in out and "must open" in out


def test_combinator_cannot_open_pipeline(ws_store):
    out, code = run_q(ws_store, "count")
    assert code == 2
    assert "opens the pipeline" in out


def test_no_silent_nontermination_constructs():
    """No loop/recursion constructs exist to register against: the grammar
    is stages-only and the stage count is hard-capped — totality by
    construction (the property that makes the algebra MCP-tier-safe)."""
    from ctx import query

    assert query.MAX_STAGES == 8
    src = (query.__file__ and open(query.__file__, encoding="utf-8").read()) or ""
    assert "MAX_STAGES" in src


# ---------------------------------------------------------------- registry
def test_registry_late_binding(ws_store):
    """Engineer C's contract: register a stage post-import, use it in q."""
    from ctx.query import STAGES, Stream, register_stage

    def fake_fails(qc, stream, args):
        rows = [
            {"test": "tests/test_05.py::test_fold_5", "failure_class": "AssertionError"},
            {"test": "tests/test_02.py::test_fold_2", "failure_class": "AssertionError"},
        ]
        return Stream("records", sorted(rows, key=lambda r: r["test"]))

    register_stage(
        "fails_fake", fake_fails, input_kinds=(), output_kind="records",
        doc="test-only fact stage",
    )
    try:
        out, code = run_q(ws_store, "fails_fake | where test~test_05 | count")
        assert code == 0
        assert "n=1" in out
        out2, code2 = run_q(ws_store, "fails_fake | count")
        assert code2 == 0 and "n=2" in out2
    finally:
        del STAGES["fails_fake"]


def test_registry_contract_surface():
    """The frozen surface facts.py binds against: module-level STAGES dict
    and register_stage with the exact keyword contract."""
    import inspect

    from ctx.query import STAGES, register_stage

    assert isinstance(STAGES, dict) and "search" in STAGES
    params = inspect.signature(register_stage).parameters
    for name in ("name", "fn", "input_kinds", "output_kind", "doc"):
        assert name in params
    st = STAGES["search"]
    assert st.input_kinds == () and st.output_kind == "sites" and st.doc


def test_facts_import_fail_open(ws_store, monkeypatch):
    """q must work when ctx.facts is absent or broken (lazy, fail-open)."""
    import sys

    monkeypatch.setitem(sys.modules, "ctx.facts", None)  # import → ImportError
    out, code = run_q(ws_store, "search FAIL --glob 'logs/*.log' | count")
    assert code == 0 and "n=21" in out


# ------------------------------------------------------------- determinism
def test_determinism_byte_identical(ws_store):
    a, code_a = run_q(ws_store, S_A_QUERY, trace=True)
    b, code_b = run_q(ws_store, S_A_QUERY, trace=True)
    assert code_a == code_b == 0
    assert a == b  # identical bytes: sorted orderings, content-addressed blob
    c, _ = run_q(ws_store, S_B_QUERY)
    d, _ = run_q(ws_store, S_B_QUERY)
    assert c == d


# --------------------------------------------------------- bounds + census
def test_row_cap_declared_omission(ws_store, tmp_path):
    ws, store = ws_store
    big = "\n".join(f"needle row {i:04d}" for i in range(300)) + "\n"
    (ws.root / "big.txt").write_text(big, encoding="utf-8")
    out, code = run_q(ws_store, "search needle --glob 'big.txt'")
    assert code == 0
    # Stage cap 200 declared; render cap 100 declared with continuation.
    assert "rows (census): 200 · shown: 100" in out
    assert "capped: 100 rows omitted upstream (declared" in out
    assert "… +100 more rows" in out
    assert "ctx get blob:" in out  # continuation hint to the stored result set
    assert_bounded(ws_store, out)


def test_result_blob_addressable(ws_store):
    """v1-lite provenance: the final stream is a derived canonical-JSON blob
    named in the header and retrievable from the store."""
    import json

    ws, store = ws_store
    out, code = run_q(ws_store, S_B_QUERY)
    assert code == 0
    m = re.search(r"blob:([0-9a-f]{12})", out)
    assert m
    blob = store.get_blob(store.resolve_id(m.group(1), kinds=("blob",)))
    doc = json.loads(blob)
    assert doc["format"] == "ctx.q/v1" and doc["kind"] == "files"
    assert [r["file"] for r in doc["rows"]] == [
        "tests/test_02.py", "tests/test_05.py", "tests/test_06.py"
    ]


# ------------------------------------------------------------------- trace
def test_trace_shape(ws_store):
    out, code = run_q(ws_store, S_A_QUERY, trace=True)
    assert code == 0
    tlines = out.splitlines()
    i = tlines.index("trace:")
    rows = tlines[i + 1:]
    assert len(rows) == 3  # one line per stage
    pat = re.compile(r"^  \d+ .+ · in \d+ → out \d+")
    for ln in rows:
        assert pat.match(ln), ln
    assert rows[0].startswith("  1 search FAIL")
    # trace is opt-in: absent without the flag
    out2, _ = run_q(ws_store, S_A_QUERY)
    assert "trace:" not in out2


# ------------------------------------------------------------- combinators
def test_where_ops(ws_store):
    out, code = run_q(ws_store, "search fold | where file~mod/ | files")
    assert code == 0
    assert "mod/helper.py" in out and "mod/legacy_helper.py" in out
    assert "tests/" not in out
    out2, code2 = run_q(ws_store, "search fold | where file=mod/helper.py | count")
    assert code2 == 0 and "n=1" in out2
    out3, code3 = run_q(ws_store, "where nonsense", )
    assert code3 == 2


def test_callgraph_stages(ws_store):
    """callers/callees/impact ride the existing ast call graph as sites."""
    ws, _ = ws_store
    (ws.root / "mod" / "chain.py").write_text(
        "from mod.helper import fold\n\n\ndef use():\n    return fold([1])\n"
        "\n\ndef outer():\n    return use()\n",
        encoding="utf-8",
    )
    out, code = run_q(ws_store, "callers fold | files")
    assert code == 0 and "mod/chain.py" in out
    out2, code2 = run_q(ws_store, "impact fold --depth 6")
    assert code2 == 0 and "use" in out2 and "outer" in out2 and "depth 2" in out2
    out3, code3 = run_q(ws_store, "callees outer")
    assert code3 == 0 and "use" in out3


# --------------------------------------------------------------------- CLI
def test_cli_q_verb(ws_store, capsys):
    from ctx.cli import main

    ws, _ = ws_store
    rc = main(["--workspace", str(ws.root), "q", S_B_QUERY, "--trace"])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.splitlines()[0].startswith("[ctx q · 2 stages · files · blob:")
    assert "tests/test_05.py" in out and "trace:" in out


def test_cli_q_error_is_exit_2(ws_store, capsys):
    from ctx.cli import main

    ws, _ = ws_store
    rc = main(["--workspace", str(ws.root), "q", "search x | outline"])
    err = capsys.readouterr().err
    assert rc == 2
    assert "needs files, got sites" in err


# ---------------------- self-healing empty results (debt fac2339eff)
# Live A/B receipt (evals/spec3-haiku-2026-07-18.md): an empty result that
# teaches nothing converts to re-execution — 3 identical dry joins + 1
# malformed variant, then abandonment. Empty results diagnose themselves;
# identical dry re-issues banner the missing precondition, never block.
def test_empty_diagnosis_at_source_stage(ws_store):
    """0 rows is never a bare census: the diagnosis names the stage that
    went empty and gives a why-shaped hint (generic, absent a note)."""
    out, code = run_q(ws_store, "search zzz_absent_needle")
    assert code == 0
    assert "rows (census): 0" in out
    assert "0 rows after stage 1 (search):" in out
    assert "may not exist yet" in out  # generic source-stage hint
    assert_bounded(ws_store, out)


def test_empty_diagnosis_at_filter_stage(ws_store):
    """The diagnosis walks the per-stage trace unconditionally (no --trace
    flag here) and points at the stage where the stream went empty."""
    out, code = run_q(ws_store, "search fold | where file~zzz_nowhere")
    assert code == 0
    assert "0 rows after stage 2 (where):" in out
    assert "upstream rows were filtered out here" in out
    assert "trace:" not in out  # diagnosis rides without the printed trace


def test_empty_diagnosis_with_stream_note(ws_store):
    """A Stream-carried note (the facts note channel) wins over the static
    empty_hint."""
    from ctx.query import STAGES, Stream, register_stage

    def dry(qc, stream, args):
        return Stream(
            "records", [], note="no captured run — run: ctx run -- pytest -q"
        )

    register_stage(
        "dry_fake", dry, input_kinds=(), output_kind="records",
        doc="test-only", empty_hint="static hint that must lose to the note",
    )
    try:
        out, code = run_q(ws_store, "dry_fake")
        assert code == 0
        assert (
            "0 rows after stage 1 (dry_fake): "
            "no captured run — run: ctx run -- pytest -q" in out
        )
        assert "static hint" not in out
    finally:
        del STAGES["dry_fake"]


def test_empty_diagnosis_with_static_empty_hint(ws_store):
    """Without a runtime note, the registered empty_hint teaches."""
    from ctx.query import STAGES, Stream, register_stage

    def dry(qc, stream, args):
        return Stream("records", [])

    register_stage(
        "dry_hint_fake", dry, input_kinds=(), output_kind="records",
        doc="test-only", empty_hint="derive facts first: ctx facts derive",
    )
    try:
        out, code = run_q(ws_store, "dry_hint_fake")
        assert code == 0
        assert (
            "0 rows after stage 1 (dry_hint_fake): "
            "derive facts first: ctx facts derive" in out
        )
    finally:
        del STAGES["dry_hint_fake"]


def test_nonempty_rendering_carries_no_diagnosis(ws_store):
    """Non-empty pipelines gain no diagnosis/banner lines (byte identity
    with the pre-fix rendering is pinned by the untouched census,
    determinism, and trace tests above)."""
    out, code = run_q(ws_store, S_B_QUERY)
    assert code == 0
    assert "0 rows after" not in out and "moments ago" not in out


# --------------------------------------------------------- did-you-mean
def test_did_you_mean_exact_live_failure(ws_store):
    """The exact live failure string from the A/B transcript: the model
    inverted stage and argument ('last | fails')."""
    out, code = run_q(ws_store, "last | fails")
    assert code == 2
    assert "unknown stage 'last'" in out
    assert "did you mean: fails last | in-changed" in out
    assert "known:" in out  # the registry list still teaches


def test_kind_mismatch_names_working_example(ws_store):
    out, code = run_q(ws_store, "search x | outline")
    assert code == 2
    assert "needs files, got sites" in out
    assert "example: search TODO --glob 'src/*.py' | files | outline" in out


# ------------------------------------------------------ dry-run guard rail
def test_dry_rerun_banner_ledger_and_still_executes(ws_store):
    import json

    ws, _ = ws_store
    q = "search zzz_dry_probe"
    out1, code1 = run_q(ws_store, q)
    assert code1 == 0 and "moments ago" not in out1  # first issue: no banner
    out2, code2 = run_q(ws_store, q)
    assert code2 == 0  # never blocks
    assert (
        "this exact query returned 0 rows moments ago — "
        "the missing precondition is:" in out2
    )
    assert "re-running unchanged will not differ" in out2
    # STILL executes: header, census, and diagnosis all present.
    assert out2.splitlines()[0].startswith("[ctx q ·")
    assert "rows (census): 0" in out2
    assert "0 rows after stage 1 (search):" in out2
    # One ledger line per dry re-issue, for the reflex plane.
    lines = (
        (session_reads_path(ws.root, "q-dry.jsonl"))
        .read_text(encoding="utf-8").splitlines()
    )
    recs = [json.loads(ln) for ln in lines]
    assert [r["op"] for r in recs] == ["q_dry_rerun"]
    assert recs[0]["pipeline"] == q
    # A different pipeline is not banner-ed.
    out3, _ = run_q(ws_store, "search zzz_other_probe")
    assert "moments ago" not in out3


def test_dry_guard_fail_open(ws_store):
    """Garbage guard state must never break a query (house ledger rule)."""
    ws, _ = ws_store
    state = session_reads_path(ws.root, "q-dry.json")
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text("{not json", encoding="utf-8")
    out, code = run_q(ws_store, "search zzz_failopen_probe")
    assert code == 0
    assert "0 rows after stage 1 (search):" in out


def test_dry_memory_clears_when_rows_return(ws_store):
    """A pipeline that produces rows again drops out of the dry set — the
    banner is deterministic given the session's query sequence."""
    from ctx.query import STAGES, Stream, register_stage

    results = [[], [{"n": 1}], []]

    def flaky(qc, stream, args):
        return Stream("records", list(results.pop(0)))

    register_stage(
        "flaky_fake", flaky, input_kinds=(), output_kind="records", doc="test-only"
    )
    try:
        out1, _ = run_q(ws_store, "flaky_fake")  # empty → remembered
        assert "moments ago" not in out1
        out2, _ = run_q(ws_store, "flaky_fake")  # rows → memory cleared
        assert "moments ago" not in out2
        out3, _ = run_q(ws_store, "flaky_fake")  # empty again, but first-dry
        assert "moments ago" not in out3
    finally:
        del STAGES["flaky_fake"]


def test_search_never_reads_the_session_ledger(ws_store):
    """The ledger dir is bookkeeping, never evidence (hook.py rule) — and
    the guard state echoes pipeline texts, so a ledger-scanning search
    would match its own guard rail."""
    ws, _ = ws_store
    d = ws.root / ".ctx-session-reads"
    d.mkdir(exist_ok=True)
    (d / "q-dry.json").write_text(
        '{"dry": ["search zzz_ledger_probe"]}', encoding="utf-8"
    )
    out, code = run_q(ws_store, "search zzz_ledger_probe")
    assert code == 0
    assert "rows (census): 0" in out  # the ledger file itself never matches


def test_search_stage_declares_the_files_its_capped_walk_did_not_read(
    state_home, workspace_dir
):
    """The stage walks the files when the text index cannot narrow them
    (here it is not built, and the tree is over the size the index is built
    at implicitly), and the walk reads the first 5,000 files in path order.
    On a 5,002-file tree `search '\\.charge\\b' lang:python` returned 0 rows
    with no word of the cap, and the empty diagnosis blamed the source ("the
    evidence it reads may not exist yet") for accesses in the two files past
    it. The census now carries how many files the walk read of how many and
    `ctx search`'s capped line, through later stages and on the MCP and plan
    surfaces, and the search that line names finds the accesses."""
    import json
    import shlex

    from _cli_harness import run_ctx_inproc
    from conftest import make_store, make_ws

    from ctx.mcp import _dispatch
    from ctx.plan_ops import OPS, PlanContext
    from ctx.query import run_query

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    (workspace_dir / "aaa").mkdir()
    for i in range(5000):
        (workspace_dir / "aaa" / f"f{i:04}.py").write_text(f"X{i} = {i}\n", encoding="utf-8")
    for rel, text in (("billing/use.py", "def settle(gw):\n    return gw.charge(1)\n"),
                      ("zzz/late.py", "def late(gw):\n    return gw.charge(9)\n")):
        (workspace_dir / rel).parent.mkdir()
        (workspace_dir / rel).write_text(text, encoding="utf-8")

    def search(cmd: str) -> list[str]:
        done = run_ctx_inproc(shlex.split(cmd)[1:], cwd=workspace_dir)
        assert done.returncode == 0, done.stderr
        return done.stdout.splitlines()

    named = "ctx search repo:billing '\\.charge\\b' lang:python"
    capped = (
        "search scanned: 5,000 of 5,002 files · capped: the walk reads the first 5,000 "
        "files in path order; 2 files were not searched, in billing and zzz "
        f"({named} searches billing under a cap of its own, and repo:zzz in its place "
        "each of the others)"
    )
    out, code = run_query(ws, store, "search '\\.charge\\b' lang:python")
    lines = out.splitlines()
    assert code == 0
    assert lines[1:4] == [
        "rows (census): 0 · shown: 0",
        capped,
        (
            "0 rows after stage 1 (search): no match in the 5,000 files the walk read; "
            "the 2 past its cap were not searched (the search scanned line under the "
            "census names the search that reads them)"
        ),
    ], out
    assert "may not exist yet" not in out
    blob = re.search(r"blob:([0-9a-f]{12})", lines[0]).group(1)
    assert json.loads(store.get_blob(store.resolve_id(blob, kinds=("blob",))))["disclosure"] == capped
    assert "  L2:     return gw.charge(1)" in search(named)
    assert "  L2:     return gw.charge(9)" in search(named.replace("repo:billing", "repo:zzz"))

    # A count of 0 is no answer either: the line rides every later stage,
    # and the MCP op and the plan's q.pipe carry it.
    pipeline = "search '\\.charge\\b' lang:python | count"
    out, _ = run_query(ws, store, pipeline)
    assert out.splitlines()[1:4] == ["rows (census): 1 · shown: 1", capped, "n=0"], out
    mcp = _dispatch({"op": "q", "workspace": str(workspace_dir), "options": {"pipeline": pipeline}})
    assert capped in mcp.splitlines()
    piped = OPS["q.pipe"].fn(PlanContext(ws=ws, store=store), {"query": pipeline}, None)
    assert piped["meta"]["engine"] == f"q · {capped}"

    # The search it names keeps the stage's glob and filters (`--` before a
    # dash-leading one) and only its first pattern, the one it searches; a
    # result with rows carries the line as well.
    out, _ = run_query(ws, store, "search '\\.charge\\b' unused -file:^aaa/f0001 lang:python "
                                  "--glob '*/*.py'")
    lines = out.splitlines()
    named = "ctx search --glob '*/*.py' -- repo:zzz '\\.charge\\b' '-file:^aaa/f0001' lang:python"
    assert lines[1:4] == [
        "rows (census): 1 · shown: 1",
        (
            "search scanned: 5,000 of 5,001 files · capped: the walk reads the first "
            f"5,000 files in path order; 1 file was not searched, in zzz ({named} "
            "searches zzz under a cap of its own)"
        ),
        "repo:billing/use.py:L2: return gw.charge(1)",
    ], out
    assert "  L2:     return gw.charge(9)" in search(named)
    # Under the cap the output is what it was.
    out, _ = run_query(ws, store, "search '\\.charge\\b' lang:python --glob 'zzz/*'")
    assert out.splitlines()[1:3] == ["rows (census): 1 · shown: 1",
                                     "repo:zzz/late.py:L2: return gw.charge(9)"], out


# --------------------------------------- emission: teaching is evidence
def test_empty_teaching_survives_engagement_filter(ws_store):
    """Teaching-on-emptiness is evidence, not a suggestion: the engagement
    filter (cap 0 strips 'next:' affordance blocks) must pass it whole."""
    from ctx.engagement import filter_digest

    q = "search zzz_filter_probe"
    run_q(ws_store, q)
    out, code = run_q(ws_store, q)  # diagnosis + banner present
    assert code == 0 and "moments ago" in out
    assert filter_digest(out, 0) == out


def test_cli_q_empty_teaching_reaches_stdout(ws_store, capsys):
    """End-to-end through _cmd_q's emission boundary (plan + filter +
    bounded): the diagnosis and the dry-rerun banner reach the model."""
    from ctx.cli import main

    ws, _ = ws_store
    q = "search zzz_cli_probe"
    assert main(["--workspace", str(ws.root), "q", q]) == 0
    capsys.readouterr()
    assert main(["--workspace", str(ws.root), "q", q]) == 0
    out = capsys.readouterr().out
    assert "0 rows after stage 1 (search):" in out
    assert "re-running unchanged will not differ" in out


# ------------------------------------------------- additive-field contracts
def test_stream_note_additive_backcompat():
    """Stream gains ``note`` additively: existing positional/keyword call
    shapes are untouched and default to None."""
    from ctx.query import Stream

    s = Stream("sites", [{"a": 1}])
    assert s.note is None and s.omitted == 0 and s.groups is None
    s2 = Stream("sites", [], 3, [("k", 3)])  # pre-existing positional shape
    assert s2.note is None and s2.omitted == 3 and s2.groups == [("k", 3)]
    s3 = Stream("records", [], note="hint")
    assert s3.note == "hint"


def test_register_stage_empty_hint_additive():
    """The frozen registration contract is extended additively: empty_hint
    is optional, defaults None, and existing stages carry no hint."""
    import inspect

    from ctx.query import STAGES, register_stage

    params = inspect.signature(register_stage).parameters
    assert "empty_hint" in params and params["empty_hint"].default is None
    for name in ("name", "fn", "input_kinds", "output_kind", "doc"):
        assert name in params  # original surface intact
    assert STAGES["search"].empty_hint is None


def test_stream_disclosure_additive_backcompat():
    """``disclosure`` is appended last, like ``omitted_reason``: the
    positional shapes in use keep their meaning and it defaults to None."""
    from ctx.query import Stream

    s = Stream("sites", [], 3, [("k", 3)])
    assert s.disclosure is None and s.omitted == 3 and s.groups == [("k", 3)]
    assert Stream("sites", [], disclosure="d").disclosure == "d"


# ------------------------------------- refs census with unresolved receivers
# The renderer printed `rows (census): 1` with no engine at all when a
# semantic rung missed every untyped-receiver call site. Rows the ladder adds
# outside the engine's own answer now carry `via`, the census line counts
# them, and the engine label rides the stream through every later stage.
_MIXED_LABEL = (
    "lsp (fake) · 2 .fold member accesses not returned by the engine added "
    "via ast (receiver type unchecked)"
)


def _candidate(rel: str, line: int, text: str) -> tuple:
    """A site the ladder added outside its engine's answer. On code without
    `UnresolvedSite` (before the member pass) it is a plain site, so a test
    built on it fails there on what it asserts, not on a missing name."""
    from ctx import codeverbs

    cls = getattr(codeverbs, "UnresolvedSite", None)
    return cls(rel, line, text) if cls is not None else (rel, line, text)


@pytest.fixture()
def mixed_refs(ws_store, monkeypatch):
    from ctx import codeverbs

    sites = [
        ("mod/helper.py", 1, "def fold(xs):"),
        _candidate("tests/test_02.py", 5, "    assert acc.fold([1, 2, 3]) == 6"),
        _candidate("tests/test_05.py", 5, "    assert acc.fold([1, 2, 3]) == 10"),
    ]
    monkeypatch.setattr(codeverbs, "resolve_refs", lambda _s, _w, _sym: (list(sites), _MIXED_LABEL))
    return ws_store


def test_refs_census_discloses_rows_the_engine_did_not_resolve(mixed_refs):
    import json

    out, code = run_q(mixed_refs, "refs fold")
    assert code == 0
    lines = out.splitlines()
    assert lines[1] == (
        "rows (census): 3 · shown: 3 · 2 of them via ast: candidates the engine "
        "did not resolve (where via!=ast drops them)"
    )
    assert lines[2] == f"refs engine: {_MIXED_LABEL}"
    assert lines[3] == "repo:mod/helper.py:L1: def fold(xs):"
    assert lines[4] == "repo:tests/test_02.py:L5: assert acc.fold([1, 2, 3]) == 6 · via ast"
    # The stored result set says the same: `via` only on the added rows.
    _ws, store = mixed_refs
    blob = re.search(r"blob:([0-9a-f]{12})", lines[0]).group(1)
    doc = json.loads(store.get_blob(store.resolve_id(blob, kinds=("blob",))))
    assert [r.get("via") for r in doc["rows"]] == [None, "ast", "ast"]
    assert doc["disclosure"] == f"refs engine: {_MIXED_LABEL}"


@pytest.mark.parametrize(
    "pipeline, census, body",
    [
        ("refs fold | where via!=ast", "rows (census): 1 · shown: 1",
         "repo:mod/helper.py:L1: def fold(xs):"),
        ("refs fold | where via=ast | top 1",
         ("rows (census): 1 · shown: 1 · capped: 1 rows omitted upstream (declared; "
          "narrow with where/top) · 1 of them via ast: candidates the engine did not "
          "resolve (where via!=ast drops them)"),
         "repo:tests/test_02.py:L5: assert acc.fold([1, 2, 3]) == 6 · via ast"),
        ("refs fold | group file | top 1",
         ("rows (census): 1 · shown: 1 · capped: 2 rows omitted upstream (declared; "
          "narrow with where/top)"), "repo:mod/helper.py:L1: def fold(xs):"),
        ("refs fold | count", "rows (census): 1 · shown: 1", "n=3"),
        ("refs fold | files", "rows (census): 3 · shown: 3", "mod/helper.py · 1 sites"),
        ("refs fold | get --context 0",
         ("rows (census): 3 · shown: 3 · 2 of them via ast: candidates the engine did "
          "not resolve (where via!=ast drops them)"), None),
    ],
)
def test_refs_disclosure_survives_every_later_stage(mixed_refs, pipeline, census, body):
    """A stage that sheds the marked rows' identity (count, files) cannot
    shed the caveat: the source's engine label is printed under the census
    whatever follows it, and the count on the census line is the final
    stream's own."""
    out, code = run_q(mixed_refs, pipeline)
    assert code == 0
    lines = out.splitlines()
    assert lines[1] == census
    assert lines[2] == f"refs engine: {_MIXED_LABEL}"
    if body is not None:
        assert body in lines


def test_refs_without_added_rows_renders_as_before(ws_store, monkeypatch):
    """No `via` row and an unannotated label: no disclosure line, no census
    segment, no payload key -- the exact answers' bytes do not move."""
    from ctx import codeverbs

    sites = [("mod/helper.py", 1, "def fold(xs):")]
    monkeypatch.setattr(codeverbs, "resolve_refs", lambda _s, _w, _sym: (list(sites), "lsp (fake)"))
    out, code = run_q(ws_store, "refs fold | group file")
    assert code == 0
    assert out.splitlines()[1:] == [
        "rows (census): 1 · shown: 1",
        "groups (census): mod/helper.py:1",
        "repo:mod/helper.py:L1: def fold(xs):",
    ]
    # A skipped-file note alone still reaches the reader.
    noted = "lsp (fake) · member-access pass skipped 1 python file naming fold that did not parse"
    monkeypatch.setattr(codeverbs, "resolve_refs", lambda _s, _w, _sym: (list(sites), noted))
    out2, _ = run_q(ws_store, "refs fold")
    assert out2.splitlines()[1:3] == ["rows (census): 1 · shown: 1", f"refs engine: {noted}"]


def test_a_records_field_named_via_is_not_a_refs_disclosure(mixed_refs):
    """The census counts `via` rows, and `group` ranks the engine's rows
    first, only under a source's disclosure: refs' candidates are counted
    and ranked last, while a stored artifact with its own `via` field is
    data, not provenance, and keeps the plain census and size order."""
    out, _ = run_q(mixed_refs, "refs fold")
    assert out.splitlines()[1].endswith(" · 2 of them via ast: candidates the engine did "
                                         "not resolve (where via!=ast drops them)")
    _ws, store = mixed_refs
    blob = store.put_blob(
        b'{"via": "proxy", "k": "a"}\n{"via": "proxy", "k": "a"}\n{"k": "b"}\n'
    )
    out, code = run_q(mixed_refs, f"records blob:{blob[:12]} --jsonl")
    assert code == 0
    assert out.splitlines()[1] == "rows (census): 3 · shown: 3"
    grouped, _ = run_q(mixed_refs, f"records blob:{blob[:12]} --jsonl | group k")
    assert grouped.splitlines()[1:4] == [
        "rows (census): 3 · shown: 3", "groups (census): a:2 · b:1", "k=a · via=proxy",
    ]


def test_group_puts_every_engine_row_before_any_candidate(ws_store, monkeypatch):
    """Ranked by size, a file of candidates led a grouped refs stream, and a
    file holding an engine row and candidates kept them together: the
    engine's rows of later groups sat past rows a render cap or `get`'s site
    cap cuts. Groups holding engine rows rank first, by how many (then by
    key, the order they had before candidates existed); every engine row
    precedes every candidate; `top` keeps whole groups."""
    from ctx import codeverbs

    U = _candidate
    sites = [
        ("a.py", 1, "def get(self):"),
        ("b.py", 3, "s.get()"),
        U("a.py", 5, "d.get(1)"), U("a.py", 6, "d.get(2)"), U("a.py", 7, "d.get(3)"),
        *(U("c.py", i, f"m.get({i})") for i in range(1, 6)),
    ]
    monkeypatch.setattr(codeverbs, "resolve_refs", lambda _s, _w, _sym: (list(sites), "lsp (fake) · …"))
    out, _ = run_q(ws_store, "refs get | group file")
    body = out.splitlines()[3:]
    assert body[0] == "groups (census, engine rows first): a.py:4 · b.py:1 · c.py:5"
    assert [ln.split(": ", 1)[0] for ln in body[1:]] == [
        "repo:a.py:L1", "repo:b.py:L3",
        "repo:a.py:L5", "repo:a.py:L6", "repo:a.py:L7",
        "repo:c.py:L1", "repo:c.py:L2", "repo:c.py:L3", "repo:c.py:L4", "repo:c.py:L5",
    ]
    top, _ = run_q(ws_store, "refs get | group file | top 1")
    assert [ln.split(": ", 1)[0] for ln in top.splitlines()[4:]] == [
        "repo:a.py:L1", "repo:a.py:L5", "repo:a.py:L6", "repo:a.py:L7",
    ]
    assert top.splitlines()[1].startswith(
        "rows (census): 4 · shown: 4 · capped: 6 rows omitted upstream (1 engine row and "
        "5 via ast candidates past top 1 group; raise N to keep them)"
    )


_DEFAULT_CUT = "declared; narrow with where/top"


@pytest.mark.parametrize(
    "pipeline, census",
    [
        ("refs fold | files | top 1",
         f"rows (census): 1 · shown: 1 · capped: 2 rows omitted upstream ({_DEFAULT_CUT})"),
        ("refs fold | where via=ast | files | top 1",
         f"rows (census): 1 · shown: 1 · capped: 1 rows omitted upstream ({_DEFAULT_CUT})"),
        ("refs fold | group file | count | top 1",
         f"rows (census): 1 · shown: 1 · capped: 2 rows omitted upstream ({_DEFAULT_CUT})"),
        ("refs fold | distinct file | top 1",
         f"rows (census): 1 · shown: 1 · capped: 2 rows omitted upstream ({_DEFAULT_CUT})"),
        ("refs fold | histogram file | top 1",
         f"rows (census): 1 · shown: 1 · capped: 2 rows omitted upstream ({_DEFAULT_CUT})"),
        ("refs fold | files | outline | top 1",
         f"rows (census): 1 · shown: 1 · capped: 2 rows omitted upstream ({_DEFAULT_CUT})"),
        # Rows that are still the engine's are counted, after `get` too.
        ("refs fold | get --context 0 | top 0",
         ("rows (census): 0 · shown: 0 · capped: 3 rows omitted upstream (1 engine row and "
          "2 via ast candidates past top 0; raise N to keep them)")),
    ],
)
def test_top_counts_only_rows_that_are_still_the_engines(mixed_refs, pipeline, census):
    """`top` counted every dropped row without `via` as an engine row under
    a refs disclosure, and `files`, `count`, `distinct`, `histogram` and
    `outline` rows never carry `via`: `refs fold | files | top 1` cut two
    candidate-only files and declared "2 engine rows past top 1", the
    engine's single answer twice over. Only the engine's own rows, which
    say so, are counted as its rows."""
    out, code = run_q(mixed_refs, pipeline)
    assert code == 0
    lines = out.splitlines()
    assert lines[1] == census
    assert lines[2] == f"refs engine: {_MIXED_LABEL}"


def test_where_after_group_reranks_by_the_rows_left(ws_store, monkeypatch):
    """`group` ranks the engine's groups first while engine rows exist; the
    rank survived a `where` that removed them, so `refs get | group file |
    where via=ast | top 1` kept a.py (3 candidates) over c.py (5), under a
    census still saying "engine rows first"."""
    from ctx import codeverbs

    U = _candidate
    sites = [
        ("a.py", 1, "def get(self):"),
        ("b.py", 3, "s.get()"),
        U("a.py", 5, "d.get(1)"), U("a.py", 6, "d.get(2)"), U("a.py", 7, "d.get(3)"),
        *(U("c.py", i, f"m.get({i})") for i in range(1, 6)),
    ]
    monkeypatch.setattr(codeverbs, "resolve_refs", lambda _s, _w, _sym: (list(sites), "lsp (fake) · …"))

    def body(pipeline):
        out, code = run_q(ws_store, pipeline)
        assert code == 0
        lines = out.splitlines()
        groups = next(ln for ln in lines if ln.startswith("groups (census"))
        return groups, [ln.split(": ", 1)[0] for ln in lines[lines.index(groups) + 1:]]

    assert body("refs get | group file | where via=ast") == (
        "groups (census): c.py:5 · a.py:3",
        ["repo:c.py:L1", "repo:c.py:L2", "repo:c.py:L3", "repo:c.py:L4", "repo:c.py:L5",
         "repo:a.py:L5", "repo:a.py:L6", "repo:a.py:L7"],
    )
    assert body("refs get | group file | where via=ast | top 1") == (
        "groups (census): c.py:5",
        ["repo:c.py:L1", "repo:c.py:L2", "repo:c.py:L3", "repo:c.py:L4", "repo:c.py:L5"],
    )
    # a.py lost its engine row: b.py leads, the candidate groups follow by size.
    assert body("refs get | group file | where line!=1") == (
        "groups (census, engine rows first): b.py:1 · c.py:4 · a.py:3",
        ["repo:b.py:L3", "repo:c.py:L2", "repo:c.py:L3", "repo:c.py:L4", "repo:c.py:L5",
         "repo:a.py:L5", "repo:a.py:L6", "repo:a.py:L7"],
    )
    assert body("refs get | group file | where via!=ast") == (
        "groups (census): a.py:1 · b.py:1", ["repo:a.py:L1", "repo:b.py:L3"],
    )


def test_each_stage_declares_only_the_rows_it_dropped(state_home, tmp_path):
    """`callers` declares the unscoped edges it hides; a `top` after it
    dropped rows of its own and the census called them all unscoped, with a
    remedy (`--unscoped`) that does not bring back a row `top` cut."""
    from conftest import make_store, make_ws

    from ctx.query import run_query

    (tmp_path / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    (tmp_path / "a.py").write_text(
        "def shared():\n    return 1\n\n\ndef c1():\n    return shared()\n\n\n"
        "def c2():\n    return shared()\n",
        encoding="utf-8",
    )
    (tmp_path / "b.py").write_text("def caller():\n    return shared()\n", encoding="utf-8")
    ws = make_ws(tmp_path)
    store = make_store(ws)

    alone, _ = run_query(ws, store, "callers shared")
    unscoped = alone.splitlines()[1].split("upstream (", 1)[1][:-1]
    assert unscoped.startswith("unscoped:") and unscoped.endswith("resolve with --unscoped")
    out, _ = run_query(ws, store, "callers shared | top 1")
    assert out.splitlines()[1] == (
        "rows (census): 1 · shown: 1 · capped: 2 rows omitted upstream "
        f"(1 at callers: {unscoped} + 1 at top: declared; narrow with where/top)"
    )


_NOTE_ONLY_LABEL = (
    "lsp (fake) · member-access pass skipped 1 python file naming fold that did not "
    "parse (zz/broken.py; ctx search repo: '\\.fold\\b' lang:python finds the accesses as text)"
)
_FIVE_ENGINE_SITES = [
    ("a.py", 1, "def fold(self):"), ("a.py", 2, "self.fold()"),
    ("b.py", 1, "x.fold()"), ("b.py", 2, "y.fold()"), ("b.py", 3, "z.fold()"),
]


def _rows_and_groups(out: str) -> list[str]:
    """The groups census and the rows: what a pipeline kept, and in which
    order, without the census line or the disclosure under it."""
    lines = out.splitlines()
    return [ln for ln in lines if ln.startswith(("groups (census", "repo:"))]


@pytest.mark.parametrize("pipeline", [
    "refs fold | group file | where line!=3",
    "refs fold | group file | where line!=3 | top 1",
])
def test_where_keeps_the_rank_when_the_disclosure_is_only_a_note(ws_store, monkeypatch, pipeline):
    """`where` re-ranked the groups whenever the source carried a disclosure.
    One that is only a note (a file that did not parse, no candidate added)
    ranked nothing engine-first, yet `where` re-sorted the groups by size and
    key, so tied groups swapped and `top 1` kept a.py where the same pipeline
    without the note (and 57ff133, before the pass) kept b.py. The order is
    the note-free one again; only the disclosure line differs."""
    from ctx import codeverbs

    def run(label):
        monkeypatch.setattr(codeverbs, "resolve_refs",
                            lambda _s, _w, _sym: (list(_FIVE_ENGINE_SITES), label))
        out, code = run_q(ws_store, pipeline)
        assert code == 0
        return out

    noted, plain = run(_NOTE_ONLY_LABEL), run("lsp (fake)")
    assert f"refs engine: {_NOTE_ONLY_LABEL}" in noted.splitlines()
    assert _rows_and_groups(noted) == _rows_and_groups(plain)
    assert _rows_and_groups(noted)[:3] == [
        "groups (census): b.py:2" + ("" if pipeline.endswith("top 1") else " · a.py:2"),
        "repo:b.py:L1: x.fold()", "repo:b.py:L2: y.fold()",
    ]


@pytest.mark.parametrize("stage", [
    "group {f}", "group {f} | count", "where {f}=True", "where {f}!=True", "where {f}~T",
    "distinct {f}", "histogram {f}",
])
def test_the_private_engine_mark_is_absent_to_named_fields(mixed_refs, stage):
    """The `_engine` mark that tells `top` which rows the engine returned is
    the executor's, not data, yet a user could name it: `refs fold | group
    _engine` printed `True:1 · ∅:2`, `histogram _engine` a `True` bucket and
    `where _engine=True` filtered on it. Named, it reads as a field no row
    has."""
    import re

    def run(field):
        out, code = run_q(mixed_refs, "refs fold | " + stage.format(f=field))
        assert code == 0
        return re.sub(r"blob:[0-9a-f]{12}", "blob:…", out)

    assert run("_engine") == run("_absent")


def test_count_after_an_engine_first_group_carries_the_engine_rows(ws_store, monkeypatch):
    """`refs get | group file | count` listed `a.py n=4`, `b.py n=1`, then
    `c.py n=5`: ranked engine-first, with no census line to say so, a group
    of 1 above a group of 5 read as a mis-sort. Each group row now carries
    the engine rows it is ranked by; without candidates nothing changes."""
    from ctx import codeverbs

    U = _candidate
    engine = [("a.py", 1, "def get(self):"), ("b.py", 3, "s.get()")]
    cands = [U("a.py", 5, "d.get(1)"), U("a.py", 6, "d.get(2)"), U("a.py", 7, "d.get(3)"),
             *(U("c.py", i, f"m.get({i})") for i in range(1, 6))]

    def body(sites, pipeline):
        monkeypatch.setattr(codeverbs, "resolve_refs",
                            lambda _s, _w, _sym: (list(sites), "lsp (fake) · …"))
        out, code = run_q(ws_store, pipeline)
        assert code == 0
        return [ln for ln in out.splitlines() if ln.startswith(("group=", "engine_rows="))]

    assert body(engine + cands, "refs get | group file | count") == [
        "engine_rows=1 · group=a.py · n=4",
        "engine_rows=1 · group=b.py · n=1",
        "engine_rows=0 · group=c.py · n=5",
    ]
    # Ranked by size (no engine row left, or no candidate): no new field.
    assert body(engine + cands, "refs get | group file | where via=ast | count") == [
        "group=c.py · n=5", "group=a.py · n=3",
    ]
    assert body(engine, "refs get | group file | count") == [
        "group=a.py · n=1", "group=b.py · n=1",
    ]
