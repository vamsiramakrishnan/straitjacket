"""Resident warm Python daemon for Straitjacket hooks and CLI commands.

Keeps Python modules initialized in memory and routes incoming Unix-socket
requests across two isolated execution lanes so large output digests or CLI
runs never stall fast pre/post-tool-use hook decisions.

Only the owning OS user can connect (0700 parent dir, 0600 socket). No network
listener is ever opened.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

MAX_MESSAGE = 16 * 1024 * 1024
DEFAULT_IDLE_SECONDS = 600.0
_FAST_WORKERS = 4
_HEAVY_WORKERS = 2
_FAST_HOOK_MAX_BYTES = 16384

_DAEMON_ENV_ALLOWLIST = (
    "CTX_STATE_HOME",
    "CTX_POST_EDIT_DIAGNOSTICS",
    "CTX_READ_DIFF_DEDUP",
    "CTX_PICKER_MODE",
    "CTX_CONFIG",
    "CTX_PRIVATE_LEDGERS_ALL",
    "CTX_PRE_INVOCATION_STEP_FORMAT",
    "CTX_ANTIGRAVITY_OVERWRITE_RESULT",
    "CTX_LSP_IDLE_S",
    "CTX_LSP",
    "CTX_LSP_REUSE",
    "CTX_EXPLORATION_LSP",
    "PYTHONPATH",
)


class DaemonError(RuntimeError):
    """Raised when daemon framing, verification, or transport fails."""


def _source_fingerprint() -> str:
    here = Path(__file__).resolve()
    hook_path = here.with_name("hook.py")
    parts = [here.read_bytes()]
    if hook_path.is_file():
        parts.append(hook_path.read_bytes())
    h = hashlib.sha256()
    for p in parts:
        h.update(p)
    return h.hexdigest()


def _private_socket_dir() -> Path:
    directory = Path(tempfile.gettempdir()) / f"ctx-daemon-{os.getuid()}"
    directory.mkdir(mode=0o700, exist_ok=True)
    st = directory.lstat()
    if directory.is_symlink() or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise DaemonError("daemon socket directory must be private to the current user")
    return directory


def default_socket_path() -> Path:
    explicit = os.environ.get("CTX_DAEMON_SOCKET", "").strip()
    if explicit:
        return Path(explicit)
    directory = _private_socket_dir()
    env_items = sorted((k, os.environ.get(k, "")) for k in _DAEMON_ENV_ALLOWLIST if k in os.environ)
    identity = [sys.executable, env_items, _source_fingerprint()]
    key = hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()[:24]
    return directory / f"{key}.sock"


def _read_exact(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise DaemonError("daemon connection closed mid-frame")
        buf.extend(chunk)
    return bytes(buf)


def _receive_or_eof(sock: socket.socket) -> dict[str, Any] | None:
    hdr = bytearray()
    while len(hdr) < 4:
        chunk = sock.recv(4 - len(hdr))
        if not chunk:
            if not hdr:
                return None
            raise DaemonError("daemon connection closed mid-header")
        hdr.extend(chunk)
    size = struct.unpack("!I", bytes(hdr))[0]
    if size <= 0 or size > MAX_MESSAGE:
        raise DaemonError(f"daemon frame size out of bounds: {size}")
    raw = _read_exact(sock, size)
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, dict):
        raise DaemonError("daemon request must be a JSON object")
    return doc


def _send_frame(sock: socket.socket, value: dict[str, Any]) -> None:
    data = json.dumps(value, separators=(",", ":")).encode("utf-8", "replace")
    if len(data) > MAX_MESSAGE:
        raise DaemonError("daemon response exceeds maximum frame size")
    sock.sendall(struct.pack("!I", len(data)) + data)


class _EngineState:
    """Shared resident engine state with bounded two-lane worker pools."""

    def __init__(self, idle_seconds: float = DEFAULT_IDLE_SECONDS) -> None:
        raw_idle = float(idle_seconds)
        self.idle_seconds = raw_idle if raw_idle >= 0.5 else 0.5
        self.started_at = time.monotonic()
        self.last_activity = self.started_at
        self.stop_event = threading.Event()
        self._lock = threading.Lock()
        self.fast_served = 0
        self.heavy_served = 0
        self.fast_pool = ThreadPoolExecutor(max_workers=_FAST_WORKERS, thread_name_prefix="ctx-daemon-fast")
        self.heavy_pool = ThreadPoolExecutor(max_workers=_HEAVY_WORKERS, thread_name_prefix="ctx-daemon-heavy")
        self._run_io_lock = threading.Lock()
        self._worker_local = threading.local()
        self._owned_stores: list[Any] = []

    def touch(self) -> None:
        with self._lock:
            self.last_activity = time.monotonic()

    def record_lane(self, is_fast: bool) -> None:
        with self._lock:
            self.last_activity = time.monotonic()
            if is_fast:
                self.fast_served += 1
            else:
                self.heavy_served += 1

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                "pid": os.getpid(),
                "uptime_s": round(time.monotonic() - self.started_at, 3),
                "fast_served": self.fast_served,
                "heavy_served": self.heavy_served,
            }

    def close(self) -> None:
        self.fast_pool.shutdown(wait=True, cancel_futures=False)
        self.heavy_pool.shutdown(wait=True, cancel_futures=False)
        with self._lock:
            stores = list(self._owned_stores)
            self._owned_stores.clear()
        for store in stores:
            try:
                store.close()
            except OSError as exc:
                sys.stderr.write(f"ctx daemon: store close warning: {exc}\n")

    def execute_request(self, req: dict[str, Any], peer_pid: int | None = None) -> dict[str, Any]:
        """Serve one request. ``peer_pid`` is the client's process (see
        :func:`_peer_pid`): a ``ctx run`` it asks for prints its result to
        that client, which is therefore the job's launcher."""
        op = req.get("op")
        if op == "ping":
            self.record_lane(True)
            return self.stats()
        if op == "shutdown":
            self.record_lane(True)
            self.stop_event.set()
            return {"ok": True}

        t_queued = time.monotonic()
        if op == "hook":
            flavor = str(req.get("flavor") or "antigravity")
            stage = str(req.get("stage") or "")
            cwd = req.get("cwd")
            if cwd is not None and not isinstance(cwd, str):
                cwd = None
            payload_raw = req.get("payload_raw")
            if not isinstance(payload_raw, str):
                payload_raw = json.dumps(req.get("payload") or {})
            is_fast = stage != "post-tool-use" or len(payload_raw.encode("utf-8", "replace")) <= _FAST_HOOK_MAX_BYTES
            pool = self.fast_pool if is_fast else self.heavy_pool

            def _do_hook() -> tuple[str, float, float]:
                t_start = time.monotonic()
                queue_ms = (t_start - t_queued) * 1000.0
                from ctx.hook import dispatch_hook

                stdout = dispatch_hook(flavor, stage, payload_raw, cwd=cwd)
                handle_ms = (time.monotonic() - t_start) * 1000.0
                return stdout, queue_ms, handle_ms

            if is_fast and getattr(self._worker_local, "in_conn_worker", False):
                stdout, queue_ms, handle_ms = _do_hook()
            else:
                pool = self.fast_pool if is_fast else self.heavy_pool
                stdout, queue_ms, handle_ms = pool.submit(_do_hook).result()
            self.record_lane(is_fast)
            return {
                "ok": True,
                "exit_code": 0,
                "stdout": stdout,
                "span_ms": {
                    "queue": round(queue_ms, 3),
                    "handle": round(handle_ms, 3),
                },
            }

        if op == "run":
            argv = req.get("argv")
            if not isinstance(argv, list) or not all(isinstance(x, str) for x in argv):
                return {"ok": False, "error": "run requires list[str] argv", "exit_code": 2}
            cwd = req.get("cwd")

            def _do_run() -> tuple[int, str, str, float, float]:
                t_start = time.monotonic()
                queue_ms = (t_start - t_queued) * 1000.0
                from ctx.cli import main as cli_main
                from ctx.jobs import launched_for

                out_buf = io.StringIO()
                err_buf = io.StringIO()
                with self._run_io_lock:
                    old_cwd = os.getcwd()
                    old_out, old_err = sys.stdout, sys.stderr
                    try:
                        if isinstance(cwd, str) and cwd:
                            os.chdir(cwd)
                        sys.stdout = out_buf
                        sys.stderr = err_buf
                        try:
                            with launched_for(peer_pid):
                                code = int(cli_main(argv))
                        except SystemExit as exc:
                            if isinstance(exc.code, int):
                                code = exc.code
                            else:
                                code = 1 if exc.code else 0
                    finally:
                        sys.stdout = old_out
                        sys.stderr = old_err
                        os.chdir(old_cwd)
                handle_ms = (time.monotonic() - t_start) * 1000.0
                return code, out_buf.getvalue(), err_buf.getvalue(), queue_ms, handle_ms

            code, out_s, err_s, queue_ms, handle_ms = self.heavy_pool.submit(_do_run).result()
            self.record_lane(False)
            return {
                "ok": True,
                "exit_code": code,
                "stdout": out_s,
                "stderr": err_s,
                "span_ms": {
                    "queue": round(queue_ms, 3),
                    "handle": round(handle_ms, 3),
                },
            }

        return {"ok": False, "error": f"unknown op: {op!r}", "exit_code": 2}


