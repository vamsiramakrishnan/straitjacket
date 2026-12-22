"""The child side of ``ToolSession.eval``: a script run in its own interpreter.

``ToolSession.eval`` runs model-written Python the way ``ctx py``
(:mod:`ctx.pyeval`) does: a ``python -I`` subprocess, the script fed on stdin
and stored as a content-addressed blob, the manifest argv recorded as
``python3 -I -`` so no host path reaches a manifest or a digest. What this
module adds is the ``ws`` helper the script finds in its globals, and the
environment the child gets.

* **The visible file set is decided here, in the parent**, with ctx's own
  rules: the corpus file set (``ctx.filesets``: ``.gitignore`` through git,
  ``.ctxignore`` and the built-in deny list through ``Workspace.is_ignored``),
  minus credential files (:func:`ctx.secretpaths.is_credential_file`) and
  minus ctx's and the SDK's state directories (:data:`STATE_DIRS`). The child
  receives that list in a temporary file outside the workspace; its path
  rides only in the executed argv and the file is deleted afterwards.
* **The child never imports ctx.** :data:`WS_BOOTSTRAP` is stdlib only: it
  reads the list, binds ``ws`` (``files``/``read``/``search``), compiles the
  stdin bytes as ``<stdin>`` and runs them as ``__main__``. A traceback keeps
  only the script's own ``<stdin>`` frames, so neither the bootstrap nor a
  host library path is shown.
* **Globs and line numbers are ctx's.** The spec file also carries the
  source of :mod:`ctx.pathglob` and of :func:`ctx.textutil.index_lines`
  (both stdlib only), which the bootstrap executes into a private namespace,
  so ``ws.files("*.py")``, ``find_file`` and ``ctx search --glob`` read a
  pattern the same way, and ``ws.read``/``ws.search`` number lines as
  ``ctx get``, ``ctx search`` and ``grep -n`` do (a newline only; a form
  feed or U+2028 does not start a line).
* **Names that are not UTF-8 stay visible.** ``os.walk`` hands such a name
  back with surrogate escapes (``caf\\udce9.py``); the list is stored and
  passed with those escapes intact, so the child opens the same bytes.
* **Reads never block and never name the host root.** The child opens each
  file non-blocking and refuses anything but a regular file, so a FIFO or a
  device in the tree cannot stall a script; an ``OSError`` from ``ws.read``
  names the repo-relative path only. ``ws.search`` decodes as ``ws.read``
  does and skips binary or unreadable files, declaring each one
  (``ws.skipped``, and one stderr line when the script ends). A path is
  repo-relative or absolute inside the root (``os.getcwd()`` itself
  included), a refusal quotes the root as ``<ws>`` where the path reaches
  it as ``ws`` reads an absolute path (lexically, ``..`` undoing the name
  before it, with each prefix resolved, so a symlink to the root counts):
  its leading run, or any spelling of the root after parts that lead to
  ``/`` (``..`` parts that climb there, or a symlink to ``/``), and the rest
  as given. Three limits, all ws's own and the same on every platform,
  bound the work one path can cost. Two take their numbers from Linux: a
  path longer than 4095 bytes (Linux's PATH_MAX, 4096, counts the
  terminating NUL) is refused, and so is an absolute path whose reading
  follows more than 40 symbolic links (Linux's ELOOP count; a link that a
  later ``..`` cancels still counts). The third: each name is looked up by
  its whole resolved path, one lookup per part, and an absolute path whose
  reading would take more than 262,144 lookups (a symlink into a very deep
  directory, followed again and again) is refused too. A refusal that
  crosses any limit, also in its quote, quotes the path by its length only
  (``<a path of 5000 bytes>``), never its text. Within them a path is read
  and quoted in one pass over its parts. A path no file can have (a NUL
  byte, or a surrogate that escapes no byte, such as ``\\ud800``, in a part
  that a later ``..`` does not cancel) is refused like any other outside
  the set, while a surrogate escape that
  names a non-UTF-8 file (``caf\\udce9.py``) reads it, and on
  POSIX a backslash is a name character, so every listed name reads. The
  bootstrap writes that line and the traceback to the stderr it
  saved before the script ran, so a script that reassigns ``sys.stderr``
  does not hide them.
* **Credential-like environment variables are dropped** by name
  (:func:`child_environment`), with ctx's existing secret-name rule
  (:func:`ctx.surface.secret_like_env_names`: ``*API_KEY*``, ``*TOKEN*``,
  ``*SECRET*``, ``*PASSWORD*``, ``*CREDENTIAL*``, ``*_KEY`` …). Names only;
  no value is read for anything but the copy, and nothing is logged. This
  keeps a script from printing a key by accident. It is not a security
  boundary: the child runs as the caller's user and can read the caller's
  own environment (``/proc/<parent pid>/environ`` on Linux), and
  ``ToolSession.run`` passes the full environment to commands.

Trust envelope: the same as ``run_command``. The script runs with the
worker's OS authority; ``ws`` confines what *it* reads, not what ``open`` can
reach. This is bounded capture, not a sandbox.
"""

