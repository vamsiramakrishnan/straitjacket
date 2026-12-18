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
* **Globs are ctx's one dialect.** The spec file also carries the source of
  :mod:`ctx.pathglob` (stdlib only), which the bootstrap executes into a
  private namespace, so ``ws.files("*.py")``, ``find_file`` and
  ``ctx search --glob`` read a pattern the same way.
* **Credential-like environment variables are dropped** by name
  (:func:`child_environment`), with ctx's existing secret-name rule
  (:func:`ctx.surface.secret_like_env_names`: ``*API_KEY*``, ``*TOKEN*``,
  ``*SECRET*``, ``*PASSWORD*``, ``*CREDENTIAL*``, ``*_KEY`` …). Names only;
  no value is read for anything but the copy, and nothing is logged.

Trust envelope: the same as ``run_command``. The script runs with the
worker's OS authority; ``ws`` confines what *it* reads, not what ``open`` can
reach. This is bounded capture, not a sandbox.
"""

from __future__ import annotations

import inspect
import json
import os
import sys
import tempfile
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator

from ctx import pathglob
from ctx.sessiondir import LEDGER_DIR_NAME

#: Model-visible argv, as ``ctx py`` records it.
RECORD_ARGV = ("python3", "-I", "-")

#: Top-level directories a script never sees through ``ws``: ctx's session
#: ledgers and the Antigravity SDK worker's ``app_data_dir`` (the launcher
#: puts it at ``<root>/.agdata``). Both change on every call and flooded a
#: grep in the setup report (35 of 46 lines were ctx's own files).
STATE_DIRS = (LEDGER_DIR_NAME, ".agdata")

# Stdlib only; runs as `python -I -c WS_BOOTSTRAP <spec>`. The spec file
# holds {"root": <abs root>, "files": [<sorted repo-relative paths>],
# "pathglob": <source of ctx.pathglob>}.
WS_BOOTSTRAP = r'''
import sys
def _ctx_boot(spec_path):
    import builtins, json, linecache, os, posixpath, re, traceback, types
    with open(spec_path, encoding="utf-8") as fh:
        spec = json.load(fh)
    root = spec["root"]
    visible = tuple(spec["files"])
    known = frozenset(visible)
    globs = {"__name__": "_ctx_pathglob"}
    exec(compile(spec["pathglob"], "<ctx.pathglob>", "exec"), globs)
    matches = globs["matches"]

    def norm(path, who):
        if not isinstance(path, str):
            raise TypeError(who + ": path must be a str")
        rel = path[5:] if path.startswith("repo:") else path
        rel = rel.replace("\\", "/")
        if rel.startswith("/"):
            prefix = root.rstrip("/") + "/"
            if not rel.startswith(prefix):
                raise PermissionError(who + "(" + repr(path) + "): outside the workspace")
            rel = rel[len(prefix):]
        rel = posixpath.normpath(rel) if rel else ""
        if rel == ".":
            rel = ""
        if rel == ".." or rel.startswith("../"):
            raise PermissionError(who + "(" + repr(path) + "): outside the workspace")
        return rel

    def refused(who, path):
        return PermissionError(
            who + "(" + repr(path) + "): not a visible workspace file (missing, ignored, "
            "a credential file or ctx state); ws.files() lists the readable files")

    class Workspace:
        """Read-only view of the files ctx exposes in this workspace."""

        def files(self, glob="**/*"):
            """Sorted repo-relative paths matching a glob, read as find_file reads it."""
            return [f for f in visible if matches(f, str(glob))]

        def read(self, path, start=1, end=None):
            """Lines start..end (1-based, inclusive) of a visible file, as one str."""
            rel = norm(path, "ws.read")
            if rel not in known:
                raise refused("ws.read", path)
            with open(os.path.join(root, rel), encoding="utf-8", errors="replace") as fh:
                lines = fh.read().splitlines()
            return "\n".join(lines[max(start, 1) - 1:end])

        def search(self, pattern, path="", glob=None):
            """Per-line regex hits: [{'path', 'line', 'text'}], in path then line order."""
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
                    with open(os.path.join(root, rel), encoding="utf-8") as fh:
                        text = fh.read()
                except (OSError, UnicodeDecodeError):
                    continue
                for number, line in enumerate(text.splitlines(), 1):
                    if rx.search(line):
                        hits.append({"path": rel, "line": number, "text": line})
            return hits

        def __repr__(self):
            return "<ws: " + str(len(visible)) + " files>"

    sys.argv[:] = ["-"]
    src = sys.stdin.buffer.read()
    linecache.cache["<stdin>"] = (len(src), None, src.decode("utf-8", "replace").splitlines(True), "<stdin>")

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
        sys.stderr.write("".join(te.format()))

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
_ctx_boot(sys.argv[1])
'''


def visible_files(ws: Any) -> list[str]:
    """The repo-relative files a script's ``ws`` may read: the corpus set
    (gitignore, ``.ctxignore``, the built-in deny list), minus credential
    files and ctx/SDK state directories. Sorted, so ``ws.files()`` is
    deterministic."""
    from ctx.filesets import enumerate_files
    from ctx.secretpaths import is_credential_file

    # Every engine rung already applies ``ws.is_ignored`` (which includes the
    # credential-name rule); the name check is repeated because it is cheap
    # and this list is the only thing between a script and the file.
    rels, _engine = enumerate_files(ws)
    return sorted({
        r for r in rels
        if r and r.split("/", 1)[0] not in STATE_DIRS and not is_credential_file(r)
    })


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
    listing = "".join(f + "\n" for f in files).encode("utf-8")
    files_blob = store.put_blob(listing)
    fd, spec = tempfile.mkstemp(prefix="ctx-eval-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"root": str(ws.root), "files": files,
                       "pathglob": inspect.getsource(pathglob)}, fh)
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
