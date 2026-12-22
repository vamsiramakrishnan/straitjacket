"""M-B acceptance: symbol-addressed code verbs (def/refs/diag) with the
provenance contract — every emitted site snapshot-backed and span-tagged."""

import builtins
import os
import re
import shutil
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
    "added via ast (receiver type unchecked; bare-name uses not searched: "
    "ctx search repo: '\\bcharge\\b' lang:python)"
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


#: What `ctx refs`/the MCP `refs` op and `ctx q` printed for the complete
#: answer on the code before the member pass existed (1.9.0), captured with
#: this fixture. Snapshot ids name the workspace's path, so they are masked.
_COMPLETE_REFS = (
    "[ctx refs charge · engine lsp (fake-ls)]\n"
    "repo:billing/gateway.py:L10:     def charge(self, amount):\n"
    "repo:billing/gateway.py:L15:         return self.charge(amount)\n"
    "repo:billing/settle.py:L7:     return gateway.charge(amount), note\n"
    "repo:billing/settle.py:L12:             .charge(1))\n"
    "repo:billing/settle.py:L16:     return gw_mod.Gateway.charge(obj, 2)\n"
    "coverage:\n"
    "  sites: 5 · shown: 5\n"
    "snapshots:\n"
    "  billing/gateway.py → snapshot:…\n"
    "  billing/settle.py → snapshot:…"
)
_COMPLETE_Q_GROUPED = (
    "[ctx q · 2 stages · sites · blob:5696f0106b70]\n"
    "rows (census): 5 · shown: 5\n"
    "groups (census): billing/settle.py:3 · billing/gateway.py:2\n"
    "repo:billing/settle.py:L7: return gateway.charge(amount), note\n"
    "repo:billing/settle.py:L12: .charge(1))\n"
    "repo:billing/settle.py:L16: return gw_mod.Gateway.charge(obj, 2)\n"
    "repo:billing/gateway.py:L10: def charge(self, amount):\n"
    "repo:billing/gateway.py:L15: return self.charge(amount)"
)


def test_refs_member_pass_changes_nothing_when_the_rung_found_every_site(
    state_home, workspace_dir, monkeypatch
):
    """The pass adds the one access a rung leaves out; given every site, it
    runs, finds all four already answered, and every renderer prints the
    bytes it printed before the pass existed (pinned from that code, not
    from this code with the pass stubbed out)."""
    from ctx import codeverbs
    from ctx.mcp import _dispatch
    from ctx.query import run_query

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_receivers(workspace_dir)
    _fake_semantic_rung(monkeypatch, [DEF_SITE, *MEMBER_SITES[:-1]])
    sites, label = codeverbs.resolve_refs(store, ws, "charge")
    assert sites == [DEF_SITE, *MEMBER_SITES]
    assert isinstance(sites[-1], codeverbs.UnresolvedSite)
    assert label.startswith("lsp (fake-ls) · 1 .charge member access not returned")

    complete = [DEF_SITE, *MEMBER_SITES]
    _fake_semantic_rung(monkeypatch, complete)
    scans = []
    real_scan = getattr(codeverbs, "_python_member_scan", None)

    def spy(store_, ws_, name):
        scans.append(real_scan(store_, ws_, name))
        return scans[-1]

    monkeypatch.setattr(codeverbs, "_python_member_scan", spy, raising=False)
    sites, label = codeverbs.resolve_refs(store, ws, "charge")
    assert len(scans) == 1 and len(scans[0].accesses) == 4 and scans[0].defined
    assert (sites, label) == (complete, "lsp (fake-ls)")
    assert not any(isinstance(s, codeverbs.UnresolvedSite) for s in sites)

    def masked(text):
        return re.sub(r"snapshot:[0-9a-f]{12}", "snapshot:…", text)

    assert masked(codeverbs.cmd_refs(store, ws, "charge", None)) == _COMPLETE_REFS
    assert run_query(ws, store, "refs charge | group file")[0] == _COMPLETE_Q_GROUPED
    mcp = _dispatch({"op": "refs", "workspace": str(workspace_dir),
                     "options": {"symbol": "charge"}})
    assert masked(mcp) == _COMPLETE_REFS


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
    # Narrowed with --path, the coverage counts what is left, and so does
    # the header (it counted the pass's repo-wide 4 before).
    scoped = cmd_refs(store, ws, "charge", "billing/gateway.py")
    assert "  sites: 2 · shown: 2 · via ast (receiver unchecked): 1" in scoped.splitlines()
    assert scoped.splitlines()[0] == (
        "[ctx refs charge · path billing/gateway.py · engine lsp (fake-ls) · 1 .charge "
        "member access not returned by the engine added via ast (receiver type "
        "unchecked; bare-name uses not searched: ctx search repo:billing/gateway.py "
        "'\\bcharge\\b' lang:python)]"
    )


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
    # The note names files, so it rides the label as its trailer.
    assert label == ADDED_LABEL
    assert label.trailer == (
        "member-access pass skipped 1 python file naming charge "
        "that did not parse (legacy/old.py; ctx search repo: '\\.charge\\b' "
        "lang:python finds the accesses as text)"
    )
    assert not any(f.startswith("legacy/") for f, _, _ in sites)


def test_refs_member_pass_leaves_non_python_symbols_alone(
    state_home, workspace_dir, monkeypatch
):
    """Dynamic receivers are Python's gap. A server for a statically typed
    language types the receiver itself, so an answer that cites no Python
    file is kept as given, even when a Python file spells `.Settle`; the
    scan does not even run. An answer citing a Python file, in the same
    tree, is the one that gets the scan and the other access."""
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
    (workspace_dir / "jobs.py").write_text("def go(c):\n    return c.Settle(2)\n", encoding="utf-8")
    go_site = ("pay/client.go", 5, "func (c *Client) Settle(amount int) int { return amount }")
    py_site = ("call.py", 2, "    return c.Settle(1)")

    scans = []
    real_scan = getattr(codeverbs, "_python_member_scan", None)
    monkeypatch.setattr(
        codeverbs, "_python_member_scan",
        lambda s, w, n: scans.append(real_scan(s, w, n)) or scans[-1],
        raising=False,
    )
    _fake_semantic_rung(monkeypatch, [py_site], server="pyright-langserver")
    sites, _ = codeverbs.resolve_refs(store, ws, "Settle")
    assert sites == [py_site, ("jobs.py", 2, "    return c.Settle(2)")]
    assert len(scans) == 1

    _fake_semantic_rung(monkeypatch, [go_site], server="gopls")
    assert codeverbs.resolve_refs(store, ws, "Settle") == ([go_site], "lsp (gopls)")
    assert len(scans) == 1  # the Go answer never started one


def test_refs_textual_floor_is_not_augmented(state_home, workspace_dir, monkeypatch):
    """The floor already matches every spelling of the name (decoys included,
    and labelled textual); the pass is for semantic answers only. The same
    tree answered by a semantic rung does get it."""
    from ctx import codeverbs

    monkeypatch.setenv("CTX_CODE_ENGINE", "ast")
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_receivers(workspace_dir)
    _fake_semantic_rung(monkeypatch, [DEF_SITE])
    assert codeverbs.resolve_refs(store, ws, "charge")[1] == ADDED_LABEL

    monkeypatch.setenv("CTX_LSP", "off")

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
    from ctx.mcp import _dispatch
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
    # The stage's private engine-row mark stays inside the executor.
    assert not [k for r in node["rows"] for k in r if k.startswith("_")]
    piped = OPS["q.pipe"].fn(pc, {"query": "refs charge | count"}, None)
    assert piped["meta"]["engine"] == f"q · refs engine: {ADDED_LABEL}"
    assert piped["rows"] == [{"n": 5}]
    # No plan cache can replay a pre-pass census of 1: `code.refs` is never
    # cached (only observe ops marked cacheable are; plan_exec), so the
    # engine identity is not part of any key this answer is stored under.
    assert not OPS["code.refs"].cacheable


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
            "ctx search repo: '\\.charge\\b' lang:python finds the accesses)")
    assert (sites, label) == ([DEF_SITE], want)
    out, _ = run_query(ws, store, "refs charge")
    assert out.splitlines()[1:3] == ["rows (census): 1 · shown: 1", f"refs engine: {want}"]


# ----------------------- refs: what the first version of the member pass missed
# Each test below failed on the first version of the pass.


def _fake_scip_rung(monkeypatch, sites):
    """The SCIP rung answers ``scip (exact)`` with exactly ``sites``."""
    from ctx import scip_ingest

    monkeypatch.setattr(scip_ingest, "refs", lambda _ws, _sym, store=None: list(sites))


_TYPED_ENGINE = [
    ("store.py", 2, "    def get(self, key: int) -> int:"),
    ("z_use.py", 5, "    return s.get(1) + s.get(2) + s.get(3)"),
    ("z_use.py", 9, "    return s.get(4)"),
]


def _seed_typed_store(root, n_dict_gets=250):
    """Fully typed code: pyright-langserver's own answer for ``Store.get`` on
    this tree is exactly ``_TYPED_ENGINE`` (observed with the real server);
    the ``d.get`` calls are ``dict.get``, typed, and rightly left out. The
    file of dict calls sorts first, as `a_utils.py` did in the review."""
    body = ["def settings(d: dict[str, str]) -> list[str]:", "    out = []"]
    body += [f"    out.append(d.get('k{i}', ''))" for i in range(n_dict_gets)]
    body.append("    return out")
    (root / "a_utils.py").write_text("\n".join(body) + "\n", encoding="utf-8")
    (root / "store.py").write_text(
        "class Store:\n    def get(self, key: int) -> int:\n        return key\n", encoding="utf-8"
    )
    (root / "z_use.py").write_text(
        "from store import Store\n\n\ndef use(s: Store) -> int:\n"
        "    return s.get(1) + s.get(2) + s.get(3)\n\n\ndef more(s: Store) -> int:\n"
        "    return s.get(4)\n",
        encoding="utf-8",
    )


def test_cmd_refs_never_lets_candidates_crowd_out_the_engine_or_the_coverage_line(
    state_home, workspace_dir, monkeypatch
):
    """250 `d.get` candidates sorted in among the engine's 3 sites filled the
    80-line cap, and the budget then cut the coverage line: `ctx refs
    Store.get` showed none of pyright's sites. The engine's lines lead, the
    candidates take what the budget leaves, and the coverage line says so."""
    from ctx import codeverbs
    from ctx.bounds import budget_bytes

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_typed_store(workspace_dir)
    _fake_semantic_rung(monkeypatch, _TYPED_ENGINE, server="pyright-langserver")

    out = codeverbs.cmd_refs(store, ws, "Store.get", None)
    lines = out.splitlines()
    assert lines[1:4] == [
        "repo:store.py:L2:     def get(self, key: int) -> int:",
        "repo:z_use.py:L5:     return s.get(1) + s.get(2) + s.get(3)",
        "repo:z_use.py:L9:     return s.get(4)",
    ]
    assert lines[4].startswith("repo:a_utils.py:L3:") and lines[4].endswith(" · via ast")
    assert "[ctx:truncated" not in out
    cov = re.fullmatch(
        r"  sites: 253 · shown: (\d+) · truncated · via ast \(receiver unchecked\): 250, (\d+) shown",
        lines[lines.index("coverage:") + 1],
    )
    assert cov, lines
    shown, shown_added = int(cov.group(1)), int(cov.group(2))
    assert shown == 3 + shown_added and 0 < shown_added < 250
    assert sum(1 for ln in lines if ln.endswith(" · via ast")) == shown_added
    assert lines[-1] == (
        f"next: ctx refs Store.get --path <subtree> (narrow scope; {253 - shown} sites "
        "omitted, all of them via ast candidates)"
    )
    # The candidates took the room that was left, and no more.
    body = out[: out.rindex("\nnext: ")]
    assert len(body.encode("utf-8")) <= budget_bytes(ws.config.budgets.result_tokens)


def test_q_refs_keeps_every_engine_row_through_the_source_cap(
    state_home, workspace_dir, monkeypatch
):
    """The refs stage's 200-row cap ran before `where`, so `refs Store.get |
    where via!=ast` -- the census line's own remedy -- returned 0 rows and
    `| files` named only the file of dict calls."""
    from ctx import codeverbs
    from ctx.query import run_query

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_typed_store(workspace_dir)
    _fake_semantic_rung(monkeypatch, _TYPED_ENGINE, server="pyright-langserver")
    label = codeverbs.resolve_refs(store, ws, "Store.get")[1]
    reason = (
        "capped: 53 rows omitted upstream (all via ast candidates, after every row "
        "the engine returned; the source cap is 200 rows; ctx refs Store.get "
        "--path <subtree> narrows them)"
    )

    out, code = run_query(ws, store, "refs Store.get | where via!=ast")
    assert code == 0
    assert out.splitlines()[1:] == [
        f"rows (census): 3 · shown: 3 · {reason}",
        f"refs engine: {label}",
        "repo:store.py:L2: def get(self, key: int) -> int:",
        "repo:z_use.py:L5: return s.get(1) + s.get(2) + s.get(3)",
        "repo:z_use.py:L9: return s.get(4)",
    ]
    files, _ = run_query(ws, store, "refs Store.get | files")
    assert files.splitlines()[1:] == [
        f"rows (census): 3 · shown: 3 · {reason}",
        f"refs engine: {label}",
        "a_utils.py · 197 sites",
        "z_use.py · 2 sites",
        "store.py · 1 sites",
    ]
    # The engine's rows lead the stream, so `top` keeps them first.
    top, _ = run_query(ws, store, "refs Store.get | top 3")
    assert [ln.split(":L")[0] for ln in top.splitlines()[3:]] == [
        "repo:store.py", "repo:z_use.py", "repo:z_use.py",
    ]


def test_q_refs_declares_engine_rows_past_the_source_cap_by_name(
    state_home, workspace_dir, monkeypatch
):
    """When the engine's own rows fill the cap, the candidates go first and
    the declaration counts each kind of row it dropped."""
    import dataclasses

    from ctx import query
    from ctx.query import run_query

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_typed_store(workspace_dir, n_dict_gets=5)
    _fake_semantic_rung(monkeypatch, _TYPED_ENGINE, server="pyright-langserver")
    monkeypatch.setitem(query.STAGES, "refs", dataclasses.replace(query.STAGES["refs"], row_cap=2))

    out, _ = run_query(ws, store, "refs Store.get")
    lines = out.splitlines()
    assert lines[1] == (
        "rows (census): 2 · shown: 2 · capped: 6 rows omitted upstream (1 engine rows and "
        "5 via ast candidates; the source cap is 2 rows; ctx refs Store.get --path "
        "<subtree> narrows them)"
    )
    assert lines[3:] == [
        "repo:store.py:L2: def get(self, key: int) -> int:",
        "repo:z_use.py:L5: return s.get(1) + s.get(2) + s.get(3)",
    ]


_UNPARSEABLE_GATEWAY = (
    "class Gateway:\n    def charge(self, amount):\n        print \"charging\"\n"
    "        return amount\n"
)
_TWO_CALLERS = {
    "billing/settle.py": "def settle(gateway):\n    return gateway.charge(1)\n",
    "billing/other.py": "def other(g):\n    return g.charge(2)\n",
}


@pytest.mark.parametrize("rung, base", [("scip", "scip (exact)"), ("lsp", "lsp (fake-ls)")])
def test_refs_member_pass_runs_when_the_defining_file_does_not_parse(
    state_home, workspace_dir, monkeypatch, rung, base
):
    """A definition file this interpreter's `ast` cannot read (newer syntax,
    or broken) left the pass with no `def` to find, so it added nothing and
    said nothing: a SCIP or jedi census of 1, no caveat. The engine's answer
    citing a Python file is what turns the pass on now, and the skipped file
    is counted."""
    from ctx import codeverbs

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    (workspace_dir / "billing").mkdir()
    (workspace_dir / "billing" / "gateway.py").write_text(_UNPARSEABLE_GATEWAY, encoding="utf-8")
    for rel, text in _TWO_CALLERS.items():
        (workspace_dir / rel).write_text(text, encoding="utf-8")
    def_site = ("billing/gateway.py", 2, "    def charge(self, amount):")
    if rung == "scip":
        _fake_scip_rung(monkeypatch, [def_site])
    else:
        _fake_semantic_rung(monkeypatch, [def_site])

    sites, label = codeverbs.resolve_refs(store, ws, "charge")
    assert sites == [
        def_site,
        ("billing/other.py", 2, "    return g.charge(2)"),
        ("billing/settle.py", 2, "    return gateway.charge(1)"),
    ]
    assert label == (
        f"{base} · 2 .charge member accesses not returned by the engine added via ast "
        "(receiver type unchecked; bare-name uses not searched: ctx search repo: "
        "'\\bcharge\\b' lang:python)"
    )
    assert label.trailer == (
        "member-access pass skipped 1 python file naming "
        "charge that did not parse (billing/gateway.py; ctx search repo: "
        "'\\.charge\\b' lang:python finds the accesses as text)"
    )


def test_refs_member_pass_declares_a_capped_scan_that_missed_the_definition(
    state_home, workspace_dir, monkeypatch
):
    """The definition sorted past the scan's file cap, so no `def` was seen
    and the cap note was never reached."""
    from ctx import codeverbs

    monkeypatch.setattr(codeverbs, "_MEMBER_SCAN_MAX_FILES", 2)
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    (workspace_dir / "a_settle.py").write_text(_TWO_CALLERS["billing/settle.py"], encoding="utf-8")
    (workspace_dir / "b_other.py").write_text(_TWO_CALLERS["billing/other.py"], encoding="utf-8")
    (workspace_dir / "z_billing").mkdir()
    (workspace_dir / "z_billing" / "gateway.py").write_text(
        "class Gateway:\n    def charge(self, amount):\n        return amount\n", encoding="utf-8"
    )
    def_site = ("z_billing/gateway.py", 2, "    def charge(self, amount):")
    _fake_semantic_rung(monkeypatch, [def_site])

    sites, label = codeverbs.resolve_refs(store, ws, "charge")
    assert [(f, ln) for f, ln, _ in sites] == [
        ("z_billing/gateway.py", 2), ("a_settle.py", 2), ("b_other.py", 2),
    ]
    assert label.endswith(
        " · member-access pass read 2 of 3 python files "
        "(the first in path order; ctx refs charge --path <subtree> scans a subtree alone)"
    )


_SETTINGS_PY = (
    "class Settings:\n    timeout = 3\n\n    def __init__(self):\n        self.retries = 2\n"
)
_CLIENT_PY = (
    "def call(settings):\n    return settings.timeout\n\n\n"
    "def again(cfg):\n    return cfg.timeout * cfg.retries\n"
)


def test_refs_member_pass_covers_python_attributes(state_home, workspace_dir, monkeypatch):
    """SCIP and jedi answer for a class attribute or an instance field, and
    an untyped receiver hides its accesses exactly as it hides a method
    call; the pass only ran for a `def`/`class` name."""
    from ctx import codeverbs

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    (workspace_dir / "app").mkdir()
    (workspace_dir / "app" / "settings.py").write_text(_SETTINGS_PY, encoding="utf-8")
    (workspace_dir / "app" / "client.py").write_text(_CLIENT_PY, encoding="utf-8")

    _fake_scip_rung(monkeypatch, [("app/settings.py", 2, "    timeout = 3")])
    sites, label = codeverbs.resolve_refs(store, ws, "Settings.timeout")
    assert sites == [
        ("app/settings.py", 2, "    timeout = 3"),
        ("app/client.py", 2, "    return settings.timeout"),
        ("app/client.py", 6, "    return cfg.timeout * cfg.retries"),
    ]
    assert label.startswith("scip (exact) · 2 .timeout member accesses not returned")

    # An instance field: the engine's `self.retries = 2` is already its own.
    _fake_scip_rung(monkeypatch, [("app/settings.py", 5, "        self.retries = 2")])
    sites, label = codeverbs.resolve_refs(store, ws, "retries")
    assert [(f, ln) for f, ln, _ in sites] == [("app/settings.py", 5), ("app/client.py", 6)]
    assert label.startswith("scip (exact) · 1 .retries member access not returned")


