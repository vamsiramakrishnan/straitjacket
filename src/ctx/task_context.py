"""Process-scoped task hints and the UserPromptSubmit hook entry point.

No workspace-global last-prompt state. This module is on the hot path of every
prompt (a fresh interpreter each time), so module scope imports json and os
only and the prompt gate (:mod:`ctx.promptgate`) is imported only for a prompt
long enough to need it.
"""
from __future__ import annotations

import json
import os

MAX_QUERY = 4096


def current_query() -> str | None:
    path = os.environ.get("CTX_TASK_CONTEXT_FILE")
    if path:
        try:
            with open(path, encoding="utf-8") as handle:
                row = json.loads(handle.read(MAX_QUERY * 6 + 256))
            value = row.get("query")
        except (OSError, ValueError, AttributeError):
            return None
    else:
        value = os.environ.get("CTX_TASK_QUERY")
    return value[:MAX_QUERY] if isinstance(value, str) and value.strip() else None


def submit_prompt(payload: dict) -> None:
    """Replace even empty/malformed prompts, so old hints cannot survive a turn.

    A prompt that fits MAX_QUERY is saved as before. A longer one is mostly a
    paste: its head and tail are kept, bounded. A prompt with paste markers
    gets an empty hint: the markers' ids are visible to whoever wrote a paste,
    so typed words cannot be told from pasted ones, and the hint feeds digest
    focus."""
    path = os.environ.get("CTX_TASK_CONTEXT_FILE")
    if not path:
        return
    prompt = payload.get("prompt")
    if not isinstance(prompt, str):
        query = ""
    elif "pasted_content" in prompt:
        query = ""   # typed words cannot be told from pasted ones: no hint (see promptgate.query_hint)
    elif len(prompt) <= MAX_QUERY:
        query = prompt
    else:
        try:
            from ctx.promptgate import query_hint

            query = query_hint(prompt, MAX_QUERY)[:MAX_QUERY]
        except Exception:
            query = prompt[:MAX_QUERY]
    # The wrapper creates this private file; the hook never chooses a shared path.
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"query": query}, handle)


def run_prompt(flavor: str, raw: str, *, cwd: str | None = None) -> str:
    """Thread-safe UserPromptSubmit handler taking raw stdin and returning JSON."""
    payload: dict = {}
    try:
        data = json.loads(raw) if raw.strip() else {}
        payload = data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        payload = {}
    if cwd and "cwd" not in payload and "Cwd" not in payload:
        payload["cwd"] = cwd
    prompt = payload.get("prompt")
    text = "{}"
    # Decide by length first: a short prompt costs nothing more than this.
    if isinstance(prompt, str) and len(prompt) >= 1024:
        text = _long_prompt(payload, flavor)
    else:
        try:
            submit_prompt(payload)
        except OSError:
            pass
    _session_shadow(payload)
    return text + "\n"


def _session_shadow(payload: dict) -> None:
    """Hand the prompt to the opt-in session log (:mod:`ctx.session_shadow`).

    Costs one small file read unless the account-home config mentions
    ``sessions``; the detached process then applies the real rules."""
    if not isinstance(payload.get("transcript_path"), str) or not isinstance(payload.get("prompt"), str):
        return
    try:
        import pwd

        home = pwd.getpwuid(os.getuid()).pw_dir
        with open(os.path.join(home, ".config", "ctx", "config.toml"), "rb") as handle:
            if b"sessions" not in handle.read(65536):
                return
        from ctx.session_shadow import spawn

        spawn(payload)
    except (ImportError, OSError, KeyError, ValueError):   # a log must never cost anyone their prompt
        pass


def main_prompt(flavor: str = "claude-code") -> int:
    """UserPromptSubmit hook: save the task hint, then let the prompt gate act.

    Always exits 0 with exactly one JSON object on stdout; any failure lets
    the prompt through unchanged. For a long prompt a deadline is armed
    before ANY work proportional to its size, hint included."""
    import sys

    try:
        raw = sys.stdin.read()
    except OSError:
        raw = ""
    sys.stdout.write(run_prompt(flavor, raw))
    return 0


