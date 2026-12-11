"""Language-server tier: the semantic questions a parser cannot answer.

The skeleton (tree-sitter) says *where* symbols are; a language server says
what a name at a position *means*: its definition across files, every
reference to it, its type and signature. This module is a small JSON-RPC
client over stdio for any server on PATH, used by ``ctx lsp`` and, as a
rung of the ``ctx refs`` ladder, above jedi and the textual fallback.

Design rules, all measured elsewhere in this repo:

- **Fail-open, disclosed.** No server for the language, a server that
  crashes, or one that times out returns ``None``/raises ``LspError``; the
  caller falls to the next rung and says so in the output header. The
  harness never blocks on a language server.
- **Bounded.** A private local broker reuses one serialized server session per
  workspace/configuration, expiring after idle time. A request that outlasts
  ``timeout`` is a failure; ``CTX_LSP_REUSE=off`` uses one process per call.
  Servers that index whole projects (pyright, rust-analyzer) can take a few
  seconds on first contact; the default budget allows that and no more.
- **Coordinates are the interchange.** Positions in are ``line:col``
  (1-based, as every other ctx verb prints them); results out are
  ``(repo-relative path, line, text)`` rows exactly like ``ctx refs``.
- **Declarative registry, overridable.** ``SERVERS`` maps a skeleton
  language to candidate argv lists; the first whose executable is on PATH
  wins. ``CTX_LSP_SERVERS`` (JSON, same shape) replaces the table, which is
  how tests run a fake server and how a user points at their own.
"""

from __future__ import annotations

from ctx.textutil import clip_redacting  # redaction-aware clips
import difflib
import io
import json
import hashlib
import re
import selectors
import signal
import os
import shutil
import subprocess
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from ctx.bounds import explicit

DEFAULT_TIMEOUT_S = 20.0

#: language (as ctx.skeleton names it) -> candidate server commands.
SERVERS: dict[str, list[list[str]]] = {
    "python": [["pyright-langserver", "--stdio"], ["pylsp"], ["jedi-language-server"]],
    "typescript": [["typescript-language-server", "--stdio"]],
    "javascript": [["typescript-language-server", "--stdio"]],
    "go": [["gopls"]],
    "rust": [["rust-analyzer"]],
    "c": [["clangd"]],
    "c++": [["clangd"]],
    "c#": [["csharp-ls"], ["omnisharp", "-lsp"]],
    "java": [["jdtls"]],
    "kotlin": [["kotlin-language-server"]],
    "lua": [["lua-language-server"]],
    "php": [["intelephense", "--stdio"], ["phpactor", "language-server"]],
    "ruby": [["ruby-lsp"], ["solargraph", "stdio"]],
    "scala": [["metals"]],
    "shell": [["bash-language-server", "start"]],
    "swift": [["sourcekit-lsp"]],
}

_LANGUAGE_IDS = {
    "python": "python", "typescript": "typescript", "javascript": "javascript", "go": "go",
    "rust": "rust", "c": "c", "c++": "cpp", "c#": "csharp", "java": "java", "kotlin": "kotlin",
    "lua": "lua", "php": "php", "ruby": "ruby", "scala": "scala", "shell": "shellscript",
    "swift": "swift",
}


#: Settings pushed at start and served to `workspace/configuration`. Only
#: pyright reads these; every other server ignores unknown sections.
_SETTINGS: dict[str, Any] = {"python": {"analysis": {"diagnosticMode": "workspace"}}}


def _configuration_for(item: Any) -> Any:
    """Answer one `workspace/configuration` item from ``_SETTINGS`` by its
    dotted section (``python.analysis`` → the analysis dict), else null."""
    section = str((item or {}).get("section") or "") if isinstance(item, dict) else ""
    node: Any = _SETTINGS
    for part in [p for p in section.split(".") if p]:
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node if section else None


DEFAULT_SETTLE_S = 3.0


def settle_seconds() -> float:
    """How long `open` waits for the server's first diagnostics before
    asking. CTX_LSP_SETTLE_S overrides (0 for a server that never publishes)."""
    raw = os.environ.get("CTX_LSP_SETTLE_S")
    try:
        return float(raw) if raw is not None else DEFAULT_SETTLE_S
    except ValueError:
        return DEFAULT_SETTLE_S


class LspError(RuntimeError):
    """A server was expected to answer and did not (crash, timeout, error)."""


def registry() -> dict[str, list[list[str]]]:
    raw = os.environ.get("CTX_LSP_SERVERS")
    if not raw:
        return SERVERS
    try:
        table = json.loads(raw)
        return {str(k): [list(map(str, argv)) for argv in v] for k, v in table.items()}
    except Exception:
        return SERVERS


def server_for(language: str | None) -> list[str] | None:
    """The first configured server command for ``language`` whose executable
    is on PATH, or None (the tier is then simply absent for that language)."""
    if not language:
        return None
    for argv in registry().get(language, []):
        if argv and shutil.which(argv[0]):
            return [shutil.which(argv[0]) or argv[0], *argv[1:]]
    return None


def roster() -> dict[str, str]:
    """language -> server command found on PATH, or 'none'. For ctx doctor."""
    from ctx.skeleton import _LANG_BY_EXT

    out = {}
    for lang in sorted(set(_LANG_BY_EXT.values())):
        argv = server_for(lang)
        out[lang] = Path(argv[0]).name if argv else "none"
    return out


_LSP_EOL_RE = re.compile(r"(\r\n|\r|\n)")


