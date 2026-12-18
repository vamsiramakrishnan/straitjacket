"""M-B acceptance: symbol-addressed code verbs (def/refs/diag) with the
provenance contract — every emitted site snapshot-backed and span-tagged."""

import builtins
import os
import re
import sys

import pytest

from conftest import make_store, make_ws


@pytest.fixture(autouse=True)
def _no_language_server(monkeypatch):
    """These tests pin the jedi and textual rungs by their disclosed labels.
    On a machine with a language server on PATH the ladder's new top rung
    (`ctx lsp`) would answer first, correctly, and the labels would differ;
    the tier has its own tests (tests/test_lsp.py)."""
    monkeypatch.setenv("CTX_LSP", "off")


def _has_jedi() -> bool:
    try:
        import jedi  # noqa: F401

        return True
    except ImportError:
        return False


jedi_required = pytest.mark.skipif(
    not _has_jedi() or os.environ.get("CTX_CODE_ENGINE") == "ast",
    reason="jedi not installed or explicitly disabled by the builtin-engine run",
)


def _seed_pkg(root):
    pkg = root / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "storelike.py").write_text(
        "class StoreLike:\n"
        "    def put_blob(self, data):\n"
        "        return len(data)\n"
        "\n"
        "    def helper(self):\n"
        "        return self.put_blob(b'x')\n",
        encoding="utf-8",
    )
    (pkg / "user.py").write_text(
        "from pkg.storelike import StoreLike\n"
        "\n"
        "def use():\n"
        "    return StoreLike().put_blob(b'abc')\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------- def
@jedi_required
def test_def_resolves_method_with_snapshot_and_span(state_home, workspace_dir):
    from ctx.codeverbs import cmd_def
    from ctx.retrieval import Selector, get

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_pkg(workspace_dir)

    out = cmd_def(store, ws, "repo:pkg/storelike.py:StoreLike.put_blob")
    assert "engine jedi" in out.splitlines()[0]
    assert "definition: repo:pkg/storelike.py L2:3" in out
    assert "snapshot: snapshot:" in out
    assert "def put_blob" in out

    # The minted span resolves through ctx get to the definition body.
    sid = re.search(r"span: (\w+)", out).group(1)
    got = get(store, ws, "repo:pkg/storelike.py", Selector(span=sid))
    assert "def put_blob" in got and "return len(data)" in got


def test_def_ast_engine_same_shape(state_home, workspace_dir, monkeypatch):
    from ctx.codeverbs import cmd_def

    monkeypatch.setenv("CTX_CODE_ENGINE", "ast")
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_pkg(workspace_dir)

    out = cmd_def(store, ws, "repo:pkg/storelike.py:StoreLike.put_blob")
    assert "engine ast" in out.splitlines()[0]
    assert "definition: repo:pkg/storelike.py L2:3" in out
    assert "snapshot: snapshot:" in out
    assert "span: " in out
    assert "def put_blob" in out
    # --symbol style parses to the same target.
    out2 = cmd_def(store, ws, "repo:pkg/storelike.py --symbol StoreLike.put_blob")
    assert out == out2


def test_def_unknown_symbol_is_actionable(state_home, workspace_dir, monkeypatch):
    from ctx.codeverbs import cmd_def
    from ctx.retrieval import RetrievalError

    monkeypatch.setenv("CTX_CODE_ENGINE", "ast")
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_pkg(workspace_dir)
    with pytest.raises(RetrievalError, match="not found"):
        cmd_def(store, ws, "repo:pkg/storelike.py:Missing.symbol")
    with pytest.raises(RetrievalError, match="grammar"):
        cmd_def(store, ws, "repo:pkg/storelike.py")


# --------------------------------------------------------------------- refs
def test_refs_three_sites_two_files_ast(state_home, workspace_dir, monkeypatch):
    from ctx.codeverbs import cmd_refs

    monkeypatch.setenv("CTX_CODE_ENGINE", "ast")
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_pkg(workspace_dir)

    out = cmd_refs(store, ws, "put_blob", None)
    assert "engine ast (textual)" in out.splitlines()[0]
    assert "sites: 3 · shown: 3" in out
    lines = out.splitlines()
    idx = [i for i, ln in enumerate(lines) if ln.startswith("repo:")]
    assert [lines[i].split(":")[1] + ":" + lines[i].split(":")[2] for i in idx] == [
        "pkg/storelike.py:L2",
        "pkg/storelike.py:L6",
        "pkg/user.py:L4",
    ]
    assert "snapshots:" in out
    assert "pkg/storelike.py → snapshot:" in out
    assert "pkg/user.py → snapshot:" in out


@jedi_required
def test_refs_jedi_across_files(state_home, workspace_dir):
    from ctx.codeverbs import cmd_refs

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_pkg(workspace_dir)

    out = cmd_refs(store, ws, "StoreLike.put_blob", None)
    assert "engine jedi" in out.splitlines()[0]
    assert "repo:pkg/storelike.py:L2:" in out
    assert "repo:pkg/user.py:L4:" in out
    assert out.index("repo:pkg/storelike.py:L2:") < out.index("repo:pkg/user.py:L4:")
    assert "snapshots:" in out


def test_refs_cap_and_continuation(state_home, workspace_dir, monkeypatch):
    from ctx.codeverbs import cmd_refs

    monkeypatch.setenv("CTX_CODE_ENGINE", "ast")
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    (workspace_dir / "many.py").write_text(
        "".join(f"needle_{i} = needle({i})\n" for i in range(90)), encoding="utf-8"
    )

    out = cmd_refs(store, ws, "needle", None)
    cap = ws.config.budgets.max_matches
    assert f"sites: 90 · shown: {cap} · truncated" in out
    assert "next: ctx refs needle" in out


# --------------------------------------------------------------------- diag
def _has_pyflakes() -> bool:
    import importlib.util

    return importlib.util.find_spec("pyflakes") is not None


@pytest.mark.skipif(not _has_pyflakes(), reason="pyflakes not installed")
def test_diag_pyflakes_unused_import(state_home, workspace_dir):
    from ctx.codeverbs import cmd_diag

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    (workspace_dir / "bad.py").write_text("import os\n\nx = 1\n", encoding="utf-8")

    out = cmd_diag(store, ws, None)
    assert "checker pyflakes" in out.splitlines()[0]
    assert "warning 1" in out
    assert "repo:bad.py:L1: 'os' imported but unused" in out
    assert "checked: 1 of 1 python files" in out
    assert cmd_diag(store, ws, None) == out  # deterministic


def test_diag_py_compile_fallback(state_home, workspace_dir, monkeypatch):
    import ctx.codeverbs as codeverbs

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    (workspace_dir / "broken.py").write_text("def f(:\n    pass\n", encoding="utf-8")
    monkeypatch.setattr(codeverbs, "_pyflakes_available", lambda: False)

    out = codeverbs.cmd_diag(store, ws, None)
    assert "checker py_compile" in out.splitlines()[0]
    assert "error 1" in out
    assert "repo:broken.py:L1:" in out


# -------------------------------------------------------------- determinism
def test_def_and_refs_byte_identical_across_invocations(state_home, workspace_dir):
    from ctx.codeverbs import cmd_def, cmd_refs

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_pkg(workspace_dir)

    d1 = cmd_def(store, ws, "repo:pkg/storelike.py:StoreLike.put_blob")
    d2 = cmd_def(store, ws, "repo:pkg/storelike.py:StoreLike.put_blob")
    assert d1 == d2
    r1 = cmd_refs(store, ws, "put_blob", None)
    r2 = cmd_refs(store, ws, "put_blob", None)
    assert r1 == r2


# ---------------------------------------------------------------------- mcp
def test_mcp_dispatch_def(state_home, workspace_dir):
    from ctx.mcp import _dispatch

    _seed_pkg(workspace_dir)
    out = _dispatch(
        {
            "op": "def",
            "workspace": str(workspace_dir),
            "options": {"target": "repo:pkg/storelike.py:StoreLike.put_blob"},
        }
    )
    assert out.startswith("[ctx def repo:pkg/storelike.py:StoreLike.put_blob")
    assert "engine" in out.splitlines()[0]
    assert "snapshot: snapshot:" in out


# ------------------------------------------------------------- jedi absence
def test_jedi_absent_degrades_to_ast_with_disclosure(
    state_home, workspace_dir, monkeypatch
):
    from ctx.codeverbs import cmd_def, cmd_refs

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_pkg(workspace_dir)

    real_import = builtins.__import__

    def no_jedi(name, *args, **kwargs):
        if name == "jedi" or name.startswith("jedi."):
            raise ImportError("jedi disabled for test")
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "jedi", raising=False)
    monkeypatch.setattr(builtins, "__import__", no_jedi)

    out = cmd_def(store, ws, "repo:pkg/storelike.py:StoreLike.put_blob")
    assert "engine ast" in out.splitlines()[0]
    assert "def put_blob" in out
    refs = cmd_refs(store, ws, "put_blob", None)
    assert "engine ast (textual)" in refs.splitlines()[0]
    assert "sites: 3" in refs


