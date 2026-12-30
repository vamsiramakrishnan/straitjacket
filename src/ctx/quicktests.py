"""``[tests] quick``: after an edit, run the tests it can reach, then all of them once.

ctx does not rewrite the command. It adds a small pytest plugin
(``data/pytest_quick``) through the environment, which works the same for
``pytest``, ``python -m pytest``, a pipe or ``make test``. Off by default:
evals/quick-tests-2026-12-30.md has what it saves and misses.
"""
from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

PLUGIN_DIR = Path(__file__).resolve().parent / "data" / "pytest_quick"


_NAMES = ("CTX_QUICK_TESTS", "CTX_QUICK_TESTS_MIN_SECONDS", "CTX_QUICK_TESTS_SKIP", "PYTHONPATH", "PYTEST_ADDOPTS")


@contextmanager
def quick_tests(ws: Any) -> Iterator[None]:
    """The environment a command inherits, with the plugin in it if the workspace asked for it."""
    env = os.environ
    if not ws.config.tests.quick or env.get("CTX_QUICK_TESTS"):
        yield
        return
    from ctx.sessiondir import LEDGER_DIR_NAME
    from ctx.store import Store

    store = Store(ws.workspace_id, workspace_root=ws.root)
    home = str(store.root / "quick-tests")
    store.close()
    before = {k: env.get(k) for k in _NAMES}
    env["CTX_QUICK_TESTS"] = home
    env["CTX_QUICK_TESTS_MIN_SECONDS"] = str(ws.config.tests.quick_min_seconds)
    env["CTX_QUICK_TESTS_SKIP"] = LEDGER_DIR_NAME
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(PLUGIN_DIR), env.get("PYTHONPATH", "")) if p)
    env["PYTEST_ADDOPTS"] = " ".join(p for p in ("-pctx_quick_tests", env.get("PYTEST_ADDOPTS", "")) if p)
    try:
        yield
    finally:
        for k, v in before.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
