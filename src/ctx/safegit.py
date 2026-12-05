"""Hardened git for every git the sidecar runs on a repository it did not write.

A repository's own ``.git/config`` can name programs git will execute during
plain read commands: ``core.fsmonitor`` on ``git status``, ``core.hooksPath`` on
``worktree add`` / ``checkout``, ``diff.external`` and ``diff.<driver>.textconv``
on ``diff``/``log``/``show``/``blame``. The environment can redirect git too
(``GIT_DIR``, ``GIT_EXTERNAL_DIFF``, ``GIT_SSH_COMMAND``...). Every sidecar git
therefore goes through this one leaf module: a fixed argv prelude that switches
those programs off, and an allowlist environment that drops the repo-steering
``GIT_*`` variables. (Borrowed from fx's safe_git: turn off what config can
name, scrub the env, refuse rather than fall back to an unhardened run.)

Threat model, in plain words: the hostile party is the REPOSITORY (its
``.git/config``, hooks and attributes) and any repo-steering variable inherited
from the environment (``GIT_DIR``, ``GIT_WORK_TREE``, ``GIT_INDEX_FILE``,
``GIT_OBJECT_DIRECTORY``, ``GIT_EXEC_PATH``...). The system and global git
config belong to the machine's admin and the user: they are as trusted as the
git binary itself, so they are NOT disabled. That matters for ``safe.directory``,
which git honours only from system, global or command-line config: a repo owned
by another uid (Docker, devcontainers, bind mounts) works through safegit
exactly when it works in plain git. ``GIT_CONFIG_SYSTEM`` and
``GIT_CONFIG_GLOBAL`` (which only relocate those trusted files) pass through.
When git refuses a repo as "dubious ownership", ``ctx doctor`` names it.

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

_DIFF_FLAGS = ("--no-ext-diff", "--no-textconv")
_TEXTCONV_ONLY = ("--no-textconv",)

#: Subcommands whose output pipeline can invoke diff.external / textconv, with
#: the switches each accepts (checked by running git: blame/annotate take
#: --no-textconv, and ``whatchanged``, ``format-patch`` and the ``diff-*``
#: plumbing take both).
_DIFFING: dict[str, tuple[str, ...]] = {
    "diff": _DIFF_FLAGS, "log": _DIFF_FLAGS, "show": _DIFF_FLAGS,
    "whatchanged": _DIFF_FLAGS, "format-patch": _DIFF_FLAGS,
    "diff-tree": _DIFF_FLAGS, "diff-index": _DIFF_FLAGS, "diff-files": _DIFF_FLAGS,
    "blame": _TEXTCONV_ONLY, "annotate": _TEXTCONV_ONLY,
}

#: Everything git needs to run a local read; nothing a repository could steer
#: it with. GIT_CONFIG_SYSTEM / GIT_CONFIG_GLOBAL only relocate the admin's and
#: the user's own (trusted) config files.
_ENV_KEEP = (
    "PATH", "HOME", "XDG_CONFIG_HOME", "TMPDIR", "SYSTEMROOT", "TEMP", "TMP", "USERPROFILE",
    "GIT_CONFIG_SYSTEM", "GIT_CONFIG_GLOBAL",
)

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
    """``[git, *PRELUDE, *args]``; for the diffing subcommands (``_DIFFING``, or
    any with ``diff=True``) the external-diff and textconv switches that
    subcommand accepts are inserted right after it. Raises
    ``FileNotFoundError`` when there is no git."""
    exe = exe or git_exe()
    if exe is None:
        raise FileNotFoundError("git")
    tail = list(args)
    at = _subcommand_index(args)
    if at is not None and (diff or args[at] in _DIFFING):
        tail[at + 1:at + 1] = _DIFFING.get(args[at], _DIFF_FLAGS)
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


GIT_MISSING_DETAIL = "git not installed; git-backed features use the walk fallback"
DUBIOUS_DETAIL = "dubious ownership (safe.directory)"


def hardening_check(root: str | os.PathLike[str] | None = None) -> tuple[bool, str]:
    """(ok, detail) for the doctor. No git installed is fine (the sidecar has a
    walk fallback), so that is ok with a detail saying so. Otherwise the
    prelude's own switches must be accepted by the installed git (detail: its
    version) and, when ``root`` is given, git must not refuse that directory as
    "dubious ownership", a ``safe.directory`` problem. Failures return the
    refusal reason, ``nonzero_exit`` or the dubious-ownership detail."""
    if git_exe() is None:
        return True, GIT_MISSING_DETAIL
    cwd = root or Path.cwd()
    got = run(cwd, "--version", timeout=10.0, text=True)
    if isinstance(got, Refusal):
        return False, got.reason
    if got.returncode != 0:
        return False, "nonzero_exit"
    if root is not None:
        top = run(cwd, "rev-parse", "--git-dir", timeout=10.0, text=True)
        if isinstance(top, Refusal):
            return False, top.reason
        if top.returncode != 0 and "dubious ownership" in (top.stderr or ""):
            return False, DUBIOUS_DETAIL
    return True, got.stdout.strip()