def lsp_splitlines(text: str, *, keepends: bool = True) -> list[str]:
    """Split text into lines strictly per LSP 3.17 §3.16.1 (CRLF, CR, or LF only)."""
    if not text:
        return []
    parts = _LSP_EOL_RE.split(text)
    lines: list[str] = []
    i = 0
    n = len(parts)
    while i < n:
        content = parts[i]
        eol = parts[i + 1] if i + 1 < n else ""
        if content or eol:
            lines.append(content + eol if keepends else content)
        i += 2
    return lines


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _line_boundary(lines: list[str], idx: int) -> dict[str, int]:
    """LSP UTF-16 position at the boundary before ``lines[idx]`` (or EOF)."""
    if idx <= 0:
        return {"line": 0, "character": 0}
    if idx < len(lines):
        return {"line": idx, "character": 0}
    last = lines[-1]
    if last.endswith(("\n", "\r")):
        return {"line": len(lines), "character": 0}
    return {"line": len(lines) - 1, "character": _utf16_len(last)}


def _utf16_offset(text: str, position: dict[str, Any]) -> int:
    """Resolve a 0-based UTF-16 LSP position to a Python str index."""
    line = position.get("line")
    character = position.get("character")
    if type(line) is not int or type(character) is not int or line < 0 or character < 0:
        raise ValueError("invalid LSP position")
    lines = lsp_splitlines(text, keepends=True)
    if not lines or text.endswith(("\n", "\r")):
        lines.append("")
    if line >= len(lines):
        raise ValueError(f"LSP line {line} outside document")
    base = sum(len(part) for part in lines[:line])
    if character == 0:
        return base
    content = lines[line].removesuffix("\n").removesuffix("\r")
    if content.isascii():
        if character > len(content):
            raise ValueError(f"LSP column {character} outside line {line}")
        return base + character
    units = 0
    for idx, ch in enumerate(content):
        if units == character:
            return base + idx
        units += 2 if ord(ch) > 0xFFFF else 1
        if units > character:
            raise ValueError("LSP position splits a UTF-16 surrogate pair")
    if units != character:
        raise ValueError(f"LSP column {character} outside line {line}")
    return base + len(content)


_INCREMENTAL_DIFF_CELL_CAP = 250_000


def compute_incremental_changes(old_text: str, new_text: str) -> list[dict[str, Any]]:
    """Compute minimal reverse-ordered LSP incremental contentChanges (UTF-16)."""
    if old_text == new_text:
        return []
    old_lines = lsp_splitlines(old_text, keepends=True)
    new_lines = lsp_splitlines(new_text, keepends=True)

    old_len = len(old_lines)
    new_len = len(new_lines)
    # Trim identical leading and trailing lines in O(N) before running
    # SequenceMatcher so single edits in large repetitive files stay linear.
    prefix = 0
    min_len = min(old_len, new_len)
    while prefix < min_len and old_lines[prefix] == new_lines[prefix]:
        prefix += 1

    suffix = 0
    max_suffix = min_len - prefix
    while (
        suffix < max_suffix
        and old_lines[old_len - 1 - suffix] == new_lines[new_len - 1 - suffix]
    ):
        suffix += 1

    old_mid_end = old_len - suffix
    new_mid_end = new_len - suffix
    mid_old_len = old_mid_end - prefix
    mid_new_len = new_mid_end - prefix

    # Bound worst-case O(M*N) diffing on huge repetitive middle spans by
    # emitting one exact ranged replacement covering the changed span.
    if mid_old_len * mid_new_len > _INCREMENTAL_DIFF_CELL_CAP:
        return [{
            "range": {
                "start": _line_boundary(old_lines, prefix),
                "end": _line_boundary(old_lines, old_mid_end),
            },
            "text": "".join(new_lines[prefix:new_mid_end]),
        }]

    mid_old = old_lines[prefix:old_mid_end]
    mid_new = new_lines[prefix:new_mid_end]
    matcher = difflib.SequenceMatcher(None, mid_old, mid_new, autojunk=False)
    changes: list[dict[str, Any]] = []
    for tag, i1, i2, j1, j2 in reversed(matcher.get_opcodes()):
        if tag == "equal":
            continue
        changes.append({
            "range": {
                "start": _line_boundary(old_lines, prefix + i1),
                "end": _line_boundary(old_lines, prefix + i2),
            },
            "text": "".join(mid_new[j1:j2]),
        })
    return changes


def apply_incremental_changes(text: str, changes: list[dict[str, Any]]) -> str:
    """Apply a sequence of LSP contentChanges (UTF-16 range or full-text)."""
    current = text
    for change in changes:
        new_text = change["text"]
        rng = change.get("range")
        if rng is None:
            current = new_text
            continue
        start = _utf16_offset(current, rng["start"])
        end = _utf16_offset(current, rng["end"])
        if end < start:
            raise ValueError("reversed LSP change range")
        current = current[:start] + new_text + current[end:]
    return current


class _ServerOutput(io.RawIOBase):
    """A pipe read that close() can interrupt even if another group holds stdout."""

    def __init__(self, stdout, cancel, selector):
        self.stdout = stdout
        self.cancel = cancel
        self.selector = selector
        selector.register(stdout, selectors.EVENT_READ)
        selector.register(cancel, selectors.EVENT_READ)

    def readable(self):
        return True

    def readinto(self, buffer):
        while True:
            ready = self.selector.select()
            if any(key.fileobj is self.cancel for key, _ in ready):
                return 0
            if ready:
                return os.readv(self.stdout.fileno(), [buffer])


