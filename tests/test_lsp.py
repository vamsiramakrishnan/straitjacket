"""The language-server tier: a JSON-RPC stdio client that answers the
semantic questions a parser cannot (definition across files, references,
hover), fail-open and disclosed.

The fake server in tests/fake_lsp_server.py is registered through
CTX_LSP_SERVERS so the tests never depend on a real server; a real one
(pyright) is exercised only when it is on PATH.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

FAKE = Path(__file__).with_name("fake_lsp_server.py")


@pytest.fixture()
def fake_registry(monkeypatch):
    monkeypatch.setenv("CTX_LSP_SERVERS", json.dumps({"python": [[sys.executable, str(FAKE)]]}))
    monkeypatch.setenv("CTX_LSP_SETTLE_S", "0")  # the fake never publishes diagnostics


@pytest.fixture()
def ws(tmp_path):
    (tmp_path / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    (tmp_path / "mod.py").write_text("def hello(name):\n    return name\n\nprint(hello('x'))\n", encoding="utf-8")
    (tmp_path / "other.py").write_text("hello\n", encoding="utf-8")
    return tmp_path


def test_registry_override_and_server_lookup(fake_registry):
    from ctx.lsp import registry, server_for

    assert registry() == {"python": [[sys.executable, str(FAKE)]]}
    assert server_for("python")[1] == str(FAKE)
    assert server_for("go") is None  # not in the override table
    assert server_for(None) is None


def test_default_registry_names_every_skeleton_language(monkeypatch):
    monkeypatch.delenv("CTX_LSP_SERVERS", raising=False)
    from ctx.lsp import SERVERS
    from ctx.skeleton import _LANG_BY_EXT

    assert set(_LANG_BY_EXT.values()) <= set(SERVERS)


def test_definition_references_hover_through_the_client(fake_registry, ws):
    from ctx.lsp import query

    sites, server = query(ws, "mod.py", 4, 7, "definition")
    assert server == Path(sys.executable).name
    assert sites == [("mod.py", 1, "def hello(name):")]

    sites, _ = query(ws, "mod.py", 4, 7, "references")
    # Workspace-confined, deduplicated, sorted; the outside file is dropped.
    assert sites == [("mod.py", 1, "def hello(name):"), ("mod.py", 3, ""), ("other.py", 1, "hello")]

    text, _ = query(ws, "mod.py", 1, 5, "hover")
    assert text == "def hello(name: str) -> str"


def test_no_server_for_language_raises_lsperror(monkeypatch, ws):
    from ctx.lsp import LspError, query

    monkeypatch.setenv("CTX_LSP_SERVERS", json.dumps({"python": [["definitely-not-a-server-binary"]]}))
    with pytest.raises(LspError, match="no language server"):
        query(ws, "mod.py", 1, 5, "hover")


def test_crashing_server_is_a_disclosed_failure_not_a_hang(monkeypatch, ws, tmp_path):
    from ctx.lsp import LspError, query

    crash = tmp_path / "crash.py"
    crash.write_text("import sys; sys.exit(3)\n", encoding="utf-8")
    monkeypatch.setenv("CTX_LSP_SERVERS", json.dumps({"python": [[sys.executable, str(crash)]]}))
    with pytest.raises(LspError):
        query(ws, "mod.py", 1, 5, "hover", timeout=5)


def test_symbol_position_from_skeleton(state_home, ws):
    from ctx.lsp import symbol_position

    assert symbol_position(ws, "mod.py", "hello") == (1, 5)
    assert symbol_position(ws, "mod.py", "nope") is None


def test_cli_lsp_verb_renders_sites_and_engine(fake_registry, state_home, ws, capsys):
    from ctx.cli import main as cli_main

    rc = cli_main(["--workspace", str(ws), "lsp", "refs", "repo:mod.py:hello"])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.startswith("[ctx lsp refs ") and "engine lsp" in out
    assert "repo:mod.py:L1: def hello(name):" in out and "repo:other.py:L1: hello" in out

    rc = cli_main(["--workspace", str(ws), "lsp", "hover", "mod.py:1:5"])
    out = capsys.readouterr().out
    assert rc == 0 and "def hello(name: str) -> str" in out

    rc = cli_main(["--workspace", str(ws), "lsp", "def", "mod.py:4:7"])
    out = capsys.readouterr().out
    assert rc == 0 and "repo:mod.py:L1" in out


def test_cli_lsp_verb_without_a_server_exits_two(monkeypatch, state_home, ws, capsys):
    from ctx.cli import main as cli_main

    monkeypatch.setenv("CTX_LSP_SERVERS", json.dumps({}))
    rc = cli_main(["--workspace", str(ws), "lsp", "hover", "mod.py:1:5"])
    err = capsys.readouterr().err
    assert rc == 2 and "no language server" in err


@pytest.mark.skipif(shutil.which("pyright-langserver") is None, reason="pyright not on PATH")
def test_real_pyright_answers_references(monkeypatch, state_home, ws):
    monkeypatch.delenv("CTX_LSP_SERVERS", raising=False)
    from ctx.lsp import query

    sites, server = query(ws, "mod.py", 1, 5, "references", timeout=60)
    assert server == "pyright-langserver"
    assert ("mod.py", 1, "def hello(name):") in sites and ("mod.py", 4, "print(hello('x'))") in sites


def test_refs_ladder_uses_the_language_server_rung_and_discloses_it(fake_registry, state_home, ws, capsys):
    from ctx.cli import main as cli_main

    rc = cli_main(["--workspace", str(ws), "refs", "hello"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "engine lsp (" in out.splitlines()[0]
    assert "repo:other.py:L1: hello" in out


def test_refs_ladder_falls_through_when_the_tier_is_off(fake_registry, state_home, ws, capsys, monkeypatch):
    from ctx.cli import main as cli_main

    monkeypatch.setenv("CTX_LSP", "off")
    rc = cli_main(["--workspace", str(ws), "refs", "hello"])
    out = capsys.readouterr().out
    assert rc == 0 and "engine lsp" not in out.splitlines()[0]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups and flock")
@pytest.mark.parametrize("launcher,detached", [
    ("exit", False), ("wait", False), ("exit", True), ("reaped", False), ("denied", False),
])
def test_close_with_inherited_stdout(tmp_path, monkeypatch, launcher, detached):
    import fcntl
    import os
    import time

    from ctx.lsp import Client

    # The child holds a file lock while live, ignores TERM, and inherits stdout.
    # A release file and independent lifetime cap also clean it up on failure.
    child = """
