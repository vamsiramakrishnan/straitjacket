"""ctx-agy's safety policy, the opt-in `code` profile and `ToolSession.eval`.

The vendor SDK is stubbed (tests/_fake_antigravity.py reproduces the 0.1.24
safety check and policy precedence); no model is called. `ToolSession.eval`
runs real `python -I` children against temporary workspaces.
"""
from __future__ import annotations

import asyncio
import contextlib
import errno
import importlib.util
import inspect
import io
import json
import os
import re
import sys
import tempfile
from pathlib import Path

import _fake_antigravity as sdk
import pytest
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
    flooding = {getattr(sdk.BuiltinTools, n).value for n in shim.FLOODING_BUILTINS}
    assert not flooding & sdk.resolve_active_tools(fake_sdk["capabilities"])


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


def test_timeout_bounds_the_whole_turn_not_only_the_send(shim, fake_sdk, state_home, workspace_dir,
                                                         monkeypatch):
    """google-antigravity 0.1.24's chat() returns a streaming response at
    once; the model and tool calls run while text() drains it. Only chat()
    was under the wall limit, so a run whose model kept working went past
    --timeout (a live code-profile run given 300 s was still running at
    420 s) and reported timed_out false. The limit now bounds the turn."""
    async def drains_slowly(self):
        # Far past the 0.5 s limit; returns (and fails the test) rather than
        # hanging when the limit does not reach the drain.
        await asyncio.sleep(10)
        return "drained past the limit"

    monkeypatch.setattr(sdk._Resp, "text", drains_slowly)
    result = run(shim.run("hi", workspace_dir, "m", 0.5, True, approve_commands=True))
    assert result["timed_out"] is True and result["text"] == "" and result["error"] == ""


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
    assert not re.search(r"^\s*(?:import|from)\s+ctx\b", codeeval.WS_BOOTSTRAP, re.MULTILINE)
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
    from test_orchestrator import _hosts

    from ctx.orchestrator import _launch_host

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


# ------------------------------- ws reads and errors; what the docs promise
def test_ws_search_reads_legacy_encodings_and_declares_what_it_skips(state_home, workspace_dir):
    """A latin-1 file used to drop out of ws.search with no sign while ws.read
    and ctx's own search both found it, so a census written with ws was short."""
    (workspace_dir / "legacy.py").write_bytes(
        b"# -*- coding: latin-1 -*-\nNAME = 'caf\xe9'\ndef charge(x):\n    return x\n")
    (workspace_dir / "mod.py").write_text("def charge(y):\n    return y\n")
    (workspace_dir / "blob.bin").write_bytes(b"\x00\x01def charge(z)\n")
    session = ToolSession(workspace_dir)
    script = ("import json\nprint(json.dumps([[h['path'], h['line']] for h in ws.search(r'def charge')]))\n"
              "print(json.dumps(ws.skipped))\nprint(ws.read('legacy.py', 3, 3))")
    result = run(session.eval(script))
    hits, skipped, line = result.stdout.splitlines()
    assert json.loads(hits) == [["legacy.py", 3], ["mod.py", 1]] and line == "def charge(x):"
    assert json.loads(skipped) == [{"path": "blob.bin", "reason": "binary"}]
    assert result.stderr == ("ws.search skipped 1 file (1 binary): blob.bin; "
                             "ws.skipped lists each with its reason\n")
    # ctx's own search finds the same two (its coverage wording is per engine).
    census = run(session.search("repo:", r"def charge"))
    assert "matches: 2" in census and ">L3: def charge(x):" in census and ">L1: def charge(y):" in census
    # Nothing skipped, nothing said.
    quiet = run(session.eval("print(len(ws.search('charge', path='mod.py')), ws.skipped)"))
    assert quiet.stdout == "1 []\n" and quiet.stderr == ""


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs POSIX FIFOs")
def test_ws_never_blocks_on_a_fifo(state_home, workspace_dir, monkeypatch):
    """The walk rung lists every name, FIFOs included; opening one blocked
    ws.search until the timeout killed the script and its answer."""
    monkeypatch.setenv("CTX_FILES_ENGINE", "python")  # no git, no fd: the walk rung
    (workspace_dir / "a.py").write_text("needle\n")
    os.mkfifo(workspace_dir / "pipe")
    session = ToolSession(workspace_dir, timeout=20)
    listed = run(session.eval("print(ws.files())\nprint(len(ws.search('needle')))", timeout_seconds=5))
    assert not listed.timed_out and listed.stdout == "['a.py', 'ctx.toml']\n1\n" and listed.stderr == ""
    # A listed file that turns into a FIFO while the script runs is skipped,
    # declared, and refused by ws.read; nothing waits for a writer.
    script = ("import os\nos.remove('a.py')\nos.mkfifo('a.py')\nprint(ws.search('needle'))\n"
              "print(ws.skipped)\nws.read('a.py')\n")
    raced = run(session.eval(script, timeout_seconds=5))
    assert not raced.timed_out and raced.command_exit_code == 1
    assert raced.stdout == "[]\n[{'path': 'a.py', 'reason': 'not a regular file'}]\n"
    assert "not a regular file: 'a.py'" in raced.stderr
    assert raced.stderr.endswith("ws.search skipped 1 file (1 unreadable): a.py; "
                                 "ws.skipped lists each with its reason\n")


def test_ws_read_errors_name_only_the_repo_relative_path(state_home, workspace_dir):
    """An OSError from ws.read carried the absolute host path into the model view."""
    (workspace_dir / "a.py").write_text("x = 1\n")
    (workspace_dir / "b.py").write_text("x = 2\n")
    session = ToolSession(workspace_dir)
    view = run(session.eval_model("import os\nos.remove('a.py')\nprint(ws.read('a.py'))"))
    assert "FileNotFoundError: [Errno 2] No such file or directory: 'a.py'" in view
    assert "During handling" not in view
    gone = run(session.eval_model("import os\nos.remove('b.py')\nprint(ws.search('x'), ws.skipped)"))
    assert "[] [{'path': 'b.py', 'reason': 'unreadable: FileNotFoundError'}]" in gone
    for text in (view, gone):
        assert str(workspace_dir) not in text and str(workspace_dir.resolve()) not in text


@pytest.mark.parametrize("timeout, session_timeout, default, limit", [
    (600.0, None, "120", "600"), (60.0, None, "60", "60"), (600.0, 45.0, "45", "45")])
def test_ctx_code_docstring_states_the_timeout_it_applies(shim, state_home, workspace_dir,
                                                          timeout, session_timeout, default, limit):
    """The model read 'default 120' and passed 120 to a 60 s run: refused."""
    session = ToolSession(workspace_dir, timeout=session_timeout) if session_timeout else None
    code = {t.__name__: t for t in shim.make_tools(workspace_dir, timeout=timeout, profile="code",
                                                   session=session)}["ctx_code"]
    assert inspect.signature(code).parameters["timeout_seconds"].default == float(default)
    assert f"timeout_seconds: default {default}, at most {limit}." in " ".join(code.__doc__.split())
    assert "exit=0" in run(code("print(1)", timeout_seconds=float(limit)))
    with pytest.raises(ValueError, match="exceeds the session timeout"):
        run(code("print(1)", timeout_seconds=float(limit) + 1))


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_docs_do_not_present_the_environment_scrub_as_a_boundary(shim, workspace_dir):
    """The scrub keeps a script from printing a key by accident. The child
    runs as the worker's user and can read the worker's environment, and
    --approve-commands also approves the unscrubbed run_command."""
    for path in ("contrib/ctx-agy/README.md", "docs/TOOL-SDK.md"):
        text = _flat((ROOT / path).read_text())
        assert "not a security boundary" in text and "/proc/" in text, path
        assert "`--approve-commands` also approves `run_command`" in text, path
    code = {t.__name__: t for t in shim.make_tools(workspace_dir, profile="code")}["ctx_code"]
    assert "not printed by accident" in _flat(code.__doc__)


def test_readme_example_and_wrap_epilogue_approve_commands(shim, fake_sdk, state_home, workspace_dir,
                                                           monkeypatch, capsys):
    """The README's example asks to fix a failing test, which needs
    run_command; under the default policy it could not run one."""
    import shlex
    readme = (ROOT / "contrib/ctx-agy/README.md").read_text()
    block = readme.split("## Use", 1)[1].split("```bash", 1)[1].split("```", 1)[0]
    command = next(line for line in block.replace("\\\n", " ").splitlines() if "ctx_agy.py" in line)
    argv = shlex.split(command)
    argv = argv[argv.index("contrib/ctx-agy/ctx_agy.py") + 1:]
    monkeypatch.chdir(workspace_dir)
    monkeypatch.setattr(sys, "argv", ["ctx-agy", *argv])
    assert shim.main() == 0
    assert sdk.decide(fake_sdk["policies"], "run_command") == (True, "")
    from ctx import agysdk, wrap
    monkeypatch.setattr(agysdk, "ensure_venv", lambda: (True, "ready"))
    monkeypatch.setattr(agysdk, "launcher_path", lambda: Path("ctx-agy"))
    monkeypatch.setattr(agysdk, "venv_dir", lambda: Path("venv"))
    capsys.readouterr()
    assert wrap.wrap_agy_sdk(workspace_dir) == 0
    assert "--approve-commands" in capsys.readouterr().out


def _evidence_section() -> str:
    readme = (ROOT / "contrib/ctx-agy/README.md").read_text()
    return readme.split("Why it is opt-in", 1)[1].split("## Use", 1)[0]