class Client:
    """One serialized language-server session, with versioned open documents."""

    def __init__(self, argv: list[str], root: Path, *, timeout: float = DEFAULT_TIMEOUT_S) -> None:
        self.argv = argv
        self.root = Path(root).resolve()
        self.timeout = timeout
        self._proc: subprocess.Popen | None = None
        self._group_pid: int | None = None
        self._cancel_write = None
        self._close_lock = threading.Lock()
        self._seq = 0
        self._lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._resp_lock = threading.Lock()
        self._waiters: dict[int, threading.Event] = {}
        self._diag_cond = threading.Condition(self._state_lock)
        self._responses: dict[int, dict[str, Any]] = {}
        self._reader: threading.Thread | None = None
        self._dead = threading.Event()
        self._diagnosed: set[str] = set()
        self.documents: dict[str, tuple[int, str]] = {}
        self._doc_stats: dict[str, tuple[int, int]] = {}
        self.diagnostics: dict[str, dict] = {}
        self._previous_diagnostics: dict[str, dict] = {}
        self._pre_change_caller_diagnostics: dict[str, dict[str, dict[str, Any]]] = {}
        self._tainted_versions: dict[str, int] = {}
        self.capabilities: dict = {}
        self._document_seq = 0
        self._server_status: dict | None = None

    # ----------------------------------------------------------- lifecycle
    def __enter__(self) -> Client:
        try:
            self._proc = subprocess.Popen(
                self.argv, cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=os.name == 'posix',
            )
        except OSError as exc:
            raise LspError(f"cannot start {self.argv[0]}: {exc}") from None
        cancel_read = None
        try:
            if os.name == "posix":
                self._group_pid = self._proc.pid
                read_fd, write_fd = os.pipe()
                cancel_read = os.fdopen(read_fd, "rb", buffering=0)
                self._cancel_write = os.fdopen(write_fd, "wb", buffering=0)
                os.set_blocking(self._proc.stdin.fileno(), False)
            reader = threading.Thread(
                target=self._read_loop, args=(self._proc, cancel_read), daemon=True)
            reader.start()
            self._reader = reader
            return self._initialize()
        except BaseException:
            if self._reader is None and cancel_read is not None:
                cancel_read.close()
            self.close()
            raise

    def _initialize(self) -> Client:
        result = self.request("initialize", {
            "processId": os.getpid(),
            "rootUri": self.root.as_uri(),
            "rootPath": str(self.root),
            "workspaceFolders": [{"uri": self.root.as_uri(), "name": self.root.name}],
            "initializationOptions": {},
            "capabilities": {
                "experimental": {"serverStatusNotification": True},
                "textDocument": {
                    "synchronization": {"didSave": True},
                    "hover": {"contentFormat": ["plaintext", "markdown"]},
                    "definition": {}, "references": {},
                    "publishDiagnostics": {"versionSupport": True},
                    "rename": {"prepareSupport": True},
                    "codeAction": {"codeActionLiteralSupport": {
                        "codeActionKind": {"valueSet": ["quickfix", "refactor"]}}},
                },
                # Advertise configuration support and then send empty
                # settings: pyright asks for its settings before it will
                # analyze anything, and without either signal it waits
                # forever (measured: initialize answered, then silence).
                "workspace": {
                    "workspaceFolders": True, "configuration": True,
                    "didChangeConfiguration": {"dynamicRegistration": True},
                },
            },
        })
        self.capabilities = (result or {}).get("capabilities", {})
        if self.capabilities.get("positionEncoding", "utf-16") != "utf-16":
            raise LspError("server selected an unsupported position encoding")
        self.notify("initialized", {})
        # Workspace-wide analysis: pyright's default `openFilesOnly` answers
        # references from the open document alone (measured: 2 sites in one
        # file for a symbol used across the repository). Other servers
        # ignore keys they do not know.
        self.notify("workspace/didChangeConfiguration", {"settings": _SETTINGS})
        if (result.get('serverInfo') or {}).get('name') == 'rust-analyzer':
            # rust-analyzer can answer empty results while loading the crate
            # graph. Its status extension gives a bounded readiness signal.
            deadline = time.monotonic() + self.timeout
            with self._state_lock:
                while not self._dead.is_set():
                    if self._server_status and self._server_status.get('quiescent'):
                        break
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise LspError('rust-analyzer did not finish loading the workspace')
                    self._diag_cond.wait(rem)
                else:
                    raise LspError('rust-analyzer did not finish loading the workspace')
        return self

    def __exit__(self, *exc: object) -> None:
        try:
            if self._proc and not self._dead.is_set():
                with suppress(LspError):
                    self.request("shutdown", None, timeout=3.0)
                with suppress(LspError):
                    self._send({"jsonrpc": "2.0", "method": "exit", "params": None}, timeout=3.0)
        finally:
            self.close()

    def _stop_process(self, p) -> None:
        if self._group_pid == p.pid and p.returncode is None:
            # Never reap this private session's leader until the last group
            # signal. Its waitable PID pins the PGID after the launcher exits.
            for sig in (signal.SIGTERM, signal.SIGKILL):
                if signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL:
                    break  # an external reaper could release the PID
                try:
                    if hasattr(os, "waitid"):
                        os.waitid(os.P_PID, p.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                    os.killpg(p.pid, sig)
                except OSError:
                    break
                if sig == signal.SIGTERM:
                    self._dead.wait(2)
            else:
                p.wait(timeout=2)
                return

        # No more group signals: poll may now reap the leader.
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=2)

    def close(self) -> None:
        with self._close_lock:
            p = self._proc
            if p is None:
                return
            try:
                with suppress(OSError, subprocess.TimeoutExpired):
                    self._stop_process(p)
            finally:
                self._proc = None
                self._group_pid = None
                self._dead.set()
                with self._resp_lock:
                    for ev in self._waiters.values():
                        ev.set()
                with self._state_lock:
                    self._diag_cond.notify_all()
                if self._cancel_write is not None:
                    self._cancel_write.close()
                    self._cancel_write = None
                if self._reader is not None:
                    self._reader.join(timeout=1)
                elif p.stdout:
                    with suppress(OSError, ValueError):
                        p.stdout.close()  # no reader took ownership
                if p.stderr:
                    with suppress(OSError, ValueError):
                        p.stderr.close()
                # A concurrent sender closes its own stream on seeing _dead.
                if self._lock.acquire(blocking=False):
                    try:
                        if p.stdin:
                            with suppress(OSError, ValueError):
                                p.stdin.close()
                    finally:
                        self._lock.release()

    # ------------------------------------------------------------- framing
    def _send(self, payload: dict[str, Any], *, timeout: float | None = None) -> None:
        p = self._proc
        if p is None or p.stdin is None or self._dead.is_set():
            raise LspError(f"{self.argv[0]} is not running")
        body = json.dumps(payload).encode("utf-8")
        frame = b"Content-Length: %d\r\n\r\n" % len(body) + body
        budget = max(0.0, self.timeout if timeout is None else timeout)
        deadline = time.monotonic() + budget
        if not self._lock.acquire(timeout=budget):
            raise LspError("language server stdin is busy")
        try:
            if os.name != "posix":
                p.stdin.write(frame)
                p.stdin.flush()
                return
            # A server or inherited pipe can stop draining stdin at any time,
            # including between shutdown and exit. Bound writes as well as replies.
            remaining = memoryview(frame)
            with selectors.DefaultSelector() as sel:
                sel.register(p.stdin, selectors.EVENT_WRITE)
                while remaining:
                    wait = deadline - time.monotonic()
                    if self._dead.is_set() or wait <= 0:
                        if len(remaining) < len(frame):
                            self._dead.set()  # a partial frame cannot be retried
                        raise LspError("language server stdin is blocked")
                    if not sel.select(min(wait, 0.1)):
                        continue
                    try:
                        sent = os.write(p.stdin.fileno(), remaining)
                    except BlockingIOError:
                        continue
                    remaining = remaining[sent:]
        except (OSError, ValueError) as exc:
            raise LspError(f"{self.argv[0]} closed its stdin: {exc}") from None
        finally:
            if self._dead.is_set():
                with suppress(OSError, ValueError):
                    p.stdin.close()
            self._lock.release()

    def _read_loop(self, proc, cancel) -> None:
        assert proc.stdout is not None
        try:
            with proc.stdout as stdout:
                if cancel is None:
                    self._read_messages(stdout)
                else:
                    with cancel, selectors.DefaultSelector() as selector:
                        with io.BufferedReader(_ServerOutput(stdout, cancel, selector)) as out:
                            self._read_messages(out)
        finally:
            self._dead.set()
            with self._resp_lock:
                for ev in self._waiters.values():
                    ev.set()
            with self._state_lock:
                self._diag_cond.notify_all()

    def _read_messages(self, out) -> None:
        try:
            while True:
                length = None
                while True:
                    line = out.readline()
                    if not line:
                        return
                    if line in (b"\r\n", b"\n"):
                        break
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":", 1)[1].strip())
                if length is None:
                    continue
                if not 0 <= length <= 8 * 1024 * 1024:
                    return
                body = out.read(length)
                if not body:
                    return
                try:
                    msg = json.loads(body.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if isinstance(msg, dict) and "id" in msg and ("result" in msg or "error" in msg):
                    rid_msg = int(msg["id"])
                    with self._resp_lock:
                        if rid_msg == self._seq or rid_msg in self._waiters:
                            self._responses[rid_msg] = msg
                            waiter = self._waiters.get(rid_msg)
                            if waiter is not None:
                                waiter.set()
                elif isinstance(msg, dict) and msg.get('method') == 'experimental/serverStatus':
                    if isinstance(msg.get('params'), dict):
                        with self._state_lock:
                            self._server_status = msg['params']
                            self._diag_cond.notify_all()
                elif isinstance(msg, dict) and msg.get("method") == "textDocument/publishDiagnostics":
                    params = msg.get("params") or {}
                    uri = str(params.get("uri") or "")
                    with self._state_lock:
                        doc = self.documents.get(uri)
                        if doc is not None:
                            pub_ver = params.get("version")
                            tainted = self._tainted_versions.get(uri)
                            if tainted is not None and (
                                pub_ver is None
                                or (type(pub_ver) is int and pub_ver <= tainted)
                            ):
                                pass
                            elif pub_ver is None or (type(pub_ver) is int and pub_ver >= doc[0]):
                                self._diagnosed.add(uri)
                                self.diagnostics[uri] = params
                                self._diag_cond.notify_all()
                elif isinstance(msg, dict) and "id" in msg and "method" in msg:
                    # A server→client request: answer so the server never
                    # blocks on us. workspace/configuration wants one entry
                    # per requested item (pyright stalls on a bare null);
                    # everything else (registerCapability, workDoneProgress/
                    # create) takes null.
                    result: Any = None
                    if msg["method"] == "workspace/applyEdit":
                        result = {"applied": False, "failureReason": "ctx requires a previewed edit plan"}
                    if msg["method"] == "workspace/configuration":
                        items = (msg.get("params") or {}).get("items") or []
                        result = [_configuration_for(it) for it in items]
                    self._send({"jsonrpc": "2.0", "id": msg["id"], "result": result})
        except Exception:
            pass

    def notify(self, method: str, params: Any) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method: str, params: Any, *, timeout: float | None = None) -> Any:
        self._seq += 1
        rid = self._seq
        budget = float(explicit(timeout, self.timeout))  # type: ignore[arg-type]
        deadline = time.monotonic() + budget
        waiter = threading.Event()
        with self._resp_lock:
            self._waiters[rid] = waiter
        try:
            self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}, timeout=budget)
            while True:
                with self._resp_lock:
                    msg = self._responses.pop(rid, None)
                if msg is not None:
                    if "error" in msg:
                        err = msg["error"] or {}
                        raise LspError(f"{method}: {err.get('message', 'error')}")
                    return msg.get("result")
                if self._dead.is_set():
                    with self._resp_lock:
                        msg = self._responses.pop(rid, None)
                    if msg is not None:
                        if "error" in msg:
                            err = msg["error"] or {}
                            raise LspError(f"{method}: {err.get('message', 'error')}")
                        return msg.get("result")
                    raise LspError(f"{self.argv[0]} exited before answering {method}")
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                waiter.wait(rem)
        finally:
            with self._resp_lock:
                self._waiters.pop(rid, None)
        raise LspError(f"{method}: no answer from {self.argv[0]} within {budget:g}s")

    # ------------------------------------------------------------- documents
    def _snapshot_other_diagnostics(
        self,
        edited_uri: str,
        pre_snapshot: dict[str, dict[str, Any] | None] | None = None,
    ) -> None:
        snap: dict[str, dict[str, Any]] = {}
        if pre_snapshot is not None:
            for other_uri, report in pre_snapshot.items():
                if other_uri == edited_uri or report is None:
                    continue
                snap[other_uri] = {
                    "items": list(report.get("items", [])),
                    "version": report.get("version"),
                    "digest": report.get("digest"),
                    "cached": True,
                }
        else:
            for other_uri in list(self.documents):
                if other_uri == edited_uri:
                    continue
                report = self.cached_diagnostic_report(other_uri)
                if report is not None:
                    snap[other_uri] = {
                        "items": list(report.get("items", [])),
                        "version": report.get("version"),
                        "digest": report.get("digest"),
                        "cached": True,
                    }
        if snap:
            self._pre_change_caller_diagnostics[edited_uri] = snap
        else:
            self._pre_change_caller_diagnostics.pop(edited_uri, None)

    def pop_pre_change_caller_diagnostics(self, edited_uri: str) -> dict[str, dict[str, Any]]:
        """Consume any pre-edit caller diagnostic snapshot recorded for ``edited_uri``."""
        return self._pre_change_caller_diagnostics.pop(edited_uri, {})

    def forget_document_snapshots(self, uri: str) -> None:
        """Drop stale pre-change snapshots involving ``uri`` after it changes or closes."""
        self._pre_change_caller_diagnostics.pop(uri, None)
        for saved in self._pre_change_caller_diagnostics.values():
            saved.pop(uri, None)

    def close_uri(self, uri: str) -> None:
        """Close ``uri`` on the server (if open) and purge all client state for it."""
        with self._state_lock:
            was_open = self.documents.pop(uri, None) is not None
            self._doc_stats.pop(uri, None)
            self.diagnostics.pop(uri, None)
            self._previous_diagnostics.pop(uri, None)
            self._diagnosed.discard(uri)
            self._tainted_versions.pop(uri, None)
            self._pre_change_caller_diagnostics.pop(uri, None)
            self.forget_document_snapshots(uri)
        try:
            if was_open:
                self.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
        finally:
            with self._state_lock:
                self._doc_stats.pop(uri, None)
                self.diagnostics.pop(uri, None)
                self._previous_diagnostics.pop(uri, None)
                self._diagnosed.discard(uri)
                self._tainted_versions.pop(uri, None)
                self._pre_change_caller_diagnostics.pop(uri, None)
                self.forget_document_snapshots(uri)

    def open_text(
        self,
        path: Path,
        text: str,
        *,
        wait_settle: bool = True,
        timeout: float | None = None,
        evict: bool = True,
        force_reopen: bool = False,
        language: str | None = None,
        pre_snapshot: dict[str, dict[str, Any] | None] | None = None,
        record_snapshots: bool = True,
    ) -> tuple[str, int]:
        """Open or update an in-memory LSP document buffer at ``path`` without writing disk."""
        raw_path = Path(path)
        resolved = (raw_path if raw_path.is_absolute() else (self.root / raw_path)).resolve()
        if not resolved.is_relative_to(self.root) or resolved.is_dir():
            raise LspError("document must be a file inside the workspace")
        if len(text.encode("utf-8")) > 2 * 1024 * 1024:
            raise LspError("document exceeds the 2 MiB LSP limit")
        uri = resolved.as_uri()
        previous = self.documents.get(uri)
        if previous and previous[1] == text and not force_reopen:
            return uri, previous[0]
        if previous and not force_reopen:
            sync = self.capabilities.get("textDocumentSync", 0)
            kind = sync.get("change", 0) if isinstance(sync, dict) else sync
            if isinstance(kind, bool) or kind not in (1, 2):
                raise LspError("server does not support document changes")
        else:
            kind = None
        if language is None:
            from ctx.skeleton import language_for

            rel = resolved.relative_to(self.root).as_posix()
            language = language_for(rel) or ""
        if record_snapshots and not force_reopen:
            # Snapshot every other open document's cached diagnostics BEFORE
            # sending didChange/didOpen so cross-file publishDiagnostics pushed
            # by the edit cannot overwrite caller baselines.
            for saved in self._pre_change_caller_diagnostics.values():
                saved.pop(uri, None)
            self._snapshot_other_diagnostics(uri, pre_snapshot=pre_snapshot)
        with self._state_lock:
            self._diagnosed.discard(uri)
            prev_diag = self.diagnostics.pop(uri, None)
            if prev_diag is not None and record_snapshots:
                self._previous_diagnostics[uri] = prev_diag
            self._document_seq += 1
            version = self._document_seq
            self.documents[uri] = (version, text)
            self._doc_stats.pop(uri, None)
            self._tainted_versions.pop(uri, None)
        if previous and not force_reopen:
            if kind == 2:
                changes = compute_incremental_changes(previous[1], text)
            else:
                changes = [{"text": text}]
            self.notify("textDocument/didChange", {"textDocument": {"uri": uri, "version": version},
                                                    "contentChanges": changes})
        else:
            if previous and force_reopen:
                self.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
            elif evict and len(self.documents) > 64:
                oldest = next(iter(self.documents))
                self.close_uri(oldest)
            self.notify("textDocument/didOpen", {"textDocument": {
                "uri": uri, "languageId": _LANGUAGE_IDS.get(language, language), "version": version, "text": text,
            }})
        # Let the server settle before the question. A server applies the
        # settings it asked for asynchronously after `initialized`; asked
        # too early, pyright answered references from the open file only
        # (2 sites) where a second later it answered from the workspace
        # (32 sites in 6 files). Its diagnostics for the opened document are
        # the signal that settings are applied and the file is analyzed;
        # a server that never publishes costs at most the settle budget.
        if wait_settle:
            budget = self.timeout if timeout is None else float(timeout)
            deadline = time.monotonic() + min(budget, max(0, settle_seconds()))
            with self._state_lock:
                while uri not in self._diagnosed and not self._dead.is_set():
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    self._diag_cond.wait(rem)
        return uri, version

    def open(
        self,
        rel: str,
        language: str,
        *,
        wait_settle: bool = True,
        force_reopen: bool = False,
        pre_snapshot: dict[str, dict[str, Any] | None] | None = None,
        trust_stats: bool = False,
    ) -> str:
        path = (self.root / rel).resolve()
        if not path.is_relative_to(self.root) or not path.is_file():
            raise LspError("document must be a file inside the workspace")
        st = path.stat()
        if st.st_size > 2 * 1024 * 1024:
            raise LspError("document exceeds the 2 MiB LSP limit")
        sig = (st.st_mtime_ns, st.st_size)
        uri = path.as_uri()
        if (
            not force_reopen
            and uri in self.documents
            and self._doc_stats.get(uri) == sig
            and (trust_stats or (time.time_ns() - st.st_mtime_ns) > 50_000_000)
        ):
            if wait_settle and uri not in self._diagnosed:
                deadline = time.monotonic() + min(float(self.timeout), max(0, settle_seconds()))
                with self._state_lock:
                    while uri not in self._diagnosed and not self._dead.is_set():
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            break
                        self._diag_cond.wait(rem)
            return uri
        text = path.read_bytes().decode("utf-8")
        uri, _ = self.open_text(
            path,
            text,
            language=language,
            wait_settle=wait_settle,
            force_reopen=force_reopen,
            pre_snapshot=pre_snapshot,
        )
        with self._state_lock:
            self._doc_stats[uri] = sig
        return uri

    def reopen(self, rel: str, language: str, *, wait_settle: bool = False) -> str:
        """Close and re-open ``rel`` at a fresh monotone version to force re-analysis."""
        return self.open(rel, language, wait_settle=wait_settle, force_reopen=True)

    def cached_diagnostic_report(self, uri: str) -> dict | None:
        with self._state_lock:
            entry = self.documents.get(uri)
            if entry is None:
                return None
            version, text = entry
            tainted = self._tainted_versions.get(uri)
            if tainted is not None and version <= tainted:
                return None
            report = self.diagnostics.get(uri)
            if report is None:
                return None
            report_version = report.get("version")
            if report_version is not None and report_version != version:
                return None
            return {
                "items": list(report.get("diagnostics", [])),
                "version": report_version,
                "digest": hashlib.sha256(text.encode()).hexdigest(),
                "cached": True,
            }

    def diagnostic_report(self, uri: str, timeout: float | None = None) -> dict:
        version, text = self.documents[uri]
        budget = self.timeout if timeout is None else float(timeout)
        if self.capabilities.get("diagnosticProvider"):
            if timeout is None:
                report = self.request("textDocument/diagnostic", {"textDocument": {"uri": uri}})
            else:
                report = self.request(
                    "textDocument/diagnostic",
                    {"textDocument": {"uri": uri}},
                    timeout=budget,
                )
            if report.get("kind") == "full":
                # Servers may split native pull diagnostics and compiler push
                # diagnostics. An empty pull result must not erase fresh errors.
                items = list(report.get("items", []))
                with self._state_lock:
                    pushed = self.diagnostics.get(uri, {})
                    if pushed.get('version') == version:
                        for item in pushed.get('diagnostics', []):
                            if item not in items:
                                items.append(item)
                    self.diagnostics[uri] = {"version": version, "diagnostics": list(items)}
                return {"items": items, "version": version,
                        "digest": hashlib.sha256(text.encode()).hexdigest(), "fresh": True}
        deadline = time.monotonic() + budget
        with self._state_lock:
            while not self._dead.is_set():
                report = self.diagnostics.get(uri)
                if report and report.get("version") == version:
                    return {"items": list(report.get("diagnostics", [])), "version": version,
                            "digest": hashlib.sha256(text.encode()).hexdigest(), "fresh": True}
                if report and report.get("version") is None:
                    return {"items": list(report.get("diagnostics", [])), "fresh": False,
                            "reason": "server omitted diagnostic version"}
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._diag_cond.wait(rem)
        return {"items": [], "fresh": False, "reason": "no current diagnostic report"}

    # --------------------------------------------------------------- queries
    def definition(self, uri: str, line: int, col: int) -> list[dict[str, Any]]:
        return _locations(self.request("textDocument/definition", _pos(uri, line, col)))

    def references(self, uri: str, line: int, col: int, *, include_declaration: bool = True) -> list[dict[str, Any]]:
        params = _pos(uri, line, col)
        params["context"] = {"includeDeclaration": include_declaration}
        return _locations(self.request("textDocument/references", params))

    def hover(self, uri: str, line: int, col: int) -> str | None:
        res = self.request("textDocument/hover", _pos(uri, line, col))
        if not res:
            return None
        contents = res.get("contents")
        if isinstance(contents, str):
            return contents
        if isinstance(contents, dict):
            return str(contents.get("value") or "")
        if isinstance(contents, list):
            return "\n".join(
                c if isinstance(c, str) else str(c.get("value") or "") for c in contents
            )
        return None