import fcntl, pathlib, signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open('live', 'w') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    pathlib.Path('ready').touch()
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and not pathlib.Path('release').exists():
        time.sleep(.01)
"""
    launch = (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {child!r}], start_new_session={detached})\n"
        + ("time.sleep(10)\n" if launcher in ("wait", "denied") else "")
    )
    client = Client([sys.executable, "-c", launch], tmp_path)
    monkeypatch.setattr(client, "_initialize", lambda: client)
    client.__enter__()
    proc = client._proc
    try:
        deadline = time.monotonic() + 4
        while not (tmp_path / "ready").exists():
            assert time.monotonic() < deadline, "child did not acquire its lock"
            time.sleep(.01)
        if launcher == "reaped":
            proc.wait(timeout=2)
            monkeypatch.setattr(os, "killpg", lambda *_: pytest.fail("reused an unowned PGID"))
        elif launcher == "denied":
            def deny_signal(*_):
                raise PermissionError("fixture")
            monkeypatch.setattr(os, "killpg", deny_signal)
        elif launcher == "exit" and hasattr(os, "waitid"):
            while os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is None:
                assert time.monotonic() < deadline, "launcher did not exit"
                time.sleep(.01)
        started = time.monotonic()
        client.close()
        assert time.monotonic() - started < 5, "close waited for the child's lifetime cap"
        assert not client._reader.is_alive()
        assert proc.returncode is not None and proc.stdin.closed and proc.stdout.closed
        with (tmp_path / "live").open() as lock:
            if detached or launcher in ("reaped", "denied"):
                with pytest.raises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                # Delivery of SIGKILL can precede the child's final fd release.
                deadline = time.monotonic() + 1
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        assert time.monotonic() < deadline, "group member survived close"
                        time.sleep(.01)
    finally:
        (tmp_path / "release").touch()
        client.close()
        proc.kill()
        proc.wait(timeout=2)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX child signals")
@pytest.mark.parametrize("term_handler, exit_signal", [("SIG_DFL", "SIGTERM"), ("SIG_IGN", "SIGKILL")])
def test_close_with_custom_sigchld_reaps_direct_child(tmp_path, monkeypatch, term_handler, exit_signal):
    import os
    import signal

    from ctx.lsp import Client

    # Initialization replies only after the server has installed its TERM disposition.
    server = (
        "import runpy, signal, sys\n"
        f"signal.signal(signal.SIGTERM, signal.{term_handler})\n"
        "runpy.run_path(sys.argv[1], run_name='__main__')"
    )
    with Client([sys.executable, "-c", server, str(FAKE)], tmp_path) as client:
        proc = client._proc
        monkeypatch.setattr(os, "killpg", lambda *_: pytest.fail("signaled an unowned group"))
        previous = signal.signal(signal.SIGCHLD, lambda *_: None)
        try:
            client.close()
            assert proc.returncode == -getattr(signal, exit_signal)
            assert not client._reader.is_alive()
            assert proc.stdin.closed and proc.stdout.closed
        finally:
            signal.signal(signal.SIGCHLD, previous)
            proc.kill()
            proc.wait(timeout=2)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX nonblocking pipes")
def test_request_deadline_includes_blocked_stdin(tmp_path, monkeypatch):
    import time

    from ctx.lsp import Client, LspError

    client = Client([sys.executable, "-c", "import time; time.sleep(8)"], tmp_path)
    monkeypatch.setattr(client, "_initialize", lambda: client)
    client.__enter__()
    try:
        start = time.monotonic()
        with pytest.raises(LspError, match="stdin is blocked"):
            client.request("fixture", {"data": "x" * (2 * 1024 * 1024)}, timeout=.2)
        assert time.monotonic() - start < 2
        assert client._dead.is_set()  # the incomplete frame made the stream unusable
    finally:
        client.close()