from __future__ import annotations

import inspect
import json
import os
import stat
import sys
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from ctx import pathglob
from ctx.sessiondir import LEDGER_DIR_NAME
from ctx.textutil import index_lines

#: Model-visible argv, as ``ctx py`` records it.
RECORD_ARGV = ("python3", "-I", "-")

#: Top-level directories a script never sees through ``ws``: ctx's session
#: ledgers and the Antigravity SDK worker's ``app_data_dir`` (the launcher
#: puts it at ``<root>/.agdata``). Both change on every call and flooded a
#: grep in the setup report (35 of 46 lines were ctx's own files).
STATE_DIRS = (LEDGER_DIR_NAME, ".agdata")

# Stdlib only; runs as `python -I -c WS_BOOTSTRAP <spec>`. The spec file
# holds {"root": <abs root>, "files": [<sorted repo-relative paths>],
# "pathglob": <source of ctx.pathglob>,
# "index_lines": <source of ctx.textutil.index_lines>}.
WS_BOOTSTRAP = r'''
import sys
def _ctx_boot(spec_path):
    import builtins, errno, io, json, linecache, os, posixpath, re, stat, traceback, types
    with open(spec_path, encoding="utf-8") as fh:
        spec = json.load(fh)
    root = spec["root"]
    visible = tuple(spec["files"])
    known = frozenset(visible)
    globs = {"__name__": "_ctx_pathglob"}
    exec(compile(spec["pathglob"], "<ctx.pathglob>", "exec"), globs)
    matches = globs["matches"]
    geometry = {"__name__": "_ctx_textutil"}
    exec(compile(spec["index_lines"], "<ctx.textutil>", "exec"), geometry)
    index_lines = geometry["index_lines"]
    # The bootstrap's own diagnostics go here even if the script reassigns
    # sys.stderr (to silence warnings, say).
    stderr = sys.stderr

    def emit(text):
        try:
            stderr.write(text)
            stderr.flush()
        except ValueError:  # the script closed it
            os.write(2, text.encode("utf-8", "backslashreplace"))

    # The root as the spec names it and as os.getcwd() does (resolved), each
    # with one trailing slash: an absolute path is inside when it is a root
    # or starts with one.
    roots = sorted({r.rstrip("/") + "/" for r in (root, os.path.realpath(root))},
                   key=len, reverse=True)
    real_root = os.path.realpath(root)
    # The same spellings as tuples of path parts: what a Walk compares the
    # names it has read with.
    root_names = frozenset(tuple(p for p in r.split("/") if p) for r in roots)
    root_lens = frozenset(len(n) for n in root_names)
    # ws's limits, the same on every platform. Two copy Linux's numbers: the
    # longest path (4095 bytes; Linux's PATH_MAX, 4096, counts the terminating
    # NUL) and the symbolic links one reading may follow (Linux's ELOOP
    # count). The third: a Walk looks each name up by its whole resolved
    # path, one lookup per part of it, so a symlink into a deep directory,
    # followed again and again, costs depth times names; past MAX_LOOKUPS in
    # one Walk it stops. norm() checks MAX_BYTES before anything reads or
    # quotes a path. A path past any of them is refused, and quoted by its
    # length only.
    MAX_BYTES, MAX_LINKS, MAX_LOOKUPS = 4095, 40, 1 << 18

    class Unbounded(Exception):
        """A Walk would follow more than MAX_LINKS symbolic links, or look
        names up more than MAX_LOOKUPS times; the message says which."""

    def size(path):
        """The path's length in bytes, as the OS would be handed it (a lone
        surrogate, which no file name holds, counted as its UTF-8 bytes)."""
        try:
            return len(os.fsencode(path))
        except ValueError:
            return len(path.encode("utf-8", "surrogatepass"))

    def unrepo(path):
        """('repo:' or '', the path without it, with '/' as the separator)."""
        tag = "repo:" if path.startswith("repo:") else ""
        rest = path[len(tag):]
        # A backslash separates path parts only where the OS says so; on
        # POSIX it is a name character, and ws.files() lists such names.
        if os.sep != "/":
            rest = rest.replace(os.sep, "/")
        return tag, rest

    def nameable(name):
        """Can a file have this name? Not with a NUL byte, nor with a
        surrogate that escapes no byte (U+D800; U+DC80-U+DCFF are the bytes
        of a non-UTF-8 name and encode)."""
        if "\x00" in name:
            return False
        try:
            os.fsencode(name)
        except ValueError:
            return False
        return True

    class Walk:
        """Where the parts of a path lead, read one at a time as norm() reads
        an absolute path: lexically ('.', '//' and 'x/..' on the way), each
        lexical prefix resolved as os.path.realpath resolves it, so a symlink
        counts. One pass: a name costs one lstat while the path exists (none
        below a missing name, or a name no file can have), and a symlink costs
        its target's names; '..' restores the state saved before the name it
        undoes, a reference, never a copy. Past MAX_LINKS symlinks followed in
        all it raises Unbounded, so a loop ends there too, and so it does past
        MAX_LOOKUPS lookups (the parts of each path it hands lstat, summed)."""

        def __init__(self, start):
            self.lex = []  # the names, read lexically
            self.res = "/"  # where they lead, resolved (while known)
            self.known = True  # does every name of res exist
            self.alive = True  # False below a name no file can have
            self.undo = []  # per lexical name: (res, known, alive) before it
            self.links = 0  # symlinks followed so far, cancelled ones included
            self.lookups = 0  # parts of the paths handed to lstat so far
            for part in start.split("/"):
                self.step(part)

        def step(self, part):
            if part in ("", "."):
                return
            if part == "..":
                if self.lex:
                    self.lex.pop()
                    self.res, self.known, self.alive = self.undo.pop()
                return
            self.lex.append(part)
            self.undo.append((self.res, self.known, self.alive))
            if not nameable(part):
                self.alive = False
            elif self.alive and self.known:
                self.res, self.known = self.follow(self.res, part)

        def follow(self, base, name):
            """Where name leads from base, an existing resolved directory, as
            os.path.realpath reads it: (that path, True) where it exists, else
            (a directory on the way, False). A symlink's target is read on from
            base (from '/' if absolute), its '..' physically, each name by
            this same rule; nothing below a missing name is probed."""
            path = ("" if base == "/" else base) + "/" + name
            self.lookups += path.count("/")
            if self.lookups > MAX_LOOKUPS:
                raise Unbounded("takes more than " + str(MAX_LOOKUPS)
                                + " name lookups to resolve, ws's limit")
            try:
                if not stat.S_ISLNK(os.lstat(path).st_mode):
                    return path, True
                target = os.readlink(path)
            except (OSError, ValueError):
                return base, False
            self.links += 1
            if self.links > MAX_LINKS:
                raise Unbounded("follows more than " + str(MAX_LINKS)
                                + " symbolic links, ws's limit (Linux's ELOOP count)")
            at, missing = ("/" if target.startswith("/") else base), 0
            for part in target.split("/"):
                if part in ("", "."):
                    continue
                if part == "..":
                    if missing:
                        missing -= 1
                    else:
                        at = at[:at.rindex("/")] or "/"
                elif missing:
                    missing += 1
                else:
                    at, found = self.follow(at, part)
                    missing = 0 if found else 1
            return at, not missing

        def is_root(self):
            """Do the names read so far spell the root or resolve to it?"""
            return self.alive and ((len(self.lex) in root_lens and tuple(self.lex) in root_names)
                                   or (self.known and self.res == real_root))

        def at(self):
            """'top' where the names read so far lead to '/' (none left, or a
            symlink to '/'), 'root' where they spell the root or resolve to
            it, else None."""
            if not self.lex:
                return "top"
            if self.alive and self.known and self.res == "/":
                return "top"
            return "root" if self.is_root() else None

    def root_run(parts):
        """How many leading parts of an absolute path name the workspace root,
        the shortest such run: spelled as a root (after '.', '..', doubled or
        extra leading slashes), or a symlink to it (/tmp/link). None if none.
        One Walk; Unbounded past its bounds."""
        walk = Walk("/")
        for i, part in enumerate(parts, 1):
            walk.step(part)
            if walk.is_root():
                return i
        return None

    def scrub(parts, start):
        """The parts joined by '/'. A run of whole parts reads <ws>, the '/'
        before it included, where the parts before it, read from the
        directory start, lead to '/' and the run, read from there, leads to
        the root, both read as norm() reads an absolute path: lexically ('.',
        '//' or 'x/..' on the way), with each prefix resolved as root_run()
        resolves it (a symlink to the root, or to '/'), and the run must not
        climb back past that point. What follows a run is read on from where
        the run led, as spelled. With the root at /w/r and /l a symlink to
        it, '../../w/r/x', '../../w/./r/x' and '../../l/x' read
        '../..<ws>/x', and '../../l/../w/r/x' reads '../..<ws>/..<ws>/x'.
        Anywhere else the root's spelling names another path and stays as
        given: 'w/r/x', 'x/w/r/y', '../w/r/x' (one climb from /w/r is /w),
        '../../w/r-old', and '../../s/../r/x' with /s a symlink to /w/q:
        the OS reaches /w/r through it, but ws reads it as /r/x. Linear in
        the number of parts."""
        if real_root == "/":  # no host path to hide
            return "/".join(parts)
        pieces, begin = [], 0
        walk = Walk(start)
        # The points at '/' since begin that the reading has not climbed back
        # past, as (the index after their part, their lexical depth), deeper
        # last. A run starts at the latest; a '..' above it falls back to the
        # one before (in 'tmp/up/../ws', with /tmp/up -> '/', the one before
        # 'tmp').
        tops = [(0, len(walk.lex))] if walk.at() == "top" else []
        for i, part in enumerate(parts):
            walk.step(part)
            depth = len(walk.lex)
            while tops and tops[-1][1] > depth:
                tops.pop()
            here = walk.at()
            if here == "top":
                while tops and tops[-1][1] >= depth:
                    tops.pop()
                tops.append((i + 1, depth))
            elif here == "root" and tops:
                pieces.append("/".join(parts[begin:tops[-1][0]]) + "<ws>")
                begin, tops = i + 1, []
        if begin < len(parts) or not pieces:
            pieces.append("/".join(parts[begin:]))
        return "/".join(pieces)

    def measured(path):
        """How a refusal quotes a path past the bounds: by its length."""
        return "<a path of " + str(size(path)) + " bytes>"

    def shown(path):
        """The path as an error quotes it: <ws> stands for each run of it that
        reaches the workspace root, that is the leading run of an absolute
        path that names the root, however spelled (root_run()), and the
        root's spelling, in any of those ways, after parts that lead to '/'
        (scrub()). A repeated 'repo:' tag is quoted as given and the path
        after it like any other. The rest is as given. A path whose reading
        crosses a Walk's bounds (more than MAX_LINKS symlinks, or MAX_LOOKUPS
        lookups) is quoted by its length only (measured()), never its text."""
        if not isinstance(path, str):
            return repr(path)
        try:
            return scrubbed(path)
        except Unbounded:
            return measured(path)

    def scrubbed(path):
        """shown() for a path norm() has bounded by length; Unbounded past a
        Walk's bounds."""
        tag, rest = unrepo(path)
        extra = re.match("(?:repo:)*", rest).group()
        tag, rest = tag + extra, rest[len(extra):]
        parts = rest.split("/")
        i = root_run(parts) if rest.startswith("/") else None
        if i is not None:
            # The tail is read on from the run as norm() reads it, lexically
            # ('/proc/self/cwd/../../..' is '/'), not from the resolved root.
            tail = parts[i:]
            return repr(tag + "<ws>" + ("/" + scrub(tail, "/".join(parts[:i])) if tail else ""))
        scrubbed = scrub(parts, "/" if rest.startswith("/") else real_root)
        return repr(path if scrubbed == rest else tag + scrubbed)

    def norm(path, who):
        if not isinstance(path, str):
            raise TypeError(who + ": path must be a str")
        if size(path) > MAX_BYTES:
            raise PermissionError(who + "(" + measured(path) + "): longer than "
                                  + str(MAX_BYTES) + " bytes, ws's limit (Linux's PATH_MAX)")
        _tag, rel = unrepo(path)
        if rel.startswith("/"):
            # posixpath keeps exactly two leading slashes ('//x' is not '/x'
            # to POSIX); the OS reads them as one, and so does this.
            absolute = posixpath.normpath("/" + rel.lstrip("/"))
            inside = [absolute[len(prefix):] for prefix in roots
                      if absolute + "/" == prefix or absolute.startswith(prefix)]
            if not inside:
                # The root reached through a symlink (/tmp/link -> the
                # workspace): the rest is read below it as for the root.
                parts = rel.split("/")
                try:
                    i = root_run(parts)
                except Unbounded as exc:
                    raise PermissionError(who + "(" + measured(path) + "): " + str(exc)) from None
                below = (posixpath.normpath("/".join(parts[i:]).lstrip("/") or ".")
                         if i is not None else "..")
                if below != ".." and not below.startswith("../"):
                    inside = ["" if below == "." else below]
            if not inside:
                raise PermissionError(who + "(" + shown(path) + "): outside the workspace")
            return inside[0]
        rel = posixpath.normpath(rel) if rel else ""
        if rel == ".":
            rel = ""
        if rel == ".." or rel.startswith("../"):
            raise PermissionError(who + "(" + shown(path) + "): outside the workspace")
        return rel

    def refused(who, path):
        return PermissionError(
            who + "(" + shown(path) + "): not a visible workspace file (missing, ignored, "
            "a credential file or ctx state); ws.files() lists the readable files")

    NOT_REGULAR = "not a regular file"
    skips = {}

    def load(rel):
        """Bytes of one listed file. Never blocks on a FIFO or a device, and an
        error names only the repo-relative path, never the host root."""
        try:
            fd = os.open(os.path.join(root, rel), os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        except OSError as exc:
            raise OSError(exc.errno, exc.strerror or type(exc).__name__, rel) from None
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise OSError(errno.EINVAL, NOT_REGULAR, rel)
            try:
                return fh.read()
            except OSError as exc:
                raise OSError(exc.errno, exc.strerror or type(exc).__name__, rel) from None

    def declare_skipped():
        if not skips:
            return
        names = sorted(skips)
        binary = sum(1 for name in names if skips[name] == "binary")
        kinds = ", ".join(str(n) + " " + kind for n, kind in
                          ((binary, "binary"), (len(names) - binary, "unreadable")) if n)
        shown = ", ".join(names[:5]) + (" and " + str(len(names) - 5) + " more" if len(names) > 5 else "")
        emit("ws.search skipped " + str(len(names)) + (" file" if len(names) == 1 else " files")
             + " (" + kinds + "): " + shown + "; ws.skipped lists each with its reason\n")

    class Workspace:
        """Read-only view of the files ctx exposes in this workspace."""

        def files(self, glob="**/*"):
            """Sorted repo-relative paths matching a glob, read as find_file reads it."""
            return [f for f in visible if matches(f, str(glob))]

        def read(self, path, start=1, end=None):
            """Lines start..end (1-based, inclusive) of a visible file, as one str.
            Lines are split on \\n only, as ctx get and grep -n number them."""
            rel = norm(path, "ws.read")
            if rel not in known:
                raise refused("ws.read", path)
            lines = index_lines(load(rel).decode("utf-8", "replace"))
            return "\n".join(lines[max(start, 1) - 1:end])

        @property
        def skipped(self):
            """Files ws.search could not search: [{'path', 'reason'}], by path."""
            return [{"path": rel, "reason": skips[rel]} for rel in sorted(skips)]

        def search(self, pattern, path="", glob=None):
            """Per-line regex hits: [{'path', 'line', 'text'}], in path then line order.

            Text is read and numbered as ws.read reads it (UTF-8, undecodable
            bytes replaced, lines split on \\n only). A binary file (a NUL
            byte in its first 8 KiB, as ctx search judges it) or one that
            cannot be read is skipped, recorded in ws.skipped and named on
            stderr when the script ends."""
            rx = re.compile(pattern)
            base = norm(path, "ws.search")
            if base in known:
                files, prefix = [base], ""
            else:
                prefix = base + "/" if base else ""
                files = [f for f in visible if f.startswith(prefix)]
                if base and not files:
                    raise refused("ws.search", path)
                if glob is not None:
                    files = [f for f in files if matches(f[len(prefix):], str(glob))]
            hits = []
            for rel in files:
                try:
                    data = load(rel)
                except OSError as exc:
                    skips[rel] = NOT_REGULAR if exc.strerror == NOT_REGULAR else (
                        "unreadable: " + type(exc).__name__)
                    continue
                if b"\0" in data[:8192]:
                    skips[rel] = "binary"
                    continue
                text = data.decode("utf-8", "replace")
                for number, line in enumerate(index_lines(text), 1):
                    if rx.search(line):
                        hits.append({"path": rel, "line": number, "text": line})
            return hits

        def __repr__(self):
            return "<ws: " + str(len(visible)) + " files>"

    sys.argv[:] = ["-"]
    src = sys.stdin.buffer.read()
    # Source lines for the traceback, split as the compiler numbers them
    # (\n, \r\n or \r; a form feed or U+2028 is not a line break).
    linecache.cache["<stdin>"] = (len(src), None, io.StringIO(src.decode("utf-8", "replace"),
                                                              newline=None).readlines(), "<stdin>")

    def report(exc):
        te = traceback.TracebackException.from_exception(exc)
        pending, seen = [te], set()
        while pending:
            t = pending.pop()
            if t is None or id(t) in seen:
                continue
            seen.add(id(t))
            t.stack = traceback.StackSummary.from_list(
                [f for f in t.stack if f.filename == "<stdin>"])
            pending.extend([t.__cause__, t.__context__, *(getattr(t, "exceptions", None) or ())])
        emit("".join(te.format()))

    try:
        code = compile(src, "<stdin>", "exec", dont_inherit=True)
    except (SyntaxError, ValueError) as exc:
        report(exc)
        sys.exit(1)
    main = types.ModuleType("__main__")
    main.__dict__["__builtins__"] = builtins
    main.__dict__["ws"] = Workspace()
    sys.modules["__main__"] = main
    try:
        exec(code, main.__dict__)
    except SystemExit:
        raise
    except BaseException as exc:
        report(exc)
        sys.exit(1)
    finally:
        declare_skipped()
_ctx_boot(sys.argv[1])
'''