def _peer_pid(conn: socket.socket) -> int | None:
    """The pid of the process at the other end of ``conn`` (``SO_PEERCRED``,
    Linux); None where it cannot be read."""
    opt = getattr(socket, "SO_PEERCRED", None)
    if opt is None:
        return None
    try:
        pid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, opt, struct.calcsize("3i")))[0]
    except (OSError, struct.error):
        return None
    return pid if pid > 0 else None


def _serve_conn(conn: socket.socket, state: _EngineState) -> None:
    state._worker_local.in_conn_worker = True
    try:
        conn.settimeout(30.0)
        peer = _peer_pid(conn)
        while not state.stop_event.is_set():
            try:
                req = _receive_or_eof(conn)
            except (DaemonError, OSError, ValueError):
                return
            if req is None:
                return
            if req.get("op") == "run" and req.get("ack") is True:
                # Said before the run starts and never after it: a client
                # that hears nothing (a daemon that stopped, or closed this
                # connection unread) knows the run never started here and
                # may run it itself; one that heard this never runs it twice.
                try:
                    _send_frame(conn, {"accepted": True})
                except (DaemonError, OSError):
                    return
            try:
                resp = state.execute_request(req, peer_pid=peer)
            except (DaemonError, OSError, ValueError, RuntimeError) as exc:
                resp = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "exit_code": 1}
            try:
                _send_frame(conn, resp)
            except (DaemonError, OSError):
                return
    finally:
        state._worker_local.in_conn_worker = False
        try:
            conn.close()
        except OSError:
            pass