# ------------------------------------------------- non-Python code verbs
# Found by `evals/verb_coverage.py`, which asks the only question that
# matters about an affordance: `ctx map` prints `repo:<path> --symbol <name>`
# as the address to use next — does `ctx def` resolve it? Baseline across six
# languages was 18/80: every Python address resolved and every other one was
# refused, because both engines were Python-only and nothing said so.

GO_SOURCE = """package api

const (
\taccept = "Accept"
)

type Client struct {
\thttp *http.Client
}

func NewClientFromHTTP(c *http.Client) *Client {
\treturn &Client{http: c}
}

func use() *Client {
\treturn NewClientFromHTTP(nil)
}
"""


def _seed_go(root):
    (root / "client.go").write_text(GO_SOURCE, encoding="utf-8")


def _skeleton_backed(ws, store, rel):
    """Whether this environment can parse `rel` at all — the roster decides,
    so a thin install skips rather than reporting a false defect."""
    from ctx.skeleton import backend_roster, language_for

    return backend_roster().get(language_for(rel) or "", "none") != "none"


def test_def_resolves_a_non_python_symbol(state_home, workspace_dir):
    from ctx.codeverbs import cmd_def

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_go(workspace_dir)
    if not _skeleton_backed(ws, store, "client.go"):
        pytest.skip("no Go backend in this environment (see ctx doctor)")

    out = cmd_def(store, ws, "repo:client.go:NewClientFromHTTP")
    assert "engine skeleton" in out.splitlines()[0]
    assert "definition: repo:client.go L" in out
    assert "func NewClientFromHTTP" in out