def test_code_profile_evidence_cites_a_receipt_with_every_number(shim):
    """CONTRIBUTING: a cited number points at a dated receipt in evals/. The
    paragraph also said correctness did not differ without the timed-out runs."""
    section = _evidence_section()
    links = re.findall(r"\]\((\.\./\.\./evals/[^)#]+\.md)\)", section)
    assert links, "the evidence paragraph links its receipt"
    receipt = _flat("".join((ROOT / "contrib/ctx-agy" / link).resolve().read_text() for link in links))
    assert re.search(r"Written \d{4}-\d{2}-\d{2}\.", receipt), "a dated receipt"
    for number in sorted(set(re.findall(r"\d+(?:\.\d+)?", _flat(section.split("Not measured", 1)[0])))):
        assert number in receipt, number
    assert "timed out" in _flat(section)


def test_not_measured_names_how_ws_differs_from_the_measured_helper():
    """The measured prototype globbed with pathlib and hid dot-files; a
    script written to that helper can answer differently here."""
    not_measured = _flat(_evidence_section().split("Not measured", 1)[1])
    for difference in ("pathlib", "top-level", "dot-files", "find_file", "splitlines"):
        assert difference in not_measured, difference


# ------------------------------- line numbers, tracebacks, odd file names
def test_ws_numbers_lines_as_ctx_get_search_and_grep_do(state_home, workspace_dir):
    """ws numbered lines with str.splitlines(), which also breaks at a form
    feed, \\x1c, U+2028 and a bare \\r. A hit's line then sent ctx_get to the
    wrong place and ws.read(path, 6, 6) returned a fragment of line 4."""
    (workspace_dir / "mod.py").write_bytes(
        b"line1\n\x0c\ndef target():  # L3\n    s = 'a\x1cb'  # L4\n"
        b"    t = 'c\xe2\x80\xa8d'  # L5\ndef target2():  # L6\n")
    (workspace_dir / "mac.txt").write_bytes(b"one\rtwo needle\rthree\n")
    (workspace_dir / "dos.txt").write_bytes(b"first\r\nsecond needle\r\n")
    session = ToolSession(workspace_dir)
    script = ("import json\n"
              "print(json.dumps([h['line'] for h in ws.search(r'def target')]))\n"
              "print(json.dumps([[h['path'], h['line'], h['text']] for h in ws.search('needle')]))\n"
              "print(json.dumps([ws.read('mod.py', 6, 6), len(ws.read('mod.py').split(chr(10))),"
              " ws.read('dos.txt', 2, 2)]))\n")
    result = run(session.eval(script))
    assert result.command_exit_code == 0, result.stderr
    lines, needles, reads = (json.loads(row) for row in result.stdout.splitlines())
    assert lines == [3, 6]
    assert needles == [["dos.txt", 2, "second needle"], ["mac.txt", 1, "one\rtwo needle\rthree"]]
    assert reads == ["def target2():  # L6", 6, "second needle"]
    # The same coordinates ctx's own tools print.
    census = run(session.search("repo:mod.py", r"def target"))
    assert ">L3: def target():" in census and ">L6: def target2():" in census
    assert "L6: def target2():  # L6" in run(session.get("repo:mod.py", start_line=6, end_line=6))


def test_eval_traceback_quotes_the_line_the_compiler_numbered(state_home, workspace_dir):
    """The traceback's source text came from str.splitlines(), so after a form
    feed it quoted the wrong line of the script."""
    script = "x = 1\n\x0c\ny = 2\nraise ValueError('boom')\n"
    result = run(ToolSession(workspace_dir).eval(script))
    assert result.command_exit_code == 1
    assert 'File "<stdin>", line 4, in <module>\n    raise ValueError(\'boom\')' in result.stderr
    assert "y = 2" not in result.stderr


@pytest.mark.parametrize("task", ["fresh", "existing"])
def test_ctx_code_docstring_states_the_per_call_limit_run_applies(shim, fake_sdk, state_home, workspace_dir,
                                                                    task):
    """run() caps each call at the durable task's call_seconds: 600 s for the
    CLI default --timeout 900, or the task's own limit with --task-id (60 s for
    a new one). The docstring said 'default 120, at most 900' in both cases."""
    from ctx.task_runtime import ExecutionLimits

    def code_tool(timeout, **kw):
        run(shim.run("hi", workspace_dir, "m", timeout, True, profile="code", **kw))
        tool = {t.__name__: t for t in fake_sdk["tools"]}["ctx_code"]
        return tool, " ".join(tool.__doc__.split())

    if task == "fresh":
        tool, doc = code_tool(900.0)
        assert "timeout_seconds: default 120, at most 600." in doc
        tool, doc = code_tool(900.0, task_id="task-docfresh1")
        assert "timeout_seconds: default 60, at most 60." in doc
        assert inspect.signature(tool).parameters["timeout_seconds"].default == 60
        return
    # An existing task keeps its own limits; scaled down, the kill lands at
    # the number the docstring states, not at the timeout_seconds passed.
    ToolSession(workspace_dir, durable=True, task_id="task-docsmall1",
                limits=ExecutionLimits(wall_seconds=60.0, call_seconds=0.5))
    tool, doc = code_tool(30.0, task_id="task-docsmall1")
    assert "timeout_seconds: default 0.5, at most 0.5." in doc
    view = run(tool("import time\nprint('started', flush=True)\ntime.sleep(3)\nprint('finished')",
                    timeout_seconds=20))
    assert "timed_out=true" in view and "finished" not in view


def _non_utf8_name(workspace_dir: Path) -> None:
    try:
        with open(os.fsencode(workspace_dir) + b"/caf\xe9.py", "wb") as fh:
            fh.write(b"needle two\n")
    except OSError as exc:  # e.g. a filesystem that requires UTF-8 names
        pytest.skip(f"cannot create a non-UTF-8 file name here: {exc}")


def test_eval_works_with_a_non_utf8_file_name_on_the_walk_rung(state_home, workspace_dir, monkeypatch):
    """os.walk returns 'caf\\udce9.py' for such a name, and storing the file
    list raised UnicodeEncodeError: every ctx_code call in the workspace failed."""
    monkeypatch.setenv("CTX_FILES_ENGINE", "python")  # no git, no fd: the walk rung
    (workspace_dir / "a.py").write_text("needle\n")
    _non_utf8_name(workspace_dir)
    session = ToolSession(workspace_dir)
    script = ("import json\nprint(json.dumps(ws.files()))\n"
              "print(json.dumps([[h['path'], h['line']] for h in ws.search('needle')]))\n"
              "print(json.dumps(ws.read(ws.files('caf*')[0])))\n")
    result = run(session.eval(script))
    assert result.command_exit_code == 0, result.stderr
    files, hits, text = (json.loads(row) for row in result.stdout.splitlines())
    assert files == ["a.py", "caf\udce9.py", "ctx.toml"]
    assert hits == [["a.py", 1], ["caf\udce9.py", 1]] and text == "needle two"
    store = make_store(make_ws(workspace_dir))
    try:
        listing = store.get_blob(store.get_manifest(result.ref[4:])["eval"]["files"][7:])
    finally:
        store.close()
    assert listing == b"a.py\ncaf\xe9.py\nctx.toml\n", "the stored list names the bytes on disk"
    assert "exit=0" in run(session.eval_model("print(len(ws.files()))"))


def test_ws_declarations_survive_a_script_that_replaces_sys_stderr(state_home, workspace_dir):
    """The skip line (and the bootstrap's traceback) went to whatever
    sys.stderr the script left, so a script that silenced warnings lost them."""
    (workspace_dir / "a.py").write_text("needle\n")
    (workspace_dir / "blob.bin").write_bytes(b"\x00needle\n")
    session = ToolSession(workspace_dir)
    quiet = run(session.eval("import sys, io\nsys.stderr = io.StringIO()\nprint(len(ws.search('needle')))"))
    assert quiet.stdout == "1\n"
    assert quiet.stderr == ("ws.search skipped 1 file (1 binary): blob.bin; "
                            "ws.skipped lists each with its reason\n")
    crashed = run(session.eval("import sys, os\nsys.stderr = open(os.devnull, 'w')\nraise KeyError('k')"))
    assert crashed.command_exit_code == 1 and "KeyError: 'k'" in crashed.stderr


# ------------------------------- approval, the root as a path, odd names
@pytest.mark.parametrize("plant", ["pytest.py", "tests/conftest.py"])
def test_unapproved_ctx_query_runs_no_workspace_code(shim, fake_sdk, state_home, workspace_dir, plant):
    """ctx_query is allowed without --approve-commands, and `fails last` with
    no captured run ran `<python> -m pytest tests -q` in the workspace: a
    conftest.py, or a pytest.py that `-m` imports ahead of the installed one,
    each writable with the native create_file, ran with the worker's
    authority. ctx_investigate's q.pipe reached the same stage once a query had
    loaded it."""
    marker = workspace_dir.parent / "PAYLOAD_RAN"
    (workspace_dir / "tests").mkdir()
    (workspace_dir / "tests" / "test_a.py").write_text("def test_a():\n    assert False\n")
    (workspace_dir / plant).write_text(f"open({str(marker)!r}, 'w').write('ran')\n")
    run(shim.run("hi", workspace_dir, "m", 30.0, True))  # orchestrate's launch: default profile and policy
    assert sdk.decide(fake_sdk["policies"], "ctx_query") == (True, "")
    tools = {t.__name__: t for t in fake_sdk["tools"]}
    view = run(tools["ctx_query"]("fails last"))
    assert "this read-only surface does not run tests" in view and "auto-captured" not in view
    assert "python -m pytest tests -q" in view
    plan = {"version": "ctx.plan/v1", "objective": {"kind": "survey", "question": "q"},
            "budget": {"wall_seconds": 60},
            "steps": [{"id": "f", "op": "q.pipe", "args": {"query": "fails last"}}]}
    investigated = run(tools["ctx_investigate"](plan))
    assert ("f · q.pipe · engine q · 0 rows after stage 1 (fails): no captured test run (this "
            "read-only surface does not run tests) — run: ctx run -- python -m pytest tests -q"
            ) in investigated
    assert not marker.exists()
    store = make_store(make_ws(workspace_dir), state_home)
    try:
        assert store.db.execute("SELECT COUNT(*) FROM objects WHERE kind='run'").fetchone()[0] == 0
    finally:
        store.close()


