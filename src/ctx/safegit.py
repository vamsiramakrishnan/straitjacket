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

fsmonitor: the prelude's ``core.fsmonitor=false`` is the default, but
:func:`fsmonitor_setting` keeps a setting that cannot run a repository-chosen
program, so a large repo that relies on fsmonitor does not lose it on every
sidecar ``git status``: git's own daemon (a boolean ``true`` in any config) or
a program named in the user's own global or system config. A program named in
the repository's config is still never run. ``include`` directives are not
followed when reading these files; a setting only reachable through one falls
back to ``false``.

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


_FSMONITOR_OFF = "core.fsmonitor=false"
_SECTION = re.compile(r'^\s*\[\s*([A-Za-z0-9.-]+)\s*(?:"(?:[^"\\]|\\.)*"\s*)?\]\s*(.*)$')
_GIT_TRUE = frozenset({"true", "yes", "on", "1"})
_GIT_FALSE = frozenset({"false", "no", "off", "0", ""})


def _config_value(raw: str) -> str:
    """A git config value with quotes and a trailing comment removed."""
    out, quoted = [], False
    for ch in raw.strip():
        if ch == '"':
            quoted = not quoted
            continue
        if ch in "#;" and not quoted:
            break
        out.append(ch)
    return "".join(out).strip()


def _fsmonitor_values(path: Path) -> list[str]:
    """Every ``core.fsmonitor`` value in one config file, in file order (a bare
    key is ``true``). Unreadable or absent: none."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    values: list[str] = []
    in_core = False
    for raw in text.splitlines():
        line = raw.strip()
        m = _SECTION.match(line)
        if m:
            in_core = m.group(1).lower() == "core" and '"' not in line.split("]", 1)[0]
            line = m.group(2).strip()
        if not in_core or not line or line[0] in "#;":
            continue
        key, sep, value = line.partition("=")
        if key.strip().lower() != "fsmonitor":
            continue
        values.append(_config_value(value) if sep else "true")
    return values


def _git_dir(root: Path) -> tuple[Path, Path] | None:
    """``(git_dir, common_dir)`` for the repository containing ``root``, found
    by walking up to a ``.git`` directory or ``gitdir:`` file; None outside one."""
    for here in (root, *root.parents):
        dot = here / ".git"
        if dot.is_dir():
            git_dir = dot
        elif dot.is_file():
            try:
                line = dot.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                return None
            if not line.startswith("gitdir:"):
                return None
            git_dir = Path(line[len("gitdir:"):].strip())
            if not git_dir.is_absolute():
                git_dir = here / git_dir
        else:
            continue
        common = git_dir
        try:
            ref = (git_dir / "commondir").read_text(encoding="utf-8").strip()
            common = Path(ref) if Path(ref).is_absolute() else git_dir / ref
        except OSError:
            pass
        return git_dir, common
    return None


def _trusted_config_files() -> list[Path]:
    """System then global config, lowest precedence first (as git reads them)."""
    files = [Path(os.environ.get("GIT_CONFIG_SYSTEM") or "/etc/gitconfig")]
    if os.environ.get("GIT_CONFIG_GLOBAL"):
        files.append(Path(os.environ["GIT_CONFIG_GLOBAL"]))
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
        files.append(Path(xdg) / "git" / "config")
        files.append(Path(os.path.expanduser("~")) / ".gitconfig")
    return files


def fsmonitor_setting(root: str | os.PathLike[str] | None) -> str:
    """The ``core.fsmonitor`` value hardened git runs with in ``root``.

    ``false`` unless the effective setting cannot run a program the
    repository chose: ``true`` when the winning value is a boolean true (git's
    built-in daemon), or the program path itself when the user's own global
    or system config names it and the repository's config does not override
    it. A program named in the repository's (or worktree's) config gives
    ``false``. Never raises."""
    if root is None:
        return "false"
    try:
        dirs = _git_dir(Path(os.fspath(root)).resolve())
        local: list[str] = []
        if dirs is not None:
            git_dir, common = dirs
            local = _fsmonitor_values(common / "config") + _fsmonitor_values(git_dir / "config.worktree")
        if local:
            value = local[-1]
            return "true" if value.lower() in _GIT_TRUE else "false"
        trusted = [v for f in _trusted_config_files() for v in _fsmonitor_values(f)]
        if not trusted:
            return "false"
        value = trusted[-1]
        if value.lower() in _GIT_TRUE:
            return "true"
        if value.lower() in _GIT_FALSE:
            return "false"
        return value
    except Exception:
        return "false"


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


def argv(
    *args: str, diff: bool = False, exe: str | None = None,
    root: str | os.PathLike[str] | None = None,
) -> list[str]:
    """``[git, *PRELUDE, *args]``; for the diffing subcommands (``_DIFFING``, or
    any with ``diff=True``) the external-diff and textconv switches that
    subcommand accepts are inserted right after it. With ``root``, the
    prelude's fsmonitor value is :func:`fsmonitor_setting` for it. Raises
    ``FileNotFoundError`` when there is no git."""
    exe = exe or git_exe()
    if exe is None:
        raise FileNotFoundError("git")
    tail = list(args)
    at = _subcommand_index(args)
    if at is not None and (diff or args[at] in _DIFFING):
        tail[at + 1:at + 1] = _DIFFING.get(args[at], _DIFF_FLAGS)
    prelude = list(PRELUDE)
    fsmonitor = fsmonitor_setting(root)
    if fsmonitor != "false":
        prelude[prelude.index(_FSMONITOR_OFF)] = f"core.fsmonitor={fsmonitor}"
    return [exe, *prelude, *tail]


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
            argv(*args, exe=exe, root=root), cwd=os.fspath(root), env=env(),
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