def test_def_resolves_a_symbol_only_ctags_knows(state_home, workspace_dir):
    """`ctx map` advertises from ctags; the skeleton answers with whichever
    backend came first, and for Go that is tree-sitter with a narrower idea of
    what counts. A package constant fell in that gap: advertised, then
    refused. The ctags rung closes it."""
    from ctx.codeverbs import cmd_def
    from ctx.skeleton import _ctags_path

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_go(workspace_dir)
    if _ctags_path() is None:
        pytest.skip("universal-ctags not on PATH (see ctx doctor)")

    out = cmd_def(store, ws, "repo:client.go:accept")
    assert "definition: repo:client.go L" in out


def test_refs_finds_sites_outside_python(state_home, workspace_dir, monkeypatch):
    """The textual rung is the ladder's floor, so it must be the least
    language-specific one. Scanning `**/*.py` only made `ctx refs` answer
    "sites: 0" on a Go repository — not a refusal, a wrong answer."""
    from ctx.codeverbs import cmd_refs

    monkeypatch.setenv("CTX_CODE_ENGINE", "ast")
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_go(workspace_dir)

    out = cmd_refs(store, ws, "NewClientFromHTTP", None)
    assert "sites: 2 · shown: 2" in out
    assert "repo:client.go:L11" in out and "repo:client.go:L16" in out