def _prewarm_modules() -> None:
    import ctx.hook  # noqa: F401
    import ctx.task_context  # noqa: F401


def _prewarm_heavy_modules() -> None:
    import ctx.commands.emit  # noqa: F401
    import ctx.commands.execute  # noqa: F401
    import ctx.commands.retrieve  # noqa: F401
    import ctx.store  # noqa: F401
    import ctx.workspace  # noqa: F401


def serve(
    socket_path: Path | None = None,
    *,
    idle_seconds: float | None = None,
) -> int:
    """Run the resident Unix-socket engine until stopped or idle timeout expires."""
    _prewarm_modules()
    target = Path(socket_path) if socket_path is not None else default_socket_path()
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if target.exists() or target.is_symlink():
        try:
            target.unlink()
        except OSError as exc:
            raise DaemonError(f"cannot replace stale socket {target}: {exc}") from exc

    idle = (
        float(idle_seconds)
        if idle_seconds is not None
        else float(os.environ.get("CTX_DAEMON_IDLE_S", DEFAULT_IDLE_SECONDS))
    )
    state = _EngineState(idle_seconds=idle)
    conn_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="ctx-daemon-conn")
    # Pre-spawn worker threads at startup so first connections pay zero thread spawn.
    list(conn_pool.map(lambda _: None, range(4)))
    old_umask = os.umask(0o077)
    srv_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv_sock.bind(str(target))
        srv_sock.listen(128)
    finally:
        os.umask(old_umask)
    os.chmod(target, 0o600)
    srv_sock.settimeout(0.5)
    threading.Thread(
        target=_prewarm_heavy_modules,
        name="ctx-daemon-prewarm",
        daemon=True,
    ).start()

    def _on_signal(_signum: int, _frame: Any) -> None:
        state.stop_event.set()

    prev_term = None
    prev_int = None
    is_main = threading.current_thread() is threading.main_thread()
    if is_main:
        prev_term = signal.signal(signal.SIGTERM, _on_signal)
        prev_int = signal.signal(signal.SIGINT, _on_signal)

    try:
        while not state.stop_event.is_set():
            try:
                conn, _ = srv_sock.accept()
            except socket.timeout:
                pass
            except OSError:
                break
            else:
                conn_pool.submit(_serve_conn, conn, state)
                continue
            with state._lock:
                idle_elapsed = time.monotonic() - state.last_activity
            if idle_elapsed >= state.idle_seconds:
                state.stop_event.set()
    finally:
        try:
            srv_sock.close()
        except OSError:
            pass
        conn_pool.shutdown(wait=True, cancel_futures=False)
        state.close()
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        if is_main:
            if prev_term is not None:
                signal.signal(signal.SIGTERM, prev_term)
            if prev_int is not None:
                signal.signal(signal.SIGINT, prev_int)
    return 0


