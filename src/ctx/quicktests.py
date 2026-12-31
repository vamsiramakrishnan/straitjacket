"""``[tests] quick``: the tests an edit can reach run first, and a failure there ends the run.

ctx does not rewrite a command for this. It adds a small pytest plugin
(``data/pytest_quick``) through the environment, which works the same for
``pytest``, ``python -m pytest``, a pipe or ``make test``. The environment comes
from ``ctx run`` and, on Claude Code, whose commands ctx leaves as typed, from
the session-start hook. Off by default.
"""
from __future__ import annotations

import os
import shlex
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

PLUGIN_DIR = Path(__file__).resolve().parent / "data" / "pytest_quick"
#: Joined with what the user already has, never replacing it.
_JOINED = {"PYTHONPATH": os.pathsep, "PYTEST_ADDOPTS": " "}


def environment(ws: Any) -> dict[str, str]:
    """What a command needs for this workspace; empty when it is off."""
    if not ws.config.tests.quick:
        return {}
    from ctx.store import Store

    store = Store(ws.workspace_id, workspace_root=ws.root)
    home = str(store.root / "quick-tests")
    store.close()
    return {"CTX_QUICK_TESTS": home, "CTX_QUICK_TESTS_MIN_SECONDS": str(ws.config.tests.quick_min_seconds),
            "PYTHONPATH": str(PLUGIN_DIR), "PYTEST_ADDOPTS": "-pctx_quick_tests"}


def shell_exports(ws: Any) -> str:
    """The same as ``export`` lines, for a file that a tool reads before each command."""
    out = []
    for k, v in environment(ws).items():
        joined = f"${{{k}:+{_JOINED[k]}${k}}}" if k in _JOINED else ""
        out.append(f'export {k}={shlex.quote(v)}' + (f'"{joined}"' if joined else "") + "\n")
    return "".join(out)


@contextmanager
def quick_tests(ws: Any) -> Iterator[None]:
    """The environment a command under ``ctx run`` inherits, with the plugin in it if the workspace asked for it."""
    env = os.environ
    ours = {} if env.get("CTX_QUICK_TESTS") else environment(ws)
    before = {k: env.get(k) for k in ours}
    for k, v in ours.items():
        env[k] = _JOINED[k].join(p for p in (v, env.get(k, "")) if p) if k in _JOINED else v
    try:
        yield
    finally:
        for k, old in before.items():
            if old is None:
                env.pop(k, None)
            else:
                env[k] = old