def test_a_definition_verb_still_refuses_a_file_it_cannot_parse(
    state_home, workspace_dir
):
    """Widening the language set must not turn a refusal into a guess."""
    from ctx.codeverbs import cmd_def
    from ctx.retrieval import RetrievalError

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    (workspace_dir / "notes.md").write_text("# Title\n\nprose\n", encoding="utf-8")

    with pytest.raises(RetrievalError):
        cmd_def(store, ws, "repo:notes.md:Title")


# --------------------------------- refs: receivers a semantic rung cannot type
# `ctx q 'refs charge'` printed `rows (census): 1` -- the definition alone --
# on a fixture that reaches the method through 24 member accesses, mostly on
# untyped parameters, 2 of 2 times: pyright (like jedi and scip-python)
# resolves a member access through the receiver's type, and an untyped
# parameter has none declared. The ladder now adds every Python
# `<expr>.charge` the semantic rung did not return, marked and counted. These
# tests stand in a fake language server for the semantic rung, so no real
# server runs.

GATEWAY_PY = '''"""Gateway module.

Example::

    gateway.charge(order.total)
"""


class Gateway:
    def charge(self, amount):
        """Charge ``amount``; ``gateway.charge(x)`` here is prose."""
        return amount

    def retry(self, amount):
        return self.charge(amount)
'''

SETTLE_PY = '''import billing.gateway as gw_mod


def settle(gateway, amount):
    # gateway.charge(amount) is retried by the worker
    note = "gateway.charge(amount) runs nightly"
    return gateway.charge(amount), note


def settle_later(gw):
    return (gw
            .charge(1))


def settle_class(obj):
    return gw_mod.Gateway.charge(obj, 2)
'''

DEF_SITE = ("billing/gateway.py", 10, "    def charge(self, amount):")
#: Every member access of `.charge` in the fixture, by (file, line): `self`
#: (gateway.py L15), an untyped parameter (settle.py L7), a call split over two
#: lines (settle.py L12, the line holding the name), a module alias (L16).
MEMBER_SITES = [
    ("billing/gateway.py", 15, "        return self.charge(amount)"),
    ("billing/settle.py", 7, "    return gateway.charge(amount), note"),
    ("billing/settle.py", 12, "            .charge(1))"),
    ("billing/settle.py", 16, "    return gw_mod.Gateway.charge(obj, 2)"),
]
ADDED_LABEL = (
    "lsp (fake-ls) · 4 .charge member accesses not returned by the engine "
    "added via ast (receiver type unchecked)"
)


def _seed_receivers(root):
    (root / "billing").mkdir()
    (root / "billing" / "__init__.py").write_text("", encoding="utf-8")
    (root / "billing" / "gateway.py").write_text(GATEWAY_PY, encoding="utf-8")
    (root / "billing" / "settle.py").write_text(SETTLE_PY, encoding="utf-8")
    # Same-name attribute in files that are not Python: never added.
    (root / "web").mkdir()
    (root / "web" / "app.js").write_text(
        "export function pay(client) { return client.charge(10); }\n", encoding="utf-8"
    )
    (root / "docs").mkdir()
    (root / "docs" / "usage.md").write_text("Call gateway.charge(order) nightly.\n", encoding="utf-8")


def _fake_semantic_rung(monkeypatch, sites, server="fake-ls"):
    """The language-server rung answers with exactly ``sites``."""
    from ctx import codeverbs

    monkeypatch.setenv("CTX_LSP", "on")
    monkeypatch.setattr(codeverbs, "_lsp_refs", lambda _s, _w, _sym: (list(sites), server))