def _pos(uri: str, line: int, col: int) -> dict[str, Any]:
    """1-based ctx coordinates → 0-based LSP position."""
    return {"textDocument": {"uri": uri}, "position": {"line": max(0, line - 1), "character": max(0, col - 1)}}


def _locations(res: Any) -> list[dict[str, Any]]:
    if res is None:
        return []
    items = res if isinstance(res, list) else [res]
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        uri = it.get("uri") or it.get("targetUri")
        rng = it.get("range") or it.get("targetSelectionRange") or it.get("targetRange") or {}
        start = (rng.get("start") or {})
        if not uri:
            continue
        out.append({"uri": str(uri), "line": int(start.get("line", 0)) + 1, "col": int(start.get("character", 0)) + 1})
    return out


# ------------------------------------------------------------------ facade
def _rel_of(uri: str, root: Path) -> str | None:
    if not uri.startswith("file://"):
        return None
    from urllib.parse import unquote, urlparse

    p = Path(unquote(urlparse(uri).path)).resolve()
    try:
        return p.relative_to(root.resolve()).as_posix()
    except ValueError:
        return None


def _sites(locs: list[dict[str, Any]], root: Path) -> list[tuple[str, int, str]]:
    """Locations → (rel, line, line text), workspace-confined, deduplicated."""
    texts: dict[str, list[str]] = {}
    sites: list[tuple[str, int, str]] = []
    seen: set[tuple[str, int]] = set()
    for loc in locs:
        rel = _rel_of(loc["uri"], root)
        if rel is None or (rel, loc["line"]) in seen:
            continue
        seen.add((rel, loc["line"]))
        if rel not in texts:
            try:
                texts[rel] = lsp_splitlines(
                    (root / rel).read_text(encoding="utf-8", errors="replace"), keepends=False
                )
            except OSError:
                texts[rel] = []
        lines = texts[rel]
        text = lines[loc["line"] - 1] if 0 < loc["line"] <= len(lines) else ""
        sites.append((rel, loc["line"], text.rstrip()))
    return sorted(sites)


