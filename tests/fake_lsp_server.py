"""A minimal language server for tests: JSON-RPC over stdio, answering
initialize / shutdown, textDocument/definition, references and hover with
fixed locations derived from the opened document, and issuing one
server→client request (workspace/configuration) so the client's null
answer path is exercised. Runs under the same interpreter as the tests."""

from __future__ import annotations

import hashlib
import json
import sys
import os
import re
import threading
from pathlib import Path

_LSP_EOL_RE = re.compile(r"(\r\n|\r|\n)")
_WRITE_LOCK = threading.Lock()


def _lsp_splitlines(text: str, *, keepends: bool = True) -> list[str]:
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


def _read() -> dict | None:
    length = None
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            break
        if line.lower().startswith(b"content-length:"):
            length = int(line.split(b":", 1)[1])
    if length is None:
        return None
    return json.loads(sys.stdin.buffer.read(length).decode("utf-8"))


def _write(msg: dict) -> None:
    body = json.dumps(msg).encode("utf-8")
    with _WRITE_LOCK:
        sys.stdout.buffer.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        sys.stdout.buffer.flush()


def _utf16_offset(text: str, position: dict) -> int:
    line = int(position["line"])
    character = int(position["character"])
    lines = _lsp_splitlines(text, keepends=True)
    if not lines or text.endswith(("\n", "\r")):
        lines.append("")
    base = sum(len(part) for part in lines[:line])
    if character == 0:
        return base
    content = lines[line].removesuffix("\n").removesuffix("\r")
    units = 0
    for idx, ch in enumerate(content):
        if units == character:
            return base + idx
        units += 2 if ord(ch) > 0xFFFF else 1
    return base + len(content)


def _apply_changes(text: str, changes: list[dict]) -> str:
    current = text
    for change in changes:
        rng = change.get("range")
        if rng is None:
            current = change.get("text", "")
            continue
        start = _utf16_offset(current, rng["start"])
        end = _utf16_offset(current, rng["end"])
        current = current[:start] + change.get("text", "") + current[end:]
    return current


def _diagnostics_for(uri: str, opened: dict[str, str]) -> list[dict]:
    text = opened.get(uri, "")
    diagnostics: list[dict] = []
    if "BROKEN" in text:
        diagnostics.append({
            "message": "unknown name BROKEN",
            "severity": 1,
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 6}},
        })
    if os.environ.get("CTX_TEST_LSP_BREAK_CALLERS"):
        broken_origin = any(
            other_uri != uri and "BREAK_CALLERS" in other_text
            for other_uri, other_text in opened.items()
        )
        if broken_origin and "hello(" in text:
            diagnostics.append({
                "message": "missing required_arg in call to hello",
                "severity": 1,
                "range": {"start": {"line": 1, "character": 0}, "end": {"line": 1, "character": 7}},
            })
    return diagnostics