def test_refs_adds_member_accesses_the_semantic_rung_did_not_return(
    state_home, workspace_dir, monkeypatch
):
    from ctx import codeverbs

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_receivers(workspace_dir)
    _fake_semantic_rung(monkeypatch, [DEF_SITE])

    sites, label = codeverbs.resolve_refs(store, ws, "charge")
    assert label == ADDED_LABEL
    assert sites == [DEF_SITE, *MEMBER_SITES]
    # The engine's own row stays plain; the added ones say what they are.
    assert not isinstance(sites[0], codeverbs.UnresolvedSite)
    assert all(isinstance(s, codeverbs.UnresolvedSite) for s in sites[1:])
    # Decoys: a docstring (gateway.py L5, L11), a comment and a string
    # (settle.py L5, L6), and the same attribute in .js / .md files.
    cited = {(f, ln) for f, ln, _ in sites}
    for decoy in (("billing/gateway.py", 5), ("billing/gateway.py", 11),
                  ("billing/settle.py", 5), ("billing/settle.py", 6)):
        assert decoy not in cited
    assert not any(f.startswith(("web/", "docs/")) for f, _, _ in sites)
    # A qualified name counts its last component's accesses the same way.
    assert codeverbs.resolve_refs(store, ws, "Gateway.charge")[1] == ADDED_LABEL


def test_refs_member_pass_changes_nothing_when_the_rung_found_every_site(
    state_home, workspace_dir, monkeypatch
):
    """The pass runs, finds the four accesses already answered, and leaves the
    answer -- and every renderer's bytes -- exactly as the rung gave them."""
    from ctx import codeverbs
    from ctx.mcp import _dispatch
    from ctx.query import run_query

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_receivers(workspace_dir)
    complete = [DEF_SITE, *MEMBER_SITES]
    _fake_semantic_rung(monkeypatch, complete)

    scans = []
    real_scan = codeverbs._python_member_scan

    def spy(store_, ws_, name):
        scans.append(real_scan(store_, ws_, name))
        return scans[-1]

    monkeypatch.setattr(codeverbs, "_python_member_scan", spy)
    sites, label = codeverbs.resolve_refs(store, ws, "charge")
    assert len(scans) == 1 and len(scans[0].accesses) == 4 and scans[0].defined
    assert (sites, label) == (complete, "lsp (fake-ls)")
    assert not any(isinstance(s, codeverbs.UnresolvedSite) for s in sites)

    def outputs():
        return (
            codeverbs.cmd_refs(store, ws, "charge", None),
            run_query(ws, store, "refs charge | group file")[0],
            _dispatch({"op": "refs", "workspace": str(workspace_dir),
                       "options": {"symbol": "charge"}}),
        )

    with_pass = outputs()
    monkeypatch.setattr(
        codeverbs, "_add_unresolved_members", lambda _s, _w, _sym, st, lb: (st, lb)
    )
    assert outputs() == with_pass  # byte-identical to the ladder without the pass
    assert with_pass[0].splitlines()[0] == "[ctx refs charge · engine lsp (fake-ls)]"
    assert "via" not in with_pass[0] and "via" not in with_pass[1]


def test_cmd_refs_marks_added_rows_and_counts_them(state_home, workspace_dir, monkeypatch):
    from ctx.codeverbs import cmd_refs

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_receivers(workspace_dir)
    _fake_semantic_rung(monkeypatch, [DEF_SITE])

    out = cmd_refs(store, ws, "charge", None)
    lines = out.splitlines()
    assert lines[0] == f"[ctx refs charge · engine {ADDED_LABEL}]"
    assert lines[1] == "repo:billing/gateway.py:L10:     def charge(self, amount):"  # the engine's
    assert "repo:billing/gateway.py:L15:         return self.charge(amount) · via ast" in lines
    assert "repo:billing/settle.py:L7:     return gateway.charge(amount), note · via ast" in lines
    assert "  sites: 5 · shown: 5 · via ast (receiver unchecked): 4" in lines
    # Narrowed with --path, the coverage counts what is left; the header
    # still states what the pass added repo-wide.
    scoped = cmd_refs(store, ws, "charge", "billing/gateway.py")
    assert "  sites: 2 · shown: 2 · via ast (receiver unchecked): 1" in scoped.splitlines()


