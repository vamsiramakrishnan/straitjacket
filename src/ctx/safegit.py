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

fsmonitor: the prelude's ``core.fsmonitor=`` (the empty value, off on every
git; before git 2.36 ``false`` is a hook command NAME) is the default, but
:func:`fsmonitor_setting` keeps a setting that cannot run a repository-chosen
program, so a large repo that relies on fsmonitor does not lose it on every
sidecar ``git status``: git's own daemon (a boolean true in any config, on git
2.36 or later) or an absolute program path outside the repository named in the
user's own global or system config. A program named in the repository's config
is still never run. Plain ``[include] path`` entries in the global and system
config are followed; an ``[includeIf]`` in any file read, or any include in the
repository's config, gives ``false``. The system file read is
``GIT_CONFIG_SYSTEM`` or ``/etc/gitconfig`` only. Every file is read with
:func:`_read_text` (regular files of at most 1 MiB), because the repository's
files are read before ``run``'s timeout starts. The answer is memoized per
process and re-checked by the identity of what it read
(``_FSMONITOR_MEMO``), so only a process's first git call in a repository
pays for reading the config.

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
PRELUDE: tuple[str, ...] = (
    "--no-pager",
    "--no-optional-locks",
    "-c", "core.fsmonitor=",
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


_FSMONITOR_OFF = "core.fsmonitor="
#: git's own fsmonitor daemon (``core.fsmonitor=true``) needs git 2.36; before
#: that every non-empty value is a hook command name.
_FSMONITOR_BUILTIN = (2, 36)
_VERSION_TIMEOUT = 5.0
#: Larger config, ``.git`` or ``commondir`` files are not read: the setting is
#: then unknown, which is ``false``.
_READ_CAP = 1 << 20
#: git's own nesting limit for config includes; deeper is an error in git.
_MAX_INCLUDE_DEPTH = 10
#: A hook value holding any of these is run by git through the shell
#: (run-command.c), so it is never passed on.
_SHELL_META = frozenset("|&;<>()$`\\\"' \t\n*?[#~=%")
#: One section header and the blanks after it, matched at a position: a line
#: holding several headers is walked once, not rescanned after each one.
_SECTION = re.compile(r'\[\s*([A-Za-z0-9.-]+)\s*("(?:[^"\\]|\\.)*"\s*)?\]\s*')
#: git reads any number of headers on one line; a real config has one or two.
#: Past this many the file is a hostile one and the setting is unknown.
_MAX_LINE_HEADERS = 100
#: The start of a value up to its first escape, quote or comment character.
_PLAIN_VALUE = re.compile(r'[^\\"#;]*')
#: Characters git versions read differently inside an unquoted value (2.43:
#: as a space; 2.56: as written) or that no program or include path needs,
#: and U+FFFD: a byte that is not UTF-8 is read as it (_read_text), so the
#: path passed on would not be the one configured.
_CONTROL = frozenset(chr(c) for c in range(0x20)) | {"\x7f", "\ufffd"}
_GIT_TRUE = frozenset({"true", "yes", "on"})
_GIT_FALSE = frozenset({"false", "no", "off", ""})
_GIT_INT = re.compile(r"([+-]?)(0[xX][0-9a-fA-F]+|0[0-7]*|[1-9][0-9]*)([kKmMgG]?)")
_INT_UNITS = {"": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30}

#: fsmonitor_setting's memo, so a process that runs git many times does not
#: re-read and re-parse every config file on each call (about 0.15 to 0.3 ms
#: a call, a tenth of a ``git rev-parse``). Keyed by the resolved root, the
#: git that runs, the effective uid and every environment value that moves a
#: trusted file. An entry holds the answer, a mark for every path the answer
#: read or found absent (_mark), the git version it used, and the wall-clock
#: time the computation started. It is used only while every mark is the same
#: and every file's timestamps are older than that start by more than the
#: filesystem's timestamp granularity: a same-size rewrite inside one
#: timestamp tick keeps every field (git's racy-clean rule; the margins are
#: rescue's: 2 s on whole-second timestamps, else 50 ms). An answer that
#: failed (any _Unsure or error) or found no repository is not kept. Even a
#: stale answer is one this function gives (off, git's own daemon, or a
#: program from the user's trusted config, passed with ``-c`` and so over the
#: repository's own value): it never names a program the repository chose.
_FSMONITOR_MEMO: dict[tuple, tuple[str, tuple, tuple[int, int] | None, int]] = {}
_FSMONITOR_MEMO_MAX = 64
_SETTLE_COARSE_NS = 2_000_000_000
_SETTLE_FINE_NS = 50_000_000
#: A mark that never equals another: a path whose stat failed for a reason
#: other than "not there" cannot be shown unchanged.
_UNKNOWN = ("?",)
_ESCAPES = {"n": "\n", "t": "\t", "b": "\b", "\\": "\\", '"': '"'}
_WANTED = frozenset({"core.fsmonitor", "extensions.worktreeconfig"})
#: Sections whose keys are read; ``include`` for ``include.path``.
_READ_SECTIONS = frozenset(k.partition(".")[0] for k in _WANTED) | {"include"}


class _Unsure(Exception):
    """The effective setting cannot be worked out safely: fsmonitor stays off."""


def _is_devnull(st: os.stat_result) -> bool:
    try:
        return stat.S_ISCHR(st.st_mode) and st.st_rdev == os.stat(os.devnull).st_rdev
    except OSError:
        return False


def _mark_of(st: os.stat_result) -> tuple:
    """What the memo compares for one path. A regular file: device, inode,
    owner, size, mtime and ctime. Anything else (a directory such as the git
    dir, ``/dev/null``): device, inode, owner and type, without timestamps,
    because a directory's timestamps move whenever git renames a file in it
    (the index, on most commands). Every answer that depends on a directory
    depends on which directory it is and who owns it, not on what is in it
    beyond the files marked on their own."""
    if stat.S_ISREG(st.st_mode):
        return ("f", st.st_dev, st.st_ino, st.st_uid, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    return ("o", st.st_dev, st.st_ino, st.st_uid, stat.S_IFMT(st.st_mode))


def _mark(path: str) -> tuple | None:
    """The mark of ``path`` now (following symlinks, as every read here
    does), None when it is not there, _UNKNOWN when that cannot be told."""
    if path == os.devnull:
        return ("null",)
    try:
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


def _read_text(path: str | os.PathLike[str], seen: list | None = None) -> str | None:
    """The text of a small regular file; None when it does not exist.

    Most files read here are the repository's (``.git``, ``commondir``, its
    config), and they are read before ``run``'s timeout starts, so a plain
    read is not safe: a FIFO blocks the open forever and ``/dev/zero`` never
    ends. Only a regular file of at most ``_READ_CAP`` bytes is read, through
    a symlink too (a dotfiles ``~/.gitconfig`` is often one); ``os.devnull``
    reads as empty, as git reads it. The type is checked before the open,
    because opening a device can itself act, and again on the open
    descriptor (non-blocking, so a FIFO swapped in between cannot hang it).
    Anything else raises :class:`_Unsure`. Decoded as git reads it: a UTF-8
    byte-order mark is skipped.

    With ``seen``, appends ``(path, mark)`` for the memo (_mark): the mark of
    the descriptor read, taken before the read, or None when absent."""
    if os.fspath(path) == os.devnull:
        if seen is not None:
            seen.append((os.fspath(path), ("null",)))
        return ""
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):
            if _is_devnull(st):
                if seen is not None:
                    seen.append((os.fspath(path), _mark_of(st)))
                return ""
            raise _Unsure(f"not a regular file: {path}")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    except (FileNotFoundError, NotADirectoryError):
        if seen is not None:
            seen.append((os.fspath(path), None))
        return None
    except OSError as exc:
        raise _Unsure(str(exc)) from None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise _Unsure(f"not a regular file: {path}")
        if seen is not None:
            seen.append((os.fspath(path), _mark_of(fst)))
        data = b""
        while len(data) <= _READ_CAP:
            chunk = os.read(fd, _READ_CAP + 1 - len(data))
            if not chunk:
                break
            data += chunk
    except OSError as exc:
        raise _Unsure(str(exc)) from None
    finally:
        os.close(fd)
    if len(data) > _READ_CAP:
        raise _Unsure(f"larger than {_READ_CAP} bytes: {path}")
    return data.decode("utf-8-sig", errors="replace")


def _git_bool(value: str) -> bool | None:
    """git's ``git_parse_maybe_bool``: ``true``/``yes``/``on`` and
    ``false``/``no``/``off``/empty in any case, or an integer that fits git's
    int (decimal, octal or hex, optional k/m/g unit, leading whitespace
    skipped as strtoimax skips it), true when non-zero. None for anything
    else, which git reads as a program."""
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
    2.43 reads it as a space. No result depends on which: a program or
    include path holding either is refused (:func:`_trusted_program`,
    :func:`_include_target`), and neither can make a boolean. An escape git rejects,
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


def _real(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.realpath(path))


def _inside(path: str | os.PathLike[str], dirs: tuple[str, ...]) -> bool:
    """Whether ``path``, symlinks resolved, is one of ``dirs`` (already real)
    or below one."""
    real = _real(path)
    return any(real == d or real.startswith(d.rstrip(os.sep) + os.sep) for d in dirs)


def _include_target(including: str | os.PathLike[str], value: str) -> str:
    """Where an ``include.path`` value points, as git resolves it: ``~``
    expanded, relative to the directory of the including file as named."""
    if value.startswith("%(prefix)/"):
        raise _Unsure("include relative to git's install prefix")
    if _CONTROL.intersection(value):
        raise _Unsure("include path with a tab, control character or non-UTF-8 byte")
    target = os.path.expanduser(value)
    if target.startswith("~"):
        raise _Unsure("include path names an unknown user")
    if not os.path.isabs(target):
        target = os.path.join(os.path.dirname(os.fspath(including)), target)
    return target


def _config_entries(
    path: str | os.PathLike[str], *, trusted: bool, repo_dirs: tuple[str, ...], depth: int = 0,
    seen: list | None = None,
) -> list[tuple[str, str]]:
    """``(key, value)`` for ``core.fsmonitor`` and ``extensions.worktreeconfig``
    in one config file, in the order git applies them (a bare key is
    ``true``). An absent file gives none.

    In a trusted file a plain ``[include] path`` is followed and its entries
    spliced in at its position (``~`` expanded, relative to the including
    file's directory, at most ``_MAX_INCLUDE_DEPTH`` deep, read the same safe
    way), and a trusted file whose real path is inside the repository is
    skipped: HOME or XDG_CONFIG_HOME pointing into the repository makes that
    file the repository's. Any ``[includeIf]`` section, any other include
    form, and any include in a repository file raise _Unsure: what it would
    set is not known here. ``seen`` collects the memo's marks (_read_text)."""
    if depth > _MAX_INCLUDE_DEPTH:
        raise _Unsure("config includes nested too deep")
    if trusted and _inside(path, repo_dirs):
        if seen is not None:
            # Skipped for where it really is: a different file there (HOME
            # moved out of the repository) must be read on the next call.
            seen.append((os.fspath(path), _mark(os.fspath(path))))
        return []
    text = _read_text(path, seen)
    if text is None:
        return []
    out: list[tuple[str, str]] = []
    section = ""
    pending: tuple[str, list[str], bool] | None = None  # a value continued by a trailing backslash

    def take(key: str, value: str | None) -> None:
        if key == "include.path":
            if value is None:
                raise _Unsure("include.path without a value")
            target = _include_target(path, value)
            out.extend(_config_entries(target, trusted=True, repo_dirs=repo_dirs, depth=depth + 1, seen=seen))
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


def _git_dirs(root: Path, seen: list | None = None) -> tuple[Path, Path, Path] | None:
    """``(worktree, git_dir, common_dir)`` for the repository containing
    ``root``, found by walking up to a ``.git`` directory or ``gitdir:`` file;
    None outside one. On POSIX a ``.git``, git dir or common dir not owned by
    this user raises _Unsure, as git refuses such a repository ("dubious
    ownership") by default. ``seen`` collects the memo's marks: each ``.git``
    passed on the way up as absent, then the three directories and the files
    read."""
    for here in (root, *root.parents):
        dot = here / ".git"
        if dot.is_dir():
            git_dir = dot
        elif dot.is_file():
            line = (_read_text(dot, seen) or "").strip()
            if not line.startswith("gitdir:"):
                raise _Unsure("not a gitdir file")
            git_dir = Path(line[len("gitdir:"):].strip())
            if not git_dir.is_absolute():
                git_dir = here / git_dir
        else:
            if seen is not None:
                seen.append((os.fspath(dot), _mark(os.fspath(dot))))
            continue
        common = git_dir
        ref = (_read_text(git_dir / "commondir", seen) or "").strip()
        if ref:
            common = Path(ref) if Path(ref).is_absolute() else git_dir / ref
        stats = [(p, os.stat(p)) for p in (dot, git_dir, common)]
        if hasattr(os, "geteuid"):
            uid = os.geteuid()
            if any(st.st_uid != uid for _p, st in stats):
                raise _Unsure("repository owned by another user")
        if seen is not None:
            seen.extend((os.fspath(p), _mark_of(st)) for p, st in stats)
        return here, git_dir, common
    return None


def _trusted_config_files() -> list[Path]:
    """System then global config, lowest precedence first (as git reads them).
    The system file is ``GIT_CONFIG_SYSTEM`` or ``/etc/gitconfig`` only: a git
    built with another prefix (Homebrew, Git for Windows) reads
    ``<prefix>/etc/gitconfig``, which is missed here, so a value set only
    there falls back to the safe ``false``."""
    files = [Path(os.environ.get("GIT_CONFIG_SYSTEM") or "/etc/gitconfig")]
    if os.environ.get("GIT_CONFIG_GLOBAL"):
        files.append(Path(os.environ["GIT_CONFIG_GLOBAL"]))
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
        files.append(Path(xdg) / "git" / "config")
        files.append(Path(os.path.expanduser("~")) / ".gitconfig")
    return files


@functools.lru_cache(maxsize=8)
def _git_version(exe: str | None) -> tuple[int, int]:
    """``(major, minor)`` of the git at ``exe``, asked once per path with
    the safegit environment and a short timeout; ``(0, 0)``, read as old,
    when it cannot be told."""
    if exe is None:
        return (0, 0)
    try:
        out = subprocess.run(
            [exe, "--version"], capture_output=True, env=env(), stdin=subprocess.DEVNULL,
            timeout=_VERSION_TIMEOUT,
        ).stdout.decode("utf-8", "replace")
    except (OSError, ValueError, subprocess.SubprocessError):
        return (0, 0)
    m = re.search(r"git version (\d+)\.(\d+)", out)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def _trusted_program(value: str, repo_dirs: tuple[str, ...]) -> str:
    """A program from trusted config as it may be passed on, else ``false``.

    git runs the hook with the worktree as its directory, through the shell
    when the value holds a ``_SHELL_META`` character, else by PATH lookup
    when it has no slash. So a relative value (git's own sample
    ``.git/hooks/query-watchman``) or a bare name with a relative PATH entry
    runs the repository's file. Only an absolute path, after ``~``
    expansion, with no shell character and whose real path is outside the
    repository is kept, expanded. A control character (a tab or carriage
    return between words reads as a space in git 2.43 and as itself in 2.56)
    is refused too, so the program never depends on the git version, and so
    is a byte that is not UTF-8 (read as U+FFFD, it would name another
    path)."""
    prog = os.path.expanduser(value)
    if (not os.path.isabs(prog) or _SHELL_META.intersection(prog) or _CONTROL.intersection(prog)
            or _inside(prog, repo_dirs)):
        return "false"
    return prog


def fsmonitor_setting(root: str | os.PathLike[str] | None, exe: str | None = None) -> str:
    """The ``core.fsmonitor`` setting hardened git runs with in ``root``:
    ``false`` (sent as the empty value), ``true`` (git's built-in daemon) or
    an absolute program path.

    The repository's value (its common ``config``, then ``config.worktree``,
    read only when that config sets ``extensions.worktreeConfig``) wins over
    the trusted system and global ones (:func:`_trusted_config_files`), as
    in git. A boolean true (``true``/``yes``/``on`` or a non-zero integer)
    gives ``true`` when the git that runs (``exe``, else :func:`git_exe`) is
    2.36 or later, else ``false``. A program is kept only when the
    repository sets no value and the trusted value passes
    :func:`_trusted_program`. Plain ``[include] path`` entries in trusted
    files are followed (:func:`_config_entries`).

    Everything else is ``false``: no root or no repository, a boolean false,
    a program named in the repository's config, a repository whose ``.git``,
    git dir or common dir another user owns, any ``[includeIf]`` in a file
    read, any include in the repository's config, a file that is not a
    regular file of at most 1 MiB (an absent file and ``os.devnull`` read as
    empty), a line with more than ``_MAX_LINE_HEADERS`` section headers, and
    any error. Never raises.

    The answer is memoized (``_FSMONITOR_MEMO``): a later call for the same
    root, git, user and environment re-checks the mark of every path the
    answer read instead of reading them again."""
    if root is None:
        return "false"
    try:
        exe = exe or git_exe()
        resolved = Path(os.fspath(root)).resolve()
        key = (
            os.fspath(resolved), exe, os.geteuid() if hasattr(os, "geteuid") else None,
            os.environ.get("GIT_CONFIG_SYSTEM"), os.environ.get("GIT_CONFIG_GLOBAL"),
            os.environ.get("XDG_CONFIG_HOME"), os.path.expanduser("~"),
        )
        hit = _FSMONITOR_MEMO.get(key)
        if hit is not None:
            answer, marks, version, started = hit
            if (all(_mark(path) == mark and _settled(mark, started) for path, mark in marks)
                    and (version is None or _git_version(exe) == version)):
                return answer
        started = time.time_ns()
        seen: list = []
        answer, version = _fsmonitor_answer(resolved, exe, seen)
    except Exception:
        return "false"
    if answer is not None:
        if len(_FSMONITOR_MEMO) >= _FSMONITOR_MEMO_MAX:
            _FSMONITOR_MEMO.clear()
        _FSMONITOR_MEMO[key] = (answer, tuple(dict.fromkeys(seen)), version, started)
        return answer
    return "false"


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
    repo_dirs = tuple(_real(p) for p in found)
    local = _config_entries(common / "config", trusted=False, repo_dirs=repo_dirs, seen=seen)
    worktree_config = [v for k, v in local if k == "extensions.worktreeconfig"]
    if worktree_config and _git_bool(worktree_config[-1]):
        local += _config_entries(git_dir / "config.worktree", trusted=False, repo_dirs=repo_dirs, seen=seen)
    values = [v for k, v in local if k == "core.fsmonitor"]
    from_repo = bool(values)
    if not from_repo:
        values = [
            v for f in _trusted_config_files()
            for k, v in _config_entries(f, trusted=True, repo_dirs=repo_dirs, seen=seen) if k == "core.fsmonitor"
        ]
    if not values:
        return "false", None
    flag = _git_bool(values[-1])
    if flag:
        version = _git_version(exe)
        return ("true" if version >= _FSMONITOR_BUILTIN else "false"), version
    if flag is False or from_repo:
        return "false", None
    program = _trusted_program(values[-1], repo_dirs)
    if program != "false":
        # Kept for where it really is: a symlink retargeted (into the
        # repository, say) gives another mark, and the next call checks again.
        seen.append((program, _mark(program)))
    return program, None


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
    prelude's fsmonitor value is :func:`fsmonitor_setting` for it and this
    git (its ``false`` stays the prelude's empty value). Raises
    ``FileNotFoundError`` when there is no git."""
    exe = exe or git_exe()
    if exe is None:
        raise FileNotFoundError("git")
    tail = list(args)
    at = _subcommand_index(args)
    if at is not None and (diff or args[at] in _DIFFING):
        tail[at + 1:at + 1] = _DIFFING.get(args[at], _DIFF_FLAGS)
    prelude = list(PRELUDE)
    fsmonitor = fsmonitor_setting(root, exe=exe)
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