def query(
    root: Path, rel: str, line: int, col: int, what: str, *, timeout: float = DEFAULT_TIMEOUT_S
) -> tuple[list[tuple[str, int, str]] | str | None, str]:
    """A semantic question at a position. Returns ``(answer, server_name)``:
    sites for ``definition``/``references``, text for ``hover``. Raises
    ``LspError`` when no server exists for the file's language or the server
    fails; the caller decides what rung comes next."""
    result = semantic_request(root, rel, what, line=line, col=col, timeout=timeout)
    answer = result['answer']
    if what in {'definition', 'references'}:
        answer = [tuple(row) for row in answer]
    return answer, result['server']


def semantic_request(
    root: Path,
    rel: str,
    operation: str,
    *,
    line: int = 1,
    col: int = 1,
    timeout: float = DEFAULT_TIMEOUT_S,
    changed_paths: list[str] | None = None,
    warm_only: bool = False,
    warm_background: bool = False,
    **options: Any,
) -> dict | None:
    from ctx.skeleton import language_for
    from ctx.lsp_service import dispatch, request, request_if_warm

    if not 0 < timeout <= 120:
        raise LspError('timeout must be greater than 0 and at most 120 seconds')
    language = language_for(rel)
    argv = server_for(language)
    if argv is None:
        raise LspError(f"no language server on PATH for {language or 'this file'}")
    payload: dict[str, Any] = dict(rel=rel, operation=operation, line=line, col=col, **options)
    if changed_paths is not None:
        payload['changed_paths'] = list(changed_paths)
    reuse = os.name == 'posix' and os.environ.get('CTX_LSP_REUSE', '').lower() not in {'off', '0', 'false'}
    try:
        if warm_only:
            if not reuse:
                return None
            return request_if_warm(Path(root), argv, payload, timeout, warm_background=warm_background)
        if reuse:
            return request(Path(root), argv, payload, timeout)
        with Client(argv, root, timeout=timeout) as client:
            return dispatch(client, {**payload, 'timeout': timeout})
    except (OSError, ValueError) as exc:
        raise LspError(str(exc)) from exc


