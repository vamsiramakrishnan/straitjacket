"""ctx-agy's safety policy, the opt-in `code` profile and `ToolSession.eval`.

The vendor SDK is stubbed (tests/_fake_antigravity.py reproduces the 0.1.24
safety check and policy precedence); no model is called. `ToolSession.eval`
runs real `python -I` children against temporary workspaces.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import inspect
import io
import json
from pathlib import Path
import re
import sys
import tempfile

import pytest

import _fake_antigravity as sdk
from conftest import make_store, make_ws
from ctx.sdk import ToolSession

ROOT = Path(__file__).resolve().parents[1]
PROFILES = ("command-output", "full", "code")


def run(coro):
    return asyncio.run(coro)


def load_shim():
    spec = importlib.util.spec_from_file_location("ctx_agy_code_test", ROOT / "contrib/ctx-agy/ctx_agy.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def shim():
    return load_shim()


@pytest.fixture()
def fake_sdk(monkeypatch):
    captured: dict = {}
    sdk.install(monkeypatch, captured)
    return captured


# --------------------------------------------------------------- the policy
@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("contain", [True, False])
@pytest.mark.parametrize("approve", [False, True])
def test_sdk_safety_check_accepts_every_launch_config(shim, fake_sdk, state_home, workspace_dir,
                                                      profile, contain, approve):
    res = run(shim.run("hi", workspace_dir, "m", 30.0, contain, profile=profile, approve_commands=approve))
    assert res["error"] == "" and res["text"] == "done"
    assert fake_sdk["policies"], "the SDK refuses write tools with no policy"
    assert res["policy"] == ("approve-commands" if approve else "confirm-commands")
    # The stub's check is live: the pre-fix empty list fails as the real SDK
    # failed every `ctx-agy` launch (setup report, check 6a).
    if not approve:
        with pytest.raises(ValueError, match="without a safety policy"):
            run(shim.run("hi", workspace_dir, "m", 30.0, contain, profile=profile, policies=[]))


def test_uncontained_run_still_refuses_the_native_run_command(shim, fake_sdk, state_home, workspace_dir):
    run(shim.run("hi", workspace_dir, "m", 30.0, False))
    assert fake_sdk["tools"] == [] and fake_sdk["capabilities"].disabled_tools == []
    allowed, message = sdk.decide(fake_sdk["policies"], sdk.BuiltinTools.RUN_COMMAND.value)
    assert not allowed and "--approve-commands" in message


def test_code_profile_offers_ctx_code_and_denies_it_by_default(shim, fake_sdk, state_home, workspace_dir):
    run(shim.run("hi", workspace_dir, "m", 30.0, True, profile="code"))
    assert "ctx_code" in [t.__name__ for t in fake_sdk["tools"]]
    allowed, message = sdk.decide(fake_sdk["policies"], "ctx_code")
    assert not allowed and message == shim.command_refusal("ctx_code")
    assert [str(getattr(t, "value", t)) for t in fake_sdk["capabilities"].disabled_tools] == [
        getattr(sdk.BuiltinTools, n).value for n in shim.FLOODING_BUILTINS]


def test_system_instruction_is_identical_across_profiles(shim, fake_sdk, state_home, workspace_dir):
    seen = set()
    for profile in PROFILES:
        run(shim.run("hi", workspace_dir, "m", 30.0, True, profile=profile))
        seen.add(fake_sdk["system_instructions"])
    assert seen == {shim.system_instructions()}
    (text,) = seen
    assert "ctx_code" not in text and "print only the answer" not in text
    code = {t.__name__: t for t in shim.make_tools(workspace_dir, profile="code")}["ctx_code"]
    assert "print only the answer" in code.__doc__


def test_json_record_names_the_policy_and_the_flag_approves(shim, fake_sdk, state_home, workspace_dir,
                                                            monkeypatch):
    def launch(*argv):
        monkeypatch.setattr(sys, "argv", ["ctx-agy", "-p", "hi", "--add-dir", str(workspace_dir), "--json", *argv])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            assert shim.main() == 0
        return json.loads(out.getvalue().strip().splitlines()[-1]), fake_sdk["policies"]

    record, policies = launch()
    assert record["policy"] == "confirm-commands" and not sdk.decide(policies, "run_command")[0]
    record, policies = launch("--approve-commands", "--tool-profile", "code")
    assert record["policy"] == "approve-commands" and sdk.decide(policies, "ctx_code") == (True, "")
    help_text = io.StringIO()
    monkeypatch.setattr(sys, "argv", ["ctx-agy", "--help"])
    with contextlib.redirect_stdout(help_text), pytest.raises(SystemExit):
        shim.main()
    assert "nobody to confirm them" in " ".join(help_text.getvalue().split())


# --------------------------------------------------------------- profiles
@pytest.mark.parametrize("navigation", [True, False])
@pytest.mark.parametrize("composition", [True, False])
def test_tool_profiles_compose_the_named_tools(shim, state_home, workspace_dir, navigation, composition):
    base = ["run_command", "ctx_get", "ctx_search", "ctx_repair"]
    base += ["ctx_navigate"] if navigation else []
    base += ["ctx_query", "ctx_investigate"] if composition else []

    def names(profile):
        return [t.__name__ for t in shim.make_tools(workspace_dir, profile=profile,
                                                    navigation=navigation, composition=composition)]
    assert names("command-output") == base
    assert names("full") == [*base, "view_file", "search_dir", "list_dir", "find_file"]
    assert names("code") == [*base, "list_dir", "find_file", "ctx_code"]
    with pytest.raises(ValueError, match="unknown tool profile"):
        shim.make_tools(workspace_dir, profile="codemode")


def test_ctx_code_tool_runs_through_tool_session_eval(shim, state_home, workspace_dir):
    (workspace_dir / "a.py").write_text("x = 1\n")
    code = {t.__name__: t for t in shim.make_tools(workspace_dir, profile="code")}["ctx_code"]
    assert inspect.signature(code).parameters["timeout_seconds"].default == 120
    short = {t.__name__: t for t in shim.make_tools(workspace_dir, timeout=30, profile="code")}["ctx_code"]
    assert inspect.signature(short).parameters["timeout_seconds"].default == 30
    view = run(code("print(ws.files('**/*.py'))"))
    assert view.startswith("[ctx run:") and "exit=0" in view and "stdout:\n['a.py']" in view
    as_json = {t.__name__: t for t in shim.make_tools(workspace_dir, profile="code", result_format="json")}
    result = json.loads(run(as_json["ctx_code"]("import sys; sys.exit(2)")))
    assert result["command_exit_code"] == 2 and result["ref"].startswith("run:")


# --------------------------------------------------------------- ToolSession.eval
def test_eval_small_output_is_inline_and_typed(state_home, workspace_dir):
    session = ToolSession(workspace_dir)
    result = run(session.eval("print('hello')"))
    assert result.delivery == "inline" and result.stdout == "hello\n" and result.stderr == ""
    assert result.command_exit_code == 0 and not result.timed_out and result.ref in session.handles
    view = run(session.eval_model("print('hello')"))
    assert view == f"[ctx {result.ref} exit=0]\nstdout:\nhello\n"


def test_eval_large_output_is_digested_with_a_retrievable_address(state_home, workspace_dir):
    session = ToolSession(workspace_dir)
    script = "for i in range(6000):\n    print('quiet-needle' if i == 4321 else f'row {i}')\n"
    view = run(session.eval_model(script))
    ref = re.search(r"run:[0-9a-f]{64}", view).group()
    assert ref in session.handles and len(view.encode()) <= 4800
    assert "omitted" in view and "quiet-needle" not in view
    assert "quiet-needle" in run(session.get(ref + "#stdout", start_line=4322, end_line=4322))
    assert "L4322" in run(session.search(ref, "quiet-needle"))


def test_eval_nonzero_exit_and_timeout_are_typed_like_run(state_home, workspace_dir):
    session = ToolSession(workspace_dir, timeout=10)
    failed = run(session.eval("import sys\nprint('partial')\nsys.exit(3)"))
    assert failed.command_exit_code == failed.native_exit_code == 3 and failed.signal is None
    slow = run(session.eval("import time\nprint('started', flush=True)\ntime.sleep(30)", timeout_seconds=0.3))
    same = run(session.run([sys.executable, "-c", "import time; time.sleep(30)"], timeout_seconds=0.3))
    for result in (slow, same):
        assert result.timed_out and result.command_exit_code is None and result.native_exit_code == 124
    assert slow.signal == same.signal and slow.delivery == same.delivery == "digest"
    assert "started" in run(session.get(slow.ref, start_line=1, end_line=1))
    with pytest.raises(ValueError, match="exceeds the session timeout"):
        run(session.eval("pass", timeout_seconds=11))
    with pytest.raises(ValueError, match="non-empty"):
        run(session.eval("   "))


def test_eval_manifest_records_the_script_blob_and_no_host_paths(state_home, workspace_dir, tmp_path, monkeypatch):
    spool = tmp_path / "spool"
    spool.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(spool))
    (workspace_dir / "src").mkdir()
    (workspace_dir / "src" / "m.py").write_text("VALUE = 1\n")
    script = "import os\nprint(len(ws.files()))\n"
    session = ToolSession(workspace_dir)
    result = run(session.eval(script))
    store = make_store(make_ws(workspace_dir))
    try:
        manifest = store.get_manifest(result.ref[4:])
        assert manifest["argv"] == ["python3", "-I", "-"] and manifest["shell"] is False
        section = manifest["eval"]
        assert section["lines"] == 2
        assert store.get_blob(section["script"][7:]) == script.encode()
        assert store.get_blob(section["files"][7:]) == b"ctx.toml\nsrc/m.py\n"
        text = json.dumps(manifest)
        for host in (str(workspace_dir), str(workspace_dir.resolve()), sys.executable, str(spool)):
            assert host not in text
        row = json.loads((store.audit_dir / "tool-calls.jsonl").read_text().splitlines()[-1])
        assert row["op"] == "eval" and row["ref"] == result.ref and script not in json.dumps(row)
    finally:
        store.close()
    assert list(spool.iterdir()) == [], "the child's file list is deleted after the run"


def test_eval_environment_drops_credential_names_and_keeps_the_overlay(state_home, workspace_dir, monkeypatch):
    names = ("FOO_API_KEY", "GITHUB_TOKEN", "DB_PASSWORD", "APP_SECRET", "GEMINI_API_KEY", "PLAIN_SETTING")
    for name in names:
        monkeypatch.setenv(name, "value-of-" + name.lower())
    session = ToolSession(workspace_dir, env={"EXPLICIT_TOKEN": "given"})
    script = ("import json, os\nprint(json.dumps({k: os.environ.get(k) for k in "
              + repr([*names, "EXPLICIT_TOKEN"]) + "}))")
    seen = json.loads(run(session.eval(script)).stdout)
    assert seen == {"FOO_API_KEY": None, "GITHUB_TOKEN": None, "DB_PASSWORD": None, "APP_SECRET": None,
                    "GEMINI_API_KEY": None, "PLAIN_SETTING": "value-of-plain_setting",
                    "EXPLICIT_TOKEN": "given"}
    # Commands keep the documented behaviour: run_command is not scrubbed.
    plain = run(session.run([sys.executable, "-c", "import os; print(os.environ.get('FOO_API_KEY'))"]))
    assert plain.stdout == "value-of-foo_api_key\n"


@pytest.fixture()
def mixed_workspace(workspace_dir):
    files = {
        "src/app.py": "def charge(x):\n    return x\n",
        "src/use.py": "gateway.charge(1)\n",
        "docs/notes.md": "charge notes\n",
        "build/out.txt": "charge in an ignored dir\n",
        ".env": "charge=secret\n",
        ".netrc": "machine charge\n",
        "keys/id_rsa": "charge\n",
        ".agdata/brain/t.jsonl": "charge from the sdk\n",
        ".ctx-session-reads/ledger.jsonl": "charge from ctx\n",
    }
    for rel, text in files.items():
        (workspace_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (workspace_dir / rel).write_text(text)
    (workspace_dir / ".ctxignore").write_text("build/\n")
    return workspace_dir


def test_ws_files_excludes_ignored_credential_and_state_files(state_home, mixed_workspace):
    session = ToolSession(mixed_workspace)
    script = ("print(ws.files())\nprint(ws.files('**/*.py'))\nprint(ws.files('*.py'))\n"
              "print(ws.files('docs/*'))\nprint(ws)")
    lines = run(session.eval(script)).stdout.splitlines()
    assert lines == [
        "['.ctxignore', 'ctx.toml', 'docs/notes.md', 'src/app.py', 'src/use.py']",
        "['src/app.py', 'src/use.py']",
        "['src/app.py', 'src/use.py']",
        "['docs/notes.md']",
        "<ws: 5 files>",
    ]


GLOBS = ("**/*", "*.py", "src/*.py", "**/*.py", "src/**", "src", "sub/*.py", "*/sub/*", "?.md", "[a-m]*.md")


def test_ws_globs_read_a_pattern_as_find_file_does(state_home, workspace_dir):
    """One glob dialect (ctx.pathglob): `*` stops at `/`, `**` crosses it, a
    pattern without `/` matches a name at any depth. find_file in the code
    profile runs `corpus --glob`, so ws.files must not answer differently."""
    from ctx import codeeval, pathglob
    from ctx.workspace import resolve_workspace
    for rel in ("src/top.py", "src/sub/nested.py", "a.md", "notes.md", "docs/z.md"):
        (workspace_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (workspace_dir / rel).write_text("x\n")
    visible = codeeval.visible_files(resolve_workspace(str(workspace_dir)))
    script = f"import json\nprint(json.dumps([ws.files(g) for g in {list(GLOBS)!r}]))"
    got = json.loads(run(ToolSession(workspace_dir).eval(script)).stdout)
    assert got == [[f for f in visible if pathglob.matches(f, g)] for g in GLOBS]
    by_glob = dict(zip(GLOBS, got))
    assert by_glob["src/*.py"] == ["src/top.py"]
    assert by_glob["*.py"] == by_glob["**/*.py"] == ["src/sub/nested.py", "src/top.py"]
    narrowed = run(ToolSession(workspace_dir).eval("print([h['path'] for h in ws.search('x', path='src', glob='*.py')])"))
    assert narrowed.stdout == "['src/sub/nested.py', 'src/top.py']\n"


def test_ws_read_and_search_refuse_paths_outside_the_set(state_home, mixed_workspace):
    session = ToolSession(mixed_workspace)
    hits = json.loads(run(session.eval("import json\nprint(json.dumps(ws.search(r'charge')))")).stdout)
    assert hits == [{"path": "docs/notes.md", "line": 1, "text": "charge notes"},
                    {"path": "src/app.py", "line": 1, "text": "def charge(x):"},
                    {"path": "src/use.py", "line": 1, "text": "gateway.charge(1)"}]
    narrowed = run(session.eval("print([h['path'] for h in ws.search('charge', path='src', glob='u*.py')])"))
    assert narrowed.stdout == "['src/use.py']\n"
    assert run(session.eval("print(ws.read('repo:src/app.py', 2))")).stdout == "    return x\n"
    for target in (".env", ".netrc", "keys/id_rsa", "build/out.txt", ".agdata/brain/t.jsonl",
                   ".ctx-session-reads/ledger.jsonl", "missing.py", "../outside.txt"):
        refused = run(session.eval(f"ws.read({target!r})"))
        assert refused.command_exit_code == 1 and "PermissionError: ws.read(" in refused.stderr, target
        assert "charge" not in refused.stderr
    refused = run(session.eval("ws.search('charge', path='build')"))
    assert "PermissionError: ws.search('build')" in refused.stderr


def test_eval_traceback_shows_only_the_scripts_frames(state_home, workspace_dir):
    session = ToolSession(workspace_dir)
    script = "import json\n\ndef parse(text):\n    return json.loads(text)\n\nparse('{')\n"
    stderr = run(session.eval(script)).stderr
    frames = re.findall(r'File "([^"]+)"', stderr)
    assert frames == ["<stdin>", "<stdin>"]
    assert "line 6, in <module>" in stderr and "line 4, in parse" in stderr
    assert "return json.loads(text)" in stderr and "JSONDecodeError" in stderr
    assert "_ctx_boot" not in stderr and "/" not in "".join(frames)
    syntax = run(session.eval("def broken(:\n    pass\n")).stderr
    assert 'File "<stdin>", line 1' in syntax and "SyntaxError" in syntax and "Traceback" not in syntax


def test_eval_child_does_not_import_ctx(state_home, workspace_dir):
    from ctx import codeeval
    assert not re.search(r"^\s*(?:import|from)\s+ctx\b", codeeval.WS_BOOTSTRAP, re.M)
    out = run(ToolSession(workspace_dir).eval(
        "import sys\nprint(sorted(m for m in sys.modules if m == 'ctx' or m.startswith('ctx.')))"))
    assert out.stdout == "[]\n"


def test_eval_counts_as_a_call_not_a_retrieval(state_home, workspace_dir):
    session = ToolSession(workspace_dir)
    result = run(session.eval("print('one')"))
    assert session.metrics == {"custom_tool_calls": 1, "retrieval_calls": 0,
                               "delivered_bytes": len(result.to_json().encode())}
    run(session.get(result.ref, start_line=1, end_line=1))
    assert session.metrics["custom_tool_calls"] == 2 and session.metrics["retrieval_calls"] == 1


def test_durable_eval_replays_a_named_operation(state_home, workspace_dir):
    session = ToolSession(workspace_dir, durable=True)
    # The script changes the tree; a retried key still replays, because the
    # identity is the caller's input (the script), as argv is for run.
    script = "import pathlib, random\npathlib.Path('made.txt').write_text('x')\nprint(random.random())"
    first = run(session.eval(script, operation_key="probe-1"))
    assert (workspace_dir / "made.txt").exists()
    again = run(session.eval(script, operation_key="probe-1"))
    assert again.ref == first.ref and again.stdout == first.stdout
    with pytest.raises(Exception, match="different inputs"):
        run(session.eval("print('other')", operation_key="probe-1"))


def test_eval_cancellation_stops_the_child(state_home, workspace_dir):
    from test_process_cancellation import _wait_stopped
    marker = workspace_dir / "child.pid"
    script = (f"import os, time\nopen({str(marker)!r}, 'w').write(str(os.getpid()))\n"
              "print('before-cancel', flush=True)\ntime.sleep(30)\n")
    session = ToolSession(workspace_dir, timeout=10)

    async def scenario():
        task = asyncio.create_task(session.eval(script))
        for _ in range(500):
            if marker.exists() and marker.read_text().strip():
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("script did not start")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert _wait_stopped(int(marker.read_text()))
        assert "before-cancel" in await session.get(session.handles[0], start_line=1, end_line=1)
    run(scenario())


def test_orchestrator_sdk_node_starts_unapproved_and_its_model_sees_the_refusal(
        shim, fake_sdk, state_home, workspace_dir, monkeypatch):
    """Claude and Codex nodes get no blanket approval and neither does an SDK
    node. Before the policy fix this launch could not start at all."""
    from ctx.orchestrator import _launch_host
    from test_orchestrator import _hosts

    host = next(h for h in _hosts("ctx-agy") if h.name == "antigravity-sdk")
    launched = {}

    def node(argv, **kwargs):
        launched["argv"] = argv
        monkeypatch.setattr(sys, "argv", ["ctx-agy", *argv[1:], "--add-dir", str(workspace_dir)])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = shim.main()
        return type("Completed", (), {"returncode": code, "stdout": out.getvalue(), "stderr": ""})()

    monkeypatch.setattr("ctx.orchestrator._run_bounded", node)
    code, out, _err, _usage = _launch_host(host, workspace_dir, "task", "ctx", timeout=5, model="m")
    assert code == 0 and out == "done"
    assert "--approve-commands" not in launched["argv"]
    allowed, message = sdk.decide(fake_sdk["policies"], "run_command")
    assert not allowed and message == shim.command_refusal("run_command")


def test_different_scripts_are_not_read_as_a_rerun(state_home, workspace_dir):
    # Every eval records the argv `python3 -I -`; the re-run detector would
    # otherwise take a second, different script for a re-run of the first.
    session = ToolSession(workspace_dir)
    first = run(session.eval_model("for i in range(3000): print('a', i)"))
    second = run(session.eval_model("for i in range(3000): print('b', i)"))
    assert "omitted" in first and "omitted" in second
    assert "densified" not in second and "re-run" not in second


def test_ws_files_honours_gitignore_in_a_git_workspace(state_home, git_workspace):
    (git_workspace / ".gitignore").write_text("out/\n")
    for rel in ("out/gen.py", ".agdata/brain/t.jsonl", ".ctx-session-reads/r.jsonl", "new.py"):
        (git_workspace / rel).parent.mkdir(parents=True, exist_ok=True)
        (git_workspace / rel).write_text("x = 1\n")
    files = run(ToolSession(git_workspace).eval("print(ws.files())")).stdout
    assert files == "['.gitignore', 'hello.py', 'new.py']\n"