def test_refs_member_pass_on_an_empty_engine_answer(state_home, workspace_dir, monkeypatch):
    """An engine that names no site at all says nothing about the symbol's
    language; the pass then runs only for a name a Python file defines or
    assigns as a member, and a name nothing defines keeps the answer."""
    from ctx import codeverbs

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    (workspace_dir / "app").mkdir()
    (workspace_dir / "app" / "settings.py").write_text(_SETTINGS_PY, encoding="utf-8")
    (workspace_dir / "app" / "client.py").write_text(
        _CLIENT_PY + "\n\ndef other(x):\n    return x.nowhere\n", encoding="utf-8"
    )
    _fake_semantic_rung(monkeypatch, [])

    sites, label = codeverbs.resolve_refs(store, ws, "timeout")
    assert [(f, ln) for f, ln, _ in sites] == [("app/client.py", 2), ("app/client.py", 6)]
    assert label.startswith("lsp (fake-ls) · 2 .timeout member accesses not returned")
    assert codeverbs.resolve_refs(store, ws, "nowhere") == ([], "lsp (fake-ls)")


def test_refs_member_pass_keeps_another_languages_answer_when_python_shares_the_name(
    state_home, workspace_dir, monkeypatch
):
    """gopls answered `refs Client.Settle` for a Go method, and an unrelated
    Python class with a `Settle` method made the pass add `l.Settle()` to
    gopls's answer. Which language answered decides, not which names exist."""
    from ctx import codeverbs

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    (workspace_dir / "pay").mkdir()
    (workspace_dir / "pay" / "client.go").write_text(
        "package pay\n\ntype Client struct{}\n\n"
        "func (c *Client) Settle(amount int) int { return amount }\n",
        encoding="utf-8",
    )
    (workspace_dir / "legacy.py").write_text(
        "class Ledger:\n    def Settle(self):\n        return 0\n\n\ndef close(l):\n    return l.Settle()\n",
        encoding="utf-8",
    )
    go_site = ("pay/client.go", 5, "func (c *Client) Settle(amount int) int { return amount }")
    _fake_semantic_rung(monkeypatch, [go_site], server="gopls")

    assert codeverbs.resolve_refs(store, ws, "Client.Settle") == ([go_site], "lsp (gopls)")
    # The Python method of that name, answered by a Python server, does get
    # the access its server could not type.
    ledger_def = ("legacy.py", 2, "    def Settle(self):")
    _fake_semantic_rung(monkeypatch, [ledger_def], server="pyright-langserver")
    sites, _ = codeverbs.resolve_refs(store, ws, "Ledger.Settle")
    assert sites == [ledger_def, ("legacy.py", 7, "    return l.Settle()")]


def test_refs_member_pass_names_searches_that_work_for_what_it_leaves_out(
    state_home, workspace_dir, monkeypatch
):
    """A method called through a parameter bound to it (`charge(x)`) is a
    bare name, not a member access: 2 of the 14 call sites in the
    experiment's fixture. The label says such uses are not searched and
    names the search that lists them; every command a note names runs."""
    import shlex

    from _cli_harness import run_ctx_inproc

    from ctx import codeverbs

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_receivers(workspace_dir)
    (workspace_dir / "billing" / "renew.py").write_text(
        "def renew(subscription, charge):\n    return charge(subscription.amount)\n",
        encoding="utf-8",
    )
    _fake_semantic_rung(monkeypatch, [DEF_SITE])

    sites, label = codeverbs.resolve_refs(store, ws, "charge")
    assert ("billing/renew.py", 2) not in {(f, ln) for f, ln, _ in sites}
    bare = codeverbs.member_search_command("charge", bare=True)
    assert f"(receiver type unchecked; bare-name uses not searched: {bare})" in label

    def run(command):
        argv = shlex.split(command)
        assert argv[0] == "ctx"
        done = run_ctx_inproc(argv[1:], cwd=workspace_dir)
        assert done.returncode == 0, done.stderr
        return done.stdout

    assert "L2:     return charge(subscription.amount)" in run(bare)
    member = run(codeverbs.member_search_command("charge"))
    assert "L7:     return gateway.charge(amount), note" in member
    assert "renew.py" not in member


# ------------------------- refs: the member pass's counts, ranks and gate
# Each test below failed on an earlier version of this change and on
# 1.9.0, before the pass.
_SOURCE_CAP_REASON = (
    "all via ast candidates, after every row the engine returned; the source "
    "cap is 200 rows; ctx refs Store.get --path <subtree> narrows them"
)


@pytest.mark.parametrize(
    "pipeline, census",
    [
        # `top` cut one of pyright's own rows; the source's "all via ast
        # candidates" described all 54 omitted rows.
        ("refs Store.get | where via!=ast | top 2",
         (f"rows (census): 2 · shown: 2 · capped: 54 rows omitted upstream (53 at refs: "
          f"{_SOURCE_CAP_REASON} + 1 at top: 1 engine row past top 2; raise N to keep them)")),
        ("refs Store.get | top 2",
         (f"rows (census): 2 · shown: 2 · capped: 251 rows omitted upstream (53 at refs: "
          f"{_SOURCE_CAP_REASON} + 198 at top: 1 engine row and 197 via ast candidates "
          "past top 2; raise N to keep them)")),
        # A cut of candidates alone keeps the default remedy for its share.
        ("refs Store.get | group file | top 2",
         (f"rows (census): 3 · shown: 3 · capped: 250 rows omitted upstream (53 at refs: "
          f"{_SOURCE_CAP_REASON} + 197 at top: declared; narrow with where/top)")),
        # A stage that drops nothing keeps the source's reason as it reads.
        ("refs Store.get | where via!=ast",
         f"rows (census): 3 · shown: 3 · capped: 53 rows omitted upstream ({_SOURCE_CAP_REASON})"),
        # File rows are not engine rows (an earlier version said "2 engine rows").
        ("refs Store.get | files | top 1",
         (f"rows (census): 1 · shown: 1 · capped: 55 rows omitted upstream (53 at refs: "
          f"{_SOURCE_CAP_REASON} + 2 at top: declared; narrow with where/top)")),
    ],
)
def test_q_refs_declares_each_drop_with_its_own_count(
    state_home, workspace_dir, monkeypatch, pipeline, census
):
    """The executor kept one reason for the running total, and `top` handed
    the source's reason on while adding drops of its own: `refs Store.get |
    group file | top 1` showed 197 candidate rows and called all 56 omitted
    rows candidates, pyright's 3 sites among them."""
    from ctx.query import run_query

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_typed_store(workspace_dir)
    _fake_semantic_rung(monkeypatch, _TYPED_ENGINE, server="pyright-langserver")

    out, code = run_query(ws, store, pipeline)
    assert code == 0
    assert out.splitlines()[1] == census


def test_q_refs_group_ranks_the_engines_files_first(state_home, workspace_dir, monkeypatch):
    """`group` ranked by size: the file of 197 `d.get` candidates led, the
    100-row render cap and the token budget ended inside it, and `refs
    Store.get | group file` -- the composition the hook's symbol hint and the
    CLI's examples advertise -- printed none of pyright's 3 sites; `| top 1`
    dropped them outright."""
    from ctx.query import run_query

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_typed_store(workspace_dir)
    _fake_semantic_rung(monkeypatch, _TYPED_ENGINE, server="pyright-langserver")

    out, _ = run_query(ws, store, "refs Store.get | group file")
    lines = out.splitlines()
    assert lines[3] == "groups (census, engine rows first): z_use.py:2 · store.py:1 · a_utils.py:197"
    assert lines[4:8] == [
        "repo:z_use.py:L5: return s.get(1) + s.get(2) + s.get(3)",
        "repo:z_use.py:L9: return s.get(4)",
        "repo:store.py:L2: def get(self, key: int) -> int:",
        "repo:a_utils.py:L3: out.append(d.get('k0', '')) · via ast",
    ]
    top, _ = run_query(ws, store, "refs Store.get | group file | top 1")
    assert top.splitlines()[3:] == [
        "groups (census): z_use.py:2",
        "repo:z_use.py:L5: return s.get(1) + s.get(2) + s.get(3)",
        "repo:z_use.py:L9: return s.get(4)",
    ]
    # The MCP schema's example composition reads the engine's sites.
    got, _ = run_query(ws, store, "refs Store.get | group file | top 3 | get --context 0")
    body = got.splitlines()[3:]
    assert any("L5" in ln and "s.get(1)" in ln for ln in body)
    assert any("L2" in ln and "def get(self" in ln for ln in body)


def test_refs_member_pass_gates_on_the_exact_rows_of_a_stale_scip_answer(
    state_home, workspace_dir, monkeypatch
):
    """With a stale index, SCIP answers the unchanged files and the textual
    rung the changed ones. The language gate read both, so one changed
    Python file naming a Go method in a comment made gopls's question a
    Python one, and an unrelated `l.Settle()` joined the Go answer."""
    from ctx import codeverbs, scip_ingest

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    (workspace_dir / "pay").mkdir()
    (workspace_dir / "pay" / "client.go").write_text(
        "package pay\n\ntype Client struct{}\n\n"
        "func (c *Client) Settle(amount int) int { return amount }\n",
        encoding="utf-8",
    )
    (workspace_dir / "scripts").mkdir()
    (workspace_dir / "scripts" / "notes.py").write_text(
        "# TODO: mirror Client.Settle from the Go service\nX = 1\n", encoding="utf-8"
    )
    (workspace_dir / "legacy").mkdir()
    (workspace_dir / "legacy" / "ledger.py").write_text(
        "class Ledger:\n    def Settle(self):\n        return 0\n\n\ndef close(l):\n    return l.Settle()\n",
        encoding="utf-8",
    )
    go_site = ("pay/client.go", 5, "func (c *Client) Settle(amount int) int { return amount }")
    note_site = ("scripts/notes.py", 1, "# TODO: mirror Client.Settle from the Go service")
    exact = {"Client.Settle": [go_site], "Ledger.Settle": [("legacy/ledger.py", 2, "    def Settle(self):")]}
    monkeypatch.setattr(scip_ingest, "refs", lambda _ws, _sym, store=None: None)
    monkeypatch.setattr(
        scip_ingest, "refs_partial",
        lambda _ws, sym, store=None: (list(exact[sym]), ["scripts/notes.py"]),
    )
    stale = "scip (exact) · 1 changed file via ast (textual)"

    assert codeverbs.resolve_refs(store, ws, "Client.Settle") == ([go_site, note_site], stale)
    # The Python method answered the same way does get its untyped access.
    sites, label = codeverbs.resolve_refs(store, ws, "Ledger.Settle")
    assert ("legacy/ledger.py", 7, "    return l.Settle()") in sites
    assert label.startswith(f"{stale} · 1 .Settle member access not returned")


def test_refs_member_pass_counts_lines_as_the_parser_does(
    state_home, workspace_dir, monkeypatch
):
    """The walk was pruned by `\\n`-only line numbers while the parser also
    ends a line at a bare `\\r`: after a docstring holding one, and in a file
    saved with CR-only line ends, every access was pruned away -- nothing
    added, nothing counted, a plain `lsp (fake-ls)` census of 1. Lines are
    now the parser's, which are the language server's too."""
    from ctx import codeverbs

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    (workspace_dir / "billing").mkdir()
    (workspace_dir / "billing" / "gateway.py").write_text(
        "class Gateway:\n    def charge(self, amount):\n        return amount\n", encoding="utf-8"
    )
    body = "def a(gw):\n    return gw.charge(1)\n\n\ndef b(gw):\n    return gw.charge(2)\n"
    (workspace_dir / "stray.py").write_bytes(
        b'"""Pasted from a tool\rthat left a bare CR."""\n' + body.encode()
    )
    (workspace_dir / "cr.py").write_bytes(body.replace("\n", "\r").encode())
    (workspace_dir / "crlf.py").write_bytes(body.replace("\n", "\r\n").encode())
    def_site = ("billing/gateway.py", 2, "    def charge(self, amount):")
    _fake_semantic_rung(monkeypatch, [def_site])

    sites, label = codeverbs.resolve_refs(store, ws, "charge")
    assert sites == [
        def_site,
        ("cr.py", 2, "    return gw.charge(1)"),
        ("cr.py", 6, "    return gw.charge(2)"),
        ("crlf.py", 2, "    return gw.charge(1)"),
        ("crlf.py", 6, "    return gw.charge(2)"),
        ("stray.py", 4, "    return gw.charge(1)"),
        ("stray.py", 8, "    return gw.charge(2)"),
    ]
    assert label.startswith("lsp (fake-ls) · 6 .charge member accesses not returned")
    # The geometry is the one the engine's rows use: a site the server did
    # return after the bare CR is recognised, not added a second time.
    _fake_semantic_rung(monkeypatch, [def_site, ("stray.py", 8, "    return gw.charge(2)")])
    sites, _ = codeverbs.resolve_refs(store, ws, "charge")
    assert [(f, ln) for f, ln, _ in sites if f == "stray.py"] == [("stray.py", 8), ("stray.py", 4)]


def test_refs_member_pass_reads_a_file_saved_with_a_byte_order_mark(
    state_home, workspace_dir, monkeypatch
):
    """A UTF-8 BOM decoded to U+FEFF, which `ast.parse` rejects, so a valid
    file was counted as "did not parse" and its access left out; the note's
    remedy, `ctx diag`, then repeated the false error. Python skips the mark."""
    from ctx import codeverbs

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    (workspace_dir / "billing").mkdir()
    (workspace_dir / "billing" / "gateway.py").write_text(
        "class Gateway:\n    def charge(self, amount):\n        return amount\n", encoding="utf-8"
    )
    (workspace_dir / "bom.py").write_bytes(b"\xef\xbb\xbfdef a(gw):\n    return gw.charge(1)\n")
    def_site = ("billing/gateway.py", 2, "    def charge(self, amount):")
    _fake_semantic_rung(monkeypatch, [def_site])

    sites, label = codeverbs.resolve_refs(store, ws, "charge")
    assert sites == [def_site, ("bom.py", 2, "    return gw.charge(1)")]
    assert "did not parse" not in label

    monkeypatch.setattr(codeverbs, "_pyflakes_available", lambda: False)
    out = codeverbs.cmd_diag(store, ws, None)
    assert "checker py_compile" in out.splitlines()[0]
    assert "diagnostics (exact): none" in out
    # A real syntax error in a BOM file is reported where it is.
    (workspace_dir / "bom.py").write_bytes(b"\xef\xbb\xbfdef a(gw):\n    return gw.charge(\n")
    out = codeverbs.cmd_diag(store, ws, None)
    assert "U+FEFF" not in out
    assert re.search(r"repo:bom\.py:L[23]: ", out), out


# ---------------------- refs: the member pass's unparsed-file note and counts
# Each test below failed on an earlier version of this change.
_CHARGE_DEF = ("billing/gateway.py", 2, "    def charge(self, amount):")
_CHARGE_USE = ("billing/use.py", 2, "    return gw.charge(1)")
_MEMBER_SEARCH = "ctx search repo: '\\.charge\\b' lang:python"


def _seed_charge(root, extra=None):
    """A method, one untyped call of it, and ``extra`` files (str or bytes)."""
    files = {
        "billing/gateway.py": "class Gateway:\n    def charge(self, amount):\n        return amount\n",
        "billing/use.py": "def settle(gw):\n    return gw.charge(1)\n",
        **(extra or {}),
    }
    for rel, data in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, bytes):
            path.write_bytes(data)
        else:
            path.write_text(data, encoding="utf-8")


#: Source Python itself cannot load: the parser's stack overflows and CPython
#: raises MemoryError (3.11 to 3.13), as generated dispatch tables can.
_TOO_COMPLEX = {
    "elif chain": "def pick(a):\n    if a == -1:\n        return 0\n"
    + "".join(f"    elif a == {i}:\n        return {i}\n" for i in range(6000)),
    "nested conditional": "X = " + "1 if a else " * 6000 + "0\n",
    "unary not": "X = " + "not " * 7000 + "1\n",
}


@pytest.mark.parametrize("shape", sorted(_TOO_COMPLEX))
def test_refs_member_pass_counts_a_file_too_complex_for_the_parser(
    state_home, workspace_dir, monkeypatch, shape
):
    """CPython raises ``MemoryError("Parser stack overflowed - Python source
    too complex to parse")`` for such a file. The pass caught only
    SyntaxError, ValueError and RecursionError, so `ctx refs`, `ctx q 'refs
    …'` and the MCP op failed (`ctx refs: MemoryError: …`, rc 1) for every
    symbol the file names, where the code before the pass answered with the
    engine's sites. The file is now one that did not parse, counted."""
    import ast

    from _cli_harness import run_ctx_inproc

    from ctx import codeverbs
    from ctx.mcp import _dispatch
    from ctx.query import run_query

    table = "# generated: charge table\n" + _TOO_COMPLEX[shape]
    with pytest.raises(MemoryError):  # the parser's own limit, not this test's
        ast.parse(table)
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_charge(workspace_dir, {"gen/table.py": table})
    _fake_semantic_rung(monkeypatch, [_CHARGE_DEF])

    sites, label = codeverbs.resolve_refs(store, ws, "charge")
    assert sites == [_CHARGE_DEF, _CHARGE_USE]
    assert label.trailer == (
        "member-access pass skipped 1 python file naming charge that did not "
        f"parse (gen/table.py; {_MEMBER_SEARCH} finds the accesses as text)"
    )
    header = f"[ctx refs charge · engine {label}]"
    assert codeverbs.cmd_refs(store, ws, "charge", None).splitlines()[0] == header
    out, code = run_query(ws, store, "refs charge")
    assert code == 0 and out.splitlines()[2] == f"refs engine: {label}"
    mcp = _dispatch({"op": "refs", "workspace": str(workspace_dir), "options": {"symbol": "charge"}})
    assert mcp.splitlines()[0] == header
    done = run_ctx_inproc(["refs", "charge"], cwd=workspace_dir)
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[0] == header


def test_refs_unparsed_note_names_the_files_and_a_search_that_reads_them(
    state_home, workspace_dir, monkeypatch
):
    """The note said "ctx diag lists syntax errors" and named no file, but
    `ctx diag` checks only the first 200 `.py` files and never a `.pyi`
    stub: on a repository of more than 200 Python files a broken file past
    the 200th, or any stub, was "diagnostics (exact): none". The note names
    the files now, the first three and then how many more, and the search
    it names reads every one of them, the unnamed one included."""
    import shlex

    from _cli_harness import run_ctx_inproc

    from ctx import codeverbs

    broken = {
        "legacy/a.py": ("def a(gw):\n    return gw.charge(1)\n\nif (\n", "L2:     return gw.charge(1)"),
        "legacy/b.py": ("def b(gw):\n    return gw.charge(2)\n\nprint 'x'\n", "L2:     return gw.charge(2)"),
        "stubs/api.pyi": ("class G:\n    def charge(self) -> int: ...\n\ny = G().charge\nx: int = (\n",
                          "L4: y = G().charge"),
        "zz/broken.py": ("def z(gw):\n    return gw.charge(3)\n\nif (\n", "L2:     return gw.charge(3)"),
    }
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_charge(workspace_dir, {rel: src for rel, (src, _) in broken.items()})
    _fake_semantic_rung(monkeypatch, [_CHARGE_DEF])

    sites, label = codeverbs.resolve_refs(store, ws, "charge")
    assert sites == [_CHARGE_DEF, _CHARGE_USE]
    assert label.trailer == (
        "member-access pass skipped 4 python files naming charge that did not parse "
        f"(legacy/a.py, legacy/b.py, stubs/api.pyi and 1 more; {_MEMBER_SEARCH} finds "
        "the accesses as text)"
    )
    assert "ctx diag" not in label and "ctx diag" not in label.trailer
    done = run_ctx_inproc(shlex.split(_MEMBER_SEARCH)[1:], cwd=workspace_dir)
    assert done.returncode == 0, done.stderr
    found = done.stdout.splitlines()
    for rel, (_, line) in broken.items():
        at = found.index(f"{rel}:")
        assert found[at + 1] == f"  {line}", (rel, found)