def _diagnostics_from_items(items: list[dict[str, Any]]):
    from ctx.post_edit_diagnostics import Diagnostic

    return tuple(
        Diagnostic(
            message=clip_redacting(str(item.get('message', '')), 500),
            severity={1: 'error', 2: 'warning', 3: 'information', 4: 'hint'}.get(
                item.get('severity', 1), 'error'
            ),
            line=item.get('range', {}).get('start', {}).get('line', 0) + 1,
            column=item.get('range', {}).get('start', {}).get('character', 0) + 1,
            code=str(item['code']) if 'code' in item else None,
        )
        for item in items
    )


def diagnostic_provider(
    root: Path,
    *,
    timeout: float = 5,
    changed_paths: list[str] | None = None,
    warm_only: bool = False,
    warm_background: bool = False,
):
    """Adapt version-checked server diagnostics to the edit receipt contract."""
    from ctx.post_edit_diagnostics import DiagnosticSnapshot

    def collect(path, baseline):
        report = semantic_request(
            root,
            path.relative_to(root).as_posix(),
            'diagnostics',
            timeout=timeout,
            changed_paths=changed_paths,
            warm_only=warm_only,
            warm_background=warm_background,
        )
        if report is None:
            return DiagnosticSnapshot(source='lsp', available=False, reason='lsp_cold_warming')
        answer = report['answer']
        diagnostics = _diagnostics_from_items(answer['items'])
        return DiagnosticSnapshot(
            source='lsp:' + report['server'],
            diagnostics=diagnostics,
            document_digest=answer.get('digest') if answer['fresh'] else None,
            version=answer.get('version') if answer['fresh'] else None,
            reason=answer.get('reason'),
        )
    return collect


