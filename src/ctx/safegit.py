"""Hardened git for every git the sidecar runs on a repository it did not write.

A repository's own ``.git/config`` can name programs git will execute during
plain read commands: ``core.fsmonitor`` on ``git status``, ``core.hooksPath`` on
``worktree add`` / ``checkout``, ``diff.external`` and ``diff.<driver>.textconv``
on ``diff``/``log``/``show``. The environment can redirect git too (``GIT_DIR``,
``GIT_EXTERNAL_DIFF``, ``GIT_SSH_COMMAND``...). Every sidecar git therefore goes
through this one leaf module: a fixed argv prelude that switches those programs
off, and an allowlist environment that drops every ``GIT_*`` variable. (Borrowed
from fx's safe_git: turn off what config can name, scrub the env, refuse rather
than fall back to an unhardened run.)

Known residual: clean/smudge filter drivers named by ``.gitattributes`` plus
``filter.<name>.*`` config still run on commands that touch file content
(``status`` on a stat-dirty file, ``add``, ``checkout``). Disabling them needs
the driver names first, an extra process per call; it is not done here.

``run`` is lossless: no output cap, no escaping. Callers keep their own limits.
Stdlib only and a leaf module; the hook hot path must never import it.
"""
from __future__ import annotations

import functools
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

#: Placed before the subcommand. ``/dev/null`` as hooksPath makes git look for
#: hooks in a path that is not a directory, i.e. finds none.
PRELUDE: tuple[str, ...] = (
    "--no-pager",
    "--no-optional-locks",
    "-c", "core.fsmonitor=false",
    "-c", f"core.hooksPath={os.devnull}",
    "-c", "core.pager=cat",
)

#: Subcommands whose output pipeline can invoke diff.external / textconv.
_DIFFING = frozenset({"diff", "log", "show"})
_DIFF_FLAGS = ("--no-ext-diff", "--no-textconv")

#: Everything git needs to run a local read; nothing it could be steered by.
_ENV_KEEP = ("PATH", "HOME", "XDG_CONFIG_HOME", "TMPDIR", "SYSTEMROOT", "TEMP", "TMP", "USERPROFILE")

# Old git rejects the global options of the prelude ("unknown option: --x"; a
# subcommand's own bad option is "unknown option `x'", the caller's bug, not
# ours). Never retry without the prelude.
_UNSAFE = re.compile(r"^(?:(?:error|fatal): )?unknown (?:option: |config\b)", re.MULTILINE)


@dataclass(frozen=True)
class Refusal:
    """Named degradation: why the hardened git would not (or could not) run."""

    reason: str  # git_missing | unsafe_git | timeout | spawn_failed


@functools.lru_cache(maxsize=8)
def _which(path: str | None) -> str | None:
    return shutil.which("git", path=path)


def git_exe() -> str | None:
    """The git to run: ``CTX_GIT`` if set (it must be an executable file, not
    a silent fallback to PATH), else the first git on PATH, else None."""
    override = os.environ.get("CTX_GIT", "").strip()
    if override:
        return override if os.path.isfile(override) and os.access(override, os.X_OK) else None
    return _which(os.environ.get("PATH"))


def env() -> dict[str, str]:
    """Allowlist environment, deterministic for a given parent environment."""
    out = {k: os.environ[k] for k in _ENV_KEEP if k in os.environ}
    out.update({
        "LANG": "C", "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
    })
    return out


def _subcommand_index(args: tuple[str, ...]) -> int | None:
    i = 0
    while i < len(args):
        if args[i] in ("-C", "-c"):
            i += 2
        elif args[i].startswith("-"):
            i += 1
        else:
            return i
    return None


def argv(*args: str, diff: bool = False, exe: str | None = None) -> list[str]:
    """``[git, *PRELUDE, *args]``; for diff/log/show (or ``diff=True``) the
    external-diff and textconv switches are inserted right after the
    subcommand. Raises ``FileNotFoundError`` when there is no git."""
    exe = exe or git_exe()
    if exe is None:
        raise FileNotFoundError("git")
    tail = list(args)
    at = _subcommand_index(args)
    if at is not None and (diff or args[at] in _DIFFING):
        tail[at + 1:at + 1] = _DIFF_FLAGS
    return [exe, *PRELUDE, *tail]


def run(
    root: str | os.PathLike[str],
    *args: str,
    timeout: float | None = 30.0,
    input_bytes: bytes | None = None,
    text: bool = False,
) -> subprocess.CompletedProcess | Refusal:
    """Run hardened git in ``root``. Returns the CompletedProcess whatever its
    exit code (the caller owns that policy) or a Refusal."""
    exe = git_exe()
    if exe is None:
        return Refusal("git_missing")
    try:
        proc = subprocess.run(
            argv(*args, exe=exe), cwd=os.fspath(root), env=env(),
            input=input_bytes, capture_output=True, timeout=timeout, text=text,
        )
    except subprocess.TimeoutExpired:
        return Refusal("timeout")
    except OSError:
        return Refusal("spawn_failed")
    if proc.returncode != 0:
        err = proc.stderr if isinstance(proc.stderr, str) else proc.stderr.decode("utf-8", "replace")
        if _UNSAFE.search(err):
            return Refusal("unsafe_git")
    return proc


def hardening_check(root: str | os.PathLike[str] | None = None) -> tuple[bool, str]:
    """(ok, detail) for the doctor: the prelude's own switches are accepted by
    the installed git. Detail is the git version, or the refusal reason."""
    got = run(root or Path.cwd(), "--version", timeout=10.0, text=True)
    if isinstance(got, Refusal):
        return False, got.reason
    if got.returncode != 0:
        return False, "nonzero_exit"
    return True, got.stdout.strip()