def _long_prompt(payload: dict, flavor: str) -> str:
    text = "{}"
    hinted = False
    try:
        from ctx import promptgate
    except Exception:
        promptgate = None
    timer = promptgate.arm() if promptgate else None
    try:
        try:
            submit_prompt(payload)
            hinted = True
        except Exception:  # noqa: BLE001 - e.g. an unwritable hint file
            pass
        if promptgate is not None:
            out = promptgate.gate(payload, flavor, armed=True)
            if out is not None:
                text = json.dumps(out)
    except BaseException as exc:  # noqa: BLE001 - the deadline is a BaseException
        if promptgate is None or not isinstance(exc, (Exception, promptgate._Deadline)):
            raise
        text = "{}"
    finally:
        if promptgate is not None:
            promptgate.disarm(timer)
    if not hinted:
        try:
            path = os.environ.get("CTX_TASK_CONTEXT_FILE")
            if path:
                with open(path, "w", encoding="utf-8") as handle:
                    json.dump({"query": str(payload.get("prompt", ""))[:MAX_QUERY]}, handle)
        except (OSError, ValueError):
            pass
    return text


import re
import shlex
import time

from ctx.sessiondir import session_reads_dir

WORKING_SET_FILENAME = "working-set.json"
_MAX_WS_ITEMS = 12
_WORKING_SET_TTL_SECS = 1800.0

_SAFE_WS_TOKEN_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{1,63}")
_WS_STOP_TOKENS = frozenset({
    "py", "js", "ts", "tsx", "jsx", "go", "rs", "md", "json", "jsonl", "toml",
    "yaml", "yml", "txt", "src", "tests", "test", "ctx", "the", "and", "for",
    "with", "from", "that", "this", "true", "false", "none", "null", "cat",
    "sed", "grep", "egrep", "fgrep", "rg", "find", "head", "tail", "echo",
    "bash", "sh", "zsh", "python", "python3", "pytest", "run", "get", "init",
    "main", "index", "mod",
})
_WS_SECRET_NAME_RE = re.compile(
    r"(?:^|[\\/])(?:\.env(?:\.|$)|credentials?(?:\.[^\\/]+)?$|secrets?(?:\.[^\\/]+)?$|\.netrc$|\.npmrc$|\.pypirc$|id_rsa|id_ed25519|.*\.(?:pem|key|p12|pfx|kdbx)$)",
    re.I,
)
_WS_SECRET_VAL_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|-----BEGIN\s+[A-Z ]*PRIVATE KEY-----|://[^/\s:@]+:[^/\s@]+@)",
)
_CODE_EXTS = (".py", ".rs", ".go", ".ts", ".tsx", ".js", ".jsx", ".toml", ".json", ".yaml", ".yml")


def _tokenize_focus(text: str, *, limit: int = _MAX_WS_ITEMS) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    if not text or _WS_SECRET_VAL_RE.search(text):
        return out
    for m in _SAFE_WS_TOKEN_RE.finditer(text):
        tok = m.group(0)
        if len(tok) < 2 or len(tok) > 64:
            continue
        low = tok.lower()
        if low in _WS_STOP_TOKENS or low in seen or tok.isdigit():
            continue
        seen.add(low)
        out.append(tok)
        if len(out) >= limit:
            break
    return out


def _safe_file_token(raw_path: str) -> str:
    if not raw_path or not isinstance(raw_path, str):
        return ""
    norm = raw_path.replace("\\", "/").strip()
    if not norm or ".." in norm.split("/") or _WS_SECRET_NAME_RE.search(norm):
        return ""
    base = os.path.basename(norm)
    if not base or len(base) > 96:
        return ""
    return base if os.path.isabs(norm) else norm


