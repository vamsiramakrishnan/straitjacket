"""In-process CLI harness for high-frequency hermetic tests.

Replaces ``subprocess.run([sys.executable, "-m", "ctx", ...])`` with direct
invocation of :func:`ctx.cli.main` while isolating ``os.environ``,
``os.getcwd()``, ``sys.argv``, ``sys.stdin``, ``sys.stdout``, ``sys.stderr``,
and env-dependent caches. Subprocess tests that explicitly exercise interpreter
startup, working-directory module shadowing, native hooks, or signal handling
continue to use :mod:`subprocess`.
"""

from __future__ import annotations

import io
import os
import subprocess
import threading
from pathlib import Path
import sys

_LOCK = threading.RLock()


class _StdinWrapper:
    """File-like stdin wrapper exposing both text methods and `.buffer`."""

    def __init__(self, data: bytes) -> None:
        self.buffer = io.BytesIO(data)
        self._text = io.TextIOWrapper(self.buffer, encoding="utf-8", errors="replace")

    def __iter__(self):
        return iter(self._text)

    def __getattr__(self, name: str):
        return getattr(self._text, name)


class _StdoutWrapper:
    """File-like output wrapper exposing both text methods and `.buffer`."""

    def __init__(self) -> None:
        self.buffer = io.BytesIO()
        self._text = io.TextIOWrapper(
            self.buffer, encoding="utf-8", errors="replace", write_through=True
        )

    def flush(self) -> None:
        self._text.flush()
        self.buffer.flush()

    def getvalue_bytes(self) -> bytes:
        self.flush()
        return self.buffer.getvalue()

    def __getattr__(self, name: str):
        return getattr(self._text, name)


def _clear_env_caches() -> None:
    from ctx import astgrep, safegit, semgrep_engine

    for fn in (astgrep.binary, astgrep.lib_available, safegit._which, semgrep_engine.binary):
        cache_clear = getattr(fn, "cache_clear", None)
        if cache_clear is not None:
            cache_clear()


def _normalize_system_exit(exc: SystemExit) -> int:
    code = exc.code
    if code is None:
        return 0
    if isinstance(code, int):
        return code
    return 1


def run_ctx_inproc(
    args: list[str] | tuple[str, ...],
    *,
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
    stdin_text: str | None = None,
    stdin_bytes: bytes | None = None,
    text: bool = True,
) -> subprocess.CompletedProcess:
    """Run ``ctx.cli.main(args)`` in-process with full stdio/env/cwd isolation."""
    from ctx.cli import main

    argv_list = [str(a) for a in args]
    if stdin_bytes is not None:
        raw_in = stdin_bytes
    elif stdin_text is not None:
        raw_in = stdin_text.encode("utf-8")
    else:
        raw_in = b""

    with _LOCK:
        old_cwd = os.getcwd()
        old_env = os.environ.copy()
        old_argv = sys.argv[:]
        old_stdin, old_stdout, old_stderr = sys.stdin, sys.stdout, sys.stderr

        stdin_wrap = _StdinWrapper(raw_in)
        stdout_wrap = _StdoutWrapper()
        stderr_wrap = _StdoutWrapper()

        _clear_env_caches()
        try:
            if env is not None:
                os.environ.clear()
                os.environ.update(env)
            if cwd is not None:
                os.chdir(cwd)
            sys.argv = ["ctx", *argv_list]
            sys.stdin = stdin_wrap  # type: ignore[assignment]
            sys.stdout = stdout_wrap  # type: ignore[assignment]
            sys.stderr = stderr_wrap  # type: ignore[assignment]
            try:
                rc = main(argv_list)
                code = 0 if rc is None else int(rc)
            except SystemExit as exc:
                if exc.code not in (None,) and not isinstance(exc.code, int):
                    sys.stderr.write(f"{exc.code}\n")
                code = _normalize_system_exit(exc)
        finally:
            _clear_env_caches()
            sys.stdin, sys.stdout, sys.stderr = old_stdin, old_stdout, old_stderr
            sys.argv = old_argv
            os.chdir(old_cwd)
            os.environ.clear()
            os.environ.update(old_env)

    out_b = stdout_wrap.getvalue_bytes()
    err_b = stderr_wrap.getvalue_bytes()
    if text:
        return subprocess.CompletedProcess(
            ["ctx", *argv_list],
            code,
            out_b.decode("utf-8", "replace"),
            err_b.decode("utf-8", "replace"),
        )
    return subprocess.CompletedProcess(["ctx", *argv_list], code, out_b, err_b)
