"""Hardened git for every git the sidecar runs on a repository it did not write.

A repository's own ``.git/config`` can name programs git will execute during
plain read commands: ``core.fsmonitor`` on ``git status``; hooks, from
``core.hooksPath`` or defined in config (``hook.<name>.command``, git 2.54+),
on ``worktree add``, ``reset`` and any command that writes the index (``git
diff`` refreshes it); ``diff.external`` and ``diff.<driver>.textconv`` on
``diff``/``log``/``show``/``blame``; ``gpg.program`` (or the ssh or x509
one) on ``log``/``show`` of a signed commit, with ``log.showSignature`` or a
``%G`` format the repository names; the same programs in a submodule's
config, through the ``git diff`` that ``diff.submodule=diff`` starts there;
and, in a partial clone, the transport of its promisor remote (an
``uploadpack`` program, an ssh command, ``ext::``, a remote helper) on any
read of an object it lacks. A relative ``PATH`` entry finds the
repository's own files, since git runs in the repository. The environment
can redirect git too (``GIT_DIR``, ``GIT_EXTERNAL_DIFF``,
``GIT_SSH_COMMAND``...). Every sidecar git therefore goes through this one
leaf module: a fixed argv prelude and an allowlist environment that switch
those programs off and drop the repo-steering ``GIT_*`` variables
(:func:`run`, or :func:`command` for a caller that starts git itself).
(Borrowed from fx's safe_git: turn off what config can name, scrub the env,
refuse rather than fall back to an unhardened run.)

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

fsmonitor: the prelude's ``core.fsmonitor=`` (the empty value, off on every
git; before git 2.36 ``false`` is a hook command NAME) is the default, but
:func:`fsmonitor_setting` keeps git's own daemon when the effective setting
is a boolean true and the git that runs is 2.36 or later, so a large repo
that relies on it does not lose it on every sidecar ``git status``. A hook
program is never passed on, from any config: whether a path runs the
repository's file depends on symlinks and mounts that can change between
the check and git's exec, so no check here could make one safe. Plain
``[include] path`` entries in the global and system config are followed; an
``[includeIf]`` in any file read, or any include in the repository's config,
gives ``false``. The system file read is ``GIT_CONFIG_SYSTEM`` or
``/etc/gitconfig`` only. Every file is read with :func:`_read_text` (regular
files of at most 1 MiB), because the repository's files are read before
``run``'s timeout starts. The answer is memoized per process and re-checked
by the identity of what it read (``_FSMONITOR_MEMO``), so only a process's
first git call in a repository pays for reading the config.

Inert-config check: before content-touching, merge, or network subcommands
(:data:`_CONTENT_VERBS`, :data:`_VERB_EXEC_KEYS`), :func:`check_inert_config`
reads repository-local config (``git config --local --list -z --show-origin``
and, when ``extensions.worktreeConfig`` is enabled, ``config.worktree`` via
``--worktree``) and refuses to run if the local config sets any executable
key that the subcommand can invoke and that :data:`PRELUDE` / ``_DIFF_FLAGS``
do not already neutralise:

- ``filter.<name>.clean`` / ``.smudge`` / ``.process`` (including
  ``filter.lfs.*`` written by ``git lfs install --local``) on worktree/index
  content-touching verbs (``status``, ``diff``, ``diff-files``, ``diff-index``,
  ``add``, ``checkout``, ``switch``, ``restore``, ``stash``, ``worktree``,
  ``reset``, ``apply``, ``blame``, ``annotate``, and merge/clone verbs);
- ``merge.<name>.driver`` on merge-type verbs (``merge``, ``rebase``,
  ``cherry-pick``, ``revert``, ``am``, ``merge-tree``, ``pull``, ``stash``);
- ``core.sshCommand`` on network verbs (``fetch``, ``pull``, ``push``,
  ``clone``, ``ls-remote``, ``remote``, ``submodule``).

``alias.*`` (including ``!`` shell aliases) never apply because ``safegit``
runs only built-in git subcommands (git ignores aliases shadowing built-ins).
System and global config stay trusted and are not judged by this check. Set
``CTX_GIT_TRUST_LOCAL_CONFIG=1`` (``1``/``true``/``yes``/``on``) only for
trusted repositories where local filter/merge/ssh drivers are intentionally
permitted.

Known residual: :data:`PRELUDE` disables implicit submodule child-git spawning
(``diff.submodule=short``, ``submodule.recurse=false``,
``status.submoduleSummary=false``), while explicit ``git submodule`` commands
recursing into nested ``.gitmodules`` / submodule-local config are not handled
because ``safegit`` runs no submodule commands. A version manager's shim that
lets the repository pick the git binary and a repository-local config file
modified concurrently between the pre-check and command execution (TOCTOU) also
remain residual risks if an untrusted process can steer them.

``run`` is lossless: no output cap, no escaping. Callers keep their own limits.
Stdlib only and a leaf module; the hook hot path must never import it.
"""
from __future__ import annotations

import functools
import os
import re
import shutil
import stat
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

