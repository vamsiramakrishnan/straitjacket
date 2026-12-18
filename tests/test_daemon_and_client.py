from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from conftest import make_ws
from ctx import daemon, hook
from ctx.native_hooks import render as render_native_hook

REPO = Path(__file__).resolve().parent.parent
SRC = str(REPO / "src")
CTX_CLIENT = REPO / "native" / "ctx-client" / "target" / "release" / "ctx-client"
REQUIRE_NATIVE = os.environ.get("CTX_REQUIRE_NATIVE") == "1"


def _sub_env(state_dir: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = SRC
    env["CTX_STATE_HOME"] = str(state_dir)
    if extra:
        env.update(extra)
    return env


def test_dispatch_hook_is_thread_safe_under_concurrency(tmp_path, state_home, monkeypatch):
    ws = make_ws(tmp_path)
    monkeypatch.setenv("CTX_STATE_HOME", str(state_home))

    def worker(i: int) -> tuple[dict, dict, dict]:
        allow_raw = json.dumps({
            "cwd": str(ws.root),
            "tool_name": "Bash",
            "tool_input": {"command": "git status"},
            "session_id": f"s-{i}",
        })
        deny_raw = json.dumps({
            "cwd": str(ws.root),
            "tool_name": "Read",
            "tool_input": {"file_path": str(ws.root / ".env")},
            "session_id": f"s-{i}",
        })
        big_raw = json.dumps({
            "cwd": str(ws.root),
            "tool_name": "Bash",
            "tool_input": {"command": f"echo item-{i}"},
            "tool_response": f"ITEM_{i}\n" + ("noise line\n" * 4000),
            "session_id": f"s-{i}",
        })
        res_allow = json.loads(hook.dispatch_hook("claude-code", "pre-tool-use", allow_raw))
        res_deny = json.loads(hook.dispatch_hook("claude-code", "pre-tool-use", deny_raw))
        res_big = json.loads(hook.dispatch_hook("claude-code", "post-tool-use", big_raw))
        return res_allow, res_deny, res_big

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(worker, range(16)))

    for idx, (res_allow, res_deny, res_big) in enumerate(outcomes):
        assert res_allow == {} or res_allow.get("hookSpecificOutput", {}).get("permissionDecision") == "allow"
        assert res_deny.get("hookSpecificOutput", {}).get("permissionDecision") in ("deny", "ask")
        hso = res_big.get("hookSpecificOutput", {})
        assert "updatedToolOutput" in hso or "additionalContext" in hso
        assert len(json.dumps(res_big)) < 25_000


def test_daemon_two_lane_isolation(tmp_path):
    ws = make_ws(tmp_path)
    state = daemon._EngineState(idle_seconds=60.0)
    entered = threading.Event()
    release = threading.Event()
    count_lock = threading.Lock()
    in_heavy = [0]

    def slow_heavy():
        with count_lock:
            in_heavy[0] += 1
            if in_heavy[0] >= daemon._HEAVY_WORKERS:
                entered.set()
        release.wait(timeout=5.0)

    try:
        heavy_futs = [state.heavy_pool.submit(slow_heavy) for _ in range(daemon._HEAVY_WORKERS)]
        assert entered.wait(timeout=2.0)

        payload = json.dumps({
            "cwd": str(ws.root),
            "tool_name": "Bash",
            "tool_input": {"command": "git status"},
        })
        t0 = time.perf_counter()
        resp = state.execute_request({
            "op": "hook",
            "flavor": "claude-code",
            "stage": "pre-tool-use",
            "payload_raw": payload,
        })
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert resp["ok"] is True
        assert elapsed_ms < 250.0
    finally:
        release.set()
        for f in heavy_futs:
            f.result(timeout=5.0)
        state.close()