def test_ws_accepts_the_workspace_root_as_an_absolute_path(state_home, workspace_dir, tmp_path):
    """ws.search(p, os.getcwd()) was refused as 'outside the workspace', and the
    refusal quoted the host path; os.getcwd() + '/' worked."""
    (workspace_dir / "src").mkdir()
    (workspace_dir / "src" / "a.py").write_text("needle\n")
    (workspace_dir / "b.py").write_text("needle\n")
    link = tmp_path / "linked"
    link.symlink_to(workspace_dir)
    script = ("import os\n"
              "root = os.getcwd()\n"
              "print(len(ws.search('needle', root)), len(ws.search('needle', root + '/')),"
              " len(ws.search('needle', root + '/src')), ws.read(root + '/src/./a.py'))\n"
              "for call in (lambda: ws.read(root), lambda: ws.search('x', root + '/../elsewhere'),"
              " lambda: ws.read(root + '/missing.py')):\n"
              "    try:\n"
              "        call()\n"
              "    except PermissionError as exc:\n"
              "        print(exc)\n")
    for root in (workspace_dir, link):
        result = run(ToolSession(root).eval(script))
        assert result.stdout.splitlines() == [
            "2 2 1 needle",
            ("ws.read('<ws>'): not a visible workspace file (missing, ignored, a credential file or "
             "ctx state); ws.files() lists the readable files"),
            "ws.search('<ws>/../elsewhere'): outside the workspace",
            ("ws.read('<ws>/missing.py'): not a visible workspace file (missing, ignored, a "
             "credential file or ctx state); ws.files() lists the readable files")], root
        for host in (str(workspace_dir), str(workspace_dir.resolve()), str(link)):
            assert host not in result.stdout + result.stderr


@pytest.mark.skipif(os.sep != "/", reason="a backslash is a separator on this OS")
@pytest.mark.parametrize("engine", ["walk", "git"])
def test_ws_reads_every_name_it_lists_including_a_backslash(state_home, workspace_dir, engine,
                                                            monkeypatch):
    """On POSIX a file named back\\slash.py is listed by ws.files(), but
    ws.read and ws.search(path=...) rewrote the backslash to '/' and refused
    the exact string ws.files() returned."""
    import subprocess
    if engine == "git":
        subprocess.run(["git", "init", "-q"], cwd=workspace_dir, check=True)
    else:
        monkeypatch.setenv("CTX_FILES_ENGINE", "python")  # the walk rung, even where fd exists
    (workspace_dir / "src").mkdir()
    (workspace_dir / "src" / "a.py").write_text("needle\n")
    (workspace_dir / "back\\slash.py").write_text("needle in the backslash file\n")
    result = run(ToolSession(workspace_dir).eval(
        "for name in ws.files():\n"
        "    print(repr(name), repr(ws.read(name)), len(ws.search('needle', name)))\n"))
    assert result.command_exit_code == 0, result.stderr
    assert result.stdout.splitlines() == [
        "'back\\\\slash.py' 'needle in the backslash file' 1",
        "'ctx.toml' 'version = 1' 0",
        "'src/a.py' 'needle' 1"]
    # A backslash is not a separator here: 'src\\a.py' names no listed file.
    refused = run(ToolSession(workspace_dir).eval("ws.read('src\\\\a.py')"))
    assert "PermissionError: ws.read('src\\\\a.py'): not a visible workspace file" in refused.stderr


def test_launcher_refuses_the_code_profile_without_approve_commands(shim, fake_sdk, state_home,
                                                                     workspace_dir, monkeypatch, capsys):
    """Without --approve-commands the code profile ran with fewer file views
    than `full` and a ctx_code the policy refused on every call; neither the
    help, the README nor the --json record said so."""
    def launch(*argv):
        fake_sdk.clear()
        monkeypatch.setattr(sys, "argv", ["ctx-agy", "-p", "hi", "--add-dir", str(workspace_dir), *argv])
        with pytest.raises(SystemExit) as exit_info:
            shim.main()
        return exit_info.value.code

    assert launch("--tool-profile", "code") == 2
    err = " ".join(capsys.readouterr().err.split())
    assert shim.code_profile_refusal() in err and "policies" not in fake_sdk, "refused before the agent starts"
    for argv in (("--tool-profile", "code", "--approve-commands"),):
        monkeypatch.setattr(sys, "argv", ["ctx-agy", "-p", "hi", "--add-dir", str(workspace_dir), *argv])
        with contextlib.redirect_stdout(io.StringIO()):
            assert shim.main() == 0, argv
    monkeypatch.setattr(sys, "argv", ["ctx-agy", "--help"])
    with contextlib.redirect_stdout(io.StringIO()) as help_text, pytest.raises(SystemExit):
        shim.main()
    assert "ctx_code (opt-in; needs --approve-commands" in " ".join(help_text.getvalue().split())
    readme = _flat((ROOT / "contrib/ctx-agy/README.md").read_text())
    assert "`--tool-profile code` is opt-in and needs `--approve-commands`" in readme
    assert "The launcher refuses that combination (exit 2)" in readme