def test_refs_unparsed_note_for_long_paths_names_no_file(state_home, workspace_dir, monkeypatch):
    """The unparsed note named its first three files whatever their length: at
    1,400-character paths the label passed the result budget alone, and the cut
    that kept the engine's site in the answer was the label's own (a special
    case, since removed). The note names files only while it is at most 512
    bytes now, as the NUL note does, so the label stays short and the site is
    the line under it, at the CLI's budget and at maxTokens 300; the search it
    names still lists every file's access."""
    import shlex

    from _cli_harness import run_ctx_inproc

    from ctx import codeverbs
    from ctx.mcp import _dispatch

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    broken = {
        f"gen/{i}_" + ("d" * 200 + "/") * 7 + "f.py": f"def b(gw):\n    return gw.charge({i})\n\nif (\n"
        for i in range(3)
    }
    assert min(len(rel) for rel in broken) > 1400
    _seed_charge(workspace_dir, broken)
    _fake_semantic_rung(monkeypatch, [_CHARGE_DEF])

    _, label = codeverbs.resolve_refs(store, ws, "charge")
    assert label.trailer == (
        "member-access pass skipped 3 python files naming charge that did not parse "
        f"({_MEMBER_SEARCH} finds the accesses as text)"
    ), label.trailer
    assert len(label.encode()) < 600
    done = run_ctx_inproc(["refs", "charge"], cwd=workspace_dir)
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[:2] == [f"[ctx refs charge · engine {label}]", _DEF_LINE]
    out = _dispatch({"op": "refs", "workspace": str(workspace_dir),
                     "options": {"symbol": "charge"}, "maxTokens": 300}).splitlines()
    assert out[:2] == [f"[ctx refs charge · engine {label}]", _DEF_LINE], out[:3]
    found = run_ctx_inproc(shlex.split(_MEMBER_SEARCH)[1:], cwd=workspace_dir).stdout.splitlines()
    for i, rel in enumerate(broken):
        assert found[found.index(f"{rel}:") + 1] == f"  L2:     return gw.charge({i})", rel


@pytest.mark.parametrize("files,depth", [(1, 12), (3, 4)])
def test_refs_and_q_keep_the_site_above_an_unparsed_note_at_key_shaped_paths(
    state_home, workspace_dir, monkeypatch, files, depth
):
    """The unparsed note was on the label's line, named its files while its RAW
    bytes were at most 512, and redaction then lengthened each AKIA directory
    into a longer marker: the label pushed the engine's site out of the answer
    at MCP maxTokens 64-180 (`refs`) and 64-195 (`q`) for one file twelve
    directories deep, and to 185/200 for three files four deep. The note rides
    the label's trailer now, as the NUL note does: it is printed last, so the
    site shows at every budget from 128 tokens up (under it the label's
    added-access note alone fills the answer), no key prefix shows, and the
    label names no file."""
    from ctx import codeverbs
    from ctx.mcp import _dispatch

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_charge(workspace_dir, {
        "g/" + "/".join(f"AKIA{i:02}{j:02}ABCDEFGHIJKL" for j in range(depth)) + f"/f{i}.py":
            f"def s(gw):\n    return gw.charge({i}\n"
        for i in range(files)
    })
    _fake_semantic_rung(monkeypatch, [_CHARGE_DEF])
    _, label = codeverbs.resolve_refs(store, ws, "charge")
    assert "did not parse" not in label and "AKIA" not in label, label
    assert label.trailer.startswith(
        f"member-access pass skipped {files} python file{'s' if files > 1 else ''} "
        "naming charge that did not parse ("), label.trailer
    site = "repo:billing/gateway.py:L2"
    for op in ("refs", "q"):
        options = {"symbol": "charge"} if op == "refs" else {"pipeline": "refs charge"}
        for tokens in [*range(64, 260, 4), None]:
            req = {"op": op, "workspace": str(workspace_dir), "options": options}
            if tokens is not None:
                req["maxTokens"] = tokens
            text = _dispatch(req)
            where = (op, tokens)
            assert "AKIA" not in text, (where, text)
            if tokens is None or tokens >= 128:
                assert any(ln.startswith(site) for ln in text.splitlines()), (where, text)
            if "[ctx:truncated" not in text:
                assert text.splitlines()[-1].startswith(
                    "note: member-access pass skipped "), (where, text)


def test_refs_member_pass_counts_accesses_and_the_lines_they_are_on(
    state_home, workspace_dir, monkeypatch
):
    """A row cites a line, and the label counted lines as "member
    accesses": three accesses on one line read "1 .charge member access".
    It counts the accesses now, and the lines too when the two differ."""
    from ctx import codeverbs
    from ctx.query import run_query

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    multi = ("billing/multi.py", 2, "    return gw.charge(1) + alt.charge(2) + gw.charge(3)")
    _seed_charge(workspace_dir, {"billing/multi.py": f"def settle(gw, alt):\n{multi[2]}\n"})
    _fake_semantic_rung(monkeypatch, [_CHARGE_DEF])

    sites, label = codeverbs.resolve_refs(store, ws, "charge")
    assert sites == [_CHARGE_DEF, multi, _CHARGE_USE]
    assert label.startswith(
        "lsp (fake-ls) · 4 .charge member accesses on 2 lines not returned by the engine "
        "added via ast (receiver type unchecked;"
    )
    out, _ = run_query(ws, store, "refs charge")
    assert out.splitlines()[1].startswith("rows (census): 3 · shown: 3 · 2 of them via ast:")
    # A line the engine returned is not counted, whatever it holds; one
    # access per line keeps the short form.
    _fake_semantic_rung(monkeypatch, [_CHARGE_DEF, multi])
    sites, label = codeverbs.resolve_refs(store, ws, "charge")
    assert sites == [_CHARGE_DEF, multi, _CHARGE_USE]
    assert label.startswith(
        "lsp (fake-ls) · 1 .charge member access not returned by the engine added via ast ("
    )


def test_refs_member_pass_counts_a_python_file_holding_a_nul_byte(
    state_home, workspace_dir, monkeypatch
):
    """The walk sets a file with a NUL byte in its first 8 KiB aside as
    binary, and the pass dropped those: a .py file Python refuses ("source
    code string cannot contain null bytes") that names the symbol got no
    count and no note, while the same file with the NUL past 8 KiB was
    counted as "did not parse". Both are counted and named now, each with a
    command that reads it. The early-NUL file's note is not on the label's
    line: it rides the label as its trailer, which `ctx refs` and `ctx q`
    print last (see the tests after this one)."""
    import shlex

    from _cli_harness import run_ctx_inproc

    from ctx import codeverbs
    from ctx.plan_ops import OPS, PlanContext

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    body = b"def settle2(gw):\n    return gw.charge(1)\nX = '\x00'\n"
    _seed_charge(workspace_dir, {
        "billing/nul.py": body,
        # A NUL file that does not name the symbol is not this answer's concern.
        "other/blob.py": b"X = '\x00'\n",
    })
    _fake_semantic_rung(monkeypatch, [_CHARGE_DEF])

    sites, label = codeverbs.resolve_refs(store, ws, "charge")
    assert sites == [_CHARGE_DEF, _CHARGE_USE]
    assert "NUL" not in label
    m = _NUL_NOTE.fullmatch(f"note: {label.trailer}")
    assert m and m.group(1, 2, 3) == ("1", "charge", "billing/nul.py L2"), label.trailer
    # The plan surfaces print the engine with the note after it.
    pc = PlanContext(ws=ws, store=store)
    node = OPS["code.refs"].fn(pc, {"symbol": "charge"}, None)
    assert node["meta"]["engine"] == f"{label} · {label.trailer}"
    piped = OPS["q.pipe"].fn(pc, {"query": "refs charge"}, None)
    assert piped["meta"]["engine"] == f"q · refs engine: {label} · note: {label.trailer}"
    # The stored `ctx q` answer keeps the note: off its disclosure line, the
    # blob carried only `refs engine: <label>`, and its reader lost the caveat.
    import json

    from ctx.query import run_query

    out, _ = run_query(ws, store, "refs charge")
    blob = re.match(r"\[ctx q · .* · blob:([0-9a-f]{12})\]", out)
    assert blob, out[:200]
    doc = json.loads(store.get_blob(store.resolve_id(blob.group(1), kinds=("blob",))))
    assert doc["disclosure"] == f"refs engine: {label}"
    assert doc["note"] == f"note: {label.trailer}"
    # The same file with the NUL past the walk's 8 KiB sniff is read as text,
    # does not parse, and the search the note names finds its access.
    (workspace_dir / "billing" / "nul.py").write_bytes(b"#" * 9000 + b"\n" + body)
    sites, label = codeverbs.resolve_refs(store, ws, "charge")
    assert sites == [_CHARGE_DEF, _CHARGE_USE]
    assert "did not parse" not in label and "NUL" not in label.trailer
    assert label.trailer == (
        "member-access pass skipped 1 python file naming charge that did not parse "
        f"(billing/nul.py; {_MEMBER_SEARCH} finds the accesses as text)"
    )
    done = run_ctx_inproc(shlex.split(_MEMBER_SEARCH)[1:], cwd=workspace_dir)
    assert done.returncode == 0, done.stderr
    found = done.stdout.splitlines()
    assert found[found.index("billing/nul.py:") + 1] == "  L3:     return gw.charge(1)"


# ---------------------------------- refs: the NUL note, bounded by construction
# The note used to name a grep over every file and a `ctx get` span per file
# on the label's own line; it grew with the files' paths, and the label's cut
# that held it to the budget needed a redaction-aware special case that
# missed one (redaction lengthens AKIA keys). It is a count, the files' names
# and lines only while the note is at most 512 bytes, and one `ctx get
# blob:<id>` of a stored listing, printed after everything else.
_NUL_NOTE = re.compile(
    r"note: member-access pass skipped ([\d,]+) python files? naming (\w+) that holds? a NUL "
    r"byte, which ctx search skips as binary(?: \((.*)\))?; ctx get (blob:[0-9a-f]{12}) "
    r"lists (?:it|them) with the commands that read (?:it|each)"
)


def _nul_head(k: int) -> str:
    """The first line of the listing a NUL note names, for ``k`` files."""
    return (
        f"member-access pass: {k} python file{'s' if k != 1 else ''} naming charge "
        f"{'hold' if k != 1 else 'holds'} a NUL byte, which ctx search skips as binary. For "
        "each: the line charge first occurs on (a .charge access first); ctx get of the bytes "
        "around it, over the CLI or the MCP get op; and a grep that lists every .charge in it "
        "as text (ctx run, a CLI verb: past the inline budget it prints a digest, and ctx get "
        "run:<id>#stdout pages every line)."
    )


def _nul_grep(rel: str) -> str:
    """The grep the listing names for ``rel``."""
    import shlex

    return ("ctx run --passthrough --cwd . -- grep -ano -e "
            f"'[^[:cntrl:]]*\\.charge\\b[^[:cntrl:]]*' -- {shlex.quote(rel)}")


def _get_page(command: str, cwd, *, mcp: bool = False, tokens: int | None = None) -> str:
    """One `ctx get` page: the CLI's from ``cwd``, or the MCP `get` op's on the
    workspace ``cwd`` (``tokens``: its maxTokens)."""
    import shlex

    from _cli_harness import run_ctx_inproc

    from ctx.mcp import _dispatch

    argv = shlex.split(command)
    assert argv[:2] == ["ctx", "get"], command
    if not mcp:
        done = run_ctx_inproc(argv[1:], cwd=cwd)
        assert done.returncode == 0, (command, done.stdout, done.stderr)
        return done.stdout
    req: dict = {"op": "get", "workspace": str(cwd), "ref": argv[2]}
    if tokens is not None:
        req["maxTokens"] = tokens
    for flag in ("--lines", "--bytes"):
        if flag in argv:
            req["selector"] = {flag[2:]: argv[argv.index(flag) + 1]}
    return _dispatch(req)


def _follow_lines(first: str, cwd, **via) -> dict[int, str]:
    """The ``L<n>: `` lines of ``first`` and of every page its ``next:``
    names, by number; a ``next:`` that names a page already read fails."""
    shown: dict[int, str] = {}
    seen: set[str] = set()
    command: str | None = first
    while command:
        assert command not in seen, f"next: names a page already read: {command}"
        seen.add(command)
        page = _get_page(command, cwd, **via)
        for m in re.finditer(r"^L(\d+): (.*)$", page, re.MULTILINE):
            shown[int(m.group(1))] = m.group(2)
        nxt = re.findall(r"^next: (ctx get .*)$", page, re.MULTILINE)
        command = nxt[-1] if nxt else None
    return shown


def _nul_listing(cwd, note: str, **via):
    """A NUL note's match, and the listing it names, read whole by following
    ``next:``: its first line, and per file the line it cites and the two
    commands it gives (``get`` absent when `ctx get` refuses the file;
    ``grep`` absent, and ``why`` saying so, when the path is masked)."""
    m = _NUL_NOTE.fullmatch(note)
    assert m, note
    shown = _follow_lines(f"ctx get {m.group(4)}", cwd, **via)
    assert sorted(shown) == list(range(1, len(shown) + 1)), sorted(shown)
    text = [shown[n] for n in sorted(shown)]
    entries: dict[str, dict] = {}
    cur: dict = {}
    for ln in text[1:]:
        if ln.startswith("  ctx get "):
            cur["get"] = ln[2:]
        elif ln.startswith("  ctx run "):
            cur["grep"] = ln[2:]
        elif ln.startswith("  ("):
            cur["why"] = ln[2:]
        else:
            rel, _, n = ln.rpartition(" L")
            cur = entries[rel] = {"line": int(n)}
    return m, text[0], entries


def _note_line(out: list[str]) -> str:
    """The NUL note's line of an answer: the last line but a ``next:``."""
    at = [i for i, ln in enumerate(out) if ln.startswith("note: member-access pass skipped ")]
    assert len(at) == 1, out
    assert all(ln.startswith("next: ") for ln in out[at[0] + 1:]), out[at[0]:]
    return out[at[0]]


def _run_lines(command: str, cwd) -> list[str]:
    """The CLI's stdout lines for ``command`` (a ``ctx ...`` line), rc 0."""
    import shlex

    from _cli_harness import run_ctx_inproc

    argv = shlex.split(command)
    assert argv[0] == "ctx", command
    done = run_ctx_inproc(argv[1:], cwd=cwd)
    assert done.returncode == 0, (command, done.stdout, done.stderr)
    return done.stdout.splitlines()


@pytest.mark.skipif(shutil.which("grep") is None, reason="the remedy runs grep")
def test_refs_nul_byte_note_names_a_command_that_reads_the_file(
    state_home, workspace_dir, monkeypatch
):
    """A .py file with a NUL byte in its first 8 KiB was counted as "did not
    parse", with `ctx search repo: '\\.charge\\b' lang:python` as the way to
    find its accesses as text; but the search shares the walk that set the
    file aside, and listed none of them (`1 binary skipped`). The note names
    a listing now, and for each file the listing gives a `ctx get` of the
    bytes around its line and a grep of the file alone: both run here from a
    subdirectory, as a reader might, and both show the access."""
    from ctx import codeverbs

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    body = b"def settle2(gw):\n    return gw.charge(1)\nX = '\x00'\n"
    _seed_charge(workspace_dir, {"billing/nul.py": body})
    _fake_semantic_rung(monkeypatch, [_CHARGE_DEF])
    sub = workspace_dir / "billing"

    out = _run_lines("ctx refs charge", sub)
    note = _note_line(out)
    assert _MEMBER_SEARCH not in note
    m, head, entries = _nul_listing(sub, note)
    assert m.group(1, 3) == ("1", "billing/nul.py L2")
    assert head == _nul_head(1)
    assert list(entries) == ["billing/nul.py"]
    entry = entries["billing/nul.py"]
    assert entry["line"] == 2 and entry["grep"] == _nul_grep("billing/nul.py")
    assert re.fullmatch(rf"ctx get blob:[0-9a-f]{{12}} --bytes 1:{len(body)}", entry["get"])
    found = _run_lines(entry["grep"], sub)
    assert found[:-1] == ["2:    return gw.charge(1)"], found
    assert re.fullmatch(r"\[ctx run:[0-9a-f]{12} · exit 0\]", found[-1]), found
    assert "    return gw.charge(1)" in _run_lines(entry["get"], sub)
    # What the search the note no longer names reports for the same file.
    assert "billing/nul.py" not in "\n".join(_run_lines(_MEMBER_SEARCH, sub))

    # Five files: the note names each with its line (it is short), the
    # listing gives each its own read and grep, and each prints its access
    # and nothing else.
    more = {f"zz/n{i}.py": f"def s{i}(gw):\n    return gw.charge({i})\nX = '\x00'\n".encode()
            for i in range(4)}
    _seed_charge(workspace_dir, more)
    nul = ["billing/nul.py", *more]
    note = _note_line(_run_lines("ctx refs charge", sub))
    m, head, entries = _nul_listing(sub, note)
    assert m.group(1, 3) == ("5", ", ".join(f"{rel} L2" for rel in nul)), note
    assert note.endswith("lists them with the commands that read each")
    assert head == _nul_head(5) and list(entries) == nul
    lines = {"billing/nul.py": "    return gw.charge(1)",
             **{f"zz/n{i}.py": f"    return gw.charge({i})" for i in range(4)}}
    for rel, entry in entries.items():
        assert entry["grep"] == _nul_grep(rel)
        assert _run_lines(entry["grep"], sub)[:-1] == [f"2:{lines[rel]}"], rel
        assert lines[rel] in _run_lines(entry["get"], sub), rel
    # Under --path the note and its listing are the subtree's.
    scoped = codeverbs.cmd_refs(store, ws, "charge", "zz").splitlines()
    m, head, entries = _nul_listing(sub, _note_line(scoped))
    assert m.group(1, 3) == ("4", ", ".join(f"zz/n{i}.py L2" for i in range(4)))
    assert head == _nul_head(4) and list(entries) == list(more)