def request(
    payload: dict[str, Any],
    *,
    socket_path: Path | None = None,
    timeout: float = 10.0,
    auto_start: bool = False,
) -> dict[str, Any]:
    target = Path(socket_path) if socket_path is not None else default_socket_path()
    sock = _connect(target, timeout=timeout, auto_start=auto_start)
    try:
        _send_frame(sock, payload)
        resp = _receive_or_eof(sock)
        if resp is None:
            raise DaemonError("daemon closed connection without replying")
        return resp
    finally:
        sock.close()


def _connect(target: Path, *, timeout: float = 10.0, auto_start: bool = False) -> socket.socket:
    def _try_once() -> socket.socket:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(str(target))
            return s
        except BaseException:
            s.close()
            raise

    try:
        return _try_once()
    except OSError:
        if not auto_start:
            raise
    ensure_daemon(socket_path=target, timeout=min(5.0, float(timeout) if timeout >= 1.0 else 1.0))
    return _try_once()


def ensure_daemon(socket_path: Path | None = None, *, timeout: float = 5.0) -> Path:
    target = Path(socket_path) if socket_path is not None else default_socket_path()
    try:
        resp = request({"op": "ping"}, socket_path=target, timeout=1.0, auto_start=False)
        if resp.get("ok"):
            return target
    except (OSError, DaemonError):
        pass

    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    cmd = [sys.executable, "-P", "-m", "ctx", "daemon", "serve", "--socket", str(target)]
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.monotonic() + max(0.5, timeout)
    delay = 0.005
    while time.monotonic() < deadline:
        time.sleep(delay)
        try:
            resp = request({"op": "ping"}, socket_path=target, timeout=1.0, auto_start=False)
            if resp.get("ok"):
                return target
        except (OSError, DaemonError):
            pass
        delay = min(0.05, delay * 2.0)
    raise DaemonError(f"timed out waiting for ctx daemon at {target}")


def stop_daemon(socket_path: Path | None = None, *, timeout: float = 3.0) -> bool:
    target = Path(socket_path) if socket_path is not None else default_socket_path()
    try:
        resp = request({"op": "shutdown"}, socket_path=target, timeout=timeout, auto_start=False)
        return bool(resp.get("ok"))
    except (OSError, DaemonError):
        return False


def daemon_status(socket_path: Path | None = None) -> dict[str, Any]:
    target = Path(socket_path) if socket_path is not None else default_socket_path()
    try:
        resp = request({"op": "ping"}, socket_path=target, timeout=1.5, auto_start=False)
        return {"running": bool(resp.get("ok")), "socket": str(target), **resp}
    except (OSError, DaemonError):
        return {"running": False, "socket": str(target)}


def _parse_flag(args: list[str], name: str) -> tuple[str | None, list[str]]:
    rest: list[str] = []
    val: str | None = None
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == name and i + 1 < len(args):
            val = args[i + 1]
            i += 2
        elif tok.startswith(name + "="):
            val = tok.split("=", 1)[1]
            i += 1
        else:
            rest.append(tok)
            i += 1
    return val, rest


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        sys.stdout.write("usage: ctx daemon <serve|status|stop|ensure> [--socket PATH] [--idle-seconds N]\n")
        return 0
    sub = argv[0]
    args = argv[1:]
    sock_str, args = _parse_flag(args, "--socket")
    idle_str, _ = _parse_flag(args, "--idle-seconds")
    sock_path = Path(sock_str) if sock_str else None
    if sub == "serve":
        idle = float(idle_str) if idle_str else None
        return serve(sock_path, idle_seconds=idle)
    if sub == "ensure":
        p = ensure_daemon(socket_path=sock_path)
        sys.stdout.write(json.dumps({"running": True, "socket": str(p)}, sort_keys=True) + "\n")
        return 0
    if sub == "stop":
        stopped = stop_daemon(socket_path=sock_path)
        sys.stdout.write(json.dumps({"stopped": stopped}, sort_keys=True) + "\n")
        return 0
    if sub == "status":
        st = daemon_status(socket_path=sock_path)
        sys.stdout.write(json.dumps(st, sort_keys=True) + "\n")
        return 0
    sys.stderr.write(f"ctx daemon: unknown subcommand {sub!r}\n")
    return 2