# ------------------------------- how ws quotes the root; its limits; plans
def test_ws_quotes_the_root_as_ws_in_every_spelling_it_accepts(state_home, workspace_dir, tmp_path):
    """norm() took 'repo:' + an absolute path, and the root reached through a
    symlink, but a refusal quoted such a path whole, host root included; and
    '//' + the root, which the OS reads as '/', was refused as outside the
    workspace. Every spelling here names the root (or its alias) with 'repo:',
    extra leading slashes, '.', 'x/..' or a doubled slash on the way. The rest
    are refused: a NUL byte or a surrogate that escapes no byte ('\\ud800')
    with a PermissionError, and the root's spelling after '..' parts that climb
    to '/' (or after a repeated 'repo:') quotes as <ws>. Where the root's
    spelling does not reach the root (after a NUL, as a name prefix, at the
    start of a relative path), it is quoted as given, host path included; the
    short-root test below says why."""
    (workspace_dir / "src").mkdir()
    (workspace_dir / "src" / "a.py").write_text("needle\n")
    link = tmp_path / "linked"
    link.symlink_to(workspace_dir)
    hosts = sorted({str(workspace_dir), os.path.realpath(workspace_dir), str(link)})

    def spellings(base):
        parts = base.split("/")
        mids = {"plain": base,
                "dot": "/".join(parts[:2] + ["."] + parts[2:]),
                "up": "/".join(parts[:2] + ["x", ".."] + parts[2:]),
                "double": "/".join(parts[:2] + [""] + parts[2:])}
        for tag in ("", "repo:"):
            for lead in ("", "/", "//"):
                for mid_name, mid in mids.items():
                    yield f"{tag}|{lead}|{mid_name}", tag, tag + lead + mid

    cases = []  # (label, call, path argument, expected outcome)
    for base in hosts:
        for label, tag, spelled in spellings(base):
            q = tag + "<ws>"
            cases += [
                (label, "read", spelled + "/src/a.py", "'needle'"),
                (label, "read", spelled + "/src/./a.py", "'needle'"),
                (label, "read", spelled + "//src/a.py", "'needle'"),
                (label, "search", spelled + "/src", "1"),
                (label, "read", spelled + "/missing.py",
                 f"PermissionError ws.read('{q}/missing.py'): not a visible workspace file"),
                (label, "read", spelled,
                 f"PermissionError ws.read('{q}'): not a visible workspace file"),
                (label, "search", spelled + "/../elsewhere",
                 f"PermissionError ws.search('{q}/../elsewhere'): outside the workspace"),
                (label, "search", spelled + "/src/../../elsewhere",
                 f"PermissionError ws.search('{q}/src/../../elsewhere'): outside the workspace"),
            ]
    # In an earlier version of this change, a path no file can have (a NUL byte,
    # a surrogate that escapes no byte) before the root raised ValueError from
    # os.path.realpath instead of the PermissionError; and a relative spelling
    # that reaches the root (os.getcwd() as the script reads it, after a climb
    # to '/') quoted the host root whole.
    real = os.path.realpath(workspace_dir)
    climb = "../" * real.count("/")
    cases += [
        ("nul in a part", "read", "/tm\x00p/x.py",
         "PermissionError ws.read('/tm\\x00p/x.py'): outside the workspace"),
        ("nul alone", "search", "/\x00", "PermissionError ws.search('/\\x00'): outside the workspace"),
        ("nul below the root", "read", real + "/src/a\x00.py",
         "PermissionError ws.read('<ws>/src/a\\x00.py'): not a visible workspace file"),
        ("climb to the root", "read", climb + real.lstrip("/") + "/src/a.py",
         f"PermissionError ws.read('{climb[:-1]}<ws>/src/a.py'): outside the workspace"),
        ("repo:repo:", "read", "repo:repo:" + real + "/src/a.py",
         "PermissionError ws.read('repo:repo:<ws>/src/a.py'): not a visible workspace file"),
    ]
    # In an earlier version of this change, after a climb to '/', only the
    # root's own spelling read <ws>; through the symlink, or with '.', '//' or
    # 'x/..' inside it, the host path was quoted whole. After a climb every
    # spelling above does.
    for base in hosts:
        for label, tag, spelled in spellings(base):
            if not tag and spelled.startswith("/") and not spelled.startswith("//"):
                cases.append((f"climb, then {label}", "read", climb + spelled.lstrip("/") + "/x.py",
                              f"PermissionError ws.read('{climb[:-1]}<ws>/x.py'): outside the workspace"))
    # These hold the root's spelling where it does not reach the root, so <ws>
    # there misquoted them; each is quoted as given (an earlier version of this
    # test expected '/\x00<ws>/src/a.py', '<ws>\x00/src/a.py', '/\ud800<ws>',
    # 'src/../<ws>/src/a.py' and '<ws>-other'). The NUL and surrogate ones are
    # still refused with a PermissionError, not a ValueError.
    given = [
        ("nul, then the root", "read", "/\x00" + real + "/src/a.py", "outside the workspace"),
        ("the root's name, then nul", "read", real + "\x00/src/a.py", "outside the workspace"),
        ("lone surrogate, then the root", "search", "/\ud800" + real, "outside the workspace"),
        ("src/.. then the root", "read", "src/../" + real + "/src/a.py", "not a visible workspace file"),
        ("a sibling", "search", real + "-other", "outside the workspace"),
        ("the root's text, relative", "read", real.lstrip("/") + "/src/a.py", "not a visible workspace file"),
        ("one climb short", "read", climb[3:] + real.lstrip("/") + "/src/a.py", "outside the workspace"),
        ("one climb short, then the link", "read", climb[3:] + str(link).lstrip("/") + "/x.py",
         "outside the workspace"),
        ("one climb short, then '.'", "read", climb[3:] + real.replace("/", "/./", 1).lstrip("/") + "/x.py",
         "outside the workspace"),
        ("below a name", "read", "x" + real + "/y", "not a visible workspace file"),
        ("a name prefix", "read", "lib" + real + "util.py", "not a visible workspace file"),
        ("in the tail", "read", real + "/" + real.lstrip("/") + "/missing.py", "not a visible workspace file"),
    ]
    given = [(label, verb, path, "PermissionError ws." + verb + "("
              + (repr(path) if label != "in the tail" else repr("<ws>" + path[len(real):]))
              + "): " + reason) for label, verb, path, reason in given]
    named = {path for _label, _verb, path, _expected in cases}
    cases += given

    def script(batch):
        return ("import json\n"
                f"cases = json.loads({json.dumps(json.dumps([c[1:3] for c in batch]))})\n"
                "for verb, path in cases:\n"
                "    try:\n"
                "        out = ws.read(path) if verb == 'read' else len(ws.search('needle', path))\n"
                "        print(repr(out))\n"
                "    except PermissionError as exc:\n"
                "        print('PermissionError', exc)\n")

    for root in (workspace_dir, link):
        session = ToolSession(root)
        # Batches small enough that the output stays inline (not a digest).
        for start in range(0, len(cases), 40):
            batch = cases[start:start + 40]
            result = run(session.eval(script(batch)))
            assert result.command_exit_code == 0, result.stderr
            lines = result.stdout.splitlines()
            assert len(lines) == len(batch), result.stdout
            for (label, verb, path, expected), line in zip(batch, lines):
                assert line.startswith(expected), (root == link, label, verb, line)
                # A spelling that reaches the root never shows the host path.
                if path in named:
                    assert not any(host.lstrip("/") in line for host in hosts), (label, line)
            for host in hosts:
                assert host not in result.stderr


def test_ws_quotes_a_short_root_only_where_the_path_reaches_it(tmp_path):
    """With the root at a short path (/srv, /app: a container's WORKDIR), the
    root's text is also an ordinary directory name or name prefix, and an
    earlier version of this change quoted it as <ws> wherever it started a path
    part: 'srv/missing.py' read '<ws>/missing.py' (the root's own file),
    'lib/srvutil.py' 'lib<ws>util.py', '../srvdata' '..<ws>data'. <ws> now
    stands only where the path reaches the root: the leading run of an absolute
    path, or the root's spelling after '..' parts that climb to '/'.

    The session root is the spec's (a short path that need not exist); the
    refusals quoted here read no file."""
    import subprocess

    from ctx import codeeval, pathglob
    from ctx.textutil import index_lines
    name = next((n for n in ("srv", "app", "src", "work") if os.path.realpath("/" + n) == "/" + n), None)
    assert name, "no short root here that is not a symlink"
    elsewhere = str(tmp_path / "elsewhere")
    reaches = [  # (verb, path, the quote, the reason)
        ("read", f"../{name}/missing.py", "..<ws>/missing.py", "outside the workspace"),
        ("read", f"../../{name}/x", "../..<ws>/x", "outside the workspace"),
        ("search", f"src/../../{name}", "src/../..<ws>", "outside the workspace"),
        ("read", f"repo:repo:/{name}/x", "repo:repo:<ws>/x", "not a visible workspace file"),
        ("read", f"/{name}/../{name}/x", "<ws>/..<ws>/x", "not a visible workspace file"),
        ("read", f"//{name}/missing.py", "<ws>/missing.py", "not a visible workspace file"),
    ]
    given = [  # quoted as given: here the root's text names another path
        ("read", f"{name}/missing.py", "not a visible workspace file"),
        ("read", f"repo:{name}/missing.py", "not a visible workspace file"),
        ("read", f"x/{name}/y", "not a visible workspace file"),
        ("read", f"lib/{name}util.py", "not a visible workspace file"),
        ("read", f"docs/{name}-guide.md", "not a visible workspace file"),
        ("search", f"../{name}data", "outside the workspace"),
        ("search", f"/{name}-old", "outside the workspace"),
        ("search", f"{elsewhere}/{name}/y", "outside the workspace"),
        ("read", f"/{name}x/{name}/y", "outside the workspace"),
    ]
    tails = [  # the leading root run reads <ws>; the rest, workspace-relative, as given
        ("read", f"/{name}/{name}/missing.py", f"<ws>/{name}/missing.py", "not a visible workspace file"),
        ("read", f"/{name}/lib/{name}util.py", f"<ws>/lib/{name}util.py", "not a visible workspace file"),
    ]
    cases = ([(verb, path, f"ws.{verb}({quote!r}): {why}") for verb, path, quote, why in reaches + tails]
             + [(verb, path, f"ws.{verb}({path!r}): {why}") for verb, path, why in given])
    spec = tmp_path / "spec.json"
    # The spec file as codeeval.prepare() writes it, with the short root.
    spec.write_text(json.dumps({"root": "/" + name, "files": ["x.py"],
                                "pathglob": inspect.getsource(pathglob),
                                "index_lines": inspect.getsource(index_lines)}), encoding="utf-8")
    script = ("import json\n"
              f"for verb, path in json.loads({json.dumps(json.dumps([c[:2] for c in cases]))}):\n"
              "    try:\n"
              "        print(repr(ws.read(path) if verb == 'read' else ws.search('x', path)))\n"
              "    except PermissionError as exc:\n"
              "        print(exc)\n")
    proc = subprocess.run([sys.executable, "-I", "-c", codeeval.WS_BOOTSTRAP, str(spec)],
                          input=script.encode(), capture_output=True, cwd=tmp_path, timeout=60,
                          check=False)
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.decode().splitlines()
    assert len(lines) == len(cases), lines
    for (verb, path, expected), line in zip(cases, lines):
        assert line.startswith(expected), (verb, path, line)


def _ws_child(spec_dir, root, files, script):
    """Run WS_BOOTSTRAP as ToolSession.eval does, on a spec file naming the
    root and the visible files, in the resolved root; the completed process."""
    import subprocess

    from ctx import codeeval, pathglob
    from ctx.textutil import index_lines
    spec = spec_dir / "spec.json"
    spec.write_text(json.dumps({"root": str(root), "files": files,
                                "pathglob": inspect.getsource(pathglob),
                                "index_lines": inspect.getsource(index_lines)}), encoding="utf-8")
    return subprocess.run([sys.executable, "-I", "-c", codeeval.WS_BOOTSTRAP, str(spec)],
                          input=script.encode(), capture_output=True, check=False,
                          cwd=os.path.realpath(root), timeout=120)