def test_refs_member_pass_counts_python_files_it_could_not_parse(
    state_home, workspace_dir, monkeypatch
):
    from ctx import codeverbs

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_receivers(workspace_dir)
    (workspace_dir / "legacy").mkdir()
    (workspace_dir / "legacy" / "old.py").write_text(
        'print "settling"\ngateway.charge(1)\n', encoding="utf-8"
    )
    # Not naming the symbol, a broken file is not this answer's concern.
    (workspace_dir / "legacy" / "other.py").write_text('print "unrelated"\n', encoding="utf-8")
    _fake_semantic_rung(monkeypatch, [DEF_SITE])

    sites, label = codeverbs.resolve_refs(store, ws, "charge")
    assert label == (
        ADDED_LABEL + " · member-access pass skipped 1 python file naming charge "
        "that did not parse (ctx diag lists syntax errors)"
    )
    assert not any(f.startswith("legacy/") for f, _, _ in sites)


def test_refs_member_pass_leaves_non_python_symbols_alone(
    state_home, workspace_dir, monkeypatch
):
    """Dynamic receivers are Python's gap. A server for a statically typed
    language types the receiver itself, so a symbol no Python file defines
    keeps the engine's answer, even when a Python file spells `.Settle`."""
    from ctx import codeverbs

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    (workspace_dir / "pay").mkdir()
    (workspace_dir / "pay" / "client.go").write_text(
        "package pay\n\ntype Client struct{}\n\n"
        "func (c *Client) Settle(amount int) int { return amount }\n",
        encoding="utf-8",
    )
    (workspace_dir / "call.py").write_text("def run(c):\n    return c.Settle(1)\n", encoding="utf-8")
    go_site = ("pay/client.go", 5, "func (c *Client) Settle(amount int) int { return amount }")
    _fake_semantic_rung(monkeypatch, [go_site], server="gopls")

    scans = []
    real_scan = codeverbs._python_member_scan
    monkeypatch.setattr(
        codeverbs, "_python_member_scan",
        lambda s, w, n: scans.append(real_scan(s, w, n)) or scans[-1],
    )
    assert codeverbs.resolve_refs(store, ws, "Settle") == ([go_site], "lsp (gopls)")
    assert len(scans[0].accesses) == 1 and not scans[0].defined


def test_refs_textual_floor_is_not_augmented(state_home, workspace_dir, monkeypatch):
    """The floor already matches every spelling of the name (decoys included,
    and labelled textual); the pass is for semantic answers only."""
    from ctx import codeverbs

    monkeypatch.setenv("CTX_LSP", "off")
    monkeypatch.setenv("CTX_CODE_ENGINE", "ast")
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_receivers(workspace_dir)

    def never(*_a):
        raise AssertionError("member-access pass ran on the textual floor")

    monkeypatch.setattr(codeverbs, "_python_member_scan", never)
    sites, label = codeverbs.resolve_refs(store, ws, "charge")
    assert label == "ast (textual)"
    assert sites == codeverbs._ast_refs(store, ws, "charge", None)[0]
    assert ("billing/settle.py", 5) in {(f, ln) for f, ln, _ in sites}  # the comment


def test_refs_member_pass_sees_decorators_and_f_strings(
    state_home, workspace_dir, monkeypatch
):
    """The walk skips subtrees that touch no line naming the symbol; a
    decorator sits above its definition's span and an f-string's inner
    positions are loose, so both are the cases that pruning could lose."""
    from ctx import codeverbs

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_receivers(workspace_dir)
    (workspace_dir / "billing" / "hooks.py").write_text(
        "import billing.gateway as gw_mod\n"
        "\n"
        "\n"
        "@gw_mod.Gateway.charge\n"
        "def wrapped():\n"
        "    return 1\n"
        "\n"
        "\n"
        "def show(gw):\n"
        "    return f\"charged {gw.charge(3)}\"\n",
        encoding="utf-8",
    )
    _fake_semantic_rung(monkeypatch, [DEF_SITE])

    sites, label = codeverbs.resolve_refs(store, ws, "charge")
    cited = {(f, ln) for f, ln, _ in sites}
    assert {("billing/hooks.py", 4), ("billing/hooks.py", 10)} <= cited
    assert label.startswith("lsp (fake-ls) · 6 .charge member accesses")