def test_daemon_lifecycle_socket_perms_and_operations(tmp_path):
    ws = make_ws(tmp_path)
    sock_dir = tmp_path / "sockdir"
    sock_dir.mkdir(mode=0o700)
    sock_path = sock_dir / "daemon.sock"
    state_dir = tmp_path / "state"
    env = _sub_env(state_dir, {"CTX_TASK_CONTEXT_FILE": str(tmp_path / "task-ctx.json")})

    proc = subprocess.Popen(
        [sys.executable, "-P", "-m", "ctx", "daemon", "serve", "--socket", str(sock_path), "--idle-seconds", "30"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 5.0
        ping = None
        while time.monotonic() < deadline:
            if sock_path.exists():
                try:
                    ping = daemon.request({"op": "ping"}, socket_path=sock_path, timeout=1.0)
                    if ping.get("ok"):
                        break
                except (OSError, daemon.DaemonError):
                    pass
            time.sleep(0.01)
        assert ping is not None and ping["ok"] is True
        assert (sock_path.stat().st_mode & 0o777) == 0o600

        prompt_resp = daemon.request({
            "op": "hook",
            "flavor": "claude-code",
            "stage": "user-prompt-submit",
            "cwd": str(ws.root),
            "payload_raw": json.dumps({"prompt": "debug the failing check"}),
        }, socket_path=sock_path)
        assert prompt_resp["ok"] is True and prompt_resp["stdout"] == "{}\n"
        assert json.loads((tmp_path / "task-ctx.json").read_text())["query"] == "debug the failing check"

        run_resp = daemon.request({
            "op": "run",
            "cwd": str(ws.root),
            "argv": ["--workspace", str(ws.root), "run", "--passthrough", "--", shutil.which("printf") or "/usr/bin/printf", "hello-daemon\n"],
        }, socket_path=sock_path)
        assert run_resp["ok"] is True
        assert run_resp["exit_code"] == 0
        assert "hello-daemon" in run_resp["stdout"]

        assert daemon.stop_daemon(socket_path=sock_path) is True
        proc.wait(timeout=5.0)
        assert proc.returncode == 0
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5.0)


def test_the_daemon_acknowledges_a_run_before_it_starts_it(tmp_path):
    """A client that asks (`"ack": true`) hears that the daemon took its
    `ctx run` before the run starts, then the answer: a client that hears
    nothing knows the run never started. One that does not ask gets the
    answer alone, as before."""
    import socket

    ws = make_ws(tmp_path)
    sock_dir = tmp_path / "sockdir"
    sock_dir.mkdir(mode=0o700)
    sock_path = sock_dir / "daemon.sock"
    proc = subprocess.Popen(
        [sys.executable, "-P", "-m", "ctx", "daemon", "serve", "--socket", str(sock_path),
         "--idle-seconds", "30"],
        env=_sub_env(tmp_path / "state"), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                if daemon.request({"op": "ping"}, socket_path=sock_path, timeout=1.0).get("ok"):
                    break
            except (OSError, daemon.DaemonError):
                time.sleep(0.01)
        printf = shutil.which("printf") or "/usr/bin/printf"
        for ack in (True, False):
            req = {"op": "run", "cwd": str(ws.root),
                   "argv": ["--workspace", str(ws.root), "run", "--passthrough", "--", printf,
                            "hello-ack\n"]}
            if ack:
                req["ack"] = True
            conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            conn.settimeout(30.0)
            try:
                conn.connect(str(sock_path))
                daemon._send_frame(conn, req)
                first = daemon._receive_or_eof(conn)
                if ack:
                    assert first == {"accepted": True}
                    first = daemon._receive_or_eof(conn)
                assert first is not None and first["ok"] is True and first["exit_code"] == 0
                assert "hello-ack" in first["stdout"]
            finally:
                conn.close()
        assert daemon.stop_daemon(socket_path=sock_path) is True
        proc.wait(timeout=5.0)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5.0)


def test_rust_ctx_client_parity_unicode_and_fallback(tmp_path):
    if not CTX_CLIENT.is_file() and not REQUIRE_NATIVE:
        pytest.skip("native ctx-client not built (cargo build --release --manifest-path native/ctx-client/Cargo.toml)")
    assert CTX_CLIENT.is_file(), f"CTX_REQUIRE_NATIVE=1 but missing compiled binary: {CTX_CLIENT}"
    ws = make_ws(tmp_path)
    sock_dir = tmp_path / "sockdir"
    sock_dir.mkdir(mode=0o700)
    sock_path = sock_dir / "client.sock"
    state_dir = tmp_path / "state"
    env = _sub_env(state_dir, {
        "CTX_DAEMON_SOCKET": str(sock_path),
        "CTX_PYTHON_BIN": sys.executable,
    })

    proc = subprocess.Popen(
        [sys.executable, "-P", "-m", "ctx", "daemon", "serve", "--socket", str(sock_path), "--idle-seconds", "30"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                if daemon.request({"op": "ping"}, socket_path=sock_path, timeout=0.5).get("ok"):
                    break
            except (OSError, daemon.DaemonError):
                time.sleep(0.01)

        cases = [
            ("pre-tool-use", {"cwd": str(ws.root), "tool_name": "Bash", "tool_input": {"command": "git status"}}),
            ("pre-tool-use", {"cwd": str(ws.root), "tool_name": "Bash", "tool_input": {"command": "grep -rn ✓ src"}}),
            ("post-tool-use", {
                "cwd": str(ws.root),
                "tool_name": "Bash",
                "tool_input": {"command": "pytest -q"},
                "tool_response": "Unicode 🚀 café\n" + ("repeated line ✓\n" * 3000),
            }),
        ]
        for stage, obj in cases:
            raw = json.dumps(obj, ensure_ascii=False)
            c_res = subprocess.run(
                [str(CTX_CLIENT), "--socket", str(sock_path), "hook", "claude-code", stage],
                input=raw, capture_output=True, text=True, env=env, cwd=str(ws.root), timeout=10,
            )
            p_res = subprocess.run(
                [sys.executable, "-P", "-m", "ctx", "hook", "claude-code", stage],
                input=raw, capture_output=True, text=True, env=env, cwd=str(ws.root), timeout=10,
            )
            assert c_res.returncode == 0
            assert p_res.returncode == 0
            assert json.loads(c_res.stdout) == json.loads(p_res.stdout)

        daemon.stop_daemon(socket_path=sock_path)
        proc.wait(timeout=5.0)

        # Verify transparent fallback when socket is gone and autostart is disabled.
        missing = sock_dir / "missing.sock"
        fb_env = dict(env, CTX_DAEMON_NO_AUTOSTART="1")
        raw = json.dumps(cases[1][1], ensure_ascii=False)
        fb = subprocess.run(
            [str(CTX_CLIENT), "--socket", str(missing), "hook", "claude-code", "pre-tool-use"],
            input=raw, capture_output=True, text=True, env=fb_env, cwd=str(ws.root), timeout=10,
        )
        direct = subprocess.run(
            [sys.executable, "-P", "-m", "ctx", "hook", "claude-code", "pre-tool-use"],
            input=raw, capture_output=True, text=True, env=fb_env, cwd=str(ws.root), timeout=10,
        )
        assert fb.returncode == 0
        assert fb.stdout == direct.stdout
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5.0)


def test_hermes_and_js_bridge_use_daemon_socket_without_subprocess(tmp_path, monkeypatch):
    ws = make_ws(tmp_path)
    (ws.root / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    sock_dir = tmp_path / "sockdir"
    sock_dir.mkdir(mode=0o700)
    sock_path = sock_dir / "bridge.sock"
    state_dir = tmp_path / "state"
    env = _sub_env(state_dir)

    proc = subprocess.Popen(
        [sys.executable, "-P", "-m", "ctx", "daemon", "serve", "--socket", str(sock_path), "--idle-seconds", "30"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                if daemon.request({"op": "ping"}, socket_path=sock_path, timeout=0.5).get("ok"):
                    break
            except (OSError, daemon.DaemonError):
                time.sleep(0.01)

        # Hermes bridge: set CTX_ARGV to nonexistent binary to prove socket path ran.
        hermes_path = ws.root / "hermes_plugin.py"
        hermes_path.write_text(render_native_hook("hermes", "/nonexistent-ctx-binary"), encoding="utf-8")
        spec = importlib.util.spec_from_file_location("hermes_daemon_test", hermes_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        hooks = {}

        class _Ctx:
            def register_hook(self, name, cb):
                hooks[name] = cb

        mod.register(_Ctx())
        monkeypatch.chdir(ws.root)
        monkeypatch.setenv("CTX_DAEMON_SOCKET", str(sock_path))
        res = hooks["pre_tool_call"]("terminal", {"command": "find . -type f"})
        assert res["action"] == "modify" and "ctx" in res["args"]["command"]
        post = hooks["transform_tool_result"]("terminal", {}, "repeated line\n" * 4000)
        assert post is not None and len(post) < 40_000

        # JS bridge (omp): prove socket path runs with nonexistent binary.
        node = shutil.which("node")
        if node:
            omp_path = ws.root / "omp.mjs"
            omp_path.write_text(render_native_hook("omp", "/nonexistent-ctx-binary"), encoding="utf-8")
            script = ws.root / "test_omp.mjs"
            script.write_text(
                """
import assert from 'node:assert/strict';
const mod = await import(process.argv[2]);
const hooks = {};
mod.default({ on: (name, cb) => hooks[name] = cb });
const pre = await hooks.tool_call({ toolName: 'bash', input: { command: 'find . -type f' }, toolCallId: 'c1' }, { cwd: process.cwd() });
assert.equal(pre.action, undefined);
assert.match(pre.input.command, /ctx/);
const large = 'raw line\\n'.repeat(4000);
const post = await hooks.tool_result({ toolName: 'bash', input: {}, content: [{ type: 'text', text: large }] }, { cwd: process.cwd() });
assert.ok(post.content[0].text.length < large.length);
                """,
                encoding="utf-8",
            )
            js_env = dict(os.environ, CTX_DAEMON_SOCKET=str(sock_path))
            res_js = subprocess.run([node, str(script), omp_path.as_uri()], cwd=ws.root, env=js_env, text=True, capture_output=True, timeout=15)
            assert res_js.returncode == 0, res_js.stderr
    finally:
        daemon.stop_daemon(socket_path=sock_path)
        if proc.poll() is None:
            proc.wait(timeout=5.0)


def test_rust_ctx_client_cli_run_get_search_parity_and_fallback(tmp_path):
    if not CTX_CLIENT.is_file() and not REQUIRE_NATIVE:
        pytest.skip("native ctx-client not built (cargo build --release --manifest-path native/ctx-client/Cargo.toml)")
    assert CTX_CLIENT.is_file(), f"CTX_REQUIRE_NATIVE=1 but missing compiled binary: {CTX_CLIENT}"
    ws = make_ws(tmp_path)
    (ws.root / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    (ws.root / "emit_noise.py").write_text(
        "for i in range(600):\n"
        "    print(f'ok line {i:04d} padding padding padding padding padding')\n"
        "print('FAILED NEEDLE_Z9K2 assertion mismatch')\n",
        encoding="utf-8",
    )
    sock_dir = tmp_path / "sockdir"
    sock_dir.mkdir(mode=0o700)
    sock_path = sock_dir / "cli_run.sock"
    state_dir = tmp_path / "state"
    env = _sub_env(state_dir, {
        "CTX_DAEMON_SOCKET": str(sock_path),
        "CTX_PYTHON_BIN": sys.executable,
    })

    proc = subprocess.Popen(
        [sys.executable, "-P", "-m", "ctx", "daemon", "serve", "--socket", str(sock_path), "--idle-seconds", "30"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                if daemon.request({"op": "ping"}, socket_path=sock_path, timeout=0.5).get("ok"):
                    break
            except (OSError, daemon.DaemonError):
                time.sleep(0.01)

        # 1. Small passthrough command preserves exact stdout & non-zero exit code without hanging stdin.
        pt = subprocess.run(
            [str(CTX_CLIENT), "--socket", str(sock_path), "run", "--passthrough", "--shell", "--", "printf 'hello-daemon\\n'"],
            capture_output=True, text=True, env=env, cwd=str(ws.root), timeout=10,
        )
        assert pt.returncode == 0
        assert "hello-daemon" in pt.stdout
        assert "[ctx run:" in pt.stdout

        nz = subprocess.run(
            [str(CTX_CLIENT), "--socket", str(sock_path), "run", "--passthrough", "--shell", "--", "echo err-out >&2; exit 7"],
            capture_output=True, text=True, env=env, cwd=str(ws.root), timeout=10,
        )
        assert nz.returncode == 7
        assert "err-out" in nz.stdout or "err-out" in nz.stderr

        # 2. Large noisy run -> digest + ctx search + ctx get all through ctx-client -> daemon.
        dig_res = subprocess.run(
            [str(CTX_CLIENT), "--socket", str(sock_path), "run", "--passthrough", "--shell", "--", f"{sys.executable} emit_noise.py"],
            capture_output=True, text=True, env=env, cwd=str(ws.root), timeout=15,
        )
        assert dig_res.returncode == 0
        assert "profile=" in dig_res.stdout
        m = re.search(r"run:([0-9a-f]{6,64})", dig_res.stdout)
        assert m is not None, dig_res.stdout
        rid = m.group(1)

        sr_res = subprocess.run(
            [str(CTX_CLIENT), "--socket", str(sock_path), "search", f"run:{rid}#stdout", "NEEDLE_Z9K2"],
            capture_output=True, text=True, env=env, cwd=str(ws.root), timeout=10,
        )
        assert sr_res.returncode == 0
        assert "NEEDLE_Z9K2" in sr_res.stdout

        gt_res = subprocess.run(
            [str(CTX_CLIENT), "--socket", str(sock_path), "get", f"run:{rid}#stdout", "--lines", "600:601"],
            capture_output=True, text=True, env=env, cwd=str(ws.root), timeout=10,
        )
        assert gt_res.returncode == 0
        assert "NEEDLE_Z9K2" in gt_res.stdout

        # 3. Prove daemon actually handled heavy requests (not subprocess fallback).
        stats = daemon.request({"op": "ping"}, socket_path=sock_path, timeout=1.0)
        assert stats["heavy_served"] >= 5

        daemon.stop_daemon(socket_path=sock_path)
        proc.wait(timeout=5.0)

        # 4. Verify transparent fallback for `run` when socket is missing and autostart disabled.
        missing = sock_dir / "missing_run.sock"
        fb_env = dict(env, CTX_DAEMON_NO_AUTOSTART="1")
        fb = subprocess.run(
            [str(CTX_CLIENT), "--socket", str(missing), "run", "--passthrough", "--shell", "--", "printf 'fallback-ok\\n'"],
            capture_output=True, text=True, env=fb_env, cwd=str(ws.root), timeout=10,
        )
        assert fb.returncode == 0
        assert "fallback-ok" in fb.stdout
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5.0)


def _silent_daemon(sock_path: Path, *, reply: bool, take: bool = True) -> threading.Thread:
    """A socket that takes one request and then closes without an answer
    (``reply`` False), or answers that it did not handle it. Taking it means
    reading it and, when the client asks for one, acknowledging it, as the
    daemon does before it starts a run. ``take`` False: it closes once the
    whole request is queued, without reading it (a daemon that is stopping)."""
    import socket
    import struct

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    srv.listen(1)

    def send(conn, doc) -> None:
        body = json.dumps(doc).encode()
        conn.sendall(struct.pack("!I", len(body)) + body)

    def serve():
        conn, _ = srv.accept()
        try:
            if not take:
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    queued = conn.recv(1 << 16, socket.MSG_PEEK)
                    if len(queued) >= 4 and len(queued) >= 4 + struct.unpack("!I", queued[:4])[0]:
                        break
                    time.sleep(0.01)
                return
            size = struct.unpack("!I", conn.recv(4))[0]
            got = b""
            while len(got) < size:
                chunk = conn.recv(size - len(got))
                if not chunk:
                    break
                got += chunk
            if json.loads(got).get("ack") is True:
                send(conn, {"accepted": True})
            if reply:
                send(conn, {"ok": False, "error": "not handled"})
        finally:
            conn.close()
            srv.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    return t


def test_rust_ctx_client_never_runs_a_command_twice_when_the_answer_is_lost(tmp_path):
    """The daemon took a `ctx run` (it acknowledged it) and its answer never
    came (a read timeout, a daemon that died): the command may be running
    there, so the client says so and exits 1 instead of running it a second
    time locally. A daemon that answers that it did not handle the run, or
    one that closes the connection without taking it (a daemon that is
    stopping), still falls back, and the command runs once.
    The read timeout follows the run's --bg-after window or --timeout, so a
    hook-backgrounded run longer than 120 s is not cut off either."""
    if not CTX_CLIENT.is_file() and not REQUIRE_NATIVE:
        pytest.skip("native ctx-client not built (cargo build --release --manifest-path native/ctx-client/Cargo.toml)")
    assert CTX_CLIENT.is_file(), f"CTX_REQUIRE_NATIVE=1 but missing compiled binary: {CTX_CLIENT}"
    ws = make_ws(tmp_path)
    (ws.root / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    sock_dir = tmp_path / "sockdir"
    sock_dir.mkdir(mode=0o700)
    env = _sub_env(tmp_path / "state", {"CTX_PYTHON_BIN": sys.executable,
                                         "CTX_DAEMON_NO_AUTOSTART": "1"})
    marker = ws.root / "ran.txt"
    for reply, take, runs in ((False, True, 0), (True, True, 1), (False, False, 1)):
        marker.unlink(missing_ok=True)
        sock_path = sock_dir / f"d{int(reply)}{int(take)}.sock"
        server = _silent_daemon(sock_path, reply=reply, take=take)
        res = subprocess.run(
            [str(CTX_CLIENT), "--socket", str(sock_path), "run", "--bg-after", "240", "--shell",
             "--", "echo started >> ran.txt"],
            capture_output=True, text=True, env=env, cwd=str(ws.root), timeout=60,
        )
        server.join(10)
        got = marker.read_text().count("started") if marker.exists() else 0
        assert got == runs, (reply, take, res.stdout, res.stderr)
        if not runs:
            assert res.returncode == 1
            assert "not running it a second time" in res.stderr
        else:
            # Not handled, or never taken (closed unread): run here, once.
            assert res.returncode == 0, res.stderr