def _publish(uri: str, opened: dict[str, str], versions: dict[str, int], *, version: int | None = None) -> None:
    report: dict = {"uri": uri, "diagnostics": _diagnostics_for(uri, dict(opened))}
    if not os.environ.get("CTX_TEST_LSP_UNVERSIONED"):
        ver = version if version is not None else versions.get(uri)
        if ver is not None:
            report["version"] = ver
    _write({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics", "params": report})


def _publish_delayed(delay_s: float, uri: str, opened: dict[str, str], versions: dict[str, int], version: int) -> None:
    def _fire() -> None:
        if versions.get(uri) == version:
            _publish(uri, opened, versions, version=version)

    timer = threading.Timer(delay_s, _fire)
    timer.daemon = True
    timer.start()


def _log_event(entry: dict) -> None:
    log_path = os.environ.get("CTX_TEST_LSP_LOG")
    if log_path:
        with open(log_path, "a", encoding="utf-8") as log:
            log.write(json.dumps(entry) + "\n")


def main() -> int:
    opened: dict[str, str] = {}
    versions: dict[str, int] = {}
    root: Path | None = None
    sync_kind = int(os.environ.get("CTX_TEST_LSP_SYNC_KIND", "2"))
    delay_ms = float(os.environ.get("CTX_TEST_LSP_CALLER_DELAY_MS", "0") or "0")
    while True:
        msg = _read()
        if msg is None:
            return 0
        method = msg.get("method")
        rid = msg.get("id")
        params = msg.get("params") or {}
        if method not in {"textDocument/didChange", "textDocument/didOpen", "workspace/didChangeWatchedFiles"}:
            _log_event({"pid": os.getpid(), "method": method})
        if method == "initialize":
            root = Path(params["rootPath"])
            _write({"jsonrpc": "2.0", "id": rid, "result": {
                "serverInfo": {"name": "rust-analyzer" if os.environ.get("CTX_TEST_LSP_STATUS") else "fake"},
                "capabilities": {
                    "diagnosticProvider": bool(os.environ.get("CTX_TEST_LSP_PULL")),
                    "definitionProvider": True,
                    "textDocumentSync": sync_kind,
                    "renameProvider": True,
                    "codeActionProvider": True,
                }}})
            # A server→client request the client must answer (with null).
            _write({"jsonrpc": "2.0", "id": 999, "method": "workspace/configuration", "params": {"items": []}})
        elif method == "initialized" and os.environ.get("CTX_TEST_LSP_STATUS"):
            _write({"jsonrpc": "2.0", "method": "experimental/serverStatus",
                    "params": {"health": "ok", "quiescent": os.environ["CTX_TEST_LSP_STATUS"] == "ready"}})
        elif method == "textDocument/didOpen":
            td = params["textDocument"]
            uri = td["uri"]
            opened[uri] = td.get("text", "")
            versions[uri] = td["version"]
            _log_event({
                "pid": os.getpid(),
                "method": method,
                "uri": uri,
                "version": td["version"],
                "text_sha256": hashlib.sha256(opened[uri].encode("utf-8")).hexdigest(),
            })
            if delay_ms > 0 and "BREAK_CALLERS" not in opened[uri] and any("BREAK_CALLERS" in t for t in opened.values()):
                _publish_delayed(delay_ms / 1000.0, uri, opened, versions, td["version"])
            else:
                _publish(uri, opened, versions)
        elif method == "textDocument/didChange":
            td = params["textDocument"]
            uri = td["uri"]
            changes = params.get("contentChanges", [])
            opened[uri] = _apply_changes(opened.get(uri, ""), changes)
            versions[uri] = td["version"]
            _log_event({
                "pid": os.getpid(),
                "method": method,
                "uri": uri,
                "version": td["version"],
                "contentChanges": changes,
                "text_sha256": hashlib.sha256(opened[uri].encode("utf-8")).hexdigest(),
            })
            _publish(uri, opened, versions)
            if os.environ.get("CTX_TEST_LSP_BREAK_CALLERS"):
                for other_uri in sorted(opened):
                    if other_uri != uri:
                        if delay_ms > 0:
                            _publish_delayed(delay_ms / 1000.0, other_uri, opened, versions, versions[other_uri])
                        else:
                            _publish(other_uri, opened, versions)
        elif method == "workspace/didChangeWatchedFiles":
            _log_event({
                "pid": os.getpid(),
                "method": method,
                "changes": params.get("changes", []),
            })
        elif method == "textDocument/didClose":
            uri = (params.get("textDocument") or {}).get("uri")
            if uri in opened:
                del opened[uri]
                versions.pop(uri, None)
        elif method == "textDocument/diagnostic":
            _write({"jsonrpc": "2.0", "id": rid, "result": {"kind": "full", "items": []}})
        elif method == "textDocument/rename":
            assert root is not None
            changes = []
            for path in sorted(root.glob("*.py")):
                uri = path.as_uri()
                edits = []
                for line, text in enumerate(_lsp_splitlines(opened.get(uri, path.read_text()), keepends=False)):
                    for hit in re.finditer(r"\bhello\b", text):
                        edits.append({"range": {"start": {"line": line, "character": hit.start()},
                                                "end": {"line": line, "character": hit.end()}},
                                      "newText": params["newName"]})
                if edits:
                    version = versions.get(uri, 0 if os.environ.get("CTX_TEST_LSP_CLOSED_ZERO") else None)
                    changes.append({"textDocument": {"uri": uri, "version": version}, "edits": edits})
            _write({"jsonrpc": "2.0", "id": rid, "result": {"documentChanges": changes}})
        elif method == "textDocument/codeAction":
            uri = params["textDocument"]["uri"]
            edit = {"range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 9}}, "newText": "greet"}
            _write({"jsonrpc": "2.0", "id": rid, "result": [
                {"title": "Rename declaration", "edit": {"changes": {uri: [edit]}}},
                {"title": "Run arbitrary command", "command": {"command": "unsafe"}}]})
        elif method == "textDocument/definition":
            uri = params["textDocument"]["uri"]
            _write({"jsonrpc": "2.0", "id": rid, "result": {
                "uri": uri, "range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 9}}}})
        elif method == "textDocument/references":
            uri = params["textDocument"]["uri"]
            raw_refs = os.environ.get("CTX_TEST_LSP_REFS_JSON")
            if raw_refs and root is not None:
                items = []
                for entry in json.loads(raw_refs):
                    ref_uri = (root / entry["rel"]).as_uri()
                    ln = int(entry.get("line", 0))
                    ch = int(entry.get("col", 0))
                    items.append({
                        "uri": ref_uri,
                        "range": {"start": {"line": ln, "character": ch}, "end": {"line": ln, "character": ch + 5}},
                    })
                items.append({
                    "uri": "file:///outside/elsewhere.py",
                    "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}},
                })
                _write({"jsonrpc": "2.0", "id": rid, "result": items})
            else:
                other = uri.rsplit("/", 1)[0] + "/other.py"
                _write({"jsonrpc": "2.0", "id": rid, "result": [
                    {"uri": uri, "range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 9}}},
                    {"uri": uri, "range": {"start": {"line": 2, "character": 11}, "end": {"line": 2, "character": 16}}},
                    {"uri": other, "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 5}}},
                    {"uri": "file:///outside/elsewhere.py", "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}},
                ]})
        elif method == "textDocument/hover":
            _write({"jsonrpc": "2.0", "id": rid, "result": {"contents": {"kind": "plaintext", "value": "def hello(name: str) -> str"}}})
        elif method == "shutdown":
            _write({"jsonrpc": "2.0", "id": rid, "result": None})
        elif method == "exit":
            return 0
        elif rid is not None:
            _write({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"unknown {method}"}})


if __name__ == "__main__":
    sys.exit(main())