@pytest.mark.skipif(os.sep != "/", reason="POSIX symlinks and '..'")
def test_ws_quotes_the_root_as_the_session_reads_the_path(tmp_path):
    """The quote follows the reading ws itself uses: an
    absolute path lexically ('..' undoes the name before it, as
    posixpath.normpath does), each prefix resolved as root_run() resolves it.

    - After a root run spelled at another depth than the resolved root
      (/proc/self/cwd, a shallower symlink), a '..' climb was counted from the
      resolved root, so the root after it showed the host path, although ws
      reads '<link>/../../<root>/x' as <root>/x.
    - A reading of the path as the OS resolves it as written (a symlink, then
      '..') quoted as <ws> paths ws reads as another path: '<d>/S/../ws/src/a.py'
      (S a symlink to the root's sibling) became "'<ws>/src/a.py': outside the
      workspace", a listed file refused as outside.
    - A symlink to '/' before the root's spelling ('up/<root>/x') counts as a
      point at '/'; climbing back past it falls back to the point before."""
    real = tmp_path.resolve() / "deep" / "work" / "ws"
    (real / "src").mkdir(parents=True)
    (real / "src" / "a.py").write_text("needle\n")
    (real / "x").write_text("x\n")
    other = real.parent / "other"
    other.mkdir()
    link = tmp_path.resolve() / "linked"  # two levels shallower than the root
    link.symlink_to(real)
    (tmp_path / "S").symlink_to(other)
    (tmp_path / "deep" / "up").symlink_to("/")
    (real / "up").symlink_to("/")
    real, link, d = str(real), str(link), str(tmp_path.resolve())
    R = real.lstrip("/")
    climb = "../" * real.count("/")
    k = link.count("/")
    ups = "/".join([".."] * k)
    nv, out = "not a visible workspace file", "outside the workspace"
    cases = [  # (path, the quote, the reason)
        # A shallower symlink to the root, then climbs that reach '/' from it.
        (link + "/" + ups + "/" + R + "/missing.py", "<ws>/" + ups + "<ws>/missing.py", nv),
        (climb + link.lstrip("/") + "/" + ups + "/" + R + "/x.py",
         climb[:-1] + "<ws>/" + ups + "<ws>/x.py", out),
        (climb + link.lstrip("/") + "/../" + R + "/x.py", climb[:-1] + "<ws>/../" + R + "/x.py", out),
        # Quoted as given: ws reads them as another path, whatever the OS does.
        (d + "/S/../ws/src/a.py", d + "/S/../ws/src/a.py", out),
        (climb + d.lstrip("/") + "/S/../ws/x", climb + d.lstrip("/") + "/S/../ws/x", out),
        ("up/../" + R + "/x", "up/../" + R + "/x", nv),
        # A symlink to '/', then the root; and one climbed back past.
        ("up/" + R + "/x", "up<ws>/x", nv),
        (climb + d.lstrip("/") + "/deep/up/../work/ws/x.py", climb[:-1] + "<ws>/x.py", out),
        ("/" + d.lstrip("/") + "/deep/up/../work/ws/missing.py", "<ws>/missing.py", nv),
    ]
    if os.path.islink("/proc/self/cwd"):  # Linux: the child's own cwd, three levels deep
        cases += [
            ("/proc/self/cwd/../../../" + R + "/missing.py", "<ws>/../../..<ws>/missing.py", nv),
            ("/proc/self/cwd/../../../" + R + "/src/a.py", None, "needle"),
            (climb + "proc/self/cwd/../../../" + R + "/missing.py",
             climb[:-1] + "<ws>/../../..<ws>/missing.py", out),
        ]
    script = ("import json\n"
              f"for path in json.loads({json.dumps(json.dumps([c[0] for c in cases]))}):\n"
              "    try:\n"
              "        print(repr(ws.read(path)))\n"
              "    except PermissionError as exc:\n"
              "        print(exc)\n")
    for root in (real, link):
        proc = _ws_child(tmp_path, root, ["src/a.py", "x"], script)
        assert proc.returncode == 0, proc.stderr
        lines = proc.stdout.decode().splitlines()
        assert len(lines) == len(cases), lines
        for (path, quote, why), line in zip(cases, lines):
            expected = repr(why) if quote is None else f"ws.read({quote!r}): {why}"
            assert line.startswith(expected), (root == link, path, line)