def cached_diagnostic_snapshot(
    root: Path,
    rel: str,
    *,
    timeout: float = 0.25,
    warm_background: bool = False,
):
    """Return a DiagnosticSnapshot from the warm LSP cache, or None without blocking."""
    from ctx.post_edit_diagnostics import DiagnosticSnapshot

    try:
        report = semantic_request(
            root,
            rel,
            'cached_diagnostics',
            timeout=timeout,
            warm_only=True,
            warm_background=warm_background,
        )
    except (LspError, OSError, ValueError):
        return None
    if not report:
        return None
    answer = report.get('answer') or {}
    if not answer.get('cached'):
        return None
    return DiagnosticSnapshot(
        source='lsp:' + report['server'],
        diagnostics=_diagnostics_from_items(answer.get('items', [])),
        version=answer.get('version'),
        document_digest=answer.get('digest'),
    )


def explore_symbol(
    root: Path,
    rel: str,
    line: int,
    col: int,
    *,
    timeout: float = 0.30,
    max_refs: int = 6,
    include_diagnostics: bool = False,
    warm_only: bool = True,
    warm_background: bool = True,
) -> dict | None:
    """Fetch definition, hover, and bounded references in one broker round-trip."""
    try:
        return semantic_request(
            Path(root),
            rel,
            'explore_symbol',
            line=line,
            col=col,
            timeout=timeout,
            warm_only=warm_only,
            warm_background=warm_background,
            max_refs=max_refs,
            include_diagnostics=include_diagnostics,
        )
    except (LspError, OSError, ValueError):
        if warm_only:
            return None
        raise