def visible_files(ws: Any) -> list[str]:
    """The repo-relative files a script's ``ws`` may read: the corpus set
    (gitignore, ``.ctxignore``, the built-in deny list), minus credential
    files, ctx/SDK state directories and anything but regular files. Sorted,
    so ``ws.files()`` is deterministic."""
    from ctx.filesets import enumerate_files
    from ctx.secretpaths import is_credential_file

    # Every engine rung already applies ``ws.is_ignored`` (which includes the
    # credential-name rule); the name check is repeated because it is cheap
    # and this list is the only thing between a script and the file.
    rels, engine = enumerate_files(ws)
    if engine == "walk":
        # The git rung (``is_file``) and fd (``--type f``) list regular files
        # only; the walk lists every name, and a FIFO in that list blocked
        # ``ws.search`` until the timeout. The child re-checks each open.
        rels = [r for r in rels if _regular(ws.root, r)]
    return sorted({
        r for r in rels
        if r and r.split("/", 1)[0] not in STATE_DIRS and not is_credential_file(r)
    })


def _regular(root: Any, rel: str) -> bool:
    """Is ``rel`` a regular file (after following a symlink the walk kept)?"""
    try:
        return stat.S_ISREG(os.stat(os.path.join(root, rel)).st_mode)
    except OSError:
        return False