def test_refs_disclosure_reaches_mcp_and_plan_surfaces(state_home, workspace_dir, monkeypatch):
    from ctx import codeverbs
    from ctx.mcp import _dispatch
    from ctx.plan_exec import _engine_identity
    from ctx.plan_ops import OPS, PlanContext

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_receivers(workspace_dir)
    _fake_semantic_rung(monkeypatch, [DEF_SITE])

    refs = _dispatch({"op": "refs", "workspace": str(workspace_dir),
                      "options": {"symbol": "charge"}})
    assert refs.splitlines()[0] == f"[ctx refs charge · engine {ADDED_LABEL}]"
    assert "return gateway.charge(amount), note · via ast" in refs
    q = _dispatch({"op": "q", "workspace": str(workspace_dir),
                   "options": {"pipeline": "refs charge | count"}})
    assert f"refs engine: {ADDED_LABEL}" in q.splitlines()

    pc = PlanContext(ws=ws, store=store)
    node = OPS["code.refs"].fn(pc, {"symbol": "charge"}, None)
    assert node["meta"]["engine"] == ADDED_LABEL
    assert [r.get("via") for r in node["rows"]] == [None, "ast", "ast", "ast", "ast"]
    piped = OPS["q.pipe"].fn(pc, {"query": "refs charge | count"}, None)
    assert piped["meta"]["engine"] == f"q · refs engine: {ADDED_LABEL}"
    assert piped["rows"] == [{"n": 5}]
    # A plan node cached before this ladder existed must not be replayed.
    assert _engine_identity(OPS["code.refs"]).endswith("+" + codeverbs.REFS_LADDER_REVISION)


def test_refs_member_pass_keeps_parser_warnings_off_stderr(
    state_home, workspace_dir, monkeypatch
):
    """A file with an invalid string escape makes the parser warn, which an
    unconfigured interpreter prints on stderr; stderr reaches hook and MCP
    hosts, and the warning is about that file, not about this answer."""
    from ctx import codeverbs

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_receivers(workspace_dir)
    (workspace_dir / "billing" / "rx.py").write_text(
        'PATTERN = "\\d+"\n\n\ndef go(gw):\n    return gw.charge(PATTERN)\n', encoding="utf-8"
    )
    _fake_semantic_rung(monkeypatch, [DEF_SITE])
    import warnings

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        sites, _ = codeverbs.resolve_refs(store, ws, "charge")
    assert ("billing/rx.py", 5) in {(f, ln) for f, ln, _ in sites}
    assert [str(w.message) for w in caught if issubclass(w.category, SyntaxWarning)] == []


def test_refs_member_pass_failure_is_declared_not_silent(state_home, workspace_dir, monkeypatch):
    """If the pass cannot read the tree, the engine's answer still comes back
    -- labelled as possibly short, with the command that finds the rest."""
    from ctx import codeverbs
    from ctx.query import run_query

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_receivers(workspace_dir)
    _fake_semantic_rung(monkeypatch, [DEF_SITE])

    def unreadable(*_a):
        raise OSError("tree unreadable")

    monkeypatch.setattr(codeverbs, "_python_member_scan", unreadable)
    sites, label = codeverbs.resolve_refs(store, ws, "charge")
    want = ("lsp (fake-ls) · member-access pass unavailable (OSError; "
            "ctx search '\\.charge\\b' finds the accesses)")
    assert (sites, label) == ([DEF_SITE], want)
    out, _ = run_query(ws, store, "refs charge")
    assert out.splitlines()[1:3] == ["rows (census): 1 · shown: 1", f"refs engine: {want}"]