def extract_tool_intent(
    tool_name: str,
    tool_input: dict | None,
    *,
    command: str = "",
) -> str:
    """Extract compact focus/query tokens from a tool invocation (hot-path safe)."""
    tokens: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        if not tok or len(tok) < 2 or len(tok) > 64 or _WS_SECRET_VAL_RE.search(tok):
            return
        low = tok.lower()
        if low in _WS_STOP_TOKENS or low in seen or tok.isdigit():
            return
        seen.add(low)
        tokens.append(tok)

    if isinstance(tool_input, dict):
        for k in (
            "pattern", "query", "Query", "grep", "search", "filter", "jq",
            "SymbolName", "SearchQuery", "regex", "Pattern",
        ):
            val = tool_input.get(k)
            if isinstance(val, str) and val.strip():
                for tok in _tokenize_focus(val):
                    _add(tok)
                    if len(tokens) >= _MAX_WS_ITEMS:
                        return " ".join(tokens)

        for k in ("file_path", "filePath", "path", "TargetFile", "AbsolutePath", "file", "filename"):
            val = tool_input.get(k)
            if isinstance(val, str) and val.strip():
                safe = _safe_file_token(val)
                if safe:
                    stem, _ = os.path.splitext(os.path.basename(safe))
                    for part in re.split(r"[._-]+", stem):
                        _add(part)
                        if len(tokens) >= _MAX_WS_ITEMS:
                            return " ".join(tokens)

    cmd_text = command
    if not cmd_text and isinstance(tool_input, dict):
        for ck in ("command", "CommandLine", "Command", "cmd"):
            cv = tool_input.get(ck)
            if isinstance(cv, str) and cv.strip():
                cmd_text = cv
                break

    if cmd_text:
        try:
            argv = shlex.split(cmd_text)
        except ValueError:
            argv = cmd_text.split()
        if argv:
            prog = os.path.basename(argv[0])
            i = 1
            if prog in ("grep", "egrep", "fgrep", "rg", "ack", "ag"):
                while i < len(argv):
                    a = argv[i]
                    if a in ("-e", "--regexp", "-f"):
                        if i + 1 < len(argv):
                            for tok in _tokenize_focus(argv[i + 1]):
                                _add(tok)
                            i += 2
                            continue
                    if a.startswith("-"):
                        i += 1
                        continue
                    for tok in _tokenize_focus(a):
                        _add(tok)
                    break
            elif prog == "pytest" or (prog in ("python", "python3") and "pytest" in argv):
                j = 1
                while j < len(argv):
                    if argv[j] == "-k" and j + 1 < len(argv):
                        for tok in _tokenize_focus(argv[j + 1]):
                            _add(tok)
                        j += 2
                        continue
                    j += 1
            elif prog == "jq":
                for a in argv[1:]:
                    if not a.startswith("-"):
                        for tok in _tokenize_focus(a):
                            _add(tok)
                        break

            for a in argv[1:]:
                if a.startswith("-") or len(a) > 96:
                    continue
                low_a = a.lower()
                if low_a.endswith(_CODE_EXTS):
                    safe = _safe_file_token(a)
                    if safe:
                        stem, _ = os.path.splitext(os.path.basename(safe))
                        for part in re.split(r"[._-]+", stem):
                            _add(part)
                if len(tokens) >= _MAX_WS_ITEMS:
                    break

    return " ".join(tokens[:_MAX_WS_ITEMS])


def _merge_mru(new_items: list[str], old_items: object) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for item in new_items:
        if not item or item in seen:
            continue
        seen.add(item)
        merged.append(item)
        if len(merged) >= _MAX_WS_ITEMS:
            return merged
    if isinstance(old_items, list):
        for item in old_items:
            if not isinstance(item, str) or not item or item in seen:
                continue
            seen.add(item)
            merged.append(item)
            if len(merged) >= _MAX_WS_ITEMS:
                break
    return merged