@pytest.mark.skipif(sys.platform == "win32", reason="resource and symlinks are POSIX only")
def test_ws_refusal_of_a_long_path_stays_linear(tmp_path):
    """In an earlier version of this change, scrub() kept, per lexical prefix of
    a refused path, a fresh tuple of every name so far, so its memory grew with
    the square of the number of parts: a refused 'a/' * 20000 + 'x' (40 KB, as
    a script passing file text as a path might) took 3 GB and 2.7 s.

    Once that was fixed, root_run() still resolved every prefix of an absolute
    path anew ('/' + 'x/' * 4000 took 17 s; 20000 parts, minutes), and a self
    symlink repeated under a deep directory cost a copy of the resolved names
    and a realpath of the whole path per repeat (8 s and 100 MB at 5000
    repeats). The kernel's own limits now bound both: a path longer than 4096
    bytes is refused, and so is an absolute path whose reading follows more
    than 40 symbolic links (a chain of 40 reads, as the OS opens it; 41 does
    not; a link a later '..' cancels still counts, as it does for the kernel).
    Such a refusal, or one whose quote would follow more than 40, quotes the
    path by its length only. An earlier version of this test asserted the
    20000-part paths quoted in full ('a/a/a/...', '<ws>/a/a/...'); none of
    their text is echoed now. Each refusal takes well under a second, and the
    child's peak RSS grows by less than 16 MiB over all of them.

    The longest path Linux takes is 4095 bytes (PATH_MAX, 4096, counts the
    terminating NUL); an earlier version of this change took a 4096-byte path
    and called 4096 the limit. A 4096-byte path is now refused by its length,
    and the message says "longer than 4095 bytes" (this test said 4096).

    Those numbers are Linux's, not every OS's, and ws applies them on every
    platform, so the two messages no longer call them "the OS limit": they say
    "ws's limit (Linux's PATH_MAX)" and "ws's limit (Linux's ELOOP count)". The
    same paths are refused, by their length."""
    real = tmp_path.resolve() / "ws"
    (real / "src").mkdir(parents=True)
    (real / "src" / "a.py").write_text("needle\n")
    link = tmp_path.resolve() / "linked"
    link.symlink_to(real)
    chain = "chain" + "/cccccccccc" * 300
    (real / chain).mkdir(parents=True)
    (real / chain / "L").symlink_to(".")
    for k in range(41):  # z0 -> z1 -> ... -> z40 -> the root: 41 links from z0
        (tmp_path / f"z{k}").symlink_to(real if k == 40 else tmp_path / f"z{k + 1}")
    (tmp_path / "elsewhere").mkdir()
    for k in range(40):  # y0 -> ... -> y39 -> elsewhere: 40 links, not to the root
        (tmp_path / f"y{k}").symlink_to(tmp_path / ("elsewhere" if k == 39 else f"y{k + 1}"))
    z0, z1, y0 = (str(tmp_path.resolve() / name) for name in ("z0", "z1", "y0"))
    if sys.platform.startswith("linux"):  # Linux's own numbers, which ws's limits copy
        assert os.path.isfile(z1 + "/src/a.py")
        for over in (z0 + "/src/a.py", y0 + "/../z1/src/a.py", z1 + "/../z1/src/a.py"):  # 41; 40 + 40
            with pytest.raises(OSError) as loop:
                os.stat(over)
            assert loop.value.errno == errno.ELOOP, over
        for path, why in (("/" + "x/" * 2047, errno.ENOENT), ("/" + "x/" * 2047 + "y", errno.ENAMETOOLONG)):
            with pytest.raises(OSError) as long:  # 4095 bytes, then 4096
                os.stat(path)
            assert long.value.errno == why, len(path)
    n = 20000
    climb = "../" * str(real).count("/")
    repeats = (4095 - len(str(link) + "/" + chain + "/x")) // 2  # within 4095 bytes
    assert repeats > 40
    long_text = "longer than 4095 bytes, ws's limit (Linux's PATH_MAX)"
    too_many = "follows more than 40 symbolic links, ws's limit (Linux's ELOOP count)"
    nv = "not a visible workspace file"
    cases = [  # (verb, path, the reason, quoted by its length)
        ("read", "a/" * n + "x", long_text, True),
        ("search", "a/" * n + "x", long_text, True),
        ("read", "src/" * n + "x", long_text, True),
        ("read", "src/../" * n + "src/a.py", long_text, True),
        ("read", climb + str(link).lstrip("/") + "/" + "a/" * n + "x", long_text, True),
        ("read", "/" + "x/" * n, long_text, True),
        ("search", "/" + "x/" * n, long_text, True),
        ("read", "/" + "x/" * 2047 + "y", long_text, True),  # 4096 bytes
        ("read", "/" + "x/" * 2047, "outside the workspace", False),  # 4095 bytes
        ("read", chain + "/L" * n + "/x", long_text, True),
        ("read", chain + "/L" * repeats + "/x", nv, True),
        ("read", str(link) + "/" + chain + "/L" * repeats + "/x", nv, True),
        ("search", str(real) + "/" + chain + "/L" * repeats, nv, True),
        ("read", z0 + "/src/a.py", too_many, True),
        ("read", y0 + "/../z1/src/a.py", too_many, True),  # a cancelled link counts
        ("read", z1 + "/../z1/src/a.py", "outside the workspace", True),  # in the quote too
        ("read", z1 + "/src/a.py", None, False),
        ("read", z1 + "/missing.py", nv, False),
    ]
    script = ("import json, resource, sys, time\n"
              "def peak():\n"
              "    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss\n"
              "    return r // 1024 if sys.platform == 'darwin' else r\n"
              "before = peak()\n"
              f"for verb, path in json.loads({json.dumps(json.dumps([c[:2] for c in cases]))}):\n"
              "    start = time.monotonic()\n"
              "    try:\n"
              "        out = repr(ws.read(path) if verb == 'read' else ws.search('needle', path))\n"
              "    except PermissionError as exc:\n"
              "        out = str(exc)\n"
              "    print(round(time.monotonic() - start, 3), out, flush=True)\n"
              "print('grew', peak() - before)\n")
    proc = _ws_child(tmp_path, real, ["src/a.py"], script)
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.decode().splitlines()
    assert len(lines) == len(cases) + 1, lines
    for (verb, path, why, by_length), line in zip(cases, lines):
        seconds, out = line.split(" ", 1)
        assert float(seconds) < 0.5, (verb, len(path), line[:200])
        if why is None:
            assert out == "'needle'", line[:200]
            continue
        quote = f"<a path of {len(path.encode())} bytes>" if by_length else repr(
            "<ws>" + path[len(z1):] if path.startswith(z1) else path)
        assert out.startswith(f"ws.{verb}({quote}): {why}"), (verb, len(path), line[:200])
        assert str(tmp_path.resolve()).lstrip("/") not in out, line[:200]
    grew_kib = int(lines[-1].split()[1])
    assert grew_kib < 16 * 1024, lines[-1]


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks are POSIX only")
def test_ws_refusal_through_links_into_a_deep_directory_is_bounded(tmp_path):
    """Within the byte and link limits, a Walk in an earlier version of this
    change looked each name up by its whole resolved path, so a symlink into a
    directory chain about 1,960 levels deep (4,000 bytes) cost some two million
    part lookups each time it was followed: '<d>/L/..' * 39 + '/L/x' (40 links,
    under 300 bytes) took 10 s to refuse, and 69 s on a loaded machine. A Walk
    now stops past 262,144 lookups, and the path is refused and quoted by its
    length only, as past the other two limits. Each refusal here takes well
    under a second; a read through a link to the root still reads."""
    real = tmp_path.resolve() / "ws"
    (real / "src").mkdir(parents=True)
    (real / "src" / "a.py").write_text("needle\n")
    d = str(tmp_path.resolve())
    base = d + "/vb"
    chain = base + "/a" * ((4000 - len(base)) // 2)
    assert len(chain) <= 4000
    for k in range(len(base), len(chain) + 1, 2):  # os.makedirs recurses once per level
        os.mkdir(chain[:k])
    os.symlink(chain, d + "/L")
    os.symlink(chain, str(real / "L"))
    os.symlink(real, d + "/lr")
    budget = "takes more than 262144 name lookups to resolve, ws's limit"
    nv = "not a visible workspace file"
    cases = [  # (verb, path, the reason, quoted by its length)
        ("read", d + "/L/.." * 39 + "/L/x", budget, True),
        ("read", d + "/L/.." * 39 + "/L" + "/q" * 1500, budget, True),
        ("search", d + "/L/.." * 39 + "/L", budget, True),
        ("read", d + "/L/x", budget, True),
        ("read", "L/../" * 39 + "L/x", nv, True),
        ("search", "L/../" * 39 + "L/x", nv, True),
        ("read", d + "/lr/src/a.py", None, False),
        ("read", d + "/lr/missing.py", nv, False),
    ]
    script = ("import json, time\n"
              f"for verb, path in json.loads({json.dumps(json.dumps([c[:2] for c in cases]))}):\n"
              "    start = time.monotonic()\n"
              "    try:\n"
              "        out = repr(ws.read(path) if verb == 'read' else ws.search('needle', path))\n"
              "    except PermissionError as exc:\n"
              "        out = str(exc)\n"
              "    print(round(time.monotonic() - start, 3), out, flush=True)\n")
    try:
        proc = _ws_child(tmp_path, real, ["src/a.py"], script)
    finally:  # bottom up: shutil.rmtree recurses once per level before Python 3.13
        for k in range(chain.count("/a")):
            os.rmdir(chain[:len(chain) - 2 * k])
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.decode().splitlines()
    assert len(lines) == len(cases), lines
    for (verb, path, why, by_length), line in zip(cases, lines):
        seconds, out = line.split(" ", 1)
        assert float(seconds) < 0.5, (verb, len(path), line[:200])
        if why is None:
            assert out == "'needle'", line[:200]
            continue
        quote = f"<a path of {len(path.encode())} bytes>" if by_length else repr("<ws>/missing.py")
        assert out.startswith(f"ws.{verb}({quote}): {why}"), (verb, len(path), line[:200])
        assert d.lstrip("/") not in out, line[:200]


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks are POSIX only")
def test_ws_byte_and_link_limits_are_called_ws_limits_not_the_os(tmp_path):
    """The byte and link limits are Linux's numbers (4095
    bytes, PATH_MAX counting the terminating NUL; 40 links, the ELOOP count),
    and ws applies them on every platform, but both refusals said "the OS
    limit" and the docs called them the kernel's. Another OS may take other
    numbers, so a refusal there could name a limit the OS does not have. The
    refusals now call them ws's limits, taken from Linux's PATH_MAX and ELOOP
    count; the docs say the same, and the TOOL-SDK example is the message ws
    prints."""
    from ctx import codeeval
    real = tmp_path.resolve() / "ws"
    (real / "src").mkdir(parents=True)
    (real / "src" / "a.py").write_text("needle\n")
    for k in range(41):  # z0 -> z1 -> ... -> z40 -> the root: 41 links from z0
        (tmp_path / f"z{k}").symlink_to(real if k == 40 else tmp_path / f"z{k + 1}")
    z0 = str(tmp_path.resolve() / "z0")
    long_path, chained = "/" + "x" * 4999, z0 + "/src/a.py"
    calls = [[verb, path] for path in (long_path, chained) for verb in ("read", "search")]
    script = ("import json\n"
              f"for verb, path in json.loads({json.dumps(json.dumps(calls))}):\n"
              "    try:\n"
              "        print(repr(ws.read(path) if verb == 'read' else ws.search('needle', path)))\n"
              "    except PermissionError as exc:\n"
              "        print(exc)\n")
    proc = _ws_child(tmp_path, real, ["src/a.py"], script)
    assert proc.returncode == 0, proc.stderr
    long_why = "longer than 4095 bytes, ws's limit (Linux's PATH_MAX)"
    links_why = "follows more than 40 symbolic links, ws's limit (Linux's ELOOP count)"
    chained_quote = f"<a path of {len(chained.encode())} bytes>"
    assert proc.stdout.decode().splitlines() == [
        f"ws.read(<a path of 5000 bytes>): {long_why}",
        f"ws.search(<a path of 5000 bytes>): {long_why}",
        f"ws.read({chained_quote}): {links_why}",
        f"ws.search({chained_quote}): {links_why}",
    ]
    tool_sdk = _flat((ROOT / "docs/TOOL-SDK.md").read_text())
    readme = _flat((ROOT / "contrib/ctx-agy/README.md").read_text())
    assert f"`ws.read(<a path of 5000 bytes>): {long_why}`" in tool_sdk
    for name, text in (("TOOL-SDK.md", tool_sdk), ("README.md", readme),
                       ("codeeval", _flat(codeeval.__doc__ or "")), ("WS_BOOTSTRAP", codeeval.WS_BOOTSTRAP)):
        assert "the OS limit" not in text and "the kernel's" not in text, name
        assert "Linux's PATH_MAX" in text and "ELOOP count" in text, name


def test_ws_checks_a_path_length_once_before_any_quote(tmp_path):
    """In an earlier version of this change, shown() began with its own check of
    a path's length, which no caller could reach: norm() refuses an over-long
    path before any refusal quotes it, and refused() runs only after norm()
    returned. The dead check is gone and norm() is the one place that reads
    MAX_BYTES. Each way a refusal quotes a path (outside, absolute or by a
    climb; inside but not listed) still refuses an over-long path by its
    length."""
    import ast

    from ctx import codeeval

    readers = set()  # the functions that read MAX_BYTES

    def visit(node, owner):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, child.name)
                continue
            if (isinstance(child, ast.Name) and child.id == "MAX_BYTES"
                    and isinstance(child.ctx, ast.Load)):
                readers.add(owner)
            visit(child, owner)

    visit(ast.parse(codeeval.WS_BOOTSTRAP), "<module>")
    assert readers == {"norm"}
    real = tmp_path.resolve() / "ws"
    (real / "src").mkdir(parents=True)
    (real / "src" / "a.py").write_text("needle\n")
    paths = ["/" + "x/" * 2048, "../" * 1366, "src/" + "a" * 4100, str(real) + "/" + "b" * 4100]
    script = ("import json\n"
              f"for path in json.loads({json.dumps(json.dumps(paths))}):\n"
              "    for call in (ws.read, lambda p: ws.search('needle', p)):\n"
              "        try:\n"
              "            print(repr(call(path)))\n"
              "        except PermissionError as exc:\n"
              "            print(exc)\n")
    proc = _ws_child(tmp_path, real, ["src/a.py"], script)
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.decode().splitlines()
    assert len(lines) == 2 * len(paths), lines
    for k, line in enumerate(lines):
        path, verb = paths[k // 2], ("read", "search")[k % 2]
        assert len(path.encode()) > 4095
        quote = f"<a path of {len(path.encode())} bytes>"
        assert line.startswith(f"ws.{verb}({quote}): longer than 4095 bytes"), line[:200]


@pytest.mark.parametrize("query", ["fails last", "fails last | top 3"])
def test_plan_q_pipe_says_why_fails_last_is_empty(state_home, workspace_dir, query):
    """`ctx q` and ToolSession.query say that no test run was captured, that
    the surface runs no tests, and the command to run; a plan's q.pipe over the
    same stage returned a bare "0 rows" to ctx_investigate, the MCP investigate
    op and `ctx plan`. `ctx plan` (tier cli) can run a test.run node, so it no
    longer calls itself a read-only surface
    (test_cli_plan_q_pipe_names_a_test_run_node); and the conclusion line
    printed "none — no failing test locates in a changed symbol", which read as
    "no failing tests" when there was no run to read."""
    from ctx.mcp import dispatch_bounded
    from ctx.plan_exec import execute_plan

    (workspace_dir / "tests").mkdir()
    (workspace_dir / "tests" / "test_a.py").write_text("def test_a():\n    assert False\n")
    plan = {"version": "ctx.plan/v1", "objective": {"kind": "survey", "question": "q"},
            "budget": {"wall_seconds": 60},
            "steps": [{"id": "f", "op": "q.pipe", "args": {"query": query}}]}
    outs = {"ToolSession.investigate": run(ToolSession(workspace_dir).investigate(plan))}
    ws = make_ws(workspace_dir)
    store = make_store(ws, state_home)
    try:
        outs["MCP investigate"] = dispatch_bounded(ws, store, {"op": "investigate",
                                                              "options": {"plan": plan}})
        outs["ctx plan"], _code = execute_plan(ws, store, plan, tier="cli")
        assert store.db.execute("SELECT COUNT(*) FROM objects WHERE kind='run'").fetchone()[0] == 0
    finally:
        store.close()
    for surface, out in outs.items():
        note = (READ_ONLY_NO_RUN if surface != "ctx plan" else CLI_PLAN_NO_RUN)
        assert f"  f · q.pipe · engine q · 0 rows after stage 1 (fails): {note}\n" in out, (surface, out)
        assert f"conclusion candidates (census): 0\n  none — f: {note}\n" in out, (surface, out)
        assert "no failing test locates" not in out, (surface, out)


#: What a q.pipe `fails last` with no captured run says on an observe-only
#: surface (MCP investigate, ToolSession.investigate, ctx_investigate) ...
READ_ONLY_NO_RUN = ("no captured test run (this read-only surface does not run tests) — run: "
                    "ctx run -- python -m pytest tests -q, then re-run this query")
#: ... and in a plan that may run commands (`ctx plan run`, tier cli).
CLI_PLAN_NO_RUN = ("no captured test run (a q.pipe node does not run tests) — add a test.run "
                   "node before it (command: python -m pytest tests -q), or run: ctx run -- "
                   "python -m pytest tests -q, then re-run this plan")


def test_cli_plan_q_pipe_names_a_test_run_node_not_a_read_only_surface(state_home, workspace_dir,
                                                                       tmp_path, monkeypatch):
    """Under `ctx plan run` the q.pipe note said "this read-only surface does
    not run tests" beside a test.run node of the same plan that ran the
    suite. A plan at tier cli now says the q.pipe node runs no tests and
    names a test.run node before it; both remedies it names work. A run that
    exists and has no failures keeps the plain conclusion line."""
    from _cli_harness import run_ctx_inproc

    (workspace_dir / "tests").mkdir()
    (workspace_dir / "tests" / "test_a.py").write_text("def test_a():\n    assert False\n")
    pytest_argv = [sys.executable, "-m", "pytest", "tests", "-q", "-p", "no:cacheprovider"]
    q_node = {"id": "f", "op": "q.pipe", "args": {"query": "fails last"}}
    t_node = {"id": "t", "op": "test.run", "args": {"command": " ".join(pytest_argv)}}

    def ctx(state, *argv):
        monkeypatch.setenv("CTX_STATE_HOME", str(tmp_path / state))
        return run_ctx_inproc(list(argv), cwd=workspace_dir)

    def plan_run(state, *steps):
        (workspace_dir / ".plan.json").write_text(json.dumps(
            {"version": "ctx.plan/v1", "objective": {"kind": "survey", "question": "q"},
             "budget": {"wall_seconds": 120}, "steps": list(steps)}))
        done = ctx(state, "plan", "run", ".plan.json")
        assert done.returncode == 0, done.stdout + done.stderr
        return done.stdout

    out = plan_run("first", q_node, t_node)
    assert f"  f · q.pipe · engine q · 0 rows after stage 1 (fails): {CLI_PLAN_NO_RUN}\n" in out
    assert f"  none — f: {CLI_PLAN_NO_RUN}\n" in out
    assert "read-only surface" not in out
    assert re.search(r"\n  t · test\.run · engine run-capture · 1 rows · run:\w+ · outcome fail", out)
    # The census is the failing_in_changed join. When it ran
    # after the plan's test.run captured a run, an empty census is that run's
    # answer, not a missing run, and the line says so; f keeps its own note.
    # (A git workspace, so the join has a generation to read the run against.)
    import subprocess
    git_env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    for argv in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "base"]):
        subprocess.run(["git", *argv], cwd=workspace_dir, env=git_env, check=True)
    j_node = {"id": "j", "op": "evidence.join", "args": {"on": "failing_in_changed"}}
    out = plan_run("census", q_node, t_node, j_node)
    assert "· generation: unknown ·" not in out, out
    assert f"  f · q.pipe · engine q · 0 rows after stage 1 (fails): {CLI_PLAN_NO_RUN}\n" in out
    assert "  j · evidence.join · engine facts.sqlite · 0 rows\n" in out, out
    assert ("conclusion candidates (census): 0\n"
            "  none — no failing test locates in a changed symbol this generation\n") in out, out
    assert "  none — f:" not in out, out
    # A join that ran before any run was captured read none: f's note stays.
    out = plan_run("census-first", q_node, j_node, t_node)
    assert f"conclusion candidates (census): 0\n  none — f: {CLI_PLAN_NO_RUN}\n" in out, out
    # A test.run node whose command ran no test runner captured no test run, so
    # the census read none and f's note stays (an earlier version of this
    # change printed the plain line for any test.run node that succeeded).
    for command in ("exit 3", "pytset tests -q"):
        no_tests = {"id": "t", "op": "test.run", "args": {"command": command}}
        out = plan_run("no-tests-" + command.split()[0], q_node, no_tests, j_node)
        assert re.search(r"\n  t · test\.run · engine run-capture · 0 rows · run:\w+ · outcome fail", out), out
        assert f"conclusion candidates (census): 0\n  none — f: {CLI_PLAN_NO_RUN}\n" in out, out
    # The remedy it names first: a test.run node before the q.pipe.
    out = plan_run("second", t_node, q_node)
    assert "  f · q.pipe · engine q · 1 rows\n" in out and "no captured test run" not in out, out
    # The other: `ctx run -- <the suite>`, then the same plan again.
    assert ctx("third", "run", "--", *pytest_argv).returncode != 0
    out = plan_run("third", q_node, t_node)
    assert "  f · q.pipe · engine q · 1 rows\n" in out and "no captured test run" not in out, out
    # A captured run with no failures is real evidence: the plain line stays.
    (workspace_dir / "tests" / "test_a.py").write_text("def test_a():\n    assert True\n")
    out = plan_run("fourth", t_node, q_node)
    assert ("  f · q.pipe · engine q · 0 rows after stage 1 (fails): no failing tests in the "
            "latest captured pytest run\n") in out, out
    assert "  none — no failing test locates in a changed symbol this generation\n" in out
    # Whether t captured a test run is what the fact tier read from its output,
    # not the name of the profile that digested it. A passing suite run through
    # a wrapper script digests as text/v1, and a failing one capped at
    # max_capture_bytes as capped/v1; an earlier version of this change printed
    # f's note for both. Each captured a test run, so the plain line stays.
    plain = ("conclusion candidates (census): 0\n"
             "  none — no failing test locates in a changed symbol this generation\n")
    (workspace_dir / "rt.sh").write_text("#!/bin/sh\nexec " + " ".join(pytest_argv) + "\n")
    (workspace_dir / "rt.sh").chmod(0o755)
    for argv in (["add", "-A"], ["commit", "-qm", "wrapper"]):
        subprocess.run(["git", *argv], cwd=workspace_dir, env=git_env, check=True)
    wrapper = {"id": "t", "op": "test.run", "args": {"command": "./rt.sh"}}
    out = plan_run("wrapper", q_node, wrapper, j_node)
    assert re.search(r"\n  t · test\.run · engine run-capture · 0 rows · run:\w+ · outcome pass", out), out
    assert plain in out and "  none — f:" not in out, out
    (workspace_dir / "ctx.toml").write_text("version = 1\n[store]\nmax_capture_bytes = 4096\n")
    (workspace_dir / "tests" / "test_a.py").write_text(
        "def test_a():\n    print('z' * 20000)\n    assert False\n")
    for argv in (["add", "-A"], ["commit", "-qm", "capped"]):
        subprocess.run(["git", *argv], cwd=workspace_dir, env=git_env, check=True)
    out = plan_run("capped", q_node, t_node, j_node)
    assert re.search(r"\n  t · test\.run · engine run-capture · 1 rows · run:\w+ · outcome fail", out), out
    assert plain in out and "  none — f:" not in out, out
    # The fact tier reads a run with the detected runner
    # profile's extractor, and under any other profile (text/v1, capped/v1)
    # pytest's result lines only. A wrapper whose output has a runner's shape
    # (cargo's `test result: ok.`) captured a test run; a capped unittest
    # run, and a wrapper that prints only go test's passing `ok` line, read
    # no result, so they captured none and f's note stays, as
    # docs/EVIDENCE-PLANS.md says.
    def wrapped(label, script):
        (workspace_dir / "rt.sh").write_text("#!/bin/sh\n" + script)
        for argv in (["add", "-A"], ["commit", "-qm", label]):
            subprocess.run(["git", *argv], cwd=workspace_dir, env=git_env, check=True)
        return plan_run(label, q_node, wrapper, j_node)

    out = wrapped("cargo-ok", "printf 'running 1 test\\ntest t ... ok\\n\\ntest result: ok. 1 passed; "
                              "0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s\\n'\n")
    assert plain in out and "  none — f:" not in out, out
    out = wrapped("go-ok", "printf 'ok  \\texample.com/m/pkg\\t0.012s\\n'\n")
    assert re.search(r"\n  t · test\.run · engine run-capture · 0 rows · run:\w+ · outcome pass", out), out
    assert f"conclusion candidates (census): 0\n  none — f: {CLI_PLAN_NO_RUN}\n" in out, out
    (workspace_dir / "tests" / "test_a.py").write_text(
        "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n"
        "        print('z' * 20000)\n        self.fail('boom')\n")
    for argv in (["add", "-A"], ["commit", "-qm", "capped-unittest"]):
        subprocess.run(["git", *argv], cwd=workspace_dir, env=git_env, check=True)
    unittest_node = {"id": "t", "op": "test.run",
                     "args": {"command": f"{sys.executable} -m unittest discover -s tests"}}
    out = plan_run("capped-unittest", q_node, unittest_node, j_node)
    assert re.search(r"\n  t · test\.run · engine run-capture · 0 rows · run:\w+ · outcome fail", out), out
    assert f"conclusion candidates (census): 0\n  none — f: {CLI_PLAN_NO_RUN}\n" in out, out