@pytest.mark.skipif(shutil.which("grep") is None, reason="the remedy runs grep")
def test_refs_nul_byte_grep_reads_a_file_named_like_an_option(
    state_home, workspace_dir, monkeypatch
):
    """The NUL note named `grep -an '\\.charge\\b' -n.py …`: grep read
    `-n.py` as options (`invalid option -- '.'`, exit 2) and listed no
    access at all. The pattern goes after `-e` and the file after `--`, so a
    dash-leading name, a stub and a name with spaces are all files to read.
    `ctx run` is a CLI verb the MCP tool lacks; the `ctx get` the listing
    names with each file reads it over MCP's `get` op, and the listing
    itself is read there too."""
    from ctx.mcp import _dispatch

    ws = make_ws(workspace_dir)
    make_store(ws)
    nul = {
        "-n.py": b"def a(gw):\n    return gw.charge(2)\nX = '\x00'\n",
        "billing/stub.pyi": b"def b(gw):\n    return gw.charge(3)\nX = '\x00'\n",
        "my dir/nul a.py": b"def c(gw):\n    return gw.charge(1)\nX = '\x00'\n",
    }
    _seed_charge(workspace_dir, nul)
    _fake_semantic_rung(monkeypatch, [_CHARGE_DEF])

    out = _dispatch({
        "op": "refs", "workspace": str(workspace_dir), "options": {"symbol": "charge"},
    }).splitlines()
    m, head, entries = _nul_listing(workspace_dir, _note_line(out), mcp=True)
    assert m.group(1, 3) == ("3", "-n.py L2, billing/stub.pyi L2, my dir/nul a.py L2")
    assert head == _nul_head(3) and list(entries) == list(nul)
    assert entries["my dir/nul a.py"]["grep"].endswith(" -- 'my dir/nul a.py'")
    for rel, data in nul.items():
        line = data.splitlines()[1].decode()
        entry = entries[rel]
        assert entry["grep"] == _nul_grep(rel)
        assert _run_lines(entry["grep"], workspace_dir / "billing")[:-1] == [f"2:{line}"], rel
        assert re.fullmatch(r"ctx get blob:[0-9a-f]{12} --bytes 1:43", entry["get"]), entry
        shown = _get_page(entry["get"], workspace_dir, mcp=True)
        assert line in shown.splitlines(), (rel, shown)


@pytest.mark.skipif(shutil.which("grep") is None, reason="the remedy runs grep")
def test_refs_nul_byte_grep_shows_every_line_for_twenty_long_paths(
    state_home, workspace_dir, monkeypatch
):
    """The grep the NUL note named for 20 files at long paths ran under a
    `ctx run` digest that echoed its 2 KB command line and showed no access
    line at all. Each file has a grep of its own now, in the listing, and
    the note names none of them (twenty paths pass 512 bytes): each grep
    prints its file's access whole. Past `ctx run`'s inline budget a grep
    prints a digest, and `ctx get run:<id>#stdout`, which the listing names,
    pages every line."""
    from ctx import codeverbs

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    nul = {
        f"packages/some_long_package_name_{i:02}/submodule/generated_dispatch_table_{i:02}.py":
        f"def s(gw):\n    return gw.charge({i})\nX = '\x00'\n".encode()
        for i in range(20)
    }
    _seed_charge(workspace_dir, nul)
    _fake_semantic_rung(monkeypatch, [_CHARGE_DEF])
    sub = workspace_dir / "billing"

    _, label = codeverbs.resolve_refs(store, ws, "charge")
    m, head, entries = _nul_listing(sub, f"note: {label.trailer}")
    assert m.group(1) == "20" and m.group(3) is None, label.trailer
    assert len(label.trailer.encode()) < 300
    assert head == _nul_head(20) and list(entries) == list(nul)
    for i, (rel, entry) in enumerate(entries.items()):
        assert _run_lines(entry["grep"], sub)[:-1] == [f"2:    return gw.charge({i})"], rel

    # Past the inline budget (240 lines) the run prints a digest; the
    # handle the listing names, with the run's id, holds every line.
    for rel in nul:
        (workspace_dir / rel).unlink()
    many = b"X = '\x00'\n" + b"".join(
        b"def f%d(gw):\n    return gw.charge(%d)\n" % (i, i) for i in range(300)
    )
    _seed_charge(workspace_dir, {"zz/many.py": many})
    _, label = codeverbs.resolve_refs(store, ws, "charge")
    m, _, entries = _nul_listing(sub, f"note: {label.trailer}")
    assert m.group(3) == "zz/many.py L3"
    out = _run_lines(entries["zz/many.py"]["grep"], sub)
    run = re.match(r"\[ctx run:([0-9a-f]{12}) ", out[0])
    assert run, out[0]
    want = [f"{2 * i + 3}:    return gw.charge({i})" for i in range(300)]
    assert sum(1 for ln in out if ln in want) < 300  # the digest shows some
    shown = _follow_lines(f"ctx get run:{run.group(1)}#stdout", sub)
    assert [shown[n] for n in sorted(shown)] == want


@pytest.mark.skipif(shutil.which("grep") is None, reason="the remedy runs grep")
def test_refs_nul_grep_prints_text_when_a_line_holds_the_nul_byte(
    state_home, workspace_dir, monkeypatch
):
    """A line grep prints could hold the NUL byte itself: an access on the
    NUL's line, or any line of a file with CR-only line ends, which grep
    reads as one line. `ctx run` then printed a binary digest with no line
    in it, the note had to say when, and a recursive form (long paths)
    could print another file's NUL and say nothing. The grep each file gets
    now prints each `.charge` up to the control bytes around it (`-o` with
    `[^[:cntrl:]]*`), never a NUL: its output is text, the CR-only file's
    accesses print one per line, and 150 lines past 8 KiB print whole."""
    from ctx import codeverbs

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    big = b"X = '\x00'\n" + b"".join(
        b"def f%d(gw):\n    return gw.charge(%d)  # padding padding padding\n" % (i, i)
        for i in range(150)
    )
    _seed_charge(workspace_dir, {
        "gen/a.py": b"def s(gw):\n    return gw.charge('\x00')\n",
        "gen/big.py": big,
        "gen/cr.py": b"def t(gw):\r    return gw.charge(2)\r    gw.charge(4)\rX = '\x00'\r",
        "gen/ok.py": b"def u(gw):\n    return gw.charge(3)\nX = '\x00'\n",
    })
    _fake_semantic_rung(monkeypatch, [_CHARGE_DEF])

    _, label = codeverbs.resolve_refs(store, ws, "charge")
    m, _, entries = _nul_listing(workspace_dir, f"note: {label.trailer}")
    assert m.group(3) == "gen/a.py L2, gen/big.py L3, gen/cr.py L1, gen/ok.py L2"
    want = {
        "gen/a.py": ["2:    return gw.charge('"],
        "gen/big.py": [f"{2 * i + 3}:    return gw.charge({i})  # padding padding padding"
                       for i in range(150)],
        "gen/cr.py": ["1:    return gw.charge(2)", "1:    gw.charge(4)"],
        "gen/ok.py": ["2:    return gw.charge(3)"],
    }
    assert len("\n".join(want["gen/big.py"]).encode()) > 8192
    for rel, lines in want.items():
        out = _run_lines(entries[rel]["grep"], workspace_dir)
        assert "profile=binary" not in "\n".join(out), (rel, out[:2])
        assert out[:-1] == lines, (rel, out[:3])
        assert re.fullmatch(r"\[ctx run:[0-9a-f]{12} · exit 0\]", out[-1]), out[-1]
        assert "gw.charge(" in "\n".join(_run_lines(entries[rel]["get"], workspace_dir)), rel


def test_refs_nul_byte_note_cites_the_line_and_a_span_around_it(
    state_home, workspace_dir, monkeypatch
):
    """The note named `ctx get repo:<file> --bytes 1:<size>` for a NUL file,
    which pages from byte 1, about 4.5 KB a page: over MCP, which has no
    `run`, a 577 KB file's access was some 127 calls away. The listing
    cites, for each file, the line the name first occurs on (a member access
    first) and a byte span centred on that match, which `ctx get` reads at
    once through the CLI and the MCP `get` op. The span is the file's own
    bytes, whatever invalid UTF-8 comes before the match."""
    from ctx import codeverbs

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    filler = b"".join(b"v%d = %d\n" % (i, i) for i in range(6000))
    big = b"X = '\x00'\n" + filler + b"def tail(gw):\n    return gw.charge(77)\n"
    # The name in a comment first, invalid UTF-8 before the access.
    odd = (b"X = '\x00'\n# charge table\nY = b'\xff\xfe\xc3'\n" + filler
           + b"def other(gw):\n    return gw.charge(78)\n")
    _seed_charge(workspace_dir, {"gen/big.py": big, "gen/odd.py": odd})
    _fake_semantic_rung(monkeypatch, [_CHARGE_DEF])

    def expect(data: bytes, access: bytes) -> tuple[int, int, int]:
        """The access's line, and the span centred on its `.charge`."""
        line = data.split(b"\n").index(access) + 1
        first = data.index(b".charge", data.index(access)) + 1
        mid = (first + first + len(b".charge") - 1) // 2
        half = 512  # about 1 KiB around the match, as docs/CLI.md says
        return line, max(1, mid - half), min(len(data), mid + half)

    _, label = codeverbs.resolve_refs(store, ws, "charge")
    m, _, entries = _nul_listing(workspace_dir / "gen", f"note: {label.trailer}")
    assert m.group(3) == "gen/big.py L6003, gen/odd.py L6005", label.trailer
    for rel, data, access in (("gen/big.py", big, "    return gw.charge(77)"),
                              ("gen/odd.py", odd, "    return gw.charge(78)")):
        line, a, b = expect(data, access.encode())
        assert b - a <= 1024 and a > 1
        entry = entries[rel]
        assert entry["line"] == line
        span = re.fullmatch(r"ctx get blob:[0-9a-f]{12} --bytes (\d+):(\d+)", entry["get"])
        assert span and (int(span.group(1)), int(span.group(2))) == (a, b), entry
        assert access in _run_lines(entry["get"], workspace_dir / "gen"), rel
        assert access in _get_page(entry["get"], workspace_dir, mcp=True).splitlines(), rel