def warm_for_file(root: Path, rel: str) -> bool:
    """Trigger non-blocking background LSP warmup for ``rel`` if a server exists."""
    from ctx.lsp_service import ensure_warm_background
    from ctx.skeleton import language_for

    if os.environ.get("CTX_LSP", "").strip().lower() in {"0", "off", "false", "no"}:
        return False
    language = language_for(rel)
    argv = server_for(language)
    if argv is None:
        return False
    return ensure_warm_background(Path(root), argv, seed_rel=rel)


def symbol_position(root: Path, rel: str, symbol: str) -> tuple[int, int] | None:
    """Where a named symbol's identifier sits, from the file's skeleton: the
    row's first line, and the column of the last dotted component on it."""
    from ctx.skeleton import skeleton_for
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    ws = resolve_workspace(str(root))
    store = Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
    try:
        rows = skeleton_for(store, ws, rel).get("symbols") or []
    finally:
        store.close()
    want = symbol.split(".")
    for row in rows:
        dotted = ([row["scope"]] if row.get("scope") else []) + [row["name"]]
        if dotted[-len(want):] == want or row["name"] == want[-1]:
            line = int(row["range"][0])
            try:
                text = (root / rel).read_text(encoding="utf-8", errors="replace").splitlines()[line - 1]
            except (OSError, IndexError):
                return line, 1
            col = text.find(want[-1])
            return line, (col + 1) if col >= 0 else 1
    return None