#: Placed before the subcommand. ``/dev/null`` as hooksPath makes git look for
#: hooks in a path that is not a directory, i.e. finds none. ``core.fsmonitor``
#: is set to the empty value, not ``false``: git 2.36+ parses it as a boolean
#: (empty is false), but git 2.16-2.35 runs ANY non-empty value as a hook
#: command, ``false`` and ``true`` included, and treats only empty as off.
#: Signature checks: ``log.showSignature`` makes ``log`` and ``show`` verify a
#: signed commit, and so does a ``%G`` placeholder in a format the repository
#: names (``format.pretty``), with ``gpg.program`` (or the ssh or x509 one),
#: which the repository can also name. Each program is set to the null device,
#: which git cannot run: a check that does start fails and reads as
#: unverified. Submodules: ``diff.submodule=diff`` (``log -p`` too) runs a
#: second ``git diff`` inside each submodule without ``--no-ext-diff``, so the
#: submodule's ``diff.external`` ran; ``submodule.recurse`` and
#: ``status.submoduleSummary`` start other git processes there. A child git
#: inherits these ``-c`` values, not a subcommand's switches.
PRELUDE: tuple[str, ...] = (
    "--no-pager",
    "--no-optional-locks",
    "-c", "core.fsmonitor=",
    "-c", f"core.hooksPath={os.devnull}",
    "-c", "core.pager=cat",
    "-c", "log.showSignature=false",
    "-c", f"gpg.program={os.devnull}",
    "-c", f"gpg.ssh.program={os.devnull}",
    "-c", f"gpg.x509.program={os.devnull}",
    "-c", "diff.submodule=short",
    "-c", "submodule.recurse=false",
    "-c", "status.submoduleSummary=false",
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

    reason: str  # git_missing | unsafe_git | timeout | spawn_failed | hooks_unknown | unsafe_local_config: ...


#: Every hook event git knows (``Documentation/githooks``, git 2.56). git 2.54
#: added hooks defined in config (``hook.<name>.command``, run for each
#: ``hook.<name>.event``), which ``core.hooksPath`` does not turn off. git
#: 2.55 added ``hook.<event>.enabled``, which turns off every hook defined in
#: config for that event; :func:`env` sets it false for each event (to older
#: git an unknown key). That switch alone is not enough: git reads
#: ``hook.<x>.enabled`` as the switch of the HOOK named x once the config
#: gives x a ``.command`` or ``.parallel``, so a repository that sets
#: ``hook.post-index-change.command`` makes the event switch a per-hook one.
#: :func:`command` therefore also turns each hook defined in config off by its
#: own name, on every git from 2.54 (_HOOKS_IN_CONFIG).
_HOOK_EVENTS = (
    "applypatch-msg", "pre-applypatch", "post-applypatch", "pre-commit", "pre-merge-commit",
    "prepare-commit-msg", "commit-msg", "post-commit", "pre-rebase", "post-checkout", "post-merge",
    "pre-push", "pre-receive", "update", "proc-receive", "post-receive", "post-update",
    "reference-transaction", "push-to-checkout", "pre-auto-gc", "post-rewrite", "sendemail-validate",
    "fsmonitor-watchman", "p4-changelist", "p4-prepare-changelist", "p4-post-changelist",
    "p4-pre-submit", "post-index-change",
)
#: The first git that runs hooks defined in config.
_HOOKS_IN_CONFIG = (2, 54)
#: Subcommands that fire no hook under the prelude: they update no ref and,
#: with optional locks off, write no index (``status`` refreshes it only when
#: it may take the lock; ``diff`` refreshes it regardless, so is not here).
_HOOKLESS = frozenset({
    "rev-parse", "status", "log", "show", "blame", "annotate", "ls-files", "ls-tree", "cat-file",
    "config", "version", "rev-list", "for-each-ref", "show-ref", "merge-base", "var",
})
#: Subcommands that never compare the worktree with the index, which is all
#: fsmonitor speeds up. Some read the index (a ``:path`` argument) or a
#: worktree file (``blame``), but none stat-compares the two. :func:`argv`
#: keeps the prelude's empty value for them, which is off on every git,
#: without working out fsmonitor_setting, whose memo check alone is 60-90 µs
#: of Python between git calls. Off is always safe.
_WORKTREE_BLIND = frozenset({
    "rev-parse", "log", "show", "blame", "annotate", "ls-tree", "cat-file", "config", "version",
    "rev-list", "for-each-ref", "show-ref", "merge-base", "var", "whatchanged", "format-patch",
    "diff-tree",
})


@functools.lru_cache(maxsize=8)
def _which(path: str | None) -> str | None:
    """The first git in an absolute directory of ``path``. A relative entry
    (``.``, ``bin``, an empty one) is skipped, and the answer is absolute:
    :func:`run` starts git with the repository as its working directory, so
    a relative name would run the repository's own file."""
    dirs = (path if path is not None else os.defpath).split(os.pathsep)
    found = shutil.which("git", path=os.pathsep.join(d for d in dirs if d and os.path.isabs(d)))
    return os.path.abspath(found) if found else None


def git_exe() -> str | None:
    """The git to run: ``CTX_GIT`` if set (it must be an executable file, not
    a silent fallback to PATH; a relative one is taken from this process's
    directory, not the repository's), else the first git on PATH (:func:`_which`),
    else None."""
    override = os.environ.get("CTX_GIT", "").strip()
    if override:
        override = os.path.abspath(override)
        return override if os.path.isfile(override) and os.access(override, os.X_OK) else None
    return _which(os.environ.get("PATH"))


#: ``GIT_ALLOW_PROTOCOL`` names the transports git may use, and this one is
#: none that a URL can select: ``/`` is not a URL scheme character, so no
#: ``<helper>::`` or ``<helper>://`` URL names it, and a URL with ``/`` before
#: its first ``:`` is a local path (the ``file`` transport). An empty value
#: is not enough: a URL that starts with ``::`` names the remote helper ``""``
#: (``git-remote-`` on PATH), which an empty list allows.
_NO_TRANSPORT = "ctx/none"


def _absolute_path_dirs(path: str | None) -> str | None:
    """``PATH`` without its relative entries (``.``, ``bin``, an empty one):
    every git runs in the repository, where a relative entry finds the
    repository's own files (a pager, a helper, ``gpg``)."""
    if path is None:
        return None
    return os.pathsep.join(d for d in path.split(os.pathsep) if d and os.path.isabs(d))


def env(hooks_off: tuple[str, ...] = ()) -> dict[str, str]:
    """Allowlist environment, deterministic for a given parent environment.

    Beyond the kept variables (``PATH`` without relative entries,
    _absolute_path_dirs) it sets: no transport at all (``GIT_ALLOW_PROTOCOL``
    names none a URL can select, _NO_TRANSPORT, which overrides every
    ``protocol.*.allow`` setting the repository makes; ``GIT_NO_LAZY_FETCH``,
    in git 2.45 and the 2.39.4 to 2.44.1 maintenance releases, stops a
    partial clone's fetch of a missing object before it starts), and
    ``hook.<event>.enabled=false`` for every hook event (_HOOK_EVENTS), plus
    ``hook.<name>.enabled=false`` for each name in ``hooks_off``, through
    ``GIT_CONFIG_COUNT``, which takes a key as written (a ``-c`` splits it at
    its first ``=``)."""
    out = {k: os.environ[k] for k in _ENV_KEEP if k in os.environ}
    if "PATH" in out:
        out["PATH"] = _absolute_path_dirs(out["PATH"])
    out.update({
        "LANG": "C", "LC_ALL": "C",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_ALLOW_PROTOCOL": _NO_TRANSPORT,
        "GIT_NO_LAZY_FETCH": "1",
    })
    keys = [f"hook.{name}.enabled" for name in (*_HOOK_EVENTS, *hooks_off)]
    out["GIT_CONFIG_COUNT"] = str(len(keys))
    for i, key in enumerate(keys):
        out[f"GIT_CONFIG_KEY_{i}"] = key
        out[f"GIT_CONFIG_VALUE_{i}"] = "false"
    return out


_FSMONITOR_OFF = "core.fsmonitor="
#: git's own fsmonitor daemon (``core.fsmonitor=true``) needs git 2.36; before
#: that every non-empty value is a hook command name.
_FSMONITOR_BUILTIN = (2, 36)
_VERSION_TIMEOUT = 5.0
#: Larger config, ``.git`` or ``commondir`` files are not read: the setting is
#: then unknown, which is ``false``.
_READ_CAP = 1 << 20
#: git reads this much of a ``HEAD`` to tell whether a directory is a git dir.
_HEAD_READ = 255
#: git's own nesting limit for config includes; deeper is an error in git.
_MAX_INCLUDE_DEPTH = 10
#: How many config files (absent ones included) and how many characters of
#: them one answer reads. git sets no such limit, but every file is read before
#: ``run``'s timeout starts, and a trusted file can be the repository's (HOME
#: inside it): ten includes per file nested ten deep would be 10^10 reads. A
#: real setup reads a handful of files. Past either limit the setting is
#: unknown, so ``false``; 4 MiB parses in about half a second at worst.
_MAX_CONFIG_FILES = 64
_MAX_CONFIG_CHARS = 4 << 20
_HEX_OID = re.compile(rb"[0-9a-fA-F]{40}")
#: git's own isspace (sane-ctype): no vertical tab or form feed.
_GIT_SPACE = b" \t\n\r"
#: One section header and the blanks after it, matched at a position: a line
#: holding several headers is walked once, not rescanned after each one.
_SECTION = re.compile(r'\[\s*([A-Za-z0-9.-]+)\s*("(?:[^"\\]|\\.)*"\s*)?\]\s*')
#: git reads any number of headers on one line; a real config has one or two.
#: Past this many the file is a hostile one and the setting is unknown.
_MAX_LINE_HEADERS = 100
#: The start of a value up to its first escape, quote or comment character.
_PLAIN_VALUE = re.compile(r'[^\\"#;]*')
#: Characters git versions read differently inside an unquoted value (2.43:
#: as a space; 2.56: as written) or that no include path needs, and U+FFFD:
#: a byte that is not UTF-8 is read as it (_read_text), so the file read
#: would not be the one git includes.
_CONTROL = frozenset(chr(c) for c in range(0x20)) | {"\x7f", "\ufffd"}
_GIT_TRUE = frozenset({"true", "yes", "on"})
_GIT_FALSE = frozenset({"false", "no", "off", ""})
_GIT_INT = re.compile(r"([+-]?)(0[xX][0-9a-fA-F]+|0[0-7]*|[1-9][0-9]*)([kKmMgG]?)")
_INT_UNITS = {"": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30}

#: fsmonitor_setting's memo, so a process that runs git many times does not
#: re-read and re-parse every config file on each call (about 100 to 130 µs
#: a call on a small repository, against about 30 µs to re-check the marks).
#: Keyed by the resolved root, the
#: effective uid and every environment value that moves a trusted file. An
#: entry holds the answer, a mark for every path the answer read, looked at or
#: found absent (_mark), the git version it used (asked again of the git that
#: runs on each use: _git_version caches it by the binary's identity and the
#: directory), and
#: the wall-clock time the computation started. It is used only while every
#: mark is the same and every file's timestamps are older than that start by
#: more than the filesystem's timestamp granularity: a same-size rewrite
#: inside one timestamp tick keeps every field (git's racy-clean rule; the
#: margins are rescue's: 2 s on whole-second timestamps, else 50 ms). Each
#: mark comes from the same stat as the decision it supports. An answer that
#: failed (any _Unsure or error, which includes every path whose stat failed
#: for another reason than "not there"), found no repository, or holds an
#: _UNKNOWN mark (a ``~name`` include, which reads the user database) is not
#: kept. A change that moves no stat field is not seen: a store through a
#: shared writable mapping, an ACL or a group membership that changes what
#: ``access`` answers for a git dir's ``objects`` or ``refs``. That is
#: accepted because every answer, stale or not, is off or git's own daemon:
#: none runs a program.
_FSMONITOR_MEMO: dict[tuple, tuple[str, tuple, tuple[int, int] | None, int]] = {}
_FSMONITOR_MEMO_MAX = 64
_SETTLE_COARSE_NS = 2_000_000_000
_SETTLE_FINE_NS = 50_000_000
#: The mark of an input whose state cannot be shown unchanged: a path whose
#: stat now fails for a reason other than "not there" (_mark), or a ``~name``
#: include (_include_target). An answer holding one is not kept, and a kept
#: mark that now reads as this one is a miss.
_UNKNOWN = ("?",)
_ESCAPES = {"n": "\n", "t": "\t", "b": "\b", "\\": "\\", '"': '"'}
_WANTED = frozenset({
    "core.fsmonitor", "extensions.worktreeconfig", "core.repositoryformatversion", "core.bare",
})
#: Sections whose keys are read; ``include`` for ``include.path``.
_READ_SECTIONS = frozenset(k.partition(".")[0] for k in _WANTED) | {"include"}


class _Unsure(Exception):
    """The effective setting cannot be worked out safely: fsmonitor stays off."""


class _NoFollow(str):
    """A path that is looked at, and marked, without following a final
    symlink (lstat), as git looks at a git dir's ``HEAD``."""


@dataclass
class _Budget:
    """What one answer may still read (_MAX_CONFIG_FILES, _MAX_CONFIG_CHARS)."""

    files: int
    chars: int

    @classmethod
    def fresh(cls) -> _Budget:
        return cls(_MAX_CONFIG_FILES, _MAX_CONFIG_CHARS)


def _see(seen: list | None, path: str, mark: tuple | None) -> None:
    if seen is not None:
        seen.append((path, mark))


def _is_devnull(st: os.stat_result) -> bool:
    try:
        return stat.S_ISCHR(st.st_mode) and st.st_rdev == os.stat(os.devnull).st_rdev
    except OSError:
        return False


def _mark_of(st: os.stat_result) -> tuple:
    """What the memo compares for one path. A regular file: device, inode,
    owner, size, mtime and ctime. Anything else (a directory such as the git
    dir, a symlink, ``/dev/null``): device, inode, owner, group and mode
    (type and permissions), without timestamps, because a directory's
    timestamps move whenever git renames a file in it (the index, on most
    commands). Every answer that depends on a directory depends on which
    directory it is, who owns it and whether it may be searched, not on what
    is in it beyond the paths marked on their own."""
    if stat.S_ISREG(st.st_mode):
        return ("f", st.st_dev, st.st_ino, st.st_uid, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    return ("o", st.st_dev, st.st_ino, st.st_uid, st.st_gid, st.st_mode)


def _mark(path: str) -> tuple | None:
    """The mark of ``path`` now (following symlinks, as every read here
    does, except for a _NoFollow path, whose mark as a symlink adds its
    target: a new link can reuse the old one's inode), None when it is not
    there, _UNKNOWN when that cannot be told."""
    if path == os.devnull:
        return ("null",)
    try:
        if isinstance(path, _NoFollow):
            st = os.lstat(path)
            return (*_mark_of(st), os.readlink(path)) if stat.S_ISLNK(st.st_mode) else _mark_of(st)
        return _mark_of(os.stat(path))
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError):
        return _UNKNOWN


def _settled(mark: tuple | None, started_ns: int) -> bool:
    """Whether a file's mark can prove it unchanged since ``started_ns``: its
    mtime and ctime are older than that by more than the timestamp
    granularity. Marks without timestamps (absent paths, directories) always
    can."""
    if mark is None or mark[0] != "f":
        return True
    mtime, ctime = mark[5], mark[6]
    coarse = mtime % 1_000_000_000 == 0 or ctime % 1_000_000_000 == 0
    margin = _SETTLE_COARSE_NS if coarse else _SETTLE_FINE_NS
    return max(mtime, ctime) + margin < started_ns


def _read_bytes(
    path: str | os.PathLike[str], seen: list | None = None, *, cap: int = _READ_CAP, truncate: bool = False,
) -> bytes | None:
    """The bytes of a small regular file; None when it does not exist.

    Most files read here are the repository's (``.git``, ``HEAD``,
    ``commondir``, its config), and they are read before ``run``'s timeout
    starts, so a plain read is not safe: a FIFO blocks the open forever and
    ``/dev/zero`` never ends. Only a regular file is read, through a symlink
    too (a dotfiles ``~/.gitconfig`` is often one) unless ``path`` is
    _NoFollow; ``os.devnull`` reads as empty, as git reads it. The type is
    checked before the open, because opening a device can itself act, and
    again on the open descriptor (non-blocking, so a FIFO swapped in between
    cannot hang it). Anything else raises :class:`_Unsure`, as does a file
    longer than ``cap`` bytes unless ``truncate`` (then its first ``cap``
    bytes are returned, as git reads only the start of a ``HEAD``).

    With ``seen``, appends ``(path, mark)`` for the memo (_mark): the mark of
    the descriptor read, taken before the read, or None when absent."""
    key = path if isinstance(path, _NoFollow) else os.fspath(path)
    nofollow = isinstance(path, _NoFollow)
    if key == os.devnull:
        _see(seen, key, ("null",))
        return b""
    try:
        st = os.lstat(key) if nofollow else os.stat(key)
        if not stat.S_ISREG(st.st_mode):
            if _is_devnull(st):
                _see(seen, key, _mark_of(st))
                return b""
            raise _Unsure(f"not a regular file: {key}")
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(key, flags | (getattr(os, "O_NOFOLLOW", 0) if nofollow else 0))
    except (FileNotFoundError, NotADirectoryError):
        _see(seen, key, None)
        return None
    except OSError as exc:
        raise _Unsure(str(exc)) from None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise _Unsure(f"not a regular file: {key}")
        _see(seen, key, _mark_of(fst))
        data = b""
        while len(data) <= cap:
            chunk = os.read(fd, cap + 1 - len(data))
            if not chunk:
                break
            data += chunk
    except OSError as exc:
        raise _Unsure(str(exc)) from None
    finally:
        os.close(fd)
    if len(data) > cap:
        if not truncate:
            raise _Unsure(f"larger than {cap} bytes: {key}")
        data = data[:cap]
    return data


def _read_text(path: str | os.PathLike[str], seen: list | None = None) -> str | None:
    """A config file's text (:func:`_read_bytes`), decoded as git reads it: a
    UTF-8 byte-order mark is skipped."""
    data = _read_bytes(path, seen)
    return None if data is None else data.decode("utf-8-sig", errors="replace")


def _git_bool(value: str) -> bool | None:
    """git's ``git_parse_maybe_bool``: ``true``/``yes``/``on`` and
    ``false``/``no``/``off``/empty in any case, or an integer that fits git's
    int (decimal, octal or hex, optional k/m/g unit, leading whitespace
    skipped as strtoimax skips it), true when non-zero. None for anything
    else, which git reads as a program, or for a key that must be a boolean
    dies on. ``0b1`` is None too: a C23 libc's strtoimax reads it as 1,
    an older one stops at the ``b``, so git's answer depends on its build."""
    low = value.lower()
    if low in _GIT_TRUE:
        return True
    if low in _GIT_FALSE:
        return False
    # strtoimax skips leading C whitespace: git reads " 1" as true.
    m = _GIT_INT.fullmatch(value.lstrip(" \t\n\v\f\r"))
    if m is None:
        return None
    _sign, digits, unit = m.groups()  # the sign cannot make a number zero
    base = 16 if digits[:2].lower() == "0x" else 8 if digits[0] == "0" else 10
    n = int(digits, base) * _INT_UNITS[unit.lower()]
    return n != 0 if n < (1 << 31) else None  # out of git's int range: not a boolean


def _scan_value(raw: str, buf: list[str], quoted: bool) -> tuple[bool, bool]:
    """git's value syntax for one line of a value, appended to ``buf``:
    returns ``(still quoted, continues on the next line)``. Quotes are
    dropped, ``#``/``;`` outside quotes starts a comment, ``\\`` escapes are
    decoded, leading and trailing blanks are dropped. A tab or carriage
    return between words outside quotes is kept, as git 2.56 keeps it; git
    2.43 reads it as a space. No result depends on which: an include path
    holding either is refused (:func:`_include_target`), and neither can
    make a boolean. An escape git rejects,
    or a quote left open at the end of the line, raises _Unsure (git refuses
    the whole file)."""
    blanks = ""
    chars = iter(raw)
    for ch in chars:
        if ch in " \t\r" and not quoted:
            blanks += ch if buf else ""
            continue
        if ch in "#;" and not quoted:
            return quoted, False
        buf.extend(blanks)
        blanks = ""
        if ch == "\\":
            nxt = next(chars, None)
            if nxt is None:
                return quoted, True
            if nxt not in _ESCAPES:
                raise _Unsure("bad escape in a config value")
            buf.append(_ESCAPES[nxt])
        elif ch == '"':
            quoted = not quoted
        else:
            buf.append(ch)
    if quoted:
        raise _Unsure("unterminated quote in a config value")
    return quoted, False


def _home() -> str | None:
    """HOME as git reads it for ``~/``: the variable as set (empty included;
    git never asks the user database for it), None when unset. git for
    Windows sets HOME from the user's profile when it is unset; Python's
    ``~`` stands in for that there (not checked against git for Windows)."""
    home = os.environ.get("HOME")
    if home is None and os.name == "nt":
        expanded = os.path.expanduser("~")
        return None if expanded == "~" else expanded
    return home


def _include_target(including: str | os.PathLike[str], value: str, seen: list | None = None) -> str:
    """Where an ``include.path`` value points, as git resolves it: ``~`` and
    ``~/`` from HOME (_home; unset is an error in git), relative to the
    directory of the including file as named. A ``~name`` form reads the
    user database, which no mark covers, so it adds an _UNKNOWN mark to
    ``seen`` and the answer is not memoized."""
    if value.startswith("%(prefix)/"):
        raise _Unsure("include relative to git's install prefix")
    if _CONTROL.intersection(value):
        raise _Unsure("include path with a tab, control character or non-UTF-8 byte")
    if value == "~" or value.startswith("~/"):
        home = _home()
        if home is None:
            raise _Unsure("include path under ~ with HOME unset")
        target = home + value[1:]
    elif value.startswith("~"):
        _see(seen, value, _UNKNOWN)
        target = os.path.expanduser(value)
        if target.startswith("~"):
            raise _Unsure("include path names an unknown user")
    else:
        target = value
    if not os.path.isabs(target):
        target = os.path.join(os.path.dirname(os.fspath(including)), target)
    return target


def _config_entries(
    path: str | os.PathLike[str], *, trusted: bool, depth: int = 0, seen: list | None = None,
    budget: _Budget | None = None,
) -> list[tuple[str, str]]:
    """``(key, value)`` for ``core.fsmonitor`` and ``extensions.worktreeconfig``
    in one config file, in the order git applies them (a bare key is
    ``true``). An absent file gives none.

    In a trusted file a plain ``[include] path`` is followed and its entries
    spliced in at its position (_include_target, at most
    ``_MAX_INCLUDE_DEPTH`` deep, read the same safe way). Any
    ``[includeIf]`` section, any other include form, and any include in a
    repository file raise _Unsure: what it would set is not known here. A
    trusted file can really be the repository's (HOME inside the
    repository). What it sets needs no check, since only a boolean is ever
    kept, which the repository's own config can set anyway; how much it
    makes this read does: ``budget`` (one per answer, a fresh one when not
    given) caps the files and characters read, and past it raises _Unsure.
    ``seen`` collects the memo's marks (_read_text)."""
    if depth > _MAX_INCLUDE_DEPTH:
        raise _Unsure("config includes nested too deep")
    budget = budget if budget is not None else _Budget.fresh()
    budget.files -= 1
    if budget.files < 0:
        raise _Unsure(f"more than {_MAX_CONFIG_FILES} config files")
    text = _read_text(path, seen)
    if text is None:
        return []
    budget.chars -= len(text)
    if budget.chars < 0:
        raise _Unsure(f"more than {_MAX_CONFIG_CHARS} characters of config")
    out: list[tuple[str, str]] = []
    section = ""
    pending: tuple[str, list[str], bool] | None = None  # a value continued by a trailing backslash

    def take(key: str, value: str | None) -> None:
        if key == "include.path":
            if value is None:
                raise _Unsure("include.path without a value")
            target = _include_target(path, value, seen)
            out.extend(_config_entries(target, trusted=True, depth=depth + 1, seen=seen, budget=budget))
        elif key in _WANTED:
            out.append((key, "true" if value is None else value))

    # git's reader folds CRLF to LF and keeps a lone CR; without the fold a
    # continuation line ending in backslash-CRLF read as a bad escape.
    for raw in text.replace("\r\n", "\n").split("\n"):
        if pending is not None:
            key, buf, quoted = pending
            quoted, more = _scan_value(raw, buf, quoted)
            pending = (key, buf, quoted) if more else None
            if not more:
                take(key, "".join(buf))
            continue
        line = raw.strip(" \t\r")
        pos = headers = 0
        while line.startswith("[", pos):  # git allows several headers on one line
            headers += 1
            if headers > _MAX_LINE_HEADERS:
                raise _Unsure("too many section headers on one line")
            m = _SECTION.match(line, pos)
            if m is None:
                raise _Unsure("config section header not understood")
            head, sub = m.group(1).lower(), m.group(2)
            if head.split(".")[0] in ("include", "includeif") and not (trusted and head == "include" and sub is None):
                raise _Unsure("conditional or repository config include")
            section = "" if sub is not None else head
            pos = m.end()
        line = line[pos:]
        if not line or line[0] in "#;":
            continue
        if section not in _READ_SECTIONS and "\\" not in line and '"' not in line:
            # Most lines of a large config ([branch], [remote]) end here: the
            # key is not read, and with no escape or quote its value can
            # neither continue on the next line nor make git refuse the file.
            continue
        name, sep, rest = line.partition("=")
        key = section + "." + name.strip(" \t").lower()
        if not sep:
            take(key, None)
            continue
        plain = _PLAIN_VALUE.match(rest).end()
        if plain == len(rest) or rest[plain] in "#;":
            # No escape or quote before the end or a comment: git's value is
            # that text with its outer blanks stripped (inner ones as in
            # _scan_value), and it does not continue. Nearly every value is
            # like this; the character scan is slow.
            take(key, rest[:plain].strip(" \t\r"))
            continue
        buf = []
        quoted, more = _scan_value(rest, buf, False)
        if more:
            pending = (key, buf, quoted)
        else:
            take(key, "".join(buf))
    if pending is not None:  # a backslash on the last line ends the value
        take(pending[0], "".join(pending[1]))
    return out


def _valid_head(path: Path, seen: list | None) -> bool:
    """git's ``validate_headref`` for a candidate git dir's ``HEAD``: a
    symlink whose target starts with ``refs/``, or a regular file whose
    first 255 bytes start with ``ref:``, git's blanks and ``refs/``, or with
    a 40-digit hex object id. Looked at, and marked, without following a
    final symlink, as git looks at it (_NoFollow). A directory is not valid
    (git's read of it fails); any other kind of file raises _Unsure (git
    would try to read a FIFO, and block)."""
    head = _NoFollow(os.fspath(path))
    try:
        st = os.lstat(head)
    except (FileNotFoundError, NotADirectoryError):
        _see(seen, head, None)
        return False
    except (OSError, ValueError) as exc:
        raise _Unsure(f"cannot stat {head}: {exc}") from None
    if stat.S_ISDIR(st.st_mode):
        _see(seen, head, _mark_of(st))
        return False
    if stat.S_ISLNK(st.st_mode):
        try:
            target = os.readlink(head)
        except OSError as exc:
            raise _Unsure(f"cannot read the link {head}: {exc}") from None
        _see(seen, head, (*_mark_of(st), target))
        return target.startswith("refs/")
    data = _read_bytes(head, seen, cap=_HEAD_READ, truncate=True)
    if data is None:
        raise _Unsure(f"{head} went away")
    # git reads it as a C string; each check below is a prefix no NUL matches
    if data.startswith(b"ref:") and data[4:].lstrip(_GIT_SPACE).startswith(b"refs/"):
        return True
    return _HEX_OID.match(data) is not None


def _searchable(path: Path, seen: list | None) -> bool:
    """git's ``access(path, X_OK)`` for a git dir's ``objects`` or ``refs``,
    with the mark of what it asked about (owner, group and mode included)."""
    key = os.fspath(path)
    mark = _mark(key)
    if mark == _UNKNOWN:
        raise _Unsure(f"cannot stat {key}")
    _see(seen, key, mark)
    return mark is not None and os.access(key, os.X_OK)


def _common_dir(git_dir: Path, seen: list | None) -> Path:
    """git's ``get_common_dir``: the directory ``git_dir/commondir`` names
    (its trailing CR and LF dropped; relative to ``git_dir``), else
    ``git_dir``. An empty ``commondir`` raises _Unsure: git dies on it."""
    data = _read_bytes(git_dir / "commondir", seen)
    if data is None:
        return git_dir
    if not data:
        raise _Unsure(f"empty {git_dir / 'commondir'}")
    ref = os.fsdecode(data.rstrip(b"\r\n"))
    return Path(ref) if os.path.isabs(ref) else git_dir / ref


def _git_directory(suspect: Path, seen: list | None) -> Path | None:
    """git's ``is_git_directory``: the common dir when ``suspect`` has a valid
    ``HEAD`` (_valid_head) and its common dir has ``objects`` and ``refs`` it
    may search; None when it is not a git dir."""
    if not _valid_head(suspect / "HEAD", seen):
        return None
    common = _common_dir(suspect, seen)
    if _searchable(common / "objects", seen) and _searchable(common / "refs", seen):
        return common
    return None


def _gitfile_target(dot: Path, seen: list | None) -> Path:
    """The git dir a ``.git`` file names, read as git's ``read_gitfile_gently``
    reads it: ``gitdir: `` with its one space, then the path with trailing
    CR and LF dropped, relative to the file's directory. Anything else
    raises _Unsure (git refuses the repository)."""
    data = _read_bytes(dot, seen)
    if data is None:
        raise _Unsure(f"{dot} went away")
    if not data.startswith(b"gitdir: "):
        raise _Unsure(f"not a gitdir file: {dot}")
    target = os.fsdecode(data.rstrip(b"\r\n")[len(b"gitdir: "):])
    if not target:
        raise _Unsure(f"no path in {dot}")
    return Path(target) if os.path.isabs(target) else dot.parent / target


def _git_dirs(root: Path, seen: list | None = None) -> tuple[Path, Path, Path] | None:
    """``(worktree, git_dir, common_dir)`` for the repository git would find
    from ``root``; None outside one. As in git's discovery, each directory
    from ``root`` up is asked, in order: is its ``.git`` a git dir
    (_git_directory), or a file naming one (_gitfile_target; naming anything
    else raises _Unsure, as git refuses it); if neither, is the directory
    itself a git dir. That last case is a bare repository, or a git dir the
    walk started in, and raises _Unsure: its config is not followed here.
    The walk stops, finding nothing, at a directory on another filesystem
    than ``root``'s, as git does without ``GIT_DISCOVERY_ACROSS_FILESYSTEM``
    (which the safegit environment drops). On POSIX a repository raises
    _Unsure when another user owns its worktree directory, its ``.git`` (file
    or directory) or its git dir, all of which git checks ("dubious
    ownership"), or its common dir, which git does not check. Stricter than
    git in both ways: ``safe.directory`` is not consulted, so a repository
    git accepts through it is off here too. ``seen`` collects the memo's marks: every directory and ``.git`` looked
    at on the way up, then the directories and files read.

    Each directory and ``.git`` is stat'ed once, and both the decision
    (another filesystem; a directory, a gitdir file, or not there) and the
    mark come from that stat, as do the ownership checks: a ``.git`` created,
    removed or re-owned, or a mount made, after its decision gives another
    mark on the next call. A ``.git`` whose stat fails for another reason
    than "not there" (a symlink loop, no search permission), or that is
    neither a directory nor a regular file, raises _Unsure: git 2.56 refuses
    such a repository, where git 2.43 passed over it to the directory above,
    so no answer fits both but off."""
    uid = os.geteuid() if hasattr(os, "geteuid") else None
    start_dev = None
    for here in (root, *root.parents):
        try:
            here_st = os.stat(here)
        except (OSError, ValueError) as exc:
            raise _Unsure(f"cannot stat {here}: {exc}") from None
        _see(seen, os.fspath(here), _mark_of(here_st))
        if start_dev is None:
            start_dev = here_st.st_dev
        elif here_st.st_dev != start_dev:
            return None  # git stops at a filesystem boundary
        dot = here / ".git"
        try:
            dot_st = os.stat(dot)
        except (FileNotFoundError, NotADirectoryError):
            dot_st = None
        except (OSError, ValueError) as exc:
            raise _Unsure(f"cannot stat {dot}: {exc}") from None
        _see(seen, os.fspath(dot), None if dot_st is None else _mark_of(dot_st))
        if dot_st is not None:
            if stat.S_ISREG(dot_st.st_mode):
                git_dir = _gitfile_target(dot, seen)
                common = _git_directory(git_dir, seen)
                if common is None:
                    raise _Unsure(f"{dot} names no git directory")
            elif stat.S_ISDIR(dot_st.st_mode):
                git_dir, common = dot, _git_directory(dot, seen)
            else:
                raise _Unsure(f"neither a directory nor a file: {dot}")
            if common is not None:
                stats = [here_st, dot_st]
                for other in dict.fromkeys(p for p in (git_dir, common) if p != dot):
                    stats.append(os.stat(other))
                    _see(seen, os.fspath(other), _mark_of(stats[-1]))
                if uid is not None and any(st.st_uid != uid for st in stats):
                    raise _Unsure("repository owned by another user")
                return here, git_dir, common
            # a .git directory that is not a git dir: git passes over it
        if _git_directory(here, seen) is not None:
            raise _Unsure(f"{here} is itself a git directory")
    return None


def _absolute(path: str) -> str:
    """``path``, which git would read relative to its working directory when
    it is relative: such a location raises _Unsure."""
    if path != os.devnull and not os.path.isabs(path):
        raise _Unsure(f"a config location relative to git's working directory: {path}")
    return path


def _trusted_config_files() -> list[str]:
    """System then global config, lowest precedence first, found as git
    finds them. System: ``GIT_CONFIG_SYSTEM`` when set (empty: no file),
    in normal form (a ``.``, ``..``, repeated or trailing separator raises
    _Unsure: git folds them its own way), else ``/etc/gitconfig``.
    Global: ``GIT_CONFIG_GLOBAL`` alone when set (empty: no file), else
    ``$XDG_CONFIG_HOME/git/config`` (``$HOME/.config/git/config`` when
    XDG_CONFIG_HOME is unset or empty) and ``$HOME/.gitconfig``, neither
    from HOME when HOME is unset (_home). A relative location raises
    _Unsure (_absolute). A git built with another prefix (Homebrew, Git for
    Windows) reads ``<prefix>/etc/gitconfig``, which is missed here, so a
    value set only there falls back to the safe ``false``."""
    files: list[str] = []
    system = os.environ.get("GIT_CONFIG_SYSTEM")
    if system is None:
        files.append("/etc/gitconfig")
    elif system:
        if system != os.devnull and os.path.normpath(system) != system:
            # git folds ".", ".." and repeated separators its own way (a
            # trailing "/" kept, ".." above the root an error), not Python's
            raise _Unsure(f"a GIT_CONFIG_SYSTEM that is not in normal form: {system}")
        files.append(_absolute(system))
    configured = os.environ.get("GIT_CONFIG_GLOBAL")
    if configured is not None:
        if configured:
            files.append(_absolute(configured))
        return files
    home = _home()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        files.append(_absolute(xdg + "/git/config"))
    elif home is not None:
        files.append(_absolute(home + "/.config/git/config"))
    if home is not None:
        files.append(_absolute(home + "/.gitconfig"))
    return files


#: _git_version's answers, keyed by the binary's path and identity and the
#: directory it was asked in. A failure is not kept.
_VERSIONS: dict[tuple, tuple[int, int]] = {}
_VERSIONS_MAX = 64


def _git_version(exe: str | None, cwd: str | os.PathLike[str] | None = None) -> tuple[int, int] | None:
    """``(major, minor)`` of the git at ``exe``, asked once per binary and
    directory: the cache is keyed by the path, the file's identity (device,
    inode, size, mtime, ctime) and ``cwd``, so a git replaced at the same
    path is asked again, and a version manager's shim, which picks a git by
    the directory it runs in, is asked in the directory git will run in.
    None when it cannot be told (no binary, a failed or timed-out run, no
    version in the output); that is not cached. Asked with the safegit
    environment and a short timeout."""
    if exe is None:
        return None
    try:
        st = os.stat(exe)
    except (OSError, ValueError):
        return None
    where = None if cwd is None else os.fspath(cwd)
    key = (exe, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, where)
    hit = _VERSIONS.get(key)
    if hit is not None:
        return hit
    try:
        proc = subprocess.run(
            [exe, "--version"], capture_output=True, env=env(), stdin=subprocess.DEVNULL,
            cwd=where, timeout=_VERSION_TIMEOUT, check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    m = re.search(r"git version (\d+)\.(\d+)", proc.stdout.decode("utf-8", "replace"))
    if proc.returncode != 0 or m is None:
        return None
    if len(_VERSIONS) >= _VERSIONS_MAX:
        _VERSIONS.clear()
    _VERSIONS[key] = version = (int(m.group(1)), int(m.group(2)))
    return version


def fsmonitor_setting(root: str | os.PathLike[str] | None, exe: str | None = None) -> str:
    """The ``core.fsmonitor`` setting hardened git runs with in ``root``:
    ``false`` (sent as the empty value) or ``true`` (git's built-in daemon).

    The repository's value (its common ``config``, then ``config.worktree``,
    read only when that config sets ``extensions.worktreeConfig``) wins over
    the trusted system and global ones (:func:`_trusted_config_files`), as
    in git. A boolean true (``true``/``yes``/``on`` or a non-zero integer)
    gives ``true`` when the git that runs (``exe``, else :func:`git_exe`) is
    2.36 or later, else ``false``. Plain ``[include] path`` entries in
    trusted files are followed (:func:`_config_entries`).

    Everything else is ``false``: no root or no repository, a boolean false,
    a hook program named in any config (git would run it with the worktree
    as its directory, and whether a path resolves into the repository can
    change between any check here and git's exec), a bare repository or a
    git dir the walk starts in (_git_dirs), a repository whose ``.git``, git
    dir or common dir another user owns, any ``[includeIf]`` in a file read,
    any include in the repository's config, an ``extensions.worktreeConfig``
    that is not a boolean, a config location relative to git's working
    directory, more than ``_MAX_CONFIG_FILES`` config files or
    ``_MAX_CONFIG_CHARS`` characters of config, a file that is not a regular
    file of at most 1 MiB (an absent file and ``os.devnull`` read as empty),
    a line with more than ``_MAX_LINE_HEADERS`` section headers, and any
    error. Never raises.

    The answer is memoized (``_FSMONITOR_MEMO``): a later call for the same
    root, user and environment re-checks the mark of every path the answer
    read, and the version of the git that now runs when the answer used one,
    instead of reading them again."""
    if root is None:
        return "false"
    try:
        exe = exe or git_exe()
        resolved = Path(os.fspath(root)).resolve()
        key = (
            os.fspath(resolved), os.geteuid() if hasattr(os, "geteuid") else None,
            os.environ.get("GIT_CONFIG_SYSTEM"), os.environ.get("GIT_CONFIG_GLOBAL"),
            os.environ.get("XDG_CONFIG_HOME"), _home(),
        )
        hit = _FSMONITOR_MEMO.get(key)
        if hit is not None:
            answer, marks, version, started = hit
            if (all(_mark(path) == mark and _settled(mark, started) for path, mark in marks)
                    and (version is None or _git_version(exe, resolved) == version)):
                return answer
        started = time.time_ns()
        seen: list = []
        answer, version = _fsmonitor_answer(resolved, exe, seen)
    except Exception:
        return "false"
    if answer is not None and not any(mark == _UNKNOWN for _path, mark in seen):
        if len(_FSMONITOR_MEMO) >= _FSMONITOR_MEMO_MAX:
            _FSMONITOR_MEMO.clear()
        _FSMONITOR_MEMO[key] = (answer, tuple(dict.fromkeys(seen)), version, started)
    return answer or "false"


def _fsmonitor_answer(
    root: Path, exe: str | None, seen: list,
) -> tuple[str | None, tuple[int, int] | None]:
    """fsmonitor_setting's work: ``(answer, git version it used)``, with
    ``seen`` filled with the marks of every path read. The answer is None
    when it must not be memoized (no repository found); errors raise."""
    found = _git_dirs(root, seen)
    if found is None:
        return None, None
    _worktree, git_dir, common = found
    budget = _Budget.fresh()
    local = _config_entries(common / "config", trusted=False, seen=seen, budget=budget)
    formats = [v for k, v in local if k == "core.repositoryformatversion"]
    if formats and formats[-1].strip(" \t") not in ("0", "1"):
        raise _Unsure("a repository format version git dies on or reads as unset")
    worktree_config = [v for k, v in local if k == "extensions.worktreeconfig"]
    if worktree_config:
        on = _git_bool(worktree_config[-1])
        if on is None:  # git dies on it, or reads it by its libc (0b1)
            raise _Unsure("extensions.worktreeConfig is not a boolean")
        if on and formats:  # with no format version git reads no extension
            local += _config_entries(git_dir / "config.worktree", trusted=False, seen=seen, budget=budget)
    bare = [v for k, v in local if k == "core.bare"]
    if bare:
        is_bare = _git_bool(bare[-1])
        if is_bare is None:
            raise _Unsure("core.bare is not a boolean")
        if is_bare:  # git takes the repository as bare: no worktree to watch
            return "false", None
    values = [v for k, v in local if k == "core.fsmonitor"]
    if not values:
        values = [
            v for f in _trusted_config_files()
            for k, v in _config_entries(f, trusted=True, seen=seen, budget=budget) if k == "core.fsmonitor"
        ]
    if not values or not _git_bool(values[-1]):
        return "false", None  # unset, a boolean false, or a hook program: never passed on
    version = _git_version(exe, root)
    if version is None:
        raise _Unsure("the version of the git that runs cannot be told")
    return ("true" if version >= _FSMONITOR_BUILTIN else "false"), version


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


def _leading_c_opts(args: tuple[str, ...]) -> tuple[str, ...]:
    """Leading ``-C <dir>`` options before the subcommand so local-config
    inspection targets the same repository as the git command itself."""
    out: list[str] = []
    i = 0
    while i < len(args):
        if args[i] == "-C" and i + 1 < len(args):
            out.extend(("-C", args[i + 1]))
            i += 2
        elif args[i] == "-c":
            i += 2
        elif args[i].startswith("-"):
            i += 1
        else:
            break
    return tuple(out)


#: Explicit opt-in environment variable for trusted repositories where
#: repository-local executable config keys (such as ``filter.lfs.*``,
#: ``merge.*.driver``, or ``core.sshCommand``) are intentionally allowed.
TRUST_LOCAL_CONFIG_ENV = "CTX_GIT_TRUST_LOCAL_CONFIG"
_TRUST_TRUE = frozenset({"1", "true", "yes", "on"})
_CONFIG_CHECK_TIMEOUT = 5.0

#: Content-touching git subcommands (finalised from every ``safegit`` call site
#: in ``src/ctx/`` plus standard worktree/index/content verbs).
_CONTENT_VERBS: frozenset[str] = frozenset({
    "status", "diff", "diff-files", "diff-index", "diff-tree",
    "add", "checkout", "switch", "restore", "stash",
    "worktree", "reset", "apply",
    "show", "log", "blame", "annotate", "whatchanged", "format-patch",
})

#: Executable repository-local config key categories each git subcommand can
#: actually invoke AND that :data:`PRELUDE` / ``_DIFF_FLAGS`` / :func:`env` do
#: not already neutralise:
#:
#: - ``"filter"``: ``filter.<name>.clean``, ``filter.<name>.smudge``,
#:   ``filter.<name>.process`` (including ``filter.lfs.*`` from
#:   ``git lfs install --local``). Applies to verbs that read/write worktree or
#:   index file content through ``.gitattributes`` filters.
#: - ``"merge"``: ``merge.<name>.driver``. Applies only to merge-type verbs.
#: - ``"ssh"``: ``core.sshCommand``. Applies only to network verbs (promisor
#:   lazy-fetch transports on local reads are already blocked by
#:   ``GIT_ALLOW_PROTOCOL=""`` and ``GIT_NO_LAZY_FETCH=1``).
#:
#: Explicitly NOT in this table:
#: - ``show``, ``log``, ``diff-tree``, ``whatchanged``, ``format-patch`` map to
#:   ``()`` because ``diff.external``/``diff.*.textconv`` are disabled by
#:   ``_DIFF_FLAGS``, ``gpg.*program`` by ``log.showSignature=false`` in
#:   :data:`PRELUDE`, and promisor transports by :func:`env`.
#: - ``alias.*`` (including ``!`` shell aliases) never apply because
#:   ``safegit`` invokes only built-in git subcommands (git ignores aliases
#:   that shadow built-ins).
#: - ``core.fsmonitor``, ``core.hooksPath``, ``core.pager``,
#:   ``log.showSignature``, and ``hook.<name>.command`` are already neutralised
#:   by :data:`PRELUDE` and :func:`env`.
_VERB_EXEC_KEYS: dict[str, tuple[str, ...]] = {
    # Worktree / index content-touching verbs (filter drivers)
    "status": ("filter",),
    "diff": ("filter",),
    "diff-files": ("filter",),
    "diff-index": ("filter",),
    "add": ("filter",),
    "checkout": ("filter",),
    "switch": ("filter",),
    "restore": ("filter",),
    "worktree": ("filter",),
    "reset": ("filter",),
    "apply": ("filter",),
    "blame": ("filter",),
    "annotate": ("filter",),
    # ODB-only content verbs: diff/textconv/gpg/transport already neutralised
    "show": (),
    "log": (),
    "diff-tree": (),
    "whatchanged": (),
    "format-patch": (),
    # Merge-type verbs
    "stash": ("filter", "merge"),
    "merge": ("filter", "merge"),
    "rebase": ("filter", "merge"),
    "cherry-pick": ("filter", "merge"),
    "revert": ("filter", "merge"),
    "am": ("filter", "merge"),
    "merge-tree": ("merge",),
    # Network verbs
    "fetch": ("ssh",),
    "pull": ("filter", "merge", "ssh"),
    "push": ("ssh",),
    "clone": ("filter", "ssh"),
    "ls-remote": ("ssh",),
    "remote": ("ssh",),
    "submodule": ("filter", "ssh"),
}


def _trust_local_config() -> bool:
    return os.environ.get(TRUST_LOCAL_CONFIG_ENV, "").strip().lower() in _TRUST_TRUE


def _parse_config_z_with_origin(raw: bytes) -> list[tuple[str, str, str | None]]:
    """Parse ``git config --list -z --show-origin`` output into
    ``[(origin, key, value_or_none), ...]``.

    With ``-z --show-origin``, git emits two NUL-terminated fields per entry:
    ``<origin>\\0<key>\\n<value>\\0`` (or ``<origin>\\0<key>\\0`` for a
    valueless boolean key).
    """
    if not raw:
        return []
    parts = raw.split(b"\0")
    if parts and parts[-1] == b"":
        parts.pop()
    entries: list[tuple[str, str, str | None]] = []
    for i in range(0, len(parts) - 1, 2):
        origin = parts[i].decode("utf-8", "replace")
        kv = parts[i + 1].decode("utf-8", "replace")
        if "\n" in kv:
            key, val = kv.split("\n", 1)
            entries.append((origin, key, val))
        else:
            entries.append((origin, kv, None))
    return entries


def _matches_exec_category(key: str, categories: tuple[str, ...]) -> bool:
    """Return True if lowercased-section/var config ``key`` belongs to any
    executable category in ``categories``."""
    parts = key.split(".")
    if "filter" in categories and len(parts) >= 3:
        if parts[0].lower() == "filter" and parts[-1].lower() in ("clean", "smudge", "process"):
            return True
    if "merge" in categories and len(parts) >= 3:
        if parts[0].lower() == "merge" and parts[-1].lower() == "driver":
            return True
    if "ssh" in categories and key.lower() == "core.sshcommand":
        return True
    return False


def check_inert_config(
    root: str | os.PathLike[str],
    *args: str,
    exe: str | None = None,
    timeout: float | None = None,
) -> Refusal | None:
    """Verify repository-local git config contains no executable key that the
    requested subcommand can invoke (unless :data:`TRUST_LOCAL_CONFIG_ENV` is
    enabled).

    Reads only repository-local config via ``git config --local --list -z
    --show-origin`` and, when ``extensions.worktreeConfig`` is enabled,
    ``git config --worktree --list -z --show-origin``. System and global config
    remain trusted. Returns ``None`` when safe to proceed, or a :class:`Refusal`.
    """
    if _trust_local_config():
        return None
    at = _subcommand_index(args)
    if at is None:
        return None
    verb = args[at]
    categories = _VERB_EXEC_KEYS.get(verb, ())
    if not categories:
        return None
    exe = exe or git_exe()
    if exe is None:
        return Refusal("git_missing")

    leading_c = _leading_c_opts(args)
    check_timeout = _CONFIG_CHECK_TIMEOUT if timeout is None else min(timeout, _CONFIG_CHECK_TIMEOUT)

    def _query(scope_flag: str) -> subprocess.CompletedProcess | Refusal:
        try:
            return subprocess.run(
                [exe, *PRELUDE, *leading_c, "config", scope_flag, "--list", "-z", "--show-origin"],
                cwd=os.fspath(root), env=env(), stdin=subprocess.DEVNULL,
                capture_output=True, timeout=check_timeout, check=False,
            )
        except subprocess.TimeoutExpired:
            return Refusal("timeout")
        except OSError:
            return Refusal("spawn_failed")

    local_proc = _query("--local")
    if isinstance(local_proc, Refusal):
        return local_proc
    if local_proc.returncode != 0:
        err = local_proc.stderr.decode("utf-8", "replace")
        if _UNSAFE.search(err):
            return Refusal("unsafe_git")
        low = err.lower()
        if (
            "--local can only be used inside a git repository" in low
            or "not a git repository" in low
            or "dubious ownership" in low
        ):
            return None
        return Refusal(
            f"unsafe_local_config: could not inspect repository-local git config for {verb}"
        )

    # Effective repository-local key -> value (last wins, matching git).
    effective: dict[str, str | None] = {}
    for _origin, key, val in _parse_config_z_with_origin(local_proc.stdout):
        effective[key] = val

    # Check extensions.worktreeConfig and read config.worktree when enabled.
    wt_vals = [
        val for k, val in effective.items() if k.lower() == "extensions.worktreeconfig"
    ]
    if wt_vals:
        wt_enabled = _git_bool("true" if wt_vals[-1] is None else wt_vals[-1])
        if wt_enabled is None:
            return Refusal(
                "unsafe_local_config: invalid extensions.worktreeConfig in repository-local git config"
            )
        if wt_enabled:
            wt_proc = _query("--worktree")
            if isinstance(wt_proc, Refusal):
                return wt_proc
            if wt_proc.returncode == 0:
                for _origin, key, val in _parse_config_z_with_origin(wt_proc.stdout):
                    effective[key] = val
            else:
                wt_err = wt_proc.stderr.decode("utf-8", "replace")
                if _UNSAFE.search(wt_err):
                    return Refusal("unsafe_git")
                if not ("config.worktree" in wt_err and "No such file or directory" in wt_err):
                    return Refusal(
                        f"unsafe_local_config: could not inspect repository worktree git config for {verb}"
                    )

    blocked = sorted({
        key for key, val in effective.items()
        if _matches_exec_category(key, categories) and (val is None or bool(val.strip()))
    })
    if blocked:
        return Refusal(
            f"unsafe_local_config: repository-local git config sets executable key(s) "
            f"for {verb}: {', '.join(blocked)} "
            f"(note: git lfs install --local writes filter.lfs.*); "
            f"set {TRUST_LOCAL_CONFIG_ENV}=1 only for trusted repositories"
        )
    return None


def argv(
    *args: str, diff: bool = False, exe: str | None = None,
    root: str | os.PathLike[str] | None = None,
) -> list[str]:
    """``[git, *PRELUDE, *args]``; for the diffing subcommands (``_DIFFING``, or
    any with ``diff=True``) the external-diff and textconv switches that
    subcommand accepts are inserted right after it. With ``root``, the
    prelude's fsmonitor value is :func:`fsmonitor_setting` for it and this
    git (its ``false`` stays the prelude's empty value), for a subcommand
    that may compare the worktree with the index; one that never does
    (_WORKTREE_BLIND), or a call with no subcommand, keeps the empty value
    and the setting is not worked out. Raises ``FileNotFoundError`` when
    there is no git."""
    exe = exe or git_exe()
    if exe is None:
        raise FileNotFoundError("git")
    tail = list(args)
    at = _subcommand_index(args)
    if at is not None and (diff or args[at] in _DIFFING):
        tail[at + 1:at + 1] = _DIFFING.get(args[at], _DIFF_FLAGS)
    prelude = list(PRELUDE)
    if at is not None and args[at] not in _WORKTREE_BLIND:
        fsmonitor = fsmonitor_setting(root, exe=exe)
        if fsmonitor != "false":
            prelude[prelude.index(_FSMONITOR_OFF)] = f"core.fsmonitor={fsmonitor}"
    return [exe, *prelude, *tail]


def _hooks_in_config(
    root: str | os.PathLike[str], exe: str, args: tuple[str, ...],
) -> tuple[str, ...] | Refusal:
    """The name of every hook defined in config that git could run for
    ``args`` in ``root``, for :func:`env` to turn off one by one: each name
    with an ``.event``, ``.command`` or ``.parallel`` key, in any config
    (a plain ``[hook]`` section is the name ``""`` to git 2.54, as is
    ``[hook ""]``). Asked of git itself, with the same prelude, environment
    and directory as the command, so every include is read as the command
    reads it. ``()`` before git 2.54 (_HOOKS_IN_CONFIG) and for a subcommand
    that fires no hook (_HOOKLESS).

    A Refusal when git's version cannot be told or git cannot list its config
    (``hooks_unknown``), when it times out, and for ``worktree`` when the
    repository's own config (local or worktree scope) has a conditional
    include: the new worktree's git reads that config under another git dir
    and branch, where such an include can define a hook this listing never
    shows."""
    at = _subcommand_index(args)
    if at is None or args[at] in _HOOKLESS:
        return ()
    version = _git_version(exe, root)
    if version is None:
        return Refusal("hooks_unknown")
    if version < _HOOKS_IN_CONFIG:
        return ()
    try:
        proc = subprocess.run(
            [exe, *PRELUDE, "config", "--null", "--show-scope", "--get-regexp", r"^(hook|includeif)\."],
            cwd=os.fspath(root), env=env(), stdin=subprocess.DEVNULL, capture_output=True,
            timeout=_VERSION_TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired:
        return Refusal("timeout")
    except OSError:
        return Refusal("spawn_failed")
    if proc.returncode == 1:  # no such key
        return ()
    if proc.returncode != 0:
        return Refusal("hooks_unknown")
    fields = proc.stdout.split(b"\0")  # --show-scope --null: "scope\0key\nvalue\0" per entry
    names = []
    for scope, item in zip(fields[0::2], fields[1::2]):
        key = item.split(b"\n", 1)[0]  # a key holds no newline
        if key.startswith(b"includeif."):
            if args[at] == "worktree" and scope in (b"local", b"worktree"):
                return Refusal("hooks_unknown")
            continue
        name, _dot, sub = key[len(b"hook."):].rpartition(b".")
        if sub in (b"event", b"command", b"parallel"):
            names.append(os.fsdecode(name))
    return tuple(dict.fromkeys(names))


def command(
    root: str | os.PathLike[str],
    *args: str,
    diff: bool = False,
    timeout: float | None = None,
) -> tuple[list[str], dict[str, str]] | Refusal:
    """``(argv, env)`` of the hardened git :func:`run` starts in ``root``, or
    the Refusal it would return before starting it, for a caller that starts
    git itself (with ``root`` as its working directory)."""
    exe = git_exe()
    if exe is None:
        return Refusal("git_missing")
    hooks_off = _hooks_in_config(root, exe, args)
    if isinstance(hooks_off, Refusal):
        return hooks_off
    inert_refusal = check_inert_config(root, *args, exe=exe, timeout=timeout)
    if inert_refusal is not None:
        return inert_refusal
    return argv(*args, diff=diff, exe=exe, root=root), env(hooks_off)


def run(
    root: str | os.PathLike[str],
    *args: str,
    timeout: float | None = 30.0,
    input_bytes: bytes | None = None,
    text: bool = False,
) -> subprocess.CompletedProcess | Refusal:
    """Run hardened git in ``root``. Returns the CompletedProcess whatever its
    exit code (the caller owns that policy) or a Refusal."""
    prepared = command(root, *args, timeout=timeout)
    if isinstance(prepared, Refusal):
        return prepared
    cmd, git_env = prepared
    try:
        proc = subprocess.run(
            cmd, cwd=os.fspath(root), env=git_env,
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