def _deep_nul_files(n: int, plen: int) -> dict[str, bytes]:
    """``n`` Python files under gen/ at ``plen``-character paths, each with
    one `.charge` access and a NUL byte on a line of its own."""
    files = {}
    for i in range(n):
        stem = f"gen/{i:02}_"
        pad = plen - len(stem) - len(".py")
        rel = stem + ("d" * 60 + "/") * (pad // 61) + "f" * (pad % 61) + ".py"
        files[rel] = f"def s(gw):\n    return gw.charge({i})\nX = '\x00'\n".encode()
    return files


_DEF_LINE = "repo:billing/gateway.py:L2:     def charge(self, amount):"


@pytest.mark.skipif(shutil.which("grep") is None, reason="the remedy runs grep")
@pytest.mark.parametrize("plen", [200, 300])
def test_refs_nul_note_for_long_paths_leaves_the_engine_site_in_the_answer(
    state_home, workspace_dir, monkeypatch, plen
):
    """The NUL note handed grep all 20 files by name, so at 200-character
    paths its command was 4 KB, and the label passed the 4,800-byte result
    budget alone: the engine's own site and the coverage block were cut.
    The note is short now whatever the paths (it names no file past 512
    bytes), and it is the answer's last line: every surface shows the
    label, the site under it and the coverage block, then the note, whose
    listing gives each of the 20 files a grep that lists its access."""
    from _cli_harness import run_ctx_inproc

    from ctx import codeverbs
    from ctx.mcp import _dispatch

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    nul = _deep_nul_files(20, plen)
    assert {len(rel) for rel in nul} == {plen}
    _seed_charge(workspace_dir, nul)
    _fake_semantic_rung(monkeypatch, [_CHARGE_DEF])

    _, label = codeverbs.resolve_refs(store, ws, "charge")
    done = run_ctx_inproc(["refs", "charge"], cwd=workspace_dir)
    assert done.returncode == 0, done.stderr
    cli = done.stdout.splitlines()
    mcp = _dispatch({"op": "refs", "workspace": str(workspace_dir),
                     "options": {"symbol": "charge"}}).splitlines()
    for out in (cli, mcp):
        assert out[0] == f"[ctx refs charge · engine {label}]", out[0][-300:]
        assert out[1] == _DEF_LINE, out[:3]
        cov = out.index("  sites: 2 · shown: 2 · via ast (receiver unchecked): 1")
        assert out.index(_note_line(out)) > cov
        assert not any(ln.startswith("[ctx:truncated") for ln in out), out
    q = _run_lines("ctx q 'refs charge'", workspace_dir)
    assert f"refs engine: {label}" in q, q[:3]
    assert "repo:billing/gateway.py:L2: def charge(self, amount):" in q, q
    m, _, entries = _nul_listing(workspace_dir, _note_line(q))
    assert m.group(1) == "20" and m.group(3) is None
    assert list(entries) == list(nul)
    # The greps the listing names list every one of the 20 files' accesses,
    # run from a subdirectory as a reader might.
    for i, (rel, entry) in enumerate(entries.items()):
        found = _run_lines(entry["grep"], workspace_dir / "billing")
        assert found[:-1] == [f"2:    return gw.charge({i})"], (rel, found)


#: Python files with a NUL byte at secret-shaped paths, by name: redaction
#: lengthens an AKIA key and shortens a ghp_ token. Not real credentials.
_NUL_SECRET_TREES = {
    # 20 files the note does not name (their names pass 512 bytes); the label
    # in earlier versions of this change named a grep over all 20, which
    # redaction lengthened past the budget: the site was lost at maxTokens
    # 337-417.
    "aws20": {f"gen/{i:02}-AKIA{i:02}ABCDEFGHIJKLMN.py": i for i in range(20)},
    # One file at a 450-character path: the cut label's redaction line was
    # lost at refs 478-480 and q 470-472.
    "ghp_long": {f"gen/{'a' * 200}/{'b' * 200}/00-ghp_{'Q7rT9xLm2V' * 4}.py": 0},
    # Short paths the note names, so the answer holds redacted text.
    "aws1": {f"gen/AKIA{0:02}ABCDEFGHIJKLMN/f0.py": 0},
    "ghp1": {f"gen/ghp_{'Q7rT9xLm2V' * 4}/f0.py": 0},
}


@pytest.mark.parametrize("tree", sorted(_NUL_SECRET_TREES))
def test_refs_and_q_keep_the_site_and_redaction_line_above_the_nul_note(
    state_home, workspace_dir, monkeypatch, tree
):
    """Across MCP budgets from the 64-token minimum up, `refs` and `q` on a
    tree of NUL files at secret-shaped paths: no key prefix shows; an answer
    that shows a redaction marker shows the `redaction: applied` line; the
    engine's site shows from 128 tokens up; a budget larger than the answer
    above the note (the site, the coverage block, the redaction line) shows all
    of that, whatever the note's size; the note is the last line; and an answer
    the budget cuts ends at a read that pages all of it, the note included,
    without naming a page twice. Before, the label held the note and was cut to
    fit as raw bytes, so redaction that lengthened it cut the site (aws20,
    maxTokens 337-417) and the redaction line (ghp_long, 478-480) instead, and
    the read of a cut answer named itself at maxTokens 64."""
    from ctx.bounds import budget_bytes
    from ctx.mcp import _dispatch

    ws = make_ws(workspace_dir)
    make_store(ws)
    files = _NUL_SECRET_TREES[tree]
    _seed_charge(workspace_dir, {
        rel: f"def s(gw):\n    return gw.charge({i})\nX = '\x00'\n".encode()
        for rel, i in files.items()
    })
    _fake_semantic_rung(monkeypatch, [_CHARGE_DEF])
    named = tree in ("aws1", "ghp1")
    budgets = range(64, 300, 5) if named else range(64, 520, 4)
    site = {"refs": _DEF_LINE, "q": "repo:billing/gateway.py:L2: def charge(self, amount):"}
    whole_read = 0
    for op in ("refs", "q"):
        options = {"symbol": "charge"} if op == "refs" else {"pipeline": "refs charge"}
        # The answer under the default budget: everything above the note is
        # its head, which any budget larger than it must show whole (checked
        # after the sweep's own checks, which hold for any shape of answer).
        lines = _dispatch({"op": op, "workspace": str(workspace_dir),
                           "options": options}).splitlines()
        note = [ln for ln in lines if ln.startswith("note: member-access pass skipped ")]
        note_at = lines.index(note[0]) if note else len(lines)
        head = "\n".join(lines[:note_at])
        for tokens in budgets:
            text = _dispatch({"op": op, "workspace": str(workspace_dir),
                              "options": options, "maxTokens": tokens})
            text.encode("utf-8")  # strict: no lone surrogate either
            where = (op, tokens)
            assert "AKIA" not in text and "ghp_" not in text, (where, text)
            out = text.splitlines()
            if tokens >= 128:
                assert site[op] in out, (where, text)
            if "[ctx:redacted:" in text:
                assert any(ln.startswith("redaction: applied [") for ln in out), (where, text)
            if note and budget_bytes(tokens) > len(head.encode()):
                assert text.startswith(head + "\n"), (where, text)
            if "[ctx:truncated" not in text:
                if note:
                    assert out[len(head.splitlines())] == note[0], (where, text)
                continue
            # Cut: its last line is a read that pages the whole answer.
            assert out[-2].startswith("[ctx:truncated "), (where, out[-3:])
            read = re.fullmatch(r"next: (ctx get blob:[0-9a-f]{12} --bytes 1:\d+)", out[-1])
            assert read, (where, out[-1])
            if whole_read < 6:
                whole_read += 1
                body: list[str] = []
                seen: set[str] = set()
                command: str | None = read.group(1)
                while command:
                    assert command not in seen, (where, command)
                    seen.add(command)
                    page = _get_page(command, workspace_dir, mcp=True, tokens=tokens)
                    rest = page.split("\n", 2)[2]
                    nxt = re.search(r"\nnext: (ctx get blob:\S+ --bytes \S+)$", rest)
                    shown = rest[: nxt.start()] if nxt else rest
                    # A page that shows redacted text says so after it.
                    body.append(re.sub(r"\nredaction: applied \[[^\]\n]*\]\Z", "", shown))
                    command = nxt.group(1) if nxt else None
                whole = "".join(body)
                assert "AKIA" not in whole and "ghp_" not in whole, where
                assert site[op] in whole.splitlines(), (where, whole)
                assert "\nnote: member-access pass skipped " in whole, (where, whole)
        # The note is the answer's last line, under the site, the coverage
        # block and the redaction line.
        assert note_at == len(lines) - 1 and lines[note_at] == _note_line(lines), lines
        assert site[op] in lines[:note_at]
        if op == "refs":
            assert lines.index("coverage:") < note_at
        if named:
            assert "[ctx:redacted:" in lines[note_at]
            assert lines[note_at - 1].startswith("redaction: applied [")
    assert whole_read, "no budget cut the answer: the sweep starts too high"


@pytest.mark.skipif(shutil.which("grep") is None, reason="the plain path's remedy runs grep")
@pytest.mark.parametrize("tree", ["aws1", "ghp1", "aws20"])
def test_nul_listing_gives_a_masked_path_its_blob_read_and_no_grep(
    state_home, workspace_dir, monkeypatch, tree
):
    """The NUL listing is redacted when read, so a grep naming a key-shaped
    path named a file that does not exist (`grep: gen/[ctx:redacted:...]/
    f0.py: No such file`). Such a file is listed with its blob read
    alone and a line that says why; the read shows the access, over the CLI
    and the MCP `get` op, and a file at a plain path keeps its grep."""
    ws = make_ws(workspace_dir)
    make_store(ws)
    files = {**_NUL_SECRET_TREES[tree], "gen/plain.py": 99}
    _seed_charge(workspace_dir, {
        rel: f"def s(gw):\n    return gw.charge({i})\nX = '\x00'\n".encode()
        for rel, i in files.items()
    })
    _fake_semantic_rung(monkeypatch, [_CHARGE_DEF])
    out = _run_lines("ctx refs charge", workspace_dir)
    _, _, entries = _nul_listing(workspace_dir, _note_line(out))
    assert len(entries) == len(files), entries
    by_rel = dict(zip(sorted(files), entries.values()))
    for rel, entry in by_rel.items():
        access = f"    return gw.charge({files[rel]})"
        for via in ({}, {"mcp": True}):
            page = _get_page(entry["get"], workspace_dir, **via)
            assert access in page.splitlines(), (rel, via, page)
        if rel == "gen/plain.py":
            assert entry["grep"] == _nul_grep(rel) and "why" not in entry, entry
            found = _run_lines(entry["grep"], workspace_dir)
            assert found[:-1] == [f"2:{access}"], found
            continue
        assert "grep" not in entry, (rel, entry)
        assert entry["why"] == (
            "(no grep: its path is masked when this listing is read, so a command "
            "naming it would not run; the ctx get above reads the whole file, by a "
            "wider range or by following next:)"), entry


def test_refs_cut_at_the_smallest_budget_ends_at_a_read_of_the_whole_answer(
    state_home, workspace_dir, monkeypatch
):
    """Under MCP maxTokens 150 (600 bytes) the label's 512-byte floor and
    its handle left no room for the engine's site: the answer ended at
    `[ctx:truncated …]`. With the note out of the label, that answer shows
    both sites and the coverage block, and the cut takes the note. At the
    64-token minimum the header alone nearly fills the budget, and the cut
    answer ends at `next: ctx get blob:<id> --bytes 1:<n>`, which pages the
    whole answer, its site, coverage block and note included, over MCP at
    that same budget; before, that read named itself as `next:` at 64 and
    was a loop."""
    import shlex

    from _cli_harness import run_ctx_inproc

    from ctx.mcp import _dispatch

    ws = make_ws(workspace_dir)
    make_store(ws)
    _seed_charge(workspace_dir, _deep_nul_files(20, 300))
    _fake_semantic_rung(monkeypatch, [_CHARGE_DEF])

    def refs(tokens: int) -> list[str]:
        return _dispatch({"op": "refs", "workspace": str(workspace_dir),
                          "options": {"symbol": "charge"}, "maxTokens": tokens}).splitlines()

    out = refs(150)
    assert out[1] == _DEF_LINE, out
    assert out[out.index("coverage:") + 1] == (
        "  sites: 2 · shown: 2 · via ast (receiver unchecked): 1"), out
    assert out[-2].startswith("[ctx:truncated ") and out[-1].startswith("next: ctx get blob:")
    assert not any(ln.startswith("note: ") for ln in out), out
    out = refs(64)
    assert out[-2].startswith("[ctx:truncated "), out
    m = re.fullmatch(r"next: (ctx get (blob:[0-9a-f]{12}) --bytes 1:(\d+))", out[-1])
    assert m, out[-1]
    pages: list[str] = []
    sel: str | None = f"1:{m.group(3)}"
    seen: set[str] = set()
    while sel:
        assert sel not in seen, sel
        seen.add(sel)
        page = _dispatch({"op": "get", "workspace": str(workspace_dir), "ref": m.group(2),
                          "selector": {"bytes": sel}, "maxTokens": 64})
        body, _, nxt = page.split("\n", 2)[2].partition(f"\nnext: ctx get {m.group(2)} --bytes ")
        pages.append(body)
        sel = nxt or None
    whole = "".join(pages)
    assert f"\n{_DEF_LINE}\ncoverage:\n  sites: 2 · shown: " in whole, whole[:600]
    assert re.search(r"\nnote: member-access pass skipped 20 python files naming charge "
                     r"that hold a NUL byte, [^\n]*\nnext: ctx refs charge --path <subtree> "
                     r"[^\n]*\Z", whole), whole[-400:]
    # The CLI reads the same bytes in one call.
    done = run_ctx_inproc(shlex.split(m.group(1))[1:], cwd=workspace_dir)
    assert done.returncode == 0, done.stderr
    assert done.stdout.split("\n", 2)[2].rstrip("\n") == whole


@pytest.mark.parametrize("tokens", [64, 100])
def test_cli_q_ends_a_cut_answer_at_the_whole_answer_read_once(
    state_home, workspace_dir, monkeypatch, tokens
):
    """`ctx q` over the CLI bounded run_query's answer, already bounded
    with a read of the whole answer as its `next:`, a second time under its
    delivery plan: under `[budgets] result_tokens` 64 the output carried two
    `[ctx:truncated` markers and ended at `next: ctx get blob:<q blob>`,
    and at 100 the note was cut mid-sentence and the answer ended there
    too. It is emitted as `ctx refs` and the MCP `q` op emit theirs now:
    one marker, then the read that pages the whole answer."""
    import shlex

    from _cli_harness import run_ctx_inproc

    (workspace_dir / "ctx.toml").write_text(
        f"version = 1\n[budgets]\nresult_tokens = {tokens}\n", encoding="utf-8")
    ws = make_ws(workspace_dir)
    make_store(ws)
    _seed_charge(workspace_dir, {
        rel: f"def s(gw):\n    return gw.charge({i})\nX = '\x00'\n".encode()
        for rel, i in _NUL_SECRET_TREES["aws1"].items()
    })
    _fake_semantic_rung(monkeypatch, [_CHARGE_DEF])
    for argv in (["q", "refs charge"], ["refs", "charge"]):
        done = run_ctx_inproc(argv, cwd=workspace_dir)
        assert done.returncode == 0, done.stderr
        out = done.stdout.rstrip("\n").splitlines()
        assert done.stdout.count("[ctx:truncated") == 1, (argv, out)
        assert out[-2].startswith("[ctx:truncated "), (argv, out[-3:])
        m = re.fullmatch(r"next: (ctx get blob:[0-9a-f]{12} --bytes 1:\d+)", out[-1])
        assert m, (argv, out[-1])
        # The read, followed at the same budget, pages to the note.
        command: str | None = m.group(1)
        whole, seen = "", set()
        while command:
            assert command not in seen, command
            seen.add(command)
            page = run_ctx_inproc(shlex.split(command)[1:], cwd=workspace_dir)
            assert page.returncode == 0, page.stderr
            rest = page.stdout.split("\n", 2)[2]
            nxt = re.search(r"\nnext: (ctx get blob:\S+ --bytes \S+)\n?$", rest)
            whole += re.sub(r"\nredaction: applied \[[^\]\n]*\]\Z", "",
                            rest[: nxt.start()] if nxt else rest.rstrip("\n"))
            command = nxt.group(1) if nxt else None
        assert "\nnote: member-access pass skipped " in whole, (argv, whole[-300:])
        assert "AKIA" not in whole, argv


def test_refs_sizes_the_engine_sites_to_the_budget_and_counts_the_rest(
    state_home, workspace_dir, monkeypatch
):
    """121 engine sites fill more than the result budget: the answer printed
    80 (the cap), the budget cut it after about 60 with the coverage block
    under them, and `next:` said 41 sites were omitted, the cap's count. The
    engine's sites take what the budget leaves now: the coverage block says
    how many were shown and `next:` counts the rest."""
    from _cli_harness import run_ctx_inproc

    from ctx.bounds import budget_bytes

    ws = make_ws(workspace_dir)
    many = [("billing/many.py", i + 2, f"    x{i}.charge({i})  # call site number {i}")
            for i in range(120)]
    _seed_charge(workspace_dir, {
        "billing/many.py": "def f():\n" + "".join(t + "\n" for _, _, t in many)})
    _fake_semantic_rung(monkeypatch, [_CHARGE_DEF, *many])
    done = run_ctx_inproc(["refs", "charge"], cwd=workspace_dir)
    assert done.returncode == 0, done.stderr
    out = done.stdout.splitlines()
    assert "[ctx:truncated" not in done.stdout, out[-4:]
    shown = sum(1 for ln in out if ln.startswith("repo:"))
    assert 40 < shown < 80 and out[1] == _DEF_LINE, out[:3]
    cov = out.index("coverage:")
    assert out[cov + 1] == (f"  sites: 122 · shown: {shown} · truncated · "
                            "via ast (receiver unchecked): 1, 0 shown"), out[cov:]
    assert out[-1] == (f"next: ctx refs charge --path <subtree> (narrow scope; {122 - shown} "
                       "sites omitted, 1 of them via ast candidates)"), out[-1]
    body = done.stdout[: done.stdout.rindex("\nnext: ")]
    assert len(body.encode()) <= budget_bytes(ws.config.budgets.result_tokens)


def test_get_lines_names_the_next_window_until_the_last_line(state_home, workspace_dir):
    """`ctx get run:<id>#stdout` of a 300-line output showed `--lines 1:240
    of 300` and named no next page; a page cut by the budget named one, but
    the page after it (`--lines 109:216`) fit whole and named none, so the
    NUL note's "ctx get run:<id>#stdout holds every line" was a chain that
    stopped short of the end. A page that ends before the last line names
    the next one now, as wide as itself (the rest of its window when the
    budget cut it), for a stored stream, a worktree file (anchored) and a
    capped capture, whose next page after its head is its tail; following
    `next:` from the first page reaches the last line."""
    import shlex

    from _cli_harness import run_ctx_inproc

    from ctx.execution import run_capture
    from ctx.textutil import short_id

    ws = make_ws(workspace_dir)
    store = make_store(ws)

    def get(command):
        done = run_ctx_inproc(shlex.split(command)[1:], cwd=workspace_dir)
        assert done.returncode == 0, done.stderr
        return done.stdout.splitlines()

    def nxt(page):
        found = [ln.removeprefix("next: ") for ln in page if ln.startswith("next: ctx get ")]
        assert len(found) <= 1, page
        return found[0] if found else None

    def follow(command):
        shown: list[str] = []
        while command:
            page = get(command)
            shown += [ln.split(": ", 1)[1] for ln in page if re.match(r"L\d+: ", ln)]
            command = nxt(page)
        return shown

    script = "print('\\n'.join(str(i) for i in range(1, 301)))"
    m = run_capture(ws, [sys.executable, "-c", script], store=store).manifest
    handle = f"ctx get run:{short_id(m['id'])}#stdout"
    page = get(handle)
    assert page[1] == "selector: --lines 1:240 of 300"
    assert nxt(page) == f"{handle} --lines 241:300"
    page = get(f"{handle} --lines 109:216")
    assert nxt(page) == f"{handle} --lines 217:300"
    assert nxt(get(f"{handle} --lines 241:300")) is None
    assert follow(handle) == [str(i) for i in range(1, 301)]

    # A worktree file: the next window carries its anchor.
    (workspace_dir / "f.txt").write_text("".join(f"row {i}\n" for i in range(1, 301)))
    page = get("ctx get repo:f.txt --lines 50:100")
    after = nxt(page)
    assert after and re.fullmatch(r"ctx get repo:f\.txt --lines 101:151@[0-9a-f]{8}", after)
    assert "L151: row 151" in get(after)
    assert follow("ctx get repo:f.txt --lines 1:120") == [f"row {i}" for i in range(1, 301)]

    # A capped capture: its head, then its tail, then nothing.
    (workspace_dir / "ctx.toml").write_text(
        "version = 1\n[store]\nmax_capture_bytes = 4096\n", encoding="utf-8")
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    script = "print('\\n'.join(f'line {i:05d} value' for i in range(1, 2001)))"
    m = run_capture(ws, [sys.executable, "-c", script], store=store).manifest
    block = m["streams"]["stdout"]["capture"]
    head, tail_first = block["headLines"], block["tailFirstLine"]
    assert block["capped"] and head < tail_first - 1
    handle = f"ctx get run:{short_id(m['id'])}#stdout"
    page = get(f"{handle} --lines 1:{head}")
    assert nxt(page) == f"{handle} --lines {tail_first}:{min(2000, tail_first + head - 1)}"
    shown = follow(handle)
    assert shown == [f"line {i:05d} value" for i in (*range(1, head + 1),
                                                     *range(tail_first, 2001))]


def _follow_every_line(first: str, cwd, **via) -> dict[int, str]:
    """Every line ``first`` (a `ctx get --lines` read) and the pages its
    ``next:`` names show, by number. A line too long for one page is shown
    cut and named as ``ctx get REF --bytes P:Q (all of L<n>), then <the next
    --lines read>``: its bytes are read past Q, page by page, and joined. No
    page may be read twice, and only such a page may be cut."""
    shown: dict[int, str] = {}
    seen: set[str] = set()

    def page_of(command: str) -> str:
        assert command not in seen, f"next: names a page already read: {command}"
        seen.add(command)
        page = _get_page(command, cwd, **via)
        if "[ctx:truncated" in page:
            assert re.search(r"^next: .* \(all of L\d+\), then ", page, re.MULTILINE), (
                command, page[-300:])
        return page

    command: str | None = first
    m: re.Match[str] | None
    while command:
        page = page_of(command)
        for m in re.finditer(r"^L(\d+): (.*)$", page, re.MULTILINE):
            shown.setdefault(int(m.group(1)), m.group(2))
        nxt = re.findall(r"^next: (ctx get .*)$", page, re.MULTILINE)
        command = nxt[-1] if nxt else None
        if command is None or ", then " not in command:
            continue
        read, command = command.split(", then ", 1)
        m = re.fullmatch(r"(ctx get \S+ --bytes (\d+):(\d+)) \(all of L(\d+)\)", read)
        assert m, read
        end, data = int(m.group(3)), []
        part: str | None = m.group(1)
        while part:
            got = page_of(part)
            data.append(got.split("\n", 2)[2].rsplit("\nnext: ", 1)[0])
            more = re.findall(r"^next: (ctx get \S+ --bytes (\d+):\d+)$", got, re.MULTILINE)
            part = more[-1][0] if more and int(more[-1][1]) <= end else None
        # A --bytes page names the next window as wide as itself, so the
        # last one read can run past Q: the line ends at its newline.
        shown[int(m.group(4))] = "".join(data).split("\n", 1)[0]
    return shown


def test_get_lines_reaches_every_line_when_one_line_passes_the_budget(
    state_home, workspace_dir
):
    """`ctx get run:<id>#stdout` of an output whose line 1 is 10,000
    characters showed part of line 1 and named `--lines 241:300` next:
    lines 2 to 240 were never shown (before that change, it named its own
    page). When not even one line of a window fits, the page names a
    `--bytes` read of all of that line, then the `--lines` window after it,
    so following `next:` from the first page reaches every line: over the
    CLI, over MCP at the 64-token minimum, and for a worktree file."""
    from ctx.execution import run_capture
    from ctx.textutil import short_id

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    want = {1: "A" * 10_000, **{n: f"row {n}" for n in range(2, 301)}}
    script = "print('A' * 10000); print('\\n'.join(f'row {i}' for i in range(2, 301)))"
    m = run_capture(ws, [sys.executable, "-c", script], store=store).manifest
    handle = f"ctx get run:{short_id(m['id'])}#stdout"
    assert _follow_every_line(handle, workspace_dir) == want
    page = _get_page(handle, workspace_dir).splitlines()
    assert page[1] == "selector: --lines 1:1 of 300", page[:2]
    assert re.fullmatch(
        rf"next: {re.escape(handle)} --bytes 1:10001 \(all of L1\), then "
        rf"{re.escape(handle)} --lines 2:\d+", page[-1]), page[-1]
    assert _follow_every_line(handle, workspace_dir, mcp=True, tokens=64) == want
    # A window that starts on the long line, and a worktree file.
    assert _follow_every_line(f"{handle} --lines 1:50", workspace_dir) == want
    (workspace_dir / "long.txt").write_text(
        "".join(f"{want[n]}\n" for n in range(1, 301)), encoding="utf-8")
    assert _follow_every_line("ctx get repo:long.txt", workspace_dir) == want
    assert _follow_every_line("ctx get repo:long.txt", workspace_dir, mcp=True, tokens=64) == want


def test_get_bytes_never_names_its_own_window_as_next(state_home, workspace_dir):
    """`ctx get --bytes` sized its page on raw bytes; redaction that
    lengthened them (an AKIA key's marker is longer than the key) or the
    64-token minimum left the page past the budget, and the fallback
    `next:` named the same selector: following it was a loop. The page is
    sized as emitted now, so each `next:` starts after the last byte the
    page showed, and following it reads every byte once, with no key
    shown. Under 128 tokens the window is fitted from the request, not cut
    to what a fixed 256-byte header reserve leaves: at maxTokens 65 that
    was 4 bytes, and this read took 1,980 pages."""
    from ctx.textutil import short_id

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    data = "".join(f"key {i:03} AKIA{i:04}ABCDEFGHIJKL end\n" for i in range(240)).encode()
    ref = f"blob:{short_id(store.put_blob(data))}"
    for via in ({}, {"mcp": True}, {"mcp": True, "tokens": 64}, {"mcp": True, "tokens": 65}):
        sel: str | None = f"1:{len(data)}"
        upto = pages = 0
        while sel:
            pages += 1
            assert pages <= len(data) // 50, (via, "pages of under 50 bytes")
            command = f"ctx get {ref} --bytes {sel}"
            page = _get_page(command, workspace_dir, **via)
            assert "AKIA" not in page, (via, command)
            shown = re.search(r"^selector: --bytes (\d+):(\d+) of ", page, re.MULTILINE)
            assert shown and int(shown.group(1)) == upto + 1, (via, command, page[:200])
            upto = int(shown.group(2))
            nxt = re.findall(rf"^next: ctx get {ref} --bytes (\d+:\d+)$", page, re.MULTILINE)
            assert not nxt or nxt[-1] != sel, (via, command)
            sel = nxt[-1] if nxt else None
        assert upto == len(data), via


def _chain_pages(first: str, cwd, spans: list | None = None, **via) -> int:
    """Pages read following ``next:`` from ``first`` the way a reader would:
    a `--bytes P:Q (all of L<n>)[, then <read>]` is read up to Q, then
    <read>. ``spans`` collects the byte ranges the `--bytes` pages showed."""
    command: str | None
    pages, command, seen = 0, first, set()

    def read(cmd: str) -> str:
        nonlocal pages
        assert cmd not in seen, cmd
        seen.add(cmd)
        pages += 1
        page = _get_page(cmd, cwd, **via)
        shown = re.search(r"^selector: --bytes (\d+):(\d+) of ", page, re.MULTILINE)
        if shown and spans is not None:
            spans.append((int(shown.group(1)), int(shown.group(2))))
        return page

    while command:
        page = read(command)
        nxt = re.findall(r"^next: (ctx get .*)$", page, re.MULTILINE)
        command = nxt[-1] if nxt else None
        m = re.fullmatch(r"(ctx get \S+) --bytes (\d+):(\d+) \(all of L\d+\)(?:, then (.*))?",
                         command or "")
        if m:
            command = m.group(4)
            part: str | None = f"{m.group(2)}:{m.group(3)}"
            while part:
                got = read(f"{m.group(1)} --bytes {part}")
                more = re.findall(r"^next: ctx get \S+ --bytes (\d+):(\d+)$", got, re.MULTILINE)
                part = (f"{more[-1][0]}:{more[-1][1]}"
                        if more and int(more[-1][0]) <= int(m.group(3)) else None)
    return pages


def test_get_lines_chain_keeps_its_width_after_a_long_line(state_home, workspace_dir):
    """A `--lines` page narrowed to fit the budget named the next window as
    wide as the part it showed, so once one long line narrowed a page to
    that line, every later page was one line wide: following `next:` over a
    300-line output with a few lines of 2-7 KB took 282 pages at the CLI
    default (`--bytes 1:<total>` took 32), and 374 at MCP maxTokens 300.
    The next window is as wide as the page was asked now, and each page is
    narrowed to what fits."""
    from ctx.execution import run_capture
    from ctx.textutil import short_id

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    long = {1: 7000, 26: 5500, 47: 2000, 77: 4800, 153: 6000, 291: 3600}
    text = "".join(f"row {i} " + "x" * long.get(i, 40 + (i * 37) % 160) + "\n"
                   for i in range(1, 301))
    (workspace_dir / "out.txt").write_text(text, encoding="utf-8")
    script = f"import sys; sys.stdout.write(open({str(workspace_dir / 'out.txt')!r}).read())"
    m = run_capture(ws, [sys.executable, "-c", script], store=store).manifest
    handle = f"ctx get run:{short_id(m['id'])}#stdout"
    for via in ({}, {"mcp": True, "tokens": 300}, {"mcp": True, "tokens": 1000}):
        by_lines = _chain_pages(handle, workspace_dir, **via)
        by_bytes = _chain_pages(f"{handle} --bytes 1:{len(text)}", workspace_dir, **via)
        assert by_lines <= 2 * by_bytes, (via, by_lines, by_bytes)
    assert _follow_every_line(handle, workspace_dir) == {
        i: ln for i, ln in enumerate(text.splitlines(), start=1)}


def test_get_lines_chain_on_a_capped_capture_keeps_the_head_and_tail_widths(
        state_home, workspace_dir):
    """The width rule of the test above, on a capped capture. Sizing the next
    window from the width left after the head's end clamped the page made the
    tail one line a page when the head held one cut line (`ctx get` named
    `--lines 8:8`, then `9:9` ...: 293 CLI pages for 299 lines, 3 before), and
    a narrowed head page named a window running past the head's end, so every
    head page carried the `lines ... were not stored` note and held one line
    where two fit (236 pages at MCP maxTokens 64, 120 before). The tail window
    is as wide as the request, a head window stops at the head's end, and the
    tail's window after the head's last line is a whole page at least
    (`[budgets] max_inline_lines`), since a head window clamped at the head's
    end lost its width: 81 pages at maxTokens 64."""
    from ctx.execution import run_capture
    from ctx.textutil import short_id

    (workspace_dir / "ctx.toml").write_text(
        "version = 1\n[store]\nmax_capture_bytes = 4096\n", encoding="utf-8")
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    scripts = {
        # One 3,000-byte line, cut by the head, then 300 short ones.
        "headcut": "print('A' * 3000); print('\\n'.join(f'row {i:03d}' for i in range(300)))",
        "lines": "print('\\n'.join(f'line {i:05d} value' for i in range(1, 600)))",
    }
    for shape, script in scripts.items():
        m = run_capture(ws, [sys.executable, "-c", script], store=store).manifest
        block = m["streams"]["stdout"]["capture"]
        assert block["capped"], block
        handle = f"ctx get run:{short_id(m['id'])}#stdout"
        for via, most in (({}, 3), ({"mcp": True, "tokens": 64}, 130)):
            pages, command, seen = 0, handle, set()
            while command:
                assert command not in seen, (shape, via, command)
                seen.add(command)
                page = _get_page(command, workspace_dir, **via)
                pages += 1
                sel = re.search(r"^selector: --lines (\d+):(\d+) ", page, re.MULTILINE)
                if shape == "lines" and sel and int(sel.group(1)) > 1:
                    # A head page after the first names no unstored line.
                    assert "were not stored" not in page or int(sel.group(1)) > 400, page
                nxt = re.findall(r"^next: (ctx get \S+ --lines \S+)$", page, re.MULTILINE)
                command = nxt[-1] if nxt else None
            assert pages <= most, (shape, via, pages)


@pytest.mark.parametrize("shape", ["oneline", "justover", "utf8_nonl", "akia_nonl"])
def test_get_lines_reaches_the_stored_end_of_a_line_the_capture_cut(
        state_home, workspace_dir, shape):
    """A capped capture whose head's last line goes on in the tail (one line
    over the cap): the `--lines` page that showed its head part named no
    `next:` for the stored end (only the cut-line note did, and a small
    budget cut the note away), and the `(all of L1)` read named the head
    part alone. That page names a read of all of the line now, from its
    start in the head to its end in the tail, so following `next:` from the
    first page reaches the tail at every budget."""
    import random

    from ctx.execution import run_capture
    from ctx.textutil import short_id

    (workspace_dir / "ctx.toml").write_text(
        "version = 1\n[store]\nmax_capture_bytes = 4096\n", encoding="utf-8")
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    rnd = random.Random(7)
    data = {
        "oneline": "x" * 20480,
        "justover": "y" * 4097,
        "utf8_nonl": "…é€😀" * 2000,
        "akia_nonl": " ".join("AKIA" + "".join(rnd.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567")
                                               for _ in range(16)) for _ in range(400)),
    }[shape]
    (workspace_dir / "out.txt").write_text(data, encoding="utf-8")
    script = f"import sys; sys.stdout.write(open({str(workspace_dir / 'out.txt')!r}).read())"
    m = run_capture(ws, [sys.executable, "-c", script], store=store).manifest
    block = m["streams"]["stdout"]["capture"]
    assert block["headLines"] == block["tailFirstLine"] == 1, block
    total, tail_start = block["totalBytes"], block["tailStartByte"]
    handle = f"ctx get run:{short_id(m['id'])}#stdout"
    for via in ({}, {"mcp": True, "tokens": 64}, {"mcp": True, "tokens": 300}):
        spans: list[tuple[int, int]] = []
        _chain_pages(handle, workspace_dir, spans, **via)
        assert any(x == tail_start for x, _ in spans), (via, spans[-3:])
        assert max(y for _, y in spans) == total, (via, spans[-3:])
        if shape == "akia_nonl":
            for x, y in spans:
                page = _get_page(f"{handle} --bytes {x}:{y}", workspace_dir, **via)
                assert "AKIA" not in page, (via, x, y)


@pytest.mark.parametrize("shape", ["head cut inside a line", "whole lines"])
def test_get_bytes_follows_a_capped_capture_from_its_head_to_its_tail(
        state_home, workspace_dir, shape):
    """`ctx get --bytes` over a capped capture named the tail only when its
    own request ran past the head; once a small budget had narrowed the
    first page (MCP maxTokens 64: `--bytes 1:52`, then `53:104` ...), the
    page that ended at the head's last byte named nothing, and the stored
    tail was never offered. Following `next:` from `--bytes 1:<total>` now
    reads every stored byte once, in order: the head, then the tail, with
    only the dropped middle skipped. A page that ends at the head's last
    byte names the tail as far as its request asked and a whole inline page
    (`[budgets] max_inline_bytes`) at least, rather than as wide as the
    bytes it could show (one byte here), so the tail is not read a byte a
    page; this test asserted the request's width (`--bytes
    <tail>:<tail + 70>`) until the head's last page could be a remainder a
    few bytes wide that set the tail's width."""
    from ctx.execution import run_capture
    from ctx.textutil import short_id

    (workspace_dir / "ctx.toml").write_text(
        "version = 1\n[store]\nmax_capture_bytes = 4096\n", encoding="utf-8")
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    if shape == "whole lines":
        script = "print('\\n'.join(f'line {i:05d} value' for i in range(1, 600)))"
    else:
        script = "print('A' * 2500); print('\\n'.join(f'b{i:05d}' for i in range(2, 300)))"
    m = run_capture(ws, [sys.executable, "-c", script], store=store).manifest
    block = m["streams"]["stdout"]["capture"]
    head, tail_start, total = block["headBytes"], block["tailStartByte"], block["totalBytes"]
    assert block["capped"] and head + 1 < tail_start <= total
    ref = f"run:{short_id(m['id'])}"
    stored = head + total - tail_start + 1
    for via in ({}, {"mcp": True}, {"mcp": True, "tokens": 64},
                {"mcp": True, "tokens": 65}, {"mcp": True, "tokens": 100}):
        sel: str | None = f"1:{total}"
        spans: list[tuple[int, int]] = []
        seen: set[str] = set()
        while sel:
            assert sel not in seen, (via, "next: names a page already read", sel)
            seen.add(sel)
            assert len(seen) <= stored // 20, (via, "pages of under 20 bytes")
            page = _get_page(f"ctx get {ref}#stdout --bytes {sel}", workspace_dir, **via)
            shown = re.search(r"^selector: --bytes (\d+):(\d+) of ", page, re.MULTILINE)
            assert shown, (via, sel, page[:300])
            spans.append((int(shown.group(1)), int(shown.group(2))))
            nxt = re.findall(rf"^next: ctx get {ref}#stdout --bytes (\d+:\d+)$", page, re.MULTILINE)
            sel = nxt[-1] if nxt else None
        starts = [x for x, _ in spans]
        ends = [y for _, y in spans]
        assert starts[0] == 1 and ends[-1] == total, (via, spans[-3:])
        assert [(y, x) for y, x in zip(ends, starts[1:]) if x != y + 1] == [(head, tail_start)], (
            via, spans)
    # A request that runs into the dropped middle: one byte shown, the rest
    # declared not stored, and the tail named a whole inline page wide.
    page = _get_page(f"ctx get {ref}#stdout --bytes {head}:{head + 70}", workspace_dir)
    assert f"selector: --bytes {head}:{head} of " in page
    assert f"note: bytes {head + 1}:{head + 70} were not stored" in page
    assert page.rstrip().endswith(
        f"next: ctx get {ref}#stdout --bytes {tail_start}:{min(total, tail_start + 16383)}")


def _capped_one_line(workspace_dir, head_tok: str, tail_tok: str):
    """A capture under a 4,096-byte cap of one line that holds ``head_tok``
    across the head's cut (its first 9 characters stored) and ``tail_tok``
    across the tail's (its first 10 not stored). Returns the manifest,
    total bytes and tail start."""
    from ctx.execution import run_capture

    (workspace_dir / "ctx.toml").write_text(
        "version = 1\n[store]\nmax_capture_bytes = 4096\n", encoding="utf-8")
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    before = "p" * 2038 + " " + head_tok + " " + "m" * 3000 + " "
    total = len(before) + 1 + 2057  # the tail's 2,048 bytes start 10 into tail_tok
    line = before + tail_tok + " " + "z" * (total - len(before) - len(tail_tok) - 2)
    path = workspace_dir / "out.txt"
    path.write_text(line + "\n", encoding="utf-8")
    script = f"import sys; sys.stdout.write(open({str(path)!r}).read())"
    capture = run_capture(ws, [sys.executable, "-c", script], store=store)
    m = capture.manifest
    block = m["streams"]["stdout"]["capture"]
    assert (block["headBytes"], block["tailStartByte"], block["totalBytes"]) == (
        2048, len(before) + 11, total), block
    return m, total, len(before) + 11, (ws, store, capture)


@pytest.mark.parametrize("head_secret", ["AKIA key at the head's cut", "ghp_ token at the head's cut"])
def test_a_capped_capture_blanks_a_secret_cut_at_either_edge(
        state_home, workspace_dir, head_secret):
    """A capture's head end and tail start are cuts with nothing stored past
    them, so a secret cut there lost the part its pattern needs (`AKIA` plus
    sixteen, `ghp_` plus twenty) and was shown raw: `--bytes 2000:2048`
    ended `AKIAFUPDSFT`, the tail started with a GitHub token's body, and
    the digest's first and last lines and `ctx search` showed the same.
    The run of token characters that touches either cut is blanked to `*`
    now, at the same width, in every reader: `ctx get --bytes` and
    `--lines` over the CLI and MCP (maxTokens 64 and 300), the digest and
    `ctx search`."""
    from _cli_harness import run_ctx_inproc

    from ctx.textutil import short_id

    akia, ghp = "AKIAQWERTYUIOPASDFGH", "ghp_" + "Zx9" * 12
    head_tok, tail_tok = (akia, ghp) if head_secret.startswith("AKIA") else (ghp, akia)
    m, total, tail_start, _ = _capped_one_line(workspace_dir, head_tok, tail_tok)
    fragments = (head_tok[:9], tail_tok[10:])
    ref = f"run:{short_id(m['id'])}#stdout"

    def clean(text: str, where) -> None:
        for frag in fragments:
            assert frag not in text, (where, frag)

    page = _get_page(f"ctx get {ref} --bytes 2030:2048", workspace_dir)
    assert "\n" + "p" * 9 + " " + "*" * 9 + "\n" in page, page
    page = _get_page(f"ctx get {ref} --bytes {tail_start}:{tail_start + 40}", workspace_dir)
    assert "\n" + "*" * (len(tail_tok) - 10) + " " + "z" * (40 - len(tail_tok) + 10) + "\n" in page
    for via in ({}, {"mcp": True, "tokens": 64}, {"mcp": True, "tokens": 300}):
        clean(_get_page(f"ctx get {ref}", workspace_dir, **via), via)
        for sel in ("2040:2048", f"{tail_start}:{tail_start + 30}", f"1:{total}"):
            seen: set[str] = set()
            nxt: str | None = sel
            while nxt and nxt not in seen and len(seen) < 400:
                seen.add(nxt)
                page = _get_page(f"ctx get {ref} --bytes {nxt}", workspace_dir, **via)
                clean(page, (via, nxt))
                more = re.findall(rf"^next: ctx get {re.escape(ref)} --bytes (\d+:\d+)$",
                                  page, re.MULTILINE)
                nxt = more[-1] if more else None
            assert nxt is None, (via, sel, "the chain did not end")
    out = workspace_dir / "out.txt"
    done = run_ctx_inproc(["run", "--", sys.executable, "-c",
                           f"import sys; sys.stdout.write(open({str(out)!r}).read())"],
                          cwd=workspace_dir)
    assert "first lines (stdout):" in done.stdout and "last lines (stdout):" in done.stdout
    clean(done.stdout, "digest")
    for pattern in fragments:
        done = run_ctx_inproc(["search", ref.split("#")[0], pattern[3:9]], cwd=workspace_dir)
        assert "matches: 0" in done.stdout, done.stdout
        clean(done.stdout, "search")


def test_a_capped_capture_tool_result_and_semantic_view_blank_the_cuts(
        state_home, workspace_dir):
    """Two more readers show a capped stream's stored bytes to a model: the
    SDK's inline tool result (under a small `[store] max_capture_bytes` a
    capped stream is small enough to inline) and the model view of a
    semantic map's `run:` source. Both blank the runs beside the cuts; the
    semantic source blob keeps the bytes as stored."""
    from ctx.semantic.evidence import _source
    from ctx.textutil import short_id
    from ctx.toolresult import render_command_result

    akia, ghp = "AKIAQWERTYUIOPASDFGH", "ghp_" + "Zx9" * 12
    m, _total, _ts, (ws, store, capture) = _capped_one_line(workspace_dir, akia, ghp)
    fragments = (akia[:9], ghp[10:])
    res = render_command_result(ws, store, capture)
    assert res.delivery == "inline", res.delivery
    for frag in fragments:
        assert frag not in res.stdout, frag
    assert "p " + "*" * 9 + "\n" in res.stdout
    raw, view, _red = _source(ws, store, f"run:{short_id(m['id'])}#stdout", 1 << 20)
    for frag in fragments:
        assert frag.encode() in raw and frag.encode() not in view, frag


def test_a_capped_capture_blanks_a_private_key_whose_begin_was_not_stored(
        state_home, workspace_dir):
    """A private-key block is redacted from its BEGIN line; when that line
    fell in a capture's dropped middle, the stored tail started inside the
    key and `ctx get` and `ctx search` showed its body lines. The tail is
    blanked up to the end of its first END PRIVATE KEY line when no BEGIN
    line comes before it.

    At MCP maxTokens 64 the page's note that those bytes are redacted
    (`note: bytes A:B redacted (*)`) leaves the line itself no room, so the
    blanked line is checked on the `--bytes` read of all of it that the page
    names; this test read the line on the page itself before that note."""
    from _cli_harness import run_ctx_inproc

    from ctx.execution import run_capture
    from ctx.textutil import short_id

    (workspace_dir / "ctx.toml").write_text(
        "version = 1\n[store]\nmax_capture_bytes = 4096\n", encoding="utf-8")
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    body = [f"MIIEbody{i:02d}" + "Q" * 56 for i in range(60)]
    lines = ([f"fill {i:04d}" for i in range(300)] + ["-----BEGIN RSA PRIVATE KEY-----"]
             + body + ["-----END RSA PRIVATE KEY-----"] + [f"done {i}" for i in range(5)])
    script = f"print({chr(10).join(lines)!r})"
    m = run_capture(ws, [sys.executable, "-c", script], store=store).manifest
    block = m["streams"]["stdout"]["capture"]
    assert block["tailFirstLine"] > 301 and block["tailStartsLine"], block
    ref = f"run:{short_id(m['id'])}#stdout"
    for via in ({}, {"mcp": True, "tokens": 64}, {"mcp": True, "tokens": 300}):
        page = _get_page(f"ctx get {ref} --lines {block['tailFirstLine']}:367", workspace_dir, **via)
        assert "MIIEbody" not in page and "END RSA" not in page, (via, page[:400])
        assert re.search(rf"^note: bytes {block['tailStartByte']}:\d+ redacted \(\*\)$",
                         page, re.MULTILINE), (via, page[:400])
        whole = re.search(r"^next: (ctx get \S+ --bytes \d+:\d+) \(all of L\d+\)", page, re.MULTILINE)
        if whole:  # the budget had no room for the line: read all of it
            page = _get_page(whole.group(1), workspace_dir, **via)
            assert re.search(r"^\*{20}", page, re.MULTILINE), (via, page[:400])
            assert "MIIEbody" not in page, (via, page[:400])
        else:
            assert re.search(r"^L\d+: \*{20}", page, re.MULTILINE), (via, page[:400])
        assert re.search(r"^L367: done 4$", _get_page(
            f"ctx get {ref} --lines 367:367", workspace_dir, **via), re.MULTILINE)
    done = run_ctx_inproc(["search", ref.split("#")[0], "MIIEbody"], cwd=workspace_dir)
    assert "matches: 0" in done.stdout, done.stdout


#: Secrets cut by a capped capture (`[store] max_capture_bytes` 4096: the
#: head is the first 2,048 bytes, the tail the last 2,048), by where the cut
#: falls: (head's stored end, its cut rest) or (tail's cut start, its stored
#: start), and the fragments no reader may show.
_CUT_SECRETS = {
    "bearer token at the tail's start": (
        "", "", "Authorization: ", "Bearer Zx9Qm2Lp7Rt4Vw8Yb3Nc6Hd1Fg5Jk0", ("Zx9Qm2", "Fg5Jk0")),
    "URL password, tail inside the scheme": (
        "", "", "po", "stgres://admin:Sup3rS3cretPassw0rd@db.example.com/app", ("Sup3rS3cret",)),
    "aws_secret_access_key at the tail's start": (
        "", "", "", "aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        ("wJalrXUtnFEMI", "EXAMPLEKEY")),
    "Slack webhook at the tail's start": (
        "", "", "", "https://hooks.slack.com/services/"
        + "T0ABCDEFG/B0HIJKLMN/" + "q1w2e3r4t5y6u7i8o9p0asdf",
        ("T0ABCDEFG", "q1w2e3r4t5")),
    "one-line JSON private key at the tail's start": (
        "", "", '{"private_key": "',
        "-----BEGIN PRIVATE KEY-----\\n" + "\\n".join(f"MIIEjsonbody{i:02d}" + "J" * 50 for i in range(10))
        + "\\n-----END PRIVATE KEY-----\\n\"}", ("MIIEjsonbody",)),
    "URL password after a $ at the tail's start": (
        "", "", "postgres://admin:", "$Sup3rS3cretPassw0rdTail@db.example.com/app", ("Sup3rS3cret",)),
    "bearer token with ~ at the head's end": (
        "Authorization: Bearer abcdefghij~klmnopqrst", "uvwxyz0123456789", "", "",
        ("abcdefghij", "klmnopqrst")),
    "URL password ending $ at the head's end": (
        "postgres://admin:Sup3rS3cretPassw0rd$", "Tail9@db.example.com/app", "", "", ("Sup3rS3cret",)),
}


def _capped_cut_at(workspace_dir, head_end: str, head_rest: str, tail_pre: str, tail_start: str):
    """A one-line capture under a 4,096-byte cap whose stored head ends with
    ``head_end`` (``head_rest`` follows it, not stored) and whose stored tail
    starts with ``tail_start`` (after ``tail_pre``, not stored), among
    words. Returns (ws, store, manifest, ref, tail start byte, total)."""
    from ctx.execution import run_capture
    from ctx.textutil import short_id

    (workspace_dir / "ctx.toml").write_text(
        "version = 1\n[store]\nmax_capture_bytes = 4096\n", encoding="utf-8")
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    head = ("word " * 500)[:2047 - len(head_end)] + " " + head_end
    middle = head_rest + " " + "m " * 2000 + tail_pre
    tail = tail_start + " " + ("z " * 2000)[:2047 - len(tail_start)]
    path = workspace_dir / "out.txt"
    path.write_text(head + middle + tail, encoding="utf-8")
    script = f"import sys; sys.stdout.write(open({str(path)!r}).read())"
    m = run_capture(ws, [sys.executable, "-c", script], store=store).manifest
    block = m["streams"]["stdout"]["capture"]
    total = len(head + middle + tail)
    assert (block["headBytes"], block["tailStartByte"], block["totalBytes"]) == (
        2048, total - 2047, total), block
    return ws, store, m, f"run:{short_id(m['id'])}#stdout", total - 2047, total


@pytest.mark.parametrize("shape", list(_CUT_SECRETS))
def test_a_capped_capture_never_shows_a_secret_its_cut_blanking_touches(
        state_home, workspace_dir, shape):
    """The run beside a cut was blanked BEFORE redaction looked at the page, so
    blanking took the words a pattern needs (`Bearer`, a URL's scheme,
    `aws_secret_access_key`, `https` of a Slack webhook, a private key's BEGIN)
    and showed the rest whole: a tail that started `Bearer <token>` read
    `****** <token>`, where an earlier version of this change redacted the
    token. Each blanked span now grows over every redaction match, judged on
    the bytes as stored, that crosses or touches it. A run is also cut at
    blanks, quotes and `<>` only, so a URL password or a bearer token that
    holds `$` or `~` is blanked whole at the head's end (`Bearer
    abcdefghij~***` showed 11 characters of the token;
    `postgres://admin:<password>$` showed it all). No reader shows a fragment:
    `ctx get` over the CLI and MCP (maxTokens 64 and 300), the digest, `ctx
    search` and `ctx compress`."""
    from _cli_harness import run_ctx_inproc

    head_end, head_rest, tail_pre, tail_start, fragments = _CUT_SECRETS[shape]
    _ws, _store, _m, ref, ts, _total = _capped_cut_at(
        workspace_dir, head_end, head_rest, tail_pre, tail_start)

    def clean(text: str, where) -> None:
        for frag in fragments:
            assert frag not in text, (where, frag, text[:600])

    edge = f"{ts}:{ts + 120}" if tail_start else "1990:2048"
    for via in ({}, {"mcp": True, "tokens": 64}, {"mcp": True, "tokens": 300}):
        nxt: str | None = edge
        for _ in range(12):  # the pages over the secret and past it
            if not nxt:
                break
            page = _get_page(f"ctx get {ref} --bytes {nxt}", workspace_dir, **via)
            clean(page, (via, nxt))
            more = re.findall(rf"^next: ctx get {re.escape(ref)} --bytes (\d+:\d+)$", page, re.MULTILINE)
            nxt = more[-1] if more else None
        clean(_get_page(f"ctx get {ref}", workspace_dir, **via), (via, "first page"))
    run = ref.split("#")[0]
    out = workspace_dir / "out.txt"
    done = run_ctx_inproc(["run", "--", sys.executable, "-c",
                           f"import sys; sys.stdout.write(open({str(out)!r}).read())"],
                          cwd=workspace_dir)
    clean(done.stdout, "digest")
    for frag in fragments:
        done = run_ctx_inproc(["search", run, frag[2:8]], cwd=workspace_dir)
        clean(done.stdout, "search")
    done = run_ctx_inproc(["compress", "--query", fragments[0][:4], "--budget-bytes", "8000", ref],
                          cwd=workspace_dir)
    clean(done.stdout, "compress")
    handle = re.search(r'"retrieve": "ctx get (blob:[0-9a-f]+) --lines A:B"', done.stdout)
    assert handle, done.stdout[-400:]
    done = run_ctx_inproc(["get", handle.group(1), "--lines", "1:2"], cwd=workspace_dir)
    assert done.returncode == 0, done.stderr
    clean(done.stdout, "compress retrieve")


def test_ctx_compress_blanks_a_capped_capture_cut_and_its_retrieve_read(
        state_home, workspace_dir):
    """`ctx compress` read a run stream's blob as stored, and the `retrieve:
    ctx get blob:<sha> --lines A:B` it handed out read that blob, with no
    capture map to blank the bytes beside its cuts: a GitHub token's body at
    the tail's start and an AKIA key's first eleven characters at the head's
    end were shown by both. Its source text is the stream with those bytes
    blanked, so its text and the blob it stores hold neither."""
    from _cli_harness import run_ctx_inproc

    akia, ghp = "AKIAQWERTYUIOPASDFGH", "ghp_" + "Zx9" * 12
    m, _total, _ts, _ = _capped_one_line(workspace_dir, akia, ghp)
    from ctx.textutil import short_id

    ref = f"run:{short_id(m['id'])}#stdout"
    fragments = (akia[:9], ghp[10:])
    for query in ("AKIA ghp", "Zx9"):
        done = run_ctx_inproc(["compress", "--query", query, "--budget-bytes", "8000", ref],
                              cwd=workspace_dir)
        for frag in fragments:
            assert frag not in done.stdout, (query, frag)
        handle = re.search(r'"retrieve": "ctx get (blob:[0-9a-f]+) --lines A:B"', done.stdout)
        assert handle, done.stdout[-400:]
        got = run_ctx_inproc(["get", handle.group(1), "--lines", "1:2"], cwd=workspace_dir)
        assert got.returncode == 0 and "L1: " in got.stdout, got.stdout
        for frag in fragments:
            assert frag not in got.stdout, (query, frag, got.stdout[-300:])


def test_a_capped_capture_says_which_bytes_beside_its_cuts_are_blanked(
        state_home, workspace_dir):
    """The bytes beside a cut were blanked with nothing on the page to say
    so: `ctx get --bytes 1:200` of a one-line capture printed 200 `*` under
    its selector, `ctx search` reported `matches: 0` over bytes it had
    blanked, and the digest showed them the same way. A `ctx get` page that
    shows blanked bytes says which (`note: bytes A:B redacted (*)`, in the
    original stream's offsets), a page that shows none says nothing, `ctx
    search` names them and counts the matches there it did not show, and
    the digest names them under the stream's capture lines."""
    from _cli_harness import run_ctx_inproc

    tok = "Zx9Qm2Lp7Rt4Vw8Yb3Nc6Hd1Fg5Jk0"
    _ws, _store, _m, ref, ts, _total = _capped_cut_at(
        workspace_dir, "AKIAQWERTYUIOP", "ASDFGH", "Authorization: ", f"Bearer {tok}")
    head_span, tail_span = "2035:2048", f"{ts}:{ts + len(tok) + 6}"
    for via in ({}, {"mcp": True, "tokens": 64}, {"mcp": True, "tokens": 300}):
        page = _get_page(f"ctx get {ref} --bytes 2030:2048", workspace_dir, **via)
        assert f"note: bytes {head_span} redacted (*)\n" in page, (via, page)
        page = _get_page(f"ctx get {ref} --bytes {ts}:{ts + 50}", workspace_dir, **via)
        assert f"note: bytes {tail_span} redacted (*)\n" in page, (via, page)
        page = _get_page(f"ctx get {ref} --bytes {ts + 60}:{ts + 90}", workspace_dir, **via)
        assert "redacted (*)" not in page, (via, page)
        page = _get_page(f"ctx get {ref} --bytes 100:140", workspace_dir, **via)
        assert "redacted (*)" not in page, (via, page)
    page = _get_page(f"ctx get {ref}", workspace_dir)  # the head's part of L1
    assert f"note: bytes {head_span} redacted (*)\n" in page, page
    page = _get_page(f"ctx get {ref} --bytes 2030:{ts + 50}", workspace_dir)
    assert f"note: bytes {head_span} redacted (*)\n" in page, page
    run = ref.split("#")[0]
    done = run_ctx_inproc(["search", run, "Zx9Q|AKIA"], cwd=workspace_dir)
    assert "matches: 0" in done.stdout, done.stdout
    assert (f"blanked: {ref} bytes {head_span} and {tail_span} beside the capture's cuts are "
            "blanked (*) by redaction and searched as blanked; 2 matches there not shown"
            in done.stdout), done.stdout
    done = run_ctx_inproc(["search", run, "word"], cwd=workspace_dir)
    assert "searched as blanked\n" in done.stdout, done.stdout
    out = workspace_dir / "out.txt"
    done = run_ctx_inproc(["run", "--", sys.executable, "-c",
                           f"import sys; sys.stdout.write(open({str(out)!r}).read())"],
                          cwd=workspace_dir)
    assert (f"  blanked (*) by redaction: bytes {head_span} and {tail_span} beside the cuts\n"
            in done.stdout), done.stdout



def test_a_capped_bytes_page_too_small_for_its_blanked_note_goes_without_it(
        state_home, workspace_dir):
    """The `redacted (*)` note took the room of the one byte a `--bytes` page
    shows at the smallest budgets: on a one-run line capped at 4,096 bytes,
    MCP maxTokens 64-70 answered "the result budget cannot hold this
    answer's header and one byte" for the head's last byte and for the
    tail's first page of a read across the dropped middle, pages the same
    budgets served before the note. Such a page goes without the note now,
    as it was before, and the head's last names the tail's whole window; a
    budget that holds the note still carries it. A page that does not fit
    even so names what it needs without the note."""
    from ctx.execution import run_capture
    from ctx.retrieval import RetrievalError
    from ctx.textutil import short_id

    (workspace_dir / "ctx.toml").write_text(
        "version = 1\n[store]\nmax_capture_bytes = 4096\n", encoding="utf-8")
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    m = run_capture(ws, [sys.executable, "-c", "print('x' * 20479)"], store=store).manifest
    block = m["streams"]["stdout"]["capture"]
    head, ts, total = block["headBytes"], block["tailStartByte"], block["totalBytes"]
    assert (head, ts, total) == (2048, 18433, 20480), block
    ref = f"run:{short_id(m['id'])}#stdout"
    for tokens in (64, 65, 66, 70):
        page = _get_page(f"ctx get {ref} --bytes {head}:{head + 70}", workspace_dir,
                         mcp=True, tokens=tokens)
        assert page.endswith(f"\n*\nnext: ctx get {ref} --bytes {ts}:{total}"), (tokens, page)
    for tokens in (65, 66, 70, 100, 300):
        page = _get_page(f"ctx get {ref} --bytes {head + 1}:{ts + 10}", workspace_dir,
                         mcp=True, tokens=tokens)
        assert f"note: bytes {head + 1}:{ts - 1} were not stored; showing from byte {ts}\n" in page
        shown = re.search(r"^selector: --bytes (\d+):(\d+) of ", page, re.MULTILINE)
        assert shown and int(shown.group(1)) == ts, (tokens, page)
        body = page.split("\n")[-2]
        assert body == "*" * (int(shown.group(2)) - ts + 1), (tokens, page)
        noted = f"note: bytes {ts}:{total - 1} redacted (*)\n" in page
        assert noted == (tokens >= 100), (tokens, page)
    # At 64 tokens not even that page fits, and the error names what it needs
    # without the note: the smallest budget past it serves the page.
    with pytest.raises(RetrievalError) as failed:
        _get_page(f"ctx get {ref} --bytes {head + 1}:{ts + 10}", workspace_dir, mcp=True, tokens=64)
    need = int(re.search(r"\((\d+) bytes before any\)", str(failed.value)).group(1))
    assert need + 1 > 64 * 4 and need + 1 <= 65 * 4, str(failed.value)

def test_get_bytes_names_a_head_window_that_stops_at_the_heads_end(
        state_home, workspace_dir):
    """`--bytes` named the window after a narrowed head page as far as the
    request asked, past the head's end, so at MCP maxTokens 300 `--bytes
    1:8144` named `945:8144`, then `1889:8144`, and each head page said
    `bytes 2041:8143 were not stored`. A window named in the head stops at
    its last stored byte, and the note is on the page that reaches it."""
    from ctx.execution import run_capture
    from ctx.textutil import short_id

    (workspace_dir / "ctx.toml").write_text(
        "version = 1\n[store]\nmax_capture_bytes = 4096\n", encoding="utf-8")
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    script = "print('\\n'.join(f'line {i:05d} value' for i in range(1, 600)))"
    m = run_capture(ws, [sys.executable, "-c", script], store=store).manifest
    block = m["streams"]["stdout"]["capture"]
    head, tail_start, total = block["headBytes"], block["tailStartByte"], block["totalBytes"]
    ref = f"run:{short_id(m['id'])}#stdout"
    for via in ({"mcp": True, "tokens": 300}, {"mcp": True, "tokens": 64}):
        sel: str | None = f"1:{tail_start + 100}"
        noted = []
        while sel:
            page = _get_page(f"ctx get {ref} --bytes {sel}", workspace_dir, **via)
            shown = re.search(r"^selector: --bytes (\d+):(\d+) of ", page, re.MULTILINE)
            assert shown, page
            if "were not stored" in page:
                noted.append(int(shown.group(2)))
            nxt = re.findall(rf"^next: ctx get {re.escape(ref)} --bytes (\d+):(\d+)$", page, re.MULTILINE)
            if not nxt or int(nxt[-1][0]) > head:
                break
            assert int(nxt[-1][1]) <= head, (via, sel, nxt)
            sel = f"{nxt[-1][0]}:{nxt[-1][1]}"
        assert noted in ([], [head]), (via, noted)
    assert total > tail_start


def test_get_bytes_into_a_capped_tail_names_the_tail_as_wide_as_the_page(
        state_home, workspace_dir):
    """A `--bytes` request that ran a few bytes into a capped capture's tail
    kept its own end as the tail's window: `--bytes 1:<tail start>` showed
    the head and named `--bytes <tail start>:<tail start>`, and every page
    after it was one byte (2,040 pages for the tail); `2035:8149` read the
    tail six bytes a page. The tail window reaches as far as the request
    asked and is a whole inline page (`[budgets] max_inline_bytes`) at
    least: with a one-byte dropped middle, the width of the bytes the page
    covered named a two-byte window (`2048:2080` named `2050:2051`), and the
    request's end alone named `2050:2088`, which this test asserted before
    the inline floor."""
    from ctx.execution import run_capture
    from ctx.textutil import short_id

    (workspace_dir / "ctx.toml").write_text(
        "version = 1\n[store]\nmax_capture_bytes = 4096\n", encoding="utf-8")
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    script = "print('\\n'.join(f'line {i:05d} value' for i in range(1, 600)))"
    m = run_capture(ws, [sys.executable, "-c", script], store=store).manifest
    block = m["streams"]["stdout"]["capture"]
    head, tail_start, total = block["headBytes"], block["tailStartByte"], block["totalBytes"]
    assert block["capped"] and head + 100 < tail_start, block
    ref = f"ctx get run:{short_id(m['id'])}#stdout"
    for sel in (f"1:{tail_start}", f"{head - 5}:{tail_start + 5}"):
        for via in ({}, {"mcp": True, "tokens": 300}):
            spans: list[tuple[int, int]] = []
            pages = _chain_pages(f"{ref} --bytes {sel}", workspace_dir, spans, **via)
            assert max(y for _, y in spans) == total, (sel, via, spans[-3:])
            assert pages <= 12, (sel, via, pages, spans[:4])
    # One line just over the cap: one byte is dropped, between the head and
    # the tail. A request from the head's last byte 40 bytes on names the
    # whole stored tail, which the page after it shows.
    script = "print('y' * 4096)"
    m = run_capture(ws, [sys.executable, "-c", script], store=store).manifest
    block = m["streams"]["stdout"]["capture"]
    head, tail_start, total = block["headBytes"], block["tailStartByte"], block["totalBytes"]
    assert block["capped"] and tail_start == head + 2, block
    ref = f"ctx get run:{short_id(m['id'])}#stdout"
    spans = []
    pages = _chain_pages(f"{ref} --bytes {head}:{head + 40}", workspace_dir, spans)
    assert spans[:2] == [(head, head), (tail_start, total)], spans[:3]
    assert max(y for _, y in spans) == total and pages <= 60, (pages, spans[-3:])



def test_get_bytes_across_a_capped_capture_keeps_the_page_width_after_its_note(
        state_home, workspace_dir):
    """A `--bytes` read across a capped capture's dropped middle carries the
    note that declares it on its first page, so a small budget narrowed
    that page, and every page after it was named as narrow, though none of
    them carried the note: `--bytes 1:<total>` at MCP maxTokens 64 took 114
    pages for 4,096 stored bytes, and the `--bytes` read of all of a line
    the capture cut took 134. The window after a narrowed page is as wide as
    the page was asked, a window named inside the head stops at its last
    stored byte, and the tail's window after the head is a whole inline
    page at least, so the chain goes as many bytes a page as the budget
    holds.

    The one-line shape is words now, not one 20,479-byte run of `x`: every
    stored byte of such a run lies beside a cut and is blanked, so every
    page carries the note that says so and holds less (`one run` below, 140
    pages); words keep the blanked runs to the few bytes at each cut, which
    is what this test measures."""
    from ctx.execution import run_capture
    from ctx.textutil import short_id

    (workspace_dir / "ctx.toml").write_text(
        "version = 1\n[store]\nmax_capture_bytes = 4096\n", encoding="utf-8")
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    scripts = {
        "lines": "print('\\n'.join(f'line {i:05d} value' for i in range(1, 600)))",
        "one line": "print(' '.join(['x' * 9] * 2048))",
        "one run": "print('x' * 20479)",
    }
    for shape, script in scripts.items():
        m = run_capture(ws, [sys.executable, "-c", script], store=store).manifest
        block = m["streams"]["stdout"]["capture"]
        head, tail_start, total = block["headBytes"], block["tailStartByte"], block["totalBytes"]
        assert block["capped"] and head + 100 < tail_start, block
        ref = f"ctx get run:{short_id(m['id'])}#stdout"
        stored = head + total - tail_start + 1
        spans: list[tuple[int, int]] = []
        pages = _chain_pages(f"{ref} --bytes 1:{total}", workspace_dir, spans,
                             mcp=True, tokens=64)
        assert spans[0][0] == 1 and spans[-1][1] == total, (shape, spans[-3:])
        ends, starts = [y for _, y in spans], [x for x, _ in spans]
        assert [(y, x) for y, x in zip(ends, starts[1:]) if x != y + 1] == [
            (head, tail_start)], (shape, spans)
        if shape == "one run":
            # Each page carries `note: bytes 1:2048 redacted (*)` (or the
            # tail's), about 30 of the 64 bytes a page holds.
            assert pages <= stored // 25, (shape, pages, spans[:4])
            continue
        # The first page carries the note; the pages after it do not, and
        # each shows about as much as the budget holds (64 bytes here).
        assert pages <= stored // 50, (shape, pages, spans[:4])

def test_bounded_cuts_at_a_character_boundary():
    """`bounded` cut at the budget's byte, inside a multibyte character when
    one straddled it, and decode_exact kept the character's first bytes as
    lone surrogates: a strict encode (telemetry, a JSON writer) raised
    UnicodeEncodeError, which `ctx refs` reported as a failure. The cut moves
    back to the character's start now, at every offset; bytes that are not
    UTF-8 at all (a `--bytes` answer's) are cut where they were."""
    from ctx.textutil import bounded, decode_exact

    for lead in range(4):
        text = "x" * lead + "…é€😀" * 300
        for tokens in range(1, 160):
            out = bounded(text, tokens)
            out.encode("utf-8")
            assert not any(0xD800 <= ord(c) <= 0xDFFF for c in out), (lead, tokens)
            assert text.startswith(out.split("\n", 1)[0]), (lead, tokens)
    raw = decode_exact(b"\xff\xfe" * 600)
    assert bounded(raw, 10).startswith(raw[:40])


def test_bounded_keeps_a_line_the_cut_ends_exactly_at():
    """A cut that fell just before a newline was trimmed back to the newline
    before it, when that one lay in the cut's second half: the last line
    that fit was dropped, a refs answer's redaction line among them when the
    budget ended exactly at it. It is kept now."""
    from ctx.textutil import bounded

    text = "a" * 15 + "\n" + "b" * 4 + "\n" + "c" * 50
    for tokens in (5, 6):  # the cut at the b line's end, then inside the c line
        out = bounded(text, tokens).split("\n")
        assert out[:2] == ["a" * 15, "b" * 4] and out[2].startswith("[ctx:truncated "), out


def test_refs_and_q_cut_answers_stay_valid_utf8(state_home, workspace_dir, monkeypatch):
    """Across the budgets where the cut label's `…` used to fall at the cut
    (maxTokens 135 on twenty NUL files at 300-character paths), `ctx refs`
    raised UnicodeEncodeError and `q` returned a lone surrogate. Every
    answer in that range is valid UTF-8 now, and holds the engine's site."""
    from ctx.mcp import _dispatch

    ws = make_ws(workspace_dir)
    make_store(ws)
    _seed_charge(workspace_dir, _deep_nul_files(20, 300))
    _fake_semantic_rung(monkeypatch, [_CHARGE_DEF])
    missing = []
    for op, options in (("refs", {"symbol": "charge"}), ("q", {"pipeline": "refs charge"})):
        for tokens in range(124, 196):
            out = _dispatch({"op": op, "workspace": str(workspace_dir), "options": options,
                             "maxTokens": tokens})
            out.encode("utf-8")
            if "repo:billing/gateway.py:L2:" not in out:
                missing.append((op, tokens))
    assert not missing, missing


def test_refs_capped_scan_qualifies_the_bare_name_search(state_home, workspace_dir, monkeypatch):
    """Under a capped scan the label still named `ctx search repo:
    '\\bcharge\\b' lang:python` for the bare-name uses, without saying that
    the search reads the same first files the pass did (on a 5,007-file
    tree it found none of the rest). The clause says so now; `--path`,
    which the cap note names, scopes it, and an uncapped subtree drops it."""
    from _cli_harness import run_ctx_inproc

    from ctx import codeverbs

    monkeypatch.setattr(codeverbs, "_MEMBER_SCAN_MAX_FILES", 2)
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    _seed_charge(workspace_dir, {"zzz/late.py": "def late(gw):\n    return gw.charge(9)\n"})
    _fake_semantic_rung(monkeypatch, [_CHARGE_DEF])

    sites, label = codeverbs.resolve_refs(store, ws, "charge")
    assert sites == [_CHARGE_DEF, _CHARGE_USE]
    assert label == (
        "lsp (fake-ls) · 1 .charge member access not returned by the engine added via ast "
        "(receiver type unchecked; bare-name uses not searched: ctx search repo: "
        "'\\bcharge\\b' lang:python, which shares this pass's file cap) · member-access "
        "pass read 2 of 3 python files (the first in path order; ctx refs charge --path "
        "<subtree> scans a subtree alone)"
    )
    assert codeverbs.resolve_refs(store, ws, "charge", path="zzz") == (
        [_CHARGE_DEF, ("zzz/late.py", 2, "    return gw.charge(9)")],
        (
            "lsp (fake-ls) · 1 .charge member access not returned by the engine added via "
            "ast (receiver type unchecked; bare-name uses not searched: ctx search repo:zzz "
            "'\\bcharge\\b' lang:python)"
        ),
    )
    # The scoped search that label names reads the file past the cap.
    done = run_ctx_inproc(
        ["search", "repo:zzz", "\\bcharge\\b", "lang:python"], cwd=workspace_dir
    )
    assert done.returncode == 0, done.stderr
    assert "  L2:     return gw.charge(9)" in done.stdout.splitlines()


def test_search_declares_the_files_its_capped_walk_did_not_read(
    state_home, workspace_dir, monkeypatch
):
    """`ctx search repo: '\\.charge\\b' lang:python`, the search the refs
    notes name, reads the first 5,000 Python files in path order with the
    Python scan and stops there. On a 5,003-file tree it printed `scanned:
    5,003 targets` and `matches: 0`, with no word of the cap, and the
    accesses in the three files past it were never read. It says how many
    it read of how many now, counts the files it did not read, names the
    subtrees they are in, and gives the same search of the first one,
    which, run with the subtree in its place, reads each of them. (The
    text index and ripgrep have no file cap; this is the Python scan.)"""
    import shlex

    from _cli_harness import run_ctx_inproc

    monkeypatch.setenv("CTX_SEARCH_ENGINE", "python")
    make_ws(workspace_dir)
    (workspace_dir / "aaa").mkdir()
    for i in range(5000):
        (workspace_dir / "aaa" / f"f{i:04}.py").write_text(f"X{i} = {i}\n", encoding="utf-8")
    _seed_charge(workspace_dir, {"zzz/late.py": "def late(gw):\n    return gw.charge(9)\n"})

    def search(argv, cwd=workspace_dir):
        done = run_ctx_inproc(argv, cwd=cwd)
        assert done.returncode == 0, done.stderr
        return done.stdout.splitlines()

    out = search(["search", "repo:", "\\.charge\\b", "lang:python"])
    assert "  scanned: 5,000 of 5,003 targets · 5,000 lines" in out, out
    named = ("ctx search repo:billing '\\.charge\\b' lang:python")
    assert (
        "  capped: the walk reads the first 5,000 files in path order; 3 files were not "
        f"searched, in billing and zzz ({named} searches billing under a cap of its own, "
        "and repo:zzz in its place each of the others)"
    ) in out, out
    assert "  matches: 0 · shown: 0" in out
    found = search(shlex.split(named)[1:], cwd=workspace_dir / "aaa")
    assert "  L2:     return gw.charge(1)" in found, found
    assert "  scanned: 2 targets · 5 lines" in found  # complete, no cap note
    found = search(shlex.split(named.replace("repo:billing", "repo:zzz"))[1:])
    assert "  L2:     return gw.charge(9)" in found, found

    # A subtree still over the cap names the subtrees below it, the first
    # three and then how many more; flags and a dash-leading filter ride
    # along, after `--`.
    for i in range(5000, 5005):
        (workspace_dir / "aaa" / f"f{i:04}.py").write_text(f"x.charge({i})\n", encoding="utf-8")
    out = search(["search", "--fixed", "--glob", "aaa/*", "--", "repo:aaa", ".charge",
                  "-file:billing"])
    assert "  scanned: 5,000 of 5,005 targets · 5,000 lines" in out, out
    named = "ctx search --fixed --glob 'aaa/*' -- repo:aaa/f5000.py .charge -file:billing"
    assert (
        "  capped: the walk reads the first 5,000 files in path order; 5 files were not "
        "searched, in aaa/f5000.py, aaa/f5001.py, aaa/f5002.py and 2 more after "
        f"aaa/f5002.py in path order ({named} searches aaa/f5000.py under a cap of its "
        "own, and repo:<subtree> in its place each of the others)"
    ) in out, out
    assert "  L1: x.charge(5000)" in search(shlex.split(named)[1:])
    # Under the cap the coverage line is what it was.
    out = search(["search", "repo:zzz", "\\.charge\\b", "lang:python"])
    assert "  scanned: 1 targets · 2 lines" in out
    assert not any(ln.startswith("  capped:") for ln in out)


def test_search_capped_note_keeps_context_and_max_matches(state_home, workspace_dir, monkeypatch):
    """The capped line's search kept `--fixed`, `--all` and `--glob` and
    dropped `--context` and `--max-matches`: asked with `--context 2
    --max-matches 500`, it named a search that printed no context line and
    stopped at the default number of matches. It keeps both now; the MCP
    `search` op names them the same way."""
    import shlex

    from _cli_harness import run_ctx_inproc

    from ctx.mcp import _dispatch

    monkeypatch.setenv("CTX_SEARCH_ENGINE", "python")
    make_ws(workspace_dir)
    (workspace_dir / "aaa").mkdir()
    for i in range(5000):
        (workspace_dir / "aaa" / f"f{i:04}.py").write_text(f"X{i} = {i}\n", encoding="utf-8")
    _seed_charge(workspace_dir, {"zzz/late.py": "def late(gw):\n    return gw.charge(9)\n"})

    def search(argv):
        done = run_ctx_inproc(argv, cwd=workspace_dir)
        assert done.returncode == 0, done.stderr
        return done.stdout.splitlines()

    out = search(["search", "--context", "1", "--max-matches", "500", "repo:", "\\.charge\\b",
                  "lang:python"])
    named = "ctx search --context 1 --max-matches 500 repo:billing '\\.charge\\b' lang:python"
    assert f"files were not searched, in billing and zzz ({named} searches billing " in "\n".join(
        out), out
    found = search(shlex.split(named)[1:])
    # The hit, marked, with the line of context above it.
    assert found[2:5] == ["billing/use.py:", "  L1: def settle(gw):",
                          " >L2:     return gw.charge(1)"], found
    mcp = _dispatch({"op": "search", "workspace": str(workspace_dir), "ref": "repo:",
                     "patterns": ["\\.charge\\b", "lang:python"],
                     "options": {"context": 1, "maxMatches": 500}})
    assert f"({named} searches billing " in mcp, mcp
    # Without them the line is as it was.
    out = search(["search", "repo:", "\\.charge\\b", "lang:python"])
    assert "(ctx search repo:billing '\\.charge\\b' lang:python searches billing " in "\n".join(
        out), out


def test_search_capped_note_keeps_the_workspace_alias(
    state_home, workspace_dir, tmp_path, monkeypatch
):
    """A search through a workspace alias (`ctx search ws:big/repo: …`) whose
    walk stopped at its cap named `ctx search repo:billing …` and
    `repo:zzz`, without the alias; run from the aliasing workspace, as
    named, it failed with `no such path in workspace: billing`. Every
    reference the line names keeps the searched one's `ws:big/` now, and
    the named searches find the accesses from there."""
    import shlex

    from _cli_harness import run_ctx_inproc

    monkeypatch.setenv("CTX_SEARCH_ENGINE", "python")
    make_ws(workspace_dir)
    (workspace_dir / "aaa").mkdir()
    for i in range(5000):
        (workspace_dir / "aaa" / f"f{i:04}.py").write_text(f"X{i} = {i}\n", encoding="utf-8")
    _seed_charge(workspace_dir, {"zzz/late.py": "def late(gw):\n    return gw.charge(9)\n"})
    front = tmp_path / "front"
    front.mkdir()
    (front / "ctx.toml").write_text(
        f'version = 1\n\n[aliases]\nbig = "../{workspace_dir.name}"\n', encoding="utf-8"
    )

    def search(argv):
        done = run_ctx_inproc(argv, cwd=front)
        assert done.returncode == 0, done.stderr
        return done.stdout.splitlines()

    out = search(["search", "ws:big/repo:", "\\.charge\\b", "lang:python"])
    named = "ctx search ws:big/repo:billing '\\.charge\\b' lang:python"
    assert (
        "  capped: the walk reads the first 5,000 files in path order; 3 files were not "
        f"searched, in billing and zzz ({named} searches billing under a cap of its own, "
        "and ws:big/repo:zzz in its place each of the others)"
    ) in out, out
    assert "  L2:     return gw.charge(1)" in search(shlex.split(named)[1:])
    zzz = named.replace("repo:billing", "repo:zzz")
    assert "  L2:     return gw.charge(9)" in search(shlex.split(zzz)[1:])
    # Past three subtrees the others are counted, under the same prefix.
    for d in ("yyy", "yyz"):
        (workspace_dir / d).mkdir()
        (workspace_dir / d / "m.py").write_text("Y = 1\n", encoding="utf-8")
    out = search(["search", "ws:big/repo:", "\\.charge\\b", "lang:python"])
    assert (
        "  capped: the walk reads the first 5,000 files in path order; 5 files were not "
        "searched, in billing, yyy, yyz and 1 more after yyz in path order "
        f"({named} searches billing under a cap of its own, and ws:big/repo:<subtree> in "
        "its place each of the others)"
    ) in out, out


def test_cmd_refs_path_counts_the_header_inside_the_path(state_home, workspace_dir, monkeypatch):
    """The label was computed before `--path` narrowed the sites: the header
    said 31 `.charge` accesses were added over a coverage line counting 1,
    and the `next:` remedy (`--path <subtree>`) could never shrink it. Every
    count in the header is now the subtree's, the skipped files too."""
    from ctx import codeverbs
    from ctx.mcp import _dispatch

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    extra = {f"other/m{i}.py": "def f(gw):\n    return gw.charge(1)\n" for i in range(30)}
    extra["other/broken.py"] = "def g(gw):\n    return gw.charge(1)\nif (\n"
    extra["billing/bad.py"] = "def h(gw):\n    return gw.charge(2)\nif (\n"
    _seed_charge(workspace_dir, extra)
    _fake_semantic_rung(monkeypatch, [_CHARGE_DEF])
    # The searches it names are the subtree's too (they share the pass's
    # file cap, so a repo-wide one can miss a subtree the pass reads).
    bare = "ctx search repo:billing '\\bcharge\\b' lang:python"
    member = "ctx search repo:billing '\\.charge\\b' lang:python"

    scoped = codeverbs.cmd_refs(store, ws, "charge", "billing").splitlines()
    assert scoped[0] == (
        "[ctx refs charge · path billing · engine lsp (fake-ls) · 1 .charge member access "
        "not returned by the engine added via ast (receiver type unchecked; bare-name uses "
        f"not searched: {bare})]"
    )
    # The skipped file's note is the subtree's too, printed after the answer.
    assert scoped[-1] == (
        "note: member-access pass skipped 1 python file naming charge "
        f"that did not parse (billing/bad.py; {member} finds the accesses as text)"
    )
    assert "  sites: 2 · shown: 2 · via ast (receiver unchecked): 1" in scoped
    mcp = _dispatch({"op": "refs", "workspace": str(workspace_dir),
                     "options": {"symbol": "charge", "path": "billing"}})
    assert mcp.splitlines()[0] == scoped[0]
    # A subtree holding no candidate keeps the engine's plain label.
    (workspace_dir / "billing" / "bad.py").unlink()
    (workspace_dir / "billing" / "use.py").unlink()
    assert codeverbs.cmd_refs(store, ws, "charge", "billing/gateway.py").splitlines()[0] == (
        "[ctx refs charge · path billing/gateway.py · engine lsp (fake-ls)]"
    )
    # Unscoped, the header counts the whole tree, as before.
    whole = codeverbs.cmd_refs(store, ws, "charge", None).splitlines()
    assert " · 30 .charge member accesses not returned" in whole[0]
    assert "skipped 1 python file naming charge that did not parse (other/broken.py;" in whole[-1]


def test_refs_path_scans_the_subtree_past_the_member_pass_cap(
    state_home, workspace_dir, monkeypatch
):
    """The pass walked the whole tree under its 5,000-file cap and `--path`
    only filtered what it found: a subtree past the first 5,000 Python files
    was never read (`refs charge --path zzz`: `sites: 0`), `--path billing`
    said `read 4 of 8 python files` though every billing file was read, and
    the cap note's remedy, `ctx search repo: … lang:python for the rest`,
    shares the cap and listed none of the rest. `--path` narrows the walk
    now, its counts are the subtree's, and the cap note names it; the
    command the note names finds the access the capped scan missed."""
    import shlex

    from _cli_harness import run_ctx_inproc

    from ctx import codeverbs

    monkeypatch.setattr(codeverbs, "_MEMBER_SCAN_MAX_FILES", 4)
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    late = ("zzz/late.py", 2, "    return gw.charge(9)")
    _seed_charge(workspace_dir, {
        **{f"aaa/f{i}.py": f"x = {i}\n" for i in range(5)},
        "zzz/late.py": "def late(gw):\n    return gw.charge(9)\n",
    })
    _fake_semantic_rung(monkeypatch, [_CHARGE_DEF])

    sites, label = codeverbs.resolve_refs(store, ws, "charge")
    assert sites == [_CHARGE_DEF]  # the first 4 of 8 are aaa/f0..f3
    note = label.split(" · member-access pass read 4 of 8 python files (", 1)[1]
    assert note == "the first in path order; ctx refs charge --path <subtree> scans a subtree alone)"
    assert "ctx search" not in note

    def header(path):
        return codeverbs.cmd_refs(store, ws, "charge", path).splitlines()

    zzz = header("zzz")
    assert zzz[0] == (
        "[ctx refs charge · path zzz · engine lsp (fake-ls) · 1 .charge member access not "
        "returned by the engine added via ast (receiver type unchecked; bare-name uses not "
        "searched: ctx search repo:zzz '\\bcharge\\b' lang:python)]"
    )
    assert "repo:zzz/late.py:L2:     return gw.charge(9) · via ast" in zzz
    # Every billing file is read: no cap note, and the subtree's own access.
    assert codeverbs.resolve_refs(store, ws, "charge", path="billing") == (
        [_CHARGE_DEF, _CHARGE_USE],
        (
            "lsp (fake-ls) · 1 .charge member access not returned by the engine added via ast "
            "(receiver type unchecked; bare-name uses not searched: "
            "ctx search repo:billing '\\bcharge\\b' lang:python)"
        ),
    )
    # A subtree over the cap counts its own files, not the tree's.
    assert header("aaa")[0] == (
        "[ctx refs charge · path aaa · engine lsp (fake-ls) · member-access pass read 4 of 5 "
        "python files (the first in path order; ctx refs charge --path <subtree> scans a "
        "subtree alone)]"
    )
    # The remedy the note names, run as a reader runs it.
    done = run_ctx_inproc(["refs", "charge", "--path", "zzz"], cwd=workspace_dir)
    assert done.returncode == 0, done.stderr
    assert "repo:zzz/late.py:L2:     return gw.charge(9) · via ast" in done.stdout
    search = run_ctx_inproc(
        shlex.split("ctx search repo:zzz '\\.charge\\b' lang:python")[1:], cwd=workspace_dir
    )
    assert search.returncode == 0, search.stderr
    assert "  L2:     return gw.charge(9)" in search.stdout.splitlines()

    # Whether the pass runs is still the whole tree's question: an empty
    # engine answer with the definition outside the subtree still gets the
    # subtree's accesses (the definition is found by a repo-wide scan).
    monkeypatch.setattr(codeverbs, "_MEMBER_SCAN_MAX_FILES", 5000)
    _fake_semantic_rung(monkeypatch, [])
    sites, label = codeverbs.resolve_refs(store, ws, "charge", path="zzz")
    assert sites == [late]
    assert label.startswith("lsp (fake-ls) · 1 .charge member access not returned")
    # A path that names nothing in the workspace scans nothing, as before.
    _fake_semantic_rung(monkeypatch, [_CHARGE_DEF])
    assert header("nope")[0] == "[ctx refs charge · path nope · engine lsp (fake-ls)]"