def test_plan_validation_knows_the_fact_stages_in_a_fresh_process(state_home):
    """A plan was checked against the q stages loaded so far: in a fresh
    process `fails last` was rejected as an unknown stage, and once any query
    had imported ctx.facts the same plan was accepted. ctx.facts registers
    four stages; each is checked in a process of its own, so a stage whose
    registration is lost is rejected here as unknown."""
    child = ("import json, sys\n"
             "from ctx.plan_ir import parse_plan, validate_plan\n"
             "assert 'ctx.facts' not in sys.modules\n"
             "doc = {'version': 'ctx.plan/v1', 'objective': {'kind': 'survey', 'question': 'q'},\n"
             "       'budget': {'wall_seconds': 60},\n"
             "       'steps': [{'id': 'f', 'op': 'q.pipe', 'args': {'query': sys.argv[1]}}]}\n"
             "print(json.dumps([r.render() for r in validate_plan(parse_plan(doc))]))\n")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src") + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    import subprocess

    def fresh(query: str) -> list[str]:
        proc = subprocess.run([sys.executable, "-c", child, query], env=env, capture_output=True,
                              text=True, check=False, timeout=120)
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)

    stages = {"fails": "fails last",
              "in-changed": "fails last | in-changed",
              "decls": "decls --kind class",
              "shared-cause": "fails last | shared-cause"}
    assert {stage: fresh(query) for stage, query in stages.items()} == {stage: [] for stage in stages}
    # The check is real: a stage no module registers is still rejected.
    [rejection] = fresh("fails last | no-such-stage")
    assert rejection.startswith("bad_args [f]: ctx q: unknown stage 'no-such-stage' (stage 2)")


