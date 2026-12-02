"""Acceptance: `ctx py` reaches the generated MCP SDKs.

Under `python3 -I` (no PYTHONPATH, no user site) `from ctx_sdk import <server>`
works once `ctx skill sdk-build` produced a package; the recorded script blob
is still the caller's original bytes, traceback line numbers are the script's
own, and the manifest's eval section names the sdk path. Without a package
the plain `python3 -I -` path is untouched. Hermetic: fake stdio MCP server.
"""

from __future__ import annotations

import subprocess

import pytest
from test_mcp_sdk import make_ws


@pytest.fixture()
def sdk_ws(tmp_path, monkeypatch):
    monkeypatch.setenv("CTX_STATE_HOME", str(tmp_path / "state"))
    from ctx import mcp_sdk
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    root = make_ws(tmp_path, monkeypatch)
    subprocess.run(["git", "init", "-q", "."], cwd=root, check=True)
    rows = {r["name"]: r for r in mcp_sdk.build_all(root)}
    assert rows["github"]["status"] == "built"
    ws = resolve_workspace(str(root))
    return ws, Store(ws.workspace_id), mcp_sdk.sdk_path()


def _manifest(store, text):
    rid = text.split("[ctx run:")[1].split(" ")[0]
    return store.get_manifest(rid)


def test_script_imports_sdk_and_calls_server(sdk_ws):
    from ctx.pyeval import run_eval
    from ctx.retrieval import Selector, get

    ws, store, sdk = sdk_ws
    script = "from ctx_sdk import github\nprint('got', github.search_code(q='needle'))\n"
    text, code, _ = run_eval(ws, store, script)
    assert code == 0, text
    assert 'got search_code:{"q": "needle"}' in text
    manifest = _manifest(store, text)
    assert manifest["eval"]["sdk"] == str(sdk)
    assert manifest["eval"]["lines"] == 2
    assert manifest["argv"] == ["python3", "-I", "-"]  # path-free, as before
    blob = text.split("script blob:")[1].split(" ")[0]
    fetched = get(store, ws, f"blob:{blob}", Selector(lines=(1, 2)))
    assert "from ctx_sdk import github" in fetched  # the ORIGINAL script is the record
    assert "_ctx_boot" not in fetched


def test_traceback_keeps_script_line_numbers(sdk_ws):
    from ctx.pyeval import run_eval

    ws, store, _ = sdk_ws
    script = "import ctx_sdk\nx = 1\nraise ValueError('boom-at-3')\n"
    text, code, _ = run_eval(ws, store, script)
    assert code == 1
    assert 'File "<stdin>", line 3' in text
    assert "ValueError: boom-at-3" in text
    assert "<string>" not in text and "_ctx_boot" not in text


def test_syntax_error_reports_script_line(sdk_ws):
    from ctx.pyeval import run_eval

    ws, store, _ = sdk_ws
    text, code, _ = run_eval(ws, store, "x = 1\ny = (\n")
    assert code == 1
    assert 'File "<stdin>", line 2' in text and "SyntaxError" in text


def test_mutation_without_confirm_raises_inside_script(sdk_ws):
    from ctx.pyeval import run_eval

    ws, store, _ = sdk_ws
    script = ("from ctx_sdk import github, ConfirmationRequired\n"
              "try:\n    github.create_issue(title='t')\n"
              "except ConfirmationRequired as e:\n    print('refused:', e)\n")
    text, code, _ = run_eval(ws, store, script)
    assert code == 0, text
    assert "refused: github.create-issue may mutate state" in text


def test_script_semantics_match_plain_stdin(sdk_ws):
    from ctx.pyeval import run_eval

    ws, store, _ = sdk_ws
    script = ("from __future__ import annotations\nimport sys\n"
              "print(__name__, sys.argv, '__file__' in globals(), sys.stdin.read() == '')\n"
              "raise SystemExit(5)\n")
    text, code, _ = run_eval(ws, store, script)
    assert code == 5
    assert "__main__ ['-'] False True" in text


def test_no_package_keeps_plain_interpreter(tmp_path, monkeypatch):
    monkeypatch.setenv("CTX_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("CTX_CATALOG_HOME", str(tmp_path / "empty-catalog"))
    from ctx.pyeval import _sdk_argv, run_eval
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    d = tmp_path / "p"
    d.mkdir()
    (d / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "."], cwd=d, check=True)
    ws = resolve_workspace(str(d))
    store = Store(ws.workspace_id)
    argv, sdk = _sdk_argv()
    assert argv[1:] == ["-I", "-"] and sdk is None
    text, code, _ = run_eval(ws, store, "import ctx_sdk\n")
    assert code == 1 and "ModuleNotFoundError" in text
    assert "sdk" not in _manifest(store, text)["eval"]