def read_working_set(ws_root: str | None) -> dict:
    """Return fresh session working-set state for ``ws_root`` or ``{}`` (fail-open)."""
    if not ws_root:
        return {}
    try:
        path = session_reads_dir(str(ws_root), WORKING_SET_FILENAME)
        with open(path, encoding="utf-8") as fh:
            doc = json.loads(fh.read(65536))
        if not isinstance(doc, dict):
            return {}
        ts = float(doc.get("ts") or 0.0)
        if time.time() - ts > _WORKING_SET_TTL_SECS:
            return {}
        return doc
    except (OSError, ValueError, TypeError):
        return {}


def note_working_set(
    ws_root: str | None,
    *,
    files: tuple[str, ...] = (),
    symbols: tuple[str, ...] = (),
    intent: str = "",
) -> None:
    """Passively record touched files, symbols, and intent tokens (fail-open)."""
    if not ws_root:
        return
    clean_files = [s for s in (_safe_file_token(f) for f in files) if s]
    clean_syms = [
        sym for sym in symbols
        if isinstance(sym, str) and 2 <= len(sym) <= 64 and not _WS_SECRET_VAL_RE.search(sym)
    ]
    clean_intent = _tokenize_focus(intent)
    if not (clean_files or clean_syms or clean_intent):
        return
    try:
        path = session_reads_dir(str(ws_root), WORKING_SET_FILENAME)
        existing = read_working_set(str(ws_root))
        doc = {
            "ts": round(time.time(), 3),
            "files": _merge_mru(clean_files, existing.get("files")),
            "symbols": _merge_mru(clean_syms, existing.get("symbols")),
            "intent": _merge_mru(clean_intent, existing.get("intent")),
        }
        parent = os.path.dirname(path)
        os.makedirs(parent, mode=0o700, exist_ok=True)
        tmp = f"{path}.{os.getpid()}.{os.urandom(4).hex()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(doc))
        os.replace(tmp, path)
    except (OSError, ValueError, TypeError):
        pass


def current_focus_context(
    ws_root: str | None = None,
    *,
    tool_intent: str = "",
) -> str | None:
    """Combine live user prompt, tool micro-intent, and recent working set.

    Returns ``None`` when all inputs are empty, returns ``current_query()``
    verbatim when no working-set / tool-intent tokens exist (preserving
    headless/query determinism), and otherwise appends deduplicated context
    tokens.
    """
    q = current_query()
    ws_doc = read_working_set(str(ws_root)) if ws_root else {}

    extra: list[str] = []
    seen = {t.lower() for t in _tokenize_focus(q or "", limit=64)} if q else set()

    def _push(tok: str) -> None:
        if not tok or len(tok) < 2 or len(tok) > 64 or _WS_SECRET_VAL_RE.search(tok):
            return
        low = tok.lower()
        if low in _WS_STOP_TOKENS or low in seen or tok.isdigit():
            return
        seen.add(low)
        extra.append(tok)

    for tok in _tokenize_focus(tool_intent):
        _push(tok)
        if len(extra) >= 24:
            break
    if len(extra) < 24 and isinstance(ws_doc.get("symbols"), list):
        for sym in ws_doc["symbols"]:
            if isinstance(sym, str):
                _push(sym)
                if len(extra) >= 24:
                    break
    if len(extra) < 24 and isinstance(ws_doc.get("files"), list):
        for rel in ws_doc["files"]:
            if isinstance(rel, str):
                stem, _ = os.path.splitext(os.path.basename(rel))
                _push(stem)
                for part in re.split(r"[._-]+", stem):
                    _push(part)
                    if len(extra) >= 24:
                        break
            if len(extra) >= 24:
                break
    if len(extra) < 24 and isinstance(ws_doc.get("intent"), list):
        for tok in ws_doc["intent"]:
            if isinstance(tok, str):
                _push(tok)
                if len(extra) >= 24:
                    break

    if not extra:
        return q
    return f"{q} {' '.join(extra)}" if q else " ".join(extra)