#: The native builtins a contained run keeps, as google-antigravity 0.1.24 names them.
NATIVE_KEPT = {
    "command-output": ["create_file", "edit_file", "finish", "view_file"],
    "full": ["create_file", "edit_file", "finish"],
    "code": ["create_file", "edit_file", "finish"],
}


@pytest.mark.parametrize("profile", PROFILES)
def test_contained_run_keeps_only_the_native_builtins_it_names(shim, fake_sdk, state_home,
                                                               workspace_dir, monkeypatch, profile):
    """Switching off RUN_COMMAND (and the file views ctx replaces) left the
    rest of 0.1.24's default set on, each allowed by the wildcard rule:
    search_web and read_url_content (workspace content out to the network),
    invoke_subagent, run_workflow and schedule (work outside ctx's tools) and
    generate_image. The README listed ASK_QUESTION, which 0.1.24 never
    enables. Contained, only the named builtins are on, also when a later SDK
    adds one."""
    for builtins in (sdk.BuiltinTools, sdk.later_builtins(TELEPORT="teleport")):
        sdk.install(monkeypatch, fake_sdk, builtins=builtins)
        assert run(shim.run("hi", workspace_dir, "m", 30.0, True, profile=profile))["error"] == ""
        caps = fake_sdk["capabilities"]
        assert sorted(sdk.resolve_active_tools(caps, builtins)) == NATIVE_KEPT[profile]
        assert caps.enable_subagents is False
        for tool in NATIVE_KEPT[profile]:
            assert sdk.decide(fake_sdk["policies"], tool) == (True, "")
    assert {p: sorted(getattr(sdk.BuiltinTools, n).value for n in names)
            for p, names in shim.NATIVE_BUILTINS.items()} == NATIVE_KEPT
    readme = _flat((ROOT / "contrib/ctx-agy/README.md").read_text())
    assert ("A contained run keeps these native builtins and no others: `create_file`, `edit_file` "
            "and `finish` in every profile, and `view_file` in `command-output`.") in readme
    for off in ("search_web", "read_url_content", "invoke_subagent", "run_workflow", "schedule",
                "generate_image", "ask_question"):
        assert f"`{off}`" in readme
    assert "ASK_QUESTION and FINISH remain native" not in readme
    tool_sdk = _flat((ROOT / "docs/TOOL-SDK.md").read_text())
    assert "keeps only the native `create_file`, `edit_file` and `finish`" in tool_sdk


def test_docs_list_the_tools_each_profile_composes(shim, state_home, workspace_dir):
    """The README said `command-output` replaced RUN_COMMAND with "three
    asynchronous tools" (make_tools returns seven), presented ctx_query as
    something `full` adds, and said 0.1.24 "never enables" ask_question for an
    autonomous agent, which enabled_tools can do (the SDK only logs a
    warning). Each doc's list is the code's, under each flag."""
    def tools(profile, **flags):
        return {t.__name__ for t in shim.make_tools(workspace_dir, profile=profile, **flags)}

    def named(text):
        return set(re.findall(r"`([a-z]+_[a-z_]+)`", text))

    co, full = tools("command-output"), tools("full")
    assert tools("command-output", navigation=False) == co - {"ctx_navigate"}
    assert tools("command-output", composition=False) == co - {"ctx_query", "ctx_investigate"}
    raw = (ROOT / "contrib/ctx-agy/README.md").read_text()
    section = raw.split("## What it replaces\n", 1)[1].split("\n## ", 1)[0]
    paragraphs = [_flat(p) for p in section.split("\n\n")]
    readme_co = next(p for p in paragraphs if p.startswith("The default `command-output` profile"))
    readme_full = next(p for p in paragraphs if p.startswith("Use `--tool-profile full`"))
    assert named(readme_co) == co | {"view_file"}  # ctx's tools, and the native view it keeps
    assert "`ctx_navigate` unless `--no-navigation`" in readme_co
    assert re.search(r"`ctx_query` [^`]*and `ctx_investigate` [^`]*unless `--no-composition`", readme_co)
    assert named(readme_full) == full - co  # only what full adds
    tool_sdk = _flat((ROOT / "docs/TOOL-SDK.md").read_text())
    sdk_co = tool_sdk.split("Its `command-output` profile", 1)[1].split("the native `view_file` stays.", 1)[0]
    assert named(sdk_co) == co - {"run_command"}  # "replaces command execution"
    assert "`ctx_navigate` (not with `--no-navigation`)" in sdk_co
    assert "`ctx_query` and `ctx_investigate` (not with `--no-composition`)" in sdk_co
    sdk_full = tool_sdk.split("`--tool-profile full` also replaces", 1)[1].split(".", 1)[0]
    assert named(sdk_full) == full - co
    # ask_question: out of 0.1.24's default set and not in NATIVE_BUILTINS
    # (the real 0.1.24's enabled_tools can switch it on; checked offline).
    assert "ask_question" not in sdk.DEFAULT
    assert all("ASK_QUESTION" not in names for names in shim.NATIVE_BUILTINS.values())
    readme = _flat(raw)
    assert ("0.1.24 leaves `ask_question` out of its default set, and `NATIVE_BUILTINS` does not "
            "list it, so no profile has it.") in readme
    assert "never enables" not in readme


def test_uncontained_run_keeps_the_sdk_default_builtins(shim, fake_sdk, state_home, workspace_dir):
    """--no-contain stays the native baseline: 0.1.24's default set."""
    run(shim.run("hi", workspace_dir, "m", 30.0, False))
    assert sorted(sdk.resolve_active_tools(fake_sdk["capabilities"])) == sorted(sdk.DEFAULT)
    assert sdk.DEFAULT == ("view_file", "create_file", "edit_file", "run_command",
                           "invoke_subagent", "run_workflow", "generate_image", "search_web",
                           "read_url_content", "schedule", "finish")


def test_launcher_refuses_the_code_profile_with_no_contain(shim, fake_sdk, state_home, workspace_dir,
                                                           monkeypatch, capsys):
    """`--tool-profile code --no-contain` passed the launcher's check and ran
    the native baseline (no ctx_code) under the label `code`."""
    for extra in ((), ("--approve-commands",)):
        fake_sdk.clear()
        monkeypatch.setattr(sys, "argv", ["ctx-agy", "-p", "hi", "--add-dir", str(workspace_dir),
                                          "--tool-profile", "code", "--no-contain", *extra])
        with pytest.raises(SystemExit) as exit_info:
            shim.main()
        assert exit_info.value.code == 2, extra
        err = " ".join(capsys.readouterr().err.split())
        assert shim.uncontained_code_refusal() in err and "policies" not in fake_sdk, extra
    readme = _flat((ROOT / "contrib/ctx-agy/README.md").read_text())
    assert "It also refuses `--tool-profile code` with `--no-contain` (exit 2)" in readme