def child_environment(environ: Mapping[str, str], overlay: Mapping[str, str] | None = None) -> dict[str, str]:
    """``environ`` without credential-looking names, then ``overlay`` on top.

    The rule is ctx's existing one (:func:`ctx.surface.secret_like_env_names`),
    applied to every name, empty value or not. The caller's explicit overlay
    is applied last: a session that hands a child a variable on purpose
    keeps it.
    """
    from ctx.surface import secret_like_env_names

    env = dict(environ)
    probe = {name: value or "x" for name, value in env.items()}
    for name in secret_like_env_names(probe):
        env.pop(name, None)
    env.update(overlay or {})
    return env


@dataclass
class EvalLaunch:
    """What ``ToolSession._run`` needs to execute one script."""

    argv: list[str]
    stdin: bytes
    record_argv: list[str]
    eval_section: dict[str, Any]
    identity: dict[str, Any]


def script_lines(data: bytes) -> int:
    """Line count as ``ctx py`` reports it (a missing final newline counts)."""
    return data.count(b"\n") + (0 if data.endswith(b"\n") else 1)


@contextmanager
def prepare(ws: Any, store: Any, script: str) -> Iterator[EvalLaunch]:
    """Store the script and its file set, write the child's spec file, and
    delete the spec file when the block exits (also on error)."""
    data = script.encode("utf-8")
    script_blob = store.put_blob(data)
    files = visible_files(ws)
    # A name that is not UTF-8 arrives surrogate-escaped from os.walk
    # ("caf\udce9.py"): store the bytes on disk, and let json carry the
    # escapes (ensure_ascii) so the child opens the same file.
    listing = "".join(f + "\n" for f in files).encode("utf-8", "surrogateescape")
    files_blob = store.put_blob(listing)
    fd, spec = tempfile.mkstemp(prefix="ctx-eval-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"root": str(ws.root), "files": files,
                       "pathglob": inspect.getsource(pathglob),
                       "index_lines": inspect.getsource(index_lines)}, fh)
        section = {"script": f"sha256:{script_blob}", "lines": script_lines(data),
                   "files": f"sha256:{files_blob}"}
        yield EvalLaunch(
            argv=[sys.executable, "-I", "-c", WS_BOOTSTRAP, spec],
            stdin=data,
            record_argv=list(RECORD_ARGV),
            eval_section=section,
            # Replay identity is what the caller chose, as for run's argv: a
            # retried key must not fail because the script changed the tree.
            identity={"argv": list(RECORD_ARGV), "script": section["script"]},
        )
    finally:
        try:
            os.unlink(spec)
        except FileNotFoundError:
            pass
