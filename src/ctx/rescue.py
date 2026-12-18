"""Lossless mid-session rescue: epoch-latched transcript elision (Tier-1).

The one structural edge a rewriting proxy (Headroom) had over the Tier-0
observer was rescuing a session whose transcript is already bloated. This
module takes that capability without the shortcuts that make rewriting
expensive and unsafe:

- **Epoch-latched, not per-request.** When window pressure crosses the
  configured threshold, ONE deterministic elision set is frozen (an
  "epoch"): old/large tool_results, superseded pre-edit Read tool_results,
  bulky edit tool_use payloads, and resolved failed edit pairs. Because the
  transcript is append-only and frozen by block ordinal (along with each
  ordinal's immutable elision reason), every subsequent request rewrites to
  a byte-identical prefix — the cache is re-bought once at the smaller size
  and stays stable. (Measured: per-request rewriting pays ~18× more cache
  churn than one epoch. evals + docs/LOSSLESS-RESCUE.md.)
- **Nothing is destroyed.** Every elided tool_result's full bytes are
  written to ``<state_dir>/elided/<sha256>.txt`` and every elided
  tool_use.input's canonical JSON is written to
  ``<state_dir>/elided/<sha256>.json`` (plus ``store.put_blob`` when a CAS
  store is supplied) BEFORE the stub replaces it, and the stub carries the
  hash, the byte count, and the retrieval handle. The agent (or a human)
  can always get the content back. A rescue that cannot persist the bytes
  does not elide them.
- **Deterministic and idempotent.** The stub is a pure function of the
  elided content (and frozen epoch note); applying a plan twice equals
  applying it once; a longer transcript sharing the epoch prefix rewrites
  to a byte-identical prefix.
- **Explicitly not Tier-0.** The observer's byte-exact invariant is the
  default; rescue only runs when the operator opts in (``--rescue-pct``).

Epoch state persists in ``<state_dir>/rescue.json`` so restarts and
concurrent handler threads agree on the frozen sets. It is crash-safe: each
save is fsynced and atomically renamed over the previous generation, which is
kept as ``rescue.last_good.json``; a damaged file is moved aside to
``rescue.json.corrupt`` and the backup is used instead. One live writer per
state dir is enforced with ``rescue.lock`` (a second proxy is observe-only).
Every degradation is named in ``RescueState.degraded_reason`` and printed; a
reset is never silent.

Elided blobs are owner-only (dir 0700, files 0600) but are the verbatim
bytes: elision moves content out of the prompt, it does not redact it.
"""

from __future__ import annotations

import bisect
from collections import Counter, OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
import difflib
import errno
import hashlib
import json
import math
import os
import posixpath
import re
import stat as _stat
import sys
import threading
import time
from pathlib import Path
from typing import Any

from ctx._atomic import atomic_write as _atomic_write_shared, fsync_dir as _fsync_dir_shared
from ctx.cachettl import COLD_MARGIN_S, LONGEST_CACHE_TTL_S, SHORTEST_CACHE_TTL_S
from ctx.sessiondir import LEDGER_DIR_NAME
from ctx.textutil import (
    PRIVATE_KEY_LINE,
    clip_redacting,
    in_line_ranges,
    private_key_line_ranges,
    sanitize_for_model,
    short_id,
)

DEFAULT_KEEP_RECENT = 6  # most recent tool_results/tool_uses never elided
DEFAULT_MIN_BLOCK_BYTES = 1024  # small blocks are not worth a stub
DEFAULT_SUPERSEDED_MIN_BYTES = 512  # lower threshold for superseded pre-edit Reads/edits
DIFF_PREVIEW_MAX_CHARS = 320  # hard cap on inline unified-diff preview in edit stubs
HEAD_LINE_MAX = 120  # chars of the elided block's first line kept on the stub
_WRITE_HINT_MAX = 64  # chars of first/last non-empty line hint in Write stubs
_MULTI_ENTRY_MIN_BYTES = 200  # compact individual MultiEdit entries at or above this size
_OLD_STRING_INLINE_KEEP = 140  # tiny old_string is shorter than a stub; keep inline
_RESCUE_STUB_PREFIX = "[ctx rescue:"

_LOCK = threading.Lock()
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_DEFAULT_REDACTION: Any = None

# Tool classification sets (matched on canonical lowercase tool name).
_READ_TOOLS = frozenset({
    "read",
    "read_file",
    "readfile",
    "view_file",
    "open_file",
    "cat_file",
    "file_read",
    "get_file_contents",
})

_EDIT_TOOLS = frozenset({
    "edit",
    "multiedit",
    "multi_edit",
    "write",
    "writefile",
    "write_file",
    "write_to_file",
    "create_file",
    "notebookedit",
    "notebook_edit",
    "replace_file_content",
    "multi_replace_file_content",
    "edit_file",
    "replace_in_file",
    "insert_edit_into_file",
    "apply_patch",
    "applypatch",
    "apply_diff",
    "patch_file",
    "patch",
    "ctx_edit",
    "ctx_edit_apply",
    "str_replace_editor",
    "str_replace_based_edit_tool",
    "text_editor",
})

_PATCH_TOOLS = frozenset({
    "apply_patch",
    "applypatch",
    "apply_diff",
    "patch_file",
    "patch",
})

_STR_REPLACE_EDITOR_TOOLS = frozenset({
    "str_replace_editor",
    "str_replace_based_edit_tool",
    "text_editor",
})

_PATH_KEYS = (
    "file_path",
    "notebook_path",
    "path",
    "TargetFile",
    "AbsolutePath",
    "target_file",
    "filepath",
    "file",
    "filename",
    "Path",
)

_PARTIAL_READ_KEYS = (
    "offset",
    "limit",
    "StartLine",
    "EndLine",
    "start_line",
    "end_line",
    "view_range",
    "line_range",
    "lines",
    # Claude Code's Read of a PDF page range (it must give one past ten pages).
    "pages",
)

_PAIR_KEYS: tuple[tuple[str, str], ...] = (
    ("old_string", "new_string"),
    ("old_str", "new_str"),
    ("TargetContent", "ReplacementContent"),
    ("old_text", "new_text"),
    ("search", "replace"),
)

_CONTENT_KEYS = (
    "content",
    "CodeContent",
    "file_text",
    "new_source",
    "replacement",
    "new_content",
    "text",
    "code",
    "source",
    "body",
    "new_str",
)

_PATCH_KEYS = ("patch", "diff", "input", "content")
_MULTI_LIST_KEYS = ("edits", "ReplacementChunks")

_CODEX_PATCH_FILE_RE = re.compile(
    r"^\*\*\*\s+(?:Update|Add|Delete)\s+File:\s*(.+?)\s*$",
    re.MULTILINE,
)
_UNIFIED_PLUS_FILE_RE = re.compile(r"^\+\+\+\s+(?:b/)?([^\t\r\n]+)", re.MULTILINE)
_UNIFIED_MINUS_FILE_RE = re.compile(r"^---\s+(?:a/)?([^\t\r\n]+)", re.MULTILINE)


def _single_text(content: Any) -> str | None:
    """The text of a tool_result content list holding one text block and
    nothing else (a breakpoint on it aside), which the API reads as that
    string; else None."""
    if isinstance(content, list) and len(content) == 1:
        block = content[0]
        if (
            isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
            and all(k in ("type", "text", "cache_control") for k in block)
        ):
            return block["text"]
    return None


def _content_text(content: Any) -> str:
    """Canonical text of a tool_result content field (str or block list), as
    the API caches it: without the breakpoints a client puts on its blocks
    (``cache_control``), and a list of one text block as its text. So a stub
    made from it never changes when the client moves a breakpoint or wraps
    the text in a block to mark it."""
    if isinstance(content, str):
        return content
    one = _single_text(content)
    if one is not None:
        return one
    if isinstance(content, list) and any(isinstance(b, dict) and "cache_control" in b for b in content):
        content = [
            {k: v for k, v in b.items() if k != "cache_control"} if isinstance(b, dict) else b for b in content
        ]
    return json.dumps(content, ensure_ascii=False, sort_keys=True)


def _nested_mark(content: Any) -> dict | None:
    """The longest-lived cache breakpoint on a block of a tool_result's
    content list, if any. A stub replaces the content, so the breakpoint moves
    onto the tool_result block, which ends where the content did; the longest
    keeps the order the API requires (longer lifetimes first)."""
    best: tuple[float, dict] | None = None
    if isinstance(content, list):
        for b in content:
            cc = b.get("cache_control") if isinstance(b, dict) else None
            if isinstance(cc, dict):
                ttl = _ttl_seconds(cc) or 0.0
                if best is None or ttl > best[0]:
                    best = (ttl, cc)
    return dict(best[1]) if best is not None else None


def _canonical_json_bytes(obj: Any) -> bytes:
    """Deterministic canonical UTF-8 JSON bytes for content addressing."""
    return json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _json_text(obj: Any) -> str:
    """``obj`` as compact JSON, keys in their order. C-level, as the
    request's own parse is, so with no Python recursion."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _is_rescue_stub(text: Any) -> bool:
    return isinstance(text, str) and text.startswith(_RESCUE_STUB_PREFIX)


def _is_private_state_dir(state_dir: Path) -> bool:
    """True when rescued blocks live under a private ledger directory outside
    the workspace (so raw absolute host paths must never be emitted to the model)."""
    if os.environ.get("CTX_PRIVATE_LEDGERS_ALL", "").strip().lower() in ("1", "true", "yes"):
        return True
    parts = Path(state_dir).parts
    return "ledgers" in parts


def _stub_prefix(state_dir: Path) -> str:
    """A path for stubs that RESOLVES from the agent's workspace cwd.

    Under `ctx wrap` the state dir is `<ws>/.ctx-session-reads/proxy` by
    construction, so the workspace-relative prefix is
    `.ctx-session-reads/proxy`. Nonstandard layouts fall back to the
    absolute path — a stub whose address cannot be followed would make the
    'lossless' claim a lie (found by PR review)."""
    parent = Path(state_dir).parent
    if parent.name == LEDGER_DIR_NAME:
        return f"{parent.name}/{Path(state_dir).name}"
    return str(state_dir)


def _default_redaction() -> Any:
    """Cached default ``Redaction`` policy (lazy import avoids import-cycle/startup cost)."""
    global _DEFAULT_REDACTION
    if _DEFAULT_REDACTION is None:
        from ctx.config import Redaction

        _DEFAULT_REDACTION = Redaction()
    return _DEFAULT_REDACTION


def _sanitize_excerpt(text: str) -> str:
    """Redact interior and edge secrets in any synthesized excerpt placed into
    a rescue stub. Verbatim bytes are persisted on disk / CAS store BEFORE
    elision, so redacting stub previews never loses data."""
    if not text:
        return text
    return sanitize_for_model(text, _default_redaction())[0]


def _safe_lines(text: str) -> list[str]:
    """Split ``text`` into lines with any multi-line PEM private-key body masked."""
    lines = text.splitlines()
    if "PRIVATE KEY-----" not in text:
        return lines
    ranges = private_key_line_ranges(text, policy=_default_redaction())
    if not ranges:
        return lines
    return [
        PRIVATE_KEY_LINE if in_line_ranges(idx, ranges) else ln
        for idx, ln in enumerate(lines, 1)
    ]


def _clean_single_line(raw: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    line = " ".join(_CONTROL_RE.sub(" ", raw).split())
    if not line:
        return ""
    line = _sanitize_excerpt(line)
    if len(line) > max_chars:
        return clip_redacting(line, max(0, max_chars - 1)) + "\u2026"
    return line


def head_line(text: str) -> str:
    """The first non-blank line of an elided block, bounded and single-line.

    Headlong's tiered context keeps a one-line tldr on every summarized
    entry so the trajectory stays a readable index without fetching. The
    stub used to carry only bytes and a hash, so a rescued transcript read
    as a column of identical placeholders and the model had to open a file
    to learn which one held the pytest run. Every harnessed tool_result
    already opens with its digest header (the operation, the counts), and
    that first line is a pure function of the elided bytes -- so it rides
    on the stub deterministically, no model, no summary. Control characters
    become spaces and runs of whitespace collapse, so the stub stays one
    line whatever the block held."""
    for raw in _safe_lines(text):
        line = _clean_single_line(raw, HEAD_LINE_MAX)
        if line:
            return line
    return ""


def _first_and_last_lines(text: str, max_chars: int = _WRITE_HINT_MAX) -> tuple[str, str]:
    first = ""
    last = ""
    lines = _safe_lines(text)
    for raw in lines:
        cleaned = _clean_single_line(raw, max_chars)
        if cleaned:
            first = cleaned
            break
    for raw in reversed(lines):
        cleaned = _clean_single_line(raw, max_chars)
        if cleaned:
            last = cleaned
            break
    return first, last


def _canonical_tool_name(name: Any) -> str:
    raw = str(name or "").strip()
    if raw.startswith("mcp__") and raw.count("__") >= 2:
        raw = raw.split("__")[-1]
    elif ":" in raw:
        raw = raw.rsplit(":", 1)[-1]
    return raw.lower()


def _normalize_path(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    s = raw.strip().replace("\\", "/")
    if not s:
        return ""
    if s.startswith("ws:") and "/repo:" in s:
        s = s.split("/repo:", 1)[1]
    elif s.startswith("repo:"):
        s = s[len("repo:"):]
    s = s.strip()
    if not s:
        return ""
    norm = posixpath.normpath(s)
    if norm in ("", "."):
        return ""
    return norm


def _safe_basename(norm_path: str) -> str:
    base = posixpath.basename(norm_path.rstrip("/")) or norm_path
    return _clean_single_line(base, 80) or "file"


def _extract_patch_paths(text: str) -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()

    def _add(candidate: str) -> None:
        cand = candidate.strip()
        if not cand or cand == "/dev/null":
            return
        norm = _normalize_path(cand)
        if norm and norm not in seen:
            seen.add(norm)
            paths.append(norm)

    for m in _CODEX_PATCH_FILE_RE.finditer(text):
        _add(m.group(1))
    if not paths:
        for m in _UNIFIED_PLUS_FILE_RE.finditer(text):
            _add(m.group(1))
        for m in _UNIFIED_MINUS_FILE_RE.finditer(text):
            _add(m.group(1))
    return paths


def _classify_tool(name: Any, inp: Any) -> tuple[str, bool, bool]:
    """Return ``(kind, is_mutating_edit, is_partial_read)``.

    ``kind`` is one of ``"read"``, ``"edit"``, or ``"other"``.
    """
    canon = _canonical_tool_name(name)
    if canon in _STR_REPLACE_EDITOR_TOOLS:
        cmd = str(inp.get("command", "")).strip().lower() if isinstance(inp, dict) else ""
        if cmd == "view":
            is_partial = isinstance(inp, dict) and inp.get("view_range") is not None
            return "read", False, is_partial
        return "edit", True, False
    if canon in _READ_TOOLS:
        is_partial = isinstance(inp, dict) and any(
            inp.get(k) is not None for k in _PARTIAL_READ_KEYS
        )
        return "read", False, is_partial
    if canon in _EDIT_TOOLS:
        if canon == "ctx_edit" and isinstance(inp, dict):
            op = str(inp.get("op", "")).strip().lower()
            if op in ("plan", "rewrite"):
                return "edit", False, False
            if op == "replace":
                return "edit", inp.get("apply") is True, False
        return "edit", True, False
    return "other", False, False


def _extract_paths(name: Any, inp: Any) -> list[str]:
    if not isinstance(inp, dict):
        return []
    paths: list[str] = []
    seen: set[str] = set()

    def _add(raw: Any) -> None:
        norm = _normalize_path(raw)
        if norm and norm not in seen:
            seen.add(norm)
            paths.append(norm)

    for key in _PATH_KEYS:
        val = inp.get(key)
        if isinstance(val, str) and val.strip():
            _add(val)

    ref_val = inp.get("ref")
    if isinstance(ref_val, str) and (ref_val.startswith("repo:") or "/repo:" in ref_val):
        _add(ref_val)

    req_val = inp.get("request")
    if isinstance(req_val, dict):
        edits = req_val.get("edits")
        if isinstance(edits, list):
            for entry in edits:
                if isinstance(entry, dict):
                    _add(entry.get("path"))

    if not paths and _canonical_tool_name(name) in _PATCH_TOOLS:
        for key in _PATCH_KEYS:
            val = inp.get(key)
            if isinstance(val, str) and val:
                for p in _extract_patch_paths(val):
                    if p not in seen:
                        seen.add(p)
                        paths.append(p)
                if paths:
                    break

    return paths


def _edit_payload_bytes(name: Any, inp: Any, *, include_small_multi: bool = False) -> int:
    """UTF-8 byte size of compactable edit payload fields (0 if none or already stubbed)."""
    if not isinstance(inp, dict):
        return 0
    canon = _canonical_tool_name(name)

    # 1. Multi-edit list shapes (MultiEdit, multi_replace_file_content)
    for list_key in _MULTI_LIST_KEYS:
        entries = inp.get(list_key)
        if isinstance(entries, list):
            total = 0
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                for old_k, new_k in _PAIR_KEYS:
                    if old_k in entry and new_k in entry:
                        ov = entry.get(old_k)
                        nv = entry.get(new_k)
                        if isinstance(ov, str) and isinstance(nv, str):
                            if _is_rescue_stub(ov) or _is_rescue_stub(nv):
                                break
                            eb = len(ov.encode("utf-8")) + len(nv.encode("utf-8"))
                            if include_small_multi or eb >= _MULTI_ENTRY_MIN_BYTES:
                                total += eb
                        break
            return total

    # 2. ctx_edit plan request.edits
    req = inp.get("request")
    if isinstance(req, dict) and isinstance(req.get("edits"), list):
        total = 0
        for entry in req["edits"]:
            if isinstance(entry, dict):
                rep = entry.get("replacement")
                if isinstance(rep, str) and not _is_rescue_stub(rep):
                    eb = len(rep.encode("utf-8"))
                    if include_small_multi or eb >= _MULTI_ENTRY_MIN_BYTES:
                        total += eb
        return total

    # 3. Single search-replace pair
    for old_k, new_k in _PAIR_KEYS:
        if old_k in inp and new_k in inp:
            ov = inp.get(old_k)
            nv = inp.get(new_k)
            if isinstance(ov, str) and isinstance(nv, str):
                if _is_rescue_stub(ov) or _is_rescue_stub(nv):
                    return 0
                return len(ov.encode("utf-8")) + len(nv.encode("utf-8"))

    # 4. Patch tools
    if canon in _PATCH_TOOLS:
        for key in _PATCH_KEYS:
            val = inp.get(key)
            if isinstance(val, str):
                return 0 if _is_rescue_stub(val) else len(val.encode("utf-8"))

    # 5. Single-field content writes (Write, write_to_file, NotebookEdit, ctx_edit replace, etc.)
    for key in _CONTENT_KEYS:
        val = inp.get(key)
        if isinstance(val, str):
            return 0 if _is_rescue_stub(val) else len(val.encode("utf-8"))

    return 0


def _is_tool_use_already_compacted(name: Any, inp: Any) -> bool:
    if not isinstance(inp, dict):
        return False
    for list_key in _MULTI_LIST_KEYS:
        entries = inp.get(list_key)
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict):
                    for old_k, new_k in _PAIR_KEYS:
                        if _is_rescue_stub(entry.get(old_k)) or _is_rescue_stub(entry.get(new_k)):
                            return True
    req = inp.get("request")
    if isinstance(req, dict) and isinstance(req.get("edits"), list):
        for entry in req["edits"]:
            if isinstance(entry, dict) and _is_rescue_stub(entry.get("replacement")):
                return True
    for old_k, new_k in _PAIR_KEYS:
        if _is_rescue_stub(inp.get(old_k)) or _is_rescue_stub(inp.get(new_k)):
            return True
    for key in _PATCH_KEYS:
        if _is_rescue_stub(inp.get(key)):
            return True
    return any(_is_rescue_stub(inp.get(key)) for key in _CONTENT_KEYS)


def _ref_location(
    sha: str,
    ext: str,
    prefix: str,
    *,
    blob_ref: str | None = None,
    private: bool = False,
    read_hint: bool = False,
) -> str:
    if blob_ref:
        return f"preserved verbatim as {blob_ref}; retrieve with `ctx get {blob_ref}`"
    if private:
        return (
            f"preserved verbatim in private rescue archive "
            f"(elided/{sha}.{ext}); retrieve by sha256:{short_id(sha)}"
        )
    tail = "; read that file for any detail" if read_hint else ""
    return f"preserved verbatim at {prefix}/elided/{sha}.{ext}{tail}"


def _format_note_clause(note: str | None) -> str:
    if not note:
        return ""
    if note.startswith("resolved_failed:"):
        rest = note[len("resolved_failed:"):]
        tool, _, basename = rest.partition(":")
        if tool and basename:
            return f"resolved failed {tool} to {basename}; "
        return f"resolved failed {rest}; "
    if note.startswith("superseded_edit:"):
        basename = note[len("superseded_edit:"):]
        return f"superseded by later edit to {basename}; "
    if note.startswith("superseded_read:"):
        basename = note[len("superseded_read:"):]
        return f"superseded by later read of {basename}; "
    return f"{note}; "


_STUB_CACHE_MAX = 4096
_STUB_CACHE: dict[tuple[Any, ...], str] = {}
_STUB_CACHE_LOCK = threading.Lock()


def stub_for(
    text: str,
    sha: str,
    prefix: str,
    *,
    blob_ref: str | None = None,
    private: bool = False,
    note: str | None = None,
) -> str:
    """The replacement content — pure function of the elided bytes (and frozen note)."""
    cache_key: tuple[Any, ...] | None = None
    if sha != _SIZING_SHA:
        cache_key = (sha, len(text), hash(text), prefix, blob_ref, private, note)
        with _STUB_CACHE_LOCK:
            cached = _STUB_CACHE.get(cache_key)
        if cached is not None:
            return cached

    nbytes = len(text.encode("utf-8"))
    result: str
    if note and note.startswith("superseded_edit:"):
        basename = note[len("superseded_edit:"):]
        loc = _ref_location(
            sha, "txt", prefix, blob_ref=blob_ref, private=private, read_hint=True
        )
        result = (
            f"[ctx rescue: tool_result elided ({nbytes} bytes, sha256:{short_id(sha)}) — "
            f"superseded by later edit to {basename}; pre-edit bytes {loc}]"
        )
    elif note and note.startswith("superseded_read:"):
        basename = note[len("superseded_read:"):]
        loc = _ref_location(
            sha, "txt", prefix, blob_ref=blob_ref, private=private, read_hint=True
        )
        result = (
            f"[ctx rescue: tool_result elided ({nbytes} bytes, sha256:{short_id(sha)}) — "
            f"superseded by later read of {basename}; prior bytes {loc}]"
        )
    elif note and note.startswith("resolved_failed:"):
        clause = _format_note_clause(note)
        loc = _ref_location(
            sha, "txt", prefix, blob_ref=blob_ref, private=private, read_hint=True
        )
        result = (
            f"[ctx rescue: tool_result elided ({nbytes} bytes, sha256:{short_id(sha)}) — "
            f"{clause}error bytes {loc}]"
        )
    else:
        head = head_line(text)
        head_part = f'first line: "{head}" — ' if head else ""
        if blob_ref:
            result = (
                f"[ctx rescue: tool_result elided ({nbytes} bytes, sha256:{short_id(sha)}) — "
                f"{head_part}full content preserved verbatim as {blob_ref}; "
                f"retrieve with `ctx get {blob_ref}`]"
            )
        elif private:
            result = (
                f"[ctx rescue: tool_result elided ({nbytes} bytes, sha256:{short_id(sha)}) — "
                f"{head_part}full content preserved verbatim in private rescue archive "
                f"(elided/{sha}.txt); retrieve by sha256:{short_id(sha)}]"
            )
        else:
            result = (
                f"[ctx rescue: tool_result elided ({nbytes} bytes, sha256:{short_id(sha)}) — "
                f"{head_part}full content preserved verbatim at "
                f"{prefix}/elided/{sha}.txt; read that file for any detail]"
            )

    if cache_key is not None:
        with _STUB_CACHE_LOCK:
            if len(_STUB_CACHE) >= _STUB_CACHE_MAX:
                _STUB_CACHE.clear()
            _STUB_CACHE[cache_key] = result
    return result


def _bound_preview_lines(lines: list[str], max_chars: int = DIFF_PREVIEW_MAX_CHARS) -> str:
    """Join lines with newlines strictly bounded to at most ``max_chars`` characters,
    with secrets (interior, edge, and multi-line PEM blocks) redacted first."""
    if not lines or max_chars <= 0:
        return ""
    # Mask multi-line PEM blocks in diff/patch hunks before per-line sanitization
    # so body lines between BEGIN and END PRIVATE KEY can never leak.
    masked_lines = list(lines)
    if any("PRIVATE KEY-----" in ln for ln in masked_lines):
        prefixes = [ln[:1] if ln[:1] in ("+", "-", " ") else "" for ln in masked_lines]
        stripped = [ln[len(p):] for ln, p in zip(masked_lines, prefixes)]
        ranges = private_key_line_ranges("\n".join(stripped), policy=_default_redaction())
        if ranges:
            masked_lines = [
                f"{p}{PRIVATE_KEY_LINE}" if in_line_ranges(idx, ranges) else ln
                for idx, (ln, p) in enumerate(zip(masked_lines, prefixes), 1)
            ]

    out: list[str] = []
    used = 0
    for idx, raw in enumerate(masked_lines):
        clean = _sanitize_excerpt(_CONTROL_RE.sub(" ", raw))
        sep = 1 if out else 0
        rem = max_chars - used - sep
        if rem <= 0:
            break
        more_after = idx < len(masked_lines) - 1
        if len(clean) <= rem:
            # Reserve 1 char for ellipsis if we're going to truncate remaining lines
            if more_after and len(clean) == rem:
                if rem > 1:
                    out.append(clip_redacting(clean, rem - 1) + "\u2026")
                break
            out.append(clean)
            used += sep + len(clean)
        else:
            if rem > 1:
                out.append(clip_redacting(clean, rem - 1) + "\u2026")
            elif not out:
                out.append("\u2026")
            break
    else:
        return "\n".join(out)

    result = "\n".join(out)
    if not result.endswith("\u2026"):
        if len(result) < max_chars:
            result += "\u2026"
        else:
            result = clip_redacting(result, max(0, max_chars - 1)) + "\u2026"
    return result[:max_chars]


def _unified_diff_summary(
    old_text: str,
    new_text: str,
    *,
    max_chars: int = DIFF_PREVIEW_MAX_CHARS,
) -> tuple[str, str]:
    """Deterministic compact unified-diff summary: ``('+N/-M lines', preview<=320)``."""
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    diff = list(difflib.unified_diff(old_lines, new_lines, lineterm="", n=0))
    added = sum(1 for ln in diff if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff if ln.startswith("-") and not ln.startswith("---"))
    counts = f"+{added}/-{removed} lines"
    if "PRIVATE KEY-----" in old_text or "PRIVATE KEY-----" in new_text:
        preview_diff = list(
            difflib.unified_diff(
                _safe_lines(old_text), _safe_lines(new_text), lineterm="", n=0
            )
        )
    else:
        preview_diff = diff
    body = [ln for ln in preview_diff if not ln.startswith("---") and not ln.startswith("+++")]
    if not body:
        return counts, ""
    return counts, _bound_preview_lines(body, max_chars=max_chars)


def _patch_diff_summary(
    patch_text: str,
    *,
    max_chars: int = DIFF_PREVIEW_MAX_CHARS,
) -> tuple[str, str]:
    lines = patch_text.splitlines()
    added = sum(1 for ln in lines if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in lines if ln.startswith("-") and not ln.startswith("---"))
    counts = f"+{added}/-{removed} lines"
    interesting = [
        ln
        for ln in lines
        if ln.startswith(("*** ", "@@ ", "+", "-"))
        and not ln.startswith(("+++ ", "--- "))
    ]
    preview = _bound_preview_lines(interesting or lines, max_chars=max_chars)
    return counts, preview


def _compact_pair_fields(
    target: dict[str, Any],
    old_key: str,
    new_key: str,
    *,
    tool_label: str,
    sha: str,
    ref_str: str,
    note_part: str,
    force_stub: bool = False,
) -> bool:
    old_val = target.get(old_key)
    new_val = target.get(new_key)
    if not isinstance(old_val, str) or not isinstance(new_val, str):
        return False
    if _is_rescue_stub(old_val) or _is_rescue_stub(new_val):
        return False
    if not old_val and not new_val:
        return False

    counts, preview = _unified_diff_summary(old_val, new_val)
    old_lines = len(old_val.splitlines())
    old_bytes = len(old_val.encode("utf-8"))
    new_lines = len(new_val.splitlines())
    new_bytes = len(new_val.encode("utf-8"))

    if new_val:
        header = (
            f"[ctx rescue: {tool_label} diff ({counts}, {new_lines} lines, {new_bytes} bytes, "
            f"sha256:{short_id(sha)}) — {note_part}{ref_str}]"
        )
        target[new_key] = f"{header}\n{preview}" if preview else header
        if old_val:
            if force_stub or old_bytes > _OLD_STRING_INLINE_KEEP:
                target[old_key] = (
                    f"[ctx rescue: {tool_label} {old_key} elided ({old_lines} lines, "
                    f"{old_bytes} bytes, sha256:{short_id(sha)}) — {note_part}{ref_str}]"
                )
            else:
                target[old_key] = _sanitize_excerpt(old_val)
        return True

    # Pure deletion (old_val non-empty, new_val == "")
    header = (
        f"[ctx rescue: {tool_label} diff ({counts}, {old_lines} lines, {old_bytes} bytes, "
        f"sha256:{short_id(sha)}) — {note_part}{ref_str}]"
    )
    target[old_key] = f"{header}\n{preview}" if preview else header
    return True


def _compact_write_field(
    target: dict[str, Any],
    field: str,
    *,
    tool_label: str,
    sha: str,
    ref_str: str,
    note_part: str,
) -> bool:
    val = target.get(field)
    if not isinstance(val, str) or not val or _is_rescue_stub(val):
        return False
    n_lines = len(val.splitlines())
    n_bytes = len(val.encode("utf-8"))
    first, last = _first_and_last_lines(val)
    if first and last and last != first:
        hint_part = f'head: "{first}"; tail: "{last}" — '
    elif first:
        hint_part = f'first line: "{first}" — '
    else:
        hint_part = ""
    target[field] = (
        f"[ctx rescue: {tool_label} {field} elided ({n_lines} lines, {n_bytes} bytes, "
        f"sha256:{short_id(sha)}) — {note_part}{hint_part}full content {ref_str}]"
    )
    return True


def _compact_patch_field(
    target: dict[str, Any],
    field: str,
    *,
    tool_label: str,
    sha: str,
    ref_str: str,
    note_part: str,
) -> bool:
    val = target.get(field)
    if not isinstance(val, str) or not val or _is_rescue_stub(val):
        return False
    n_lines = len(val.splitlines())
    n_bytes = len(val.encode("utf-8"))
    counts, preview = _patch_diff_summary(val)
    header = (
        f"[ctx rescue: {tool_label} patch elided ({counts}, {n_lines} lines, {n_bytes} bytes, "
        f"sha256:{short_id(sha)}) — {note_part}{ref_str}]"
    )
    target[field] = f"{header}\n{preview}" if preview else header
    return True


def _compact_edit_input(
    tool_name: str,
    orig_input: dict[str, Any],
    sha: str,
    prefix: str,
    *,
    blob_ref: str | None = None,
    private: bool = False,
    note: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """Return ``(compacted_input, changed)`` preserving schema-valid field types.

    Never mutates ``orig_input`` and never adds or removes keys.
    """
    new_inp = dict(orig_input)
    canon = _canonical_tool_name(tool_name)
    ref_str = _ref_location(sha, "json", prefix, blob_ref=blob_ref, private=private)
    note_part = _format_note_clause(note)
    force_stub = bool(note and note.startswith("resolved_failed:"))

    # 1. Multi-edit list shapes (MultiEdit, multi_replace_file_content)
    for list_key in _MULTI_LIST_KEYS:
        entries = new_inp.get(list_key)
        if isinstance(entries, list):
            new_entries: list[Any] = []
            any_changed = False
            for idx, entry in enumerate(entries):
                if not isinstance(entry, dict):
                    new_entries.append(entry)
                    continue
                entry_copy = dict(entry)
                for old_k, new_k in _PAIR_KEYS:
                    if old_k in entry_copy and new_k in entry_copy:
                        ov = entry_copy.get(old_k)
                        nv = entry_copy.get(new_k)
                        if isinstance(ov, str) and isinstance(nv, str):
                            entry_bytes = len(ov.encode("utf-8")) + len(nv.encode("utf-8"))
                            if force_stub or entry_bytes >= _MULTI_ENTRY_MIN_BYTES:
                                if _compact_pair_fields(
                                    entry_copy,
                                    old_k,
                                    new_k,
                                    tool_label=f"{tool_name}[{idx}]",
                                    sha=sha,
                                    ref_str=ref_str,
                                    note_part=note_part,
                                    force_stub=force_stub,
                                ):
                                    any_changed = True
                        break
                new_entries.append(entry_copy)
            if any_changed:
                new_inp[list_key] = new_entries
            return new_inp, any_changed

    # 2. ctx_edit plan: request.edits[*].replacement
    req = new_inp.get("request")
    if isinstance(req, dict) and isinstance(req.get("edits"), list):
        req_copy = dict(req)
        new_req_edits: list[Any] = []
        any_changed = False
        for idx, entry in enumerate(req["edits"]):
            if not isinstance(entry, dict):
                new_req_edits.append(entry)
                continue
            entry_copy = dict(entry)
            rep = entry_copy.get("replacement")
            if isinstance(rep, str) and (
                force_stub or len(rep.encode("utf-8")) >= _MULTI_ENTRY_MIN_BYTES
            ):
                if _compact_write_field(
                    entry_copy,
                    "replacement",
                    tool_label=f"{tool_name}[{idx}]",
                    sha=sha,
                    ref_str=ref_str,
                    note_part=note_part,
                ):
                    any_changed = True
            new_req_edits.append(entry_copy)
        if any_changed:
            req_copy["edits"] = new_req_edits
            new_inp["request"] = req_copy
        return new_inp, any_changed

    # 3. Single search-replace pair (Edit, replace_file_content, str_replace_editor str_replace)
    for old_k, new_k in _PAIR_KEYS:
        if old_k in new_inp and new_k in new_inp:
            changed = _compact_pair_fields(
                new_inp,
                old_k,
                new_k,
                tool_label=tool_name,
                sha=sha,
                ref_str=ref_str,
                note_part=note_part,
                force_stub=force_stub,
            )
            return new_inp, changed

    # 4. Patch tools (apply_patch, apply_diff, patch_file)
    if canon in _PATCH_TOOLS:
        for key in _PATCH_KEYS:
            if isinstance(new_inp.get(key), str):
                changed = _compact_patch_field(
                    new_inp,
                    key,
                    tool_label=tool_name,
                    sha=sha,
                    ref_str=ref_str,
                    note_part=note_part,
                )
                return new_inp, changed

    # 5. Whole-file / single-field writes (Write, write_to_file, NotebookEdit, ctx_edit replace, etc.)
    for key in _CONTENT_KEYS:
        if isinstance(new_inp.get(key), str):
            changed = _compact_write_field(
                new_inp,
                key,
                tool_label=tool_name,
                sha=sha,
                ref_str=ref_str,
                note_part=note_part,
            )
            return new_inp, changed

    return new_inp, False


# --------------------------------------------------------------- epoch planner
@dataclass(frozen=True)
class EpochPlan:
    """Deterministic frozen elision plan for one rescue epoch."""

    elide_tool_results: tuple[int, ...]
    elide_tool_uses: tuple[int, ...]
    result_notes: dict[int, str]
    tool_use_notes: dict[int, str]
    # The id of every tool_result (its tool_use_id) and tool_use block, indexed
    # by ordinal, so a caller can freeze blocks by id instead of by position.
    tool_result_ids: tuple[str, ...] = ()
    tool_use_ids: tuple[str, ...] = ()
    # For a block elided because a later tool call made it dead (a superseded
    # Read or edit, a resolved failed edit): the id of the first such later call,
    # by ordinal. Once a conversation is rewound to before that call, the block
    # is live again; see apply_elision's evidence maps.
    result_evidence: dict[int, str] = field(default_factory=dict)
    tool_use_evidence: dict[int, str] = field(default_factory=dict)


def _first_after(calls: list[tuple[int, str]], seq: int) -> tuple[int, str] | None:
    """The first ``(seq, id)`` in ``calls`` (ascending seq) later than ``seq``."""
    i = bisect.bisect_left(calls, (seq + 1, ""))  # seqs are ints: the first later one
    return calls[i] if i < len(calls) else None


def _evidence_for(calls: dict[str, list[tuple[int, str]]], paths: list[str], seq: int) -> str:
    """The id of the latest of the first later calls on each of ``paths``:
    the one call whose presence proves every path was acted on after ``seq``
    (a rewind drops a suffix, so the earlier ones are then present too)."""
    firsts = [_first_after(calls.get(p, []), seq) for p in paths]
    if not firsts or any(f is None for f in firsts):
        return ""
    return max(firsts)[1]  # type: ignore[type-var]


@dataclass
class _ToolUseRec:
    tu_ordinal: int
    seq: int
    tool_id: str
    name: str
    kind: str
    is_mutating_edit: bool
    is_partial_read: bool
    paths: list[str]
    payload_bytes: int
    any_payload_bytes: int
    already_compacted: bool
    paired_tr: _ToolResultRec | None = None


@dataclass
class _ToolResultRec:
    tr_ordinal: int
    seq: int
    tool_use_id: str
    size_bytes: int
    is_error: bool
    already_compacted: bool


def plan_epoch_details(
    messages: list[dict],
    *,
    keep_recent: int = DEFAULT_KEEP_RECENT,
    min_block_bytes: int = DEFAULT_MIN_BLOCK_BYTES,
    superseded_min_bytes: int = DEFAULT_SUPERSEDED_MIN_BYTES,
) -> EpochPlan:
    """Deterministic epoch plan covering:

    1. Old large ``tool_result`` blocks (existing Tier-1 rule).
    2. Superseded pre-edit / pre-full-read ``Read``/``view_file`` ``tool_result``
       blocks (lower threshold ``superseded_min_bytes`` = 512).
    3. Bulky old or superseded edit ``tool_use`` input payloads.
    4. Resolved failed edit pairs (failed edit ``tool_use`` + ``is_error=True``
       ``tool_result`` preceding a later successful edit to the same file).

    Pure function of ``messages`` and thresholds.
    """
    tool_uses: list[_ToolUseRec] = []
    tool_results: list[_ToolResultRec] = []
    tu_by_id: dict[str, _ToolUseRec] = {}

    seq = 0
    tu_ordinal = 0
    tr_ordinal = 0
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "tool_use":
                tid = str(block.get("id") or "")
                name = str(block.get("name") or "")
                inp = block.get("input")
                kind, is_mutating, is_partial = _classify_tool(name, inp)
                paths = _extract_paths(name, inp) if kind in ("read", "edit") else []
                payload_bytes = _edit_payload_bytes(name, inp) if kind == "edit" else 0
                any_payload_bytes = (
                    _edit_payload_bytes(name, inp, include_small_multi=True)
                    if kind == "edit"
                    else 0
                )
                already = _is_tool_use_already_compacted(name, inp) if kind == "edit" else False
                rec = _ToolUseRec(
                    tu_ordinal=tu_ordinal,
                    seq=seq,
                    tool_id=tid,
                    name=name,
                    kind=kind,
                    is_mutating_edit=is_mutating,
                    is_partial_read=is_partial,
                    paths=paths,
                    payload_bytes=payload_bytes,
                    any_payload_bytes=any_payload_bytes,
                    already_compacted=already,
                )
                tool_uses.append(rec)
                if tid:
                    tu_by_id[tid] = rec
                tu_ordinal += 1
                seq += 1
            elif btype == "tool_result":
                tuid = str(block.get("tool_use_id") or "")
                text = _content_text(block.get("content", ""))
                tr_rec = _ToolResultRec(
                    tr_ordinal=tr_ordinal,
                    seq=seq,
                    tool_use_id=tuid,
                    size_bytes=len(text.encode("utf-8")),
                    is_error=block.get("is_error") is True,
                    already_compacted=_is_rescue_stub(text),
                )
                tool_results.append(tr_rec)
                if tuid and tuid in tu_by_id and tu_by_id[tuid].paired_tr is None:
                    tu_by_id[tuid].paired_tr = tr_rec
                tr_ordinal += 1
                seq += 1

    # Latest confirmed successful mutating edit / full read per normalized path
    latest_success_edit_seq: dict[str, int] = {}
    latest_success_full_read_seq: dict[str, int] = {}
    # Every such call per path, (seq, id) in transcript order: the evidence ids.
    success_edits: dict[str, list[tuple[int, str]]] = {}
    success_full_reads: dict[str, list[tuple[int, str]]] = {}
    for tu in tool_uses:
        if tu.paired_tr is None or tu.paired_tr.is_error:
            continue
        if tu.kind == "edit" and tu.is_mutating_edit:
            for p in tu.paths:
                if tu.seq > latest_success_edit_seq.get(p, -1):
                    latest_success_edit_seq[p] = tu.seq
                success_edits.setdefault(p, []).append((tu.seq, tu.tool_id))
        elif tu.kind == "read" and not tu.is_partial_read:
            for p in tu.paths:
                if tu.seq > latest_success_full_read_seq.get(p, -1):
                    latest_success_full_read_seq[p] = tu.seq
                success_full_reads.setdefault(p, []).append((tu.seq, tu.tool_id))

    effective_superseded_min = min(superseded_min_bytes, min_block_bytes)
    tr_cutoff = max(0, len(tool_results) - keep_recent)
    tu_cutoff = max(0, len(tool_uses) - keep_recent)

    elide_tr: list[int] = []
    result_notes: dict[int, str] = {}
    result_evidence: dict[int, str] = {}
    for tr in tool_results:
        if tr.already_compacted:
            continue
        tu = tu_by_id.get(tr.tool_use_id)

        # 1. Resolved failed edit tool_result
        if (
            tu is not None
            and tu.kind == "edit"
            and tr.is_error
            and tu.paths
            and all(latest_success_edit_seq.get(p, -1) > tu.seq for p in tu.paths)
        ):
            elide_tr.append(tr.tr_ordinal)
            result_notes[tr.tr_ordinal] = (
                f"resolved_failed:{tu.name}:{_safe_basename(tu.paths[0])}"
            )
            result_evidence[tr.tr_ordinal] = _evidence_for(success_edits, tu.paths, tu.seq)
            continue

        # 2. Superseded pre-edit or pre-full-read Read tool_result
        if (
            tu is not None
            and tu.kind == "read"
            and not tr.is_error
            and tu.paths
            and tr.size_bytes >= effective_superseded_min
        ):
            edited_path = next(
                (p for p in tu.paths if latest_success_edit_seq.get(p, -1) > tu.seq),
                None,
            )
            if edited_path is not None:
                elide_tr.append(tr.tr_ordinal)
                result_notes[tr.tr_ordinal] = f"superseded_edit:{_safe_basename(edited_path)}"
                result_evidence[tr.tr_ordinal] = _evidence_for(success_edits, [edited_path], tu.seq)
                continue
            reread_path = next(
                (p for p in tu.paths if latest_success_full_read_seq.get(p, -1) > tu.seq),
                None,
            )
            if reread_path is not None:
                elide_tr.append(tr.tr_ordinal)
                result_notes[tr.tr_ordinal] = f"superseded_read:{_safe_basename(reread_path)}"
                result_evidence[tr.tr_ordinal] = _evidence_for(
                    success_full_reads, [reread_path], tu.seq
                )
                continue

        # 3. Standard old large tool_result
        if tr.tr_ordinal < tr_cutoff and tr.size_bytes >= min_block_bytes:
            elide_tr.append(tr.tr_ordinal)

    elide_tu: list[int] = []
    tool_use_notes: dict[int, str] = {}
    tool_use_evidence: dict[int, str] = {}
    for tu in tool_uses:
        if tu.kind != "edit" or tu.already_compacted or tu.any_payload_bytes <= 0:
            continue

        # 1. Resolved failed edit tool_use
        if (
            tu.paired_tr is not None
            and tu.paired_tr.is_error
            and tu.paths
            and all(latest_success_edit_seq.get(p, -1) > tu.seq for p in tu.paths)
        ):
            elide_tu.append(tu.tu_ordinal)
            tool_use_notes[tu.tu_ordinal] = (
                f"resolved_failed:{tu.name}:{_safe_basename(tu.paths[0])}"
            )
            tool_use_evidence[tu.tu_ordinal] = _evidence_for(success_edits, tu.paths, tu.seq)
            continue

        if tu.payload_bytes <= 0:
            continue

        # 2. Superseded bulky edit tool_use (followed by later successful edit to same file(s))
        if (
            (tu.paired_tr is None or not tu.paired_tr.is_error)
            and tu.paths
            and all(latest_success_edit_seq.get(p, -1) > tu.seq for p in tu.paths)
            and tu.payload_bytes >= effective_superseded_min
        ):
            elide_tu.append(tu.tu_ordinal)
            tool_use_evidence[tu.tu_ordinal] = _evidence_for(success_edits, tu.paths, tu.seq)
            continue

        # 3. Old bulky edit tool_use outside keep_recent
        if tu.tu_ordinal < tu_cutoff and tu.payload_bytes >= min_block_bytes:
            elide_tu.append(tu.tu_ordinal)

    return EpochPlan(
        elide_tool_results=tuple(elide_tr),
        elide_tool_uses=tuple(elide_tu),
        result_notes=result_notes,
        tool_use_notes=tool_use_notes,
        tool_result_ids=tuple(tr.tool_use_id for tr in tool_results),
        tool_use_ids=tuple(tu.tool_id for tu in tool_uses),
        result_evidence={o: e for o, e in result_evidence.items() if e},
        tool_use_evidence={o: e for o, e in tool_use_evidence.items() if e},
    )


def plan_epoch(
    messages: list[dict],
    *,
    keep_recent: int,
    min_block_bytes: int,
    superseded_min_bytes: int = DEFAULT_SUPERSEDED_MIN_BYTES,
) -> list[int]:
    """Deterministic elision set for an epoch: ordinals (counting tool_result
    blocks from the start of the transcript) that are old and large,
    superseded pre-edit/pre-read Reads, or resolved failed edit results. Pure."""
    plan = plan_epoch_details(
        messages,
        keep_recent=keep_recent,
        min_block_bytes=min_block_bytes,
        superseded_min_bytes=superseded_min_bytes,
    )
    return list(plan.elide_tool_results)


def _bump(stats: dict[str, int] | None, key: str) -> None:
    if stats is not None:
        stats[key] = stats.get(key, 0) + 1


# Blobs this process has verified (hashed) or written, keyed by path: the file
# identity (device, inode, size, mtime, ctime) seen then, the sha, and the
# wall-clock time the entry was made. A later check that finds the same
# identity skips the re-read and SHA-256, so the steady per-request cost is one
# stat per elided block, as before 1.3.0, instead of a read and a hash.
#
# An identity only proves "unchanged" once the file's timestamps are older than
# the entry by more than the filesystem's timestamp granularity: a same-size
# rewrite inside one timestamp tick keeps every field. So an entry is trusted
# only when its mtime and ctime are older than the entry by a margin (git's
# racy-clean rule): 2 s when a timestamp falls on a whole second (1 s and 2 s
# filesystems), else 50 ms (a kernel tick, Windows' 15.6 ms timer, exFAT's
# 10 ms). A blob checked again inside that margin, as just after an epoch, is
# hashed again, as 1.3.0 always did. A new process starts empty, so a blob is
# always hashed once after a restart or crash.
#
# An entry is made only after an elided/ fsync that followed the rename (or
# that covers a blob found intact by hashing), so finding one also proves the
# directory entry is durable.
_BlobIdentity = tuple[int, int, int, int, int]
_VERIFIED_BLOBS: dict[str, tuple[_BlobIdentity, str, int]] = {}
_VERIFIED_BLOBS_MAX = 65_536
_SETTLE_COARSE_NS = 2_000_000_000
_SETTLE_FINE_NS = 50_000_000


def _blob_identity(st: os.stat_result) -> _BlobIdentity:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _settled(identity: _BlobIdentity, recorded_ns: int) -> bool:
    mtime, ctime = identity[3], identity[4]
    coarse = mtime % 1_000_000_000 == 0 or ctime % 1_000_000_000 == 0
    margin = _SETTLE_COARSE_NS if coarse else _SETTLE_FINE_NS
    return max(mtime, ctime) + margin < recorded_ns


def _remember_blob(path: Path, entry: tuple[_BlobIdentity, str, int]) -> None:
    if len(_VERIFIED_BLOBS) >= _VERIFIED_BLOBS_MAX:
        _VERIFIED_BLOBS.clear()  # bounded: forgetting only costs a re-hash
    _VERIFIED_BLOBS[str(path)] = entry


@dataclass(frozen=True)
class _BlobCheck:
    """What :func:`_check_blob` found at a path that holds the right bytes.
    ``entry`` is the memo entry to store (None after a trusted memo hit);
    ``durable`` says an earlier elided/ fsync already covers this file."""

    entry: tuple[_BlobIdentity, str, int] | None
    durable: bool


def _check_blob(path: Path, sha: str, raw_bytes: bytes) -> _BlobCheck | None:
    """None when ``path`` does not hold exactly ``raw_bytes`` (missing,
    truncated, corrupt, or changing while read), so it must be written. The
    size check short-circuits the common truncated-blob case; only a size match
    is hashed, and a settled memo entry skips even that."""
    try:
        now = time.time_ns()
        st = os.stat(path)
        if not _stat.S_ISREG(st.st_mode) or st.st_size != len(raw_bytes):
            return None
        identity = _blob_identity(st)
        known = _VERIFIED_BLOBS.get(str(path))
        same = known is not None and known[0] == identity and known[1] == sha
        if same and _settled(identity, known[2]):
            return _BlobCheck(None, True)
        with open(path, "rb") as fh:
            # Memoize only the identity of the file actually hashed.
            if _blob_identity(os.fstat(fh.fileno())) != identity:
                return None
            ok = hashlib.sha256(fh.read()).hexdigest() == sha
    except OSError:
        return None
    return _BlobCheck((identity, sha, now), same) if ok else None


_LOOSE_DIRS_REPORTED: set[str] = set()


def _tighten_elided_dir(elided_dir: Path, stats: dict[str, int] | None) -> None:
    """Keep a pre-existing ``elided/`` owner-only. A directory made by an older
    version is 0755; a 0700 directory already protects every blob inside it.
    A failed chmod (not the owner, read-only fs) is never fatal and never
    silent: it is counted in ``stats['elided_dir_loose']`` (RescueState turns
    that into a named degradation) and reported once per directory on stderr."""
    if os.name != "posix":
        return
    try:
        mode = elided_dir.stat().st_mode & 0o777
    except OSError:
        return  # absent yet: mkdir below creates it 0700
    if not mode & 0o077:
        return
    try:
        os.chmod(elided_dir, 0o700)
    except OSError as exc:
        _bump(stats, "elided_dir_loose")
        key = str(elided_dir)
        if key not in _LOOSE_DIRS_REPORTED:
            _LOOSE_DIRS_REPORTED.add(key)
            print(
                f"ctx rescue: elided_dir_permissions ({elided_dir} is {mode:04o} and could not be "
                f"tightened to 0700: {exc})",
                file=sys.stderr,
            )


def _fsync_dir(directory: Path) -> None:
    """Best-effort fsync of a directory so a just-renamed entry survives power
    loss. POSIX only; failures are ignored (the data fsync already happened)."""
    _fsync_dir_shared(directory)


_BLOB_TMP_RE = re.compile(r"\.[0-9a-f]{64}\.\d+\.\d+(?:\.\d+)?\.tmp")


def _sweep_stale_blob_tmps(elided_dir: Path) -> int:
    """Delete hidden ``.<sha>.<pid>.<tid>[.<n>].tmp`` files a hard-killed writer left in
    ``elided_dir`` (each is a full-size copy of an elided payload). Only call
    while holding the single-writer lock: no live writer owns such a file then.
    Returns the number removed; a missing directory or an unremovable file is
    skipped, the file simply stays for the next start."""
    removed = 0
    try:
        names = sorted(p for p in os.listdir(elided_dir) if _BLOB_TMP_RE.fullmatch(p))
    except OSError:
        return 0
    for name in names:
        try:
            (elided_dir / name).unlink()
            removed += 1
        except OSError:
            pass
    return removed


def _write_blob_atomic(elided_dir: Path, path: Path, sha: str, raw_bytes: bytes) -> None:
    """Write one blob durably: temp file, data fsync, rename, directory fsync."""
    batch = _BlobBatch()
    batch.add(elided_dir, path, sha, raw_bytes)
    batch.flush()


# Blobs written at once: each worker writes, fsyncs and closes one temp file at
# a time, so a flush holds at most this many descriptors open, and up to this
# many fsyncs overlap (a journaling filesystem then commits them together).
_BLOB_WRITE_WORKERS = 8


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        view = view[n:]


@dataclass(frozen=True)
class _StagedBlob:
    tmp: Path
    path: Path
    sha: str
    dev: int
    ino: int


def _stage_blob(elided_dir: Path, path: Path, sha: str, raw_bytes: bytes, tag: str) -> _StagedBlob:
    """Write ``raw_bytes`` to a new temp file in ``elided_dir`` and fsync it:
    the stub must never outlive a blob the disk lost. Owner-only regardless of
    umask: elided bytes are verbatim transcript content and may carry secrets.
    On any error the temp file is removed and the error re-raised."""
    tmp = elided_dir / f".{sha}.{tag}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(tmp, flags, 0o600)
    except FileExistsError:
        # Our own pid+thread name, left by a crashed earlier run; nobody else can hold it.
        tmp.unlink()
        fd = os.open(tmp, flags, 0o600)
    try:
        try:
            _write_all(fd, raw_bytes)
            os.fsync(fd)
            st = os.fstat(fd)
        finally:
            os.close(fd)  # exactly once, even when it fails: the fd is gone either way
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return _StagedBlob(tmp, path, sha, st.st_dev, st.st_ino)


def _stage_each(
    items: list[tuple[Path, Path, str, bytes]],
) -> tuple[list[_StagedBlob | None], dict[int, OSError]]:
    """Stage every blob, concurrently when there are several: each staged, or
    None, with its error by index, when it could not be (an OSError). Any
    other error removes every temp file this call made and is raised. Temp
    names carry the flushing thread and the blob's index, so concurrent
    flushes and a sha queued twice (a .txt result and a .json edit input
    with the same bytes) never share one."""
    base = f"{os.getpid()}.{threading.get_ident()}"
    staged: list[_StagedBlob | None] = [None] * len(items)
    started = [False] * len(items)
    errors: dict[int, BaseException] = {}

    def stage(i: int) -> None:
        started[i] = True
        elided_dir, path, sha, raw = items[i]
        try:
            staged[i] = _stage_blob(elided_dir, path, sha, raw, f"{base}.{i}")
        except BaseException as exc:
            errors[i] = exc

    try:
        if len(items) > 1:
            try:
                from concurrent.futures import ThreadPoolExecutor

                with ThreadPoolExecutor(max_workers=min(_BLOB_WRITE_WORKERS, len(items))) as pool:
                    for i in range(len(items)):
                        pool.submit(stage, i)
            except RuntimeError:
                pass  # no worker could start (thread limit, interpreter exit): finish here
        for i in range(len(items)):
            if not started[i]:
                stage(i)
        fatal = [errors[i] for i in sorted(errors) if not isinstance(errors[i], OSError)]
        if fatal:
            raise fatal[0]
    except BaseException:
        for blob in staged:
            if blob is not None:
                try:
                    blob.tmp.unlink()
                except OSError:
                    pass
        raise
    return staged, {i: exc for i, exc in errors.items() if isinstance(exc, OSError)}


def _stage_blobs(items: list[tuple[Path, Path, str, bytes]]) -> list[_StagedBlob]:
    """Stage every blob (see :func:`_stage_each`). Returns them all staged, or
    removes every temp file this call made and raises the first error."""
    staged, errors = _stage_each(items)
    if errors:
        for blob in staged:
            if blob is not None:
                try:
                    blob.tmp.unlink()
                except OSError:
                    pass
        raise errors[min(errors)]
    return [blob for blob in staged if blob is not None]


class _BlobBatch:
    """Blobs one :func:`apply_elision` call must archive, made durable together
    before any stub is sent: each blob's data is fsynced before its rename,
    every rename happens after all data fsyncs, and each elided/ directory is
    then fsynced once (best-effort, as :func:`_fsync_dir` says). A blob found
    intact by hashing that no earlier fsync is known to cover gets the same
    directory fsync, so a stub never goes out for a rename another request has
    not yet made durable."""

    def __init__(self) -> None:
        self._pending: dict[Path, tuple[Path, str, bytes]] = {}
        self._verified: dict[Path, tuple[Path, tuple[_BlobIdentity, str, int]]] = {}

    def add(self, elided_dir: Path, path: Path, sha: str, raw_bytes: bytes) -> None:
        self._pending.setdefault(path, (elided_dir, sha, raw_bytes))

    def add_verified(self, elided_dir: Path, path: Path, entry: tuple[_BlobIdentity, str, int]) -> None:
        self._verified[path] = (elided_dir, entry)

    def flush(self, *, each: bool = False) -> dict[Path, OSError]:
        """Make every queued blob durable. On any error, removes this batch's
        temp files, fsyncs the directory over any renames already made, and
        re-raises (the caller fails closed). With ``each``, a blob that could
        not be made durable (an OSError: no space, say) is left out instead,
        unless another request put the same bytes there meanwhile (a blob is
        named by its content), and every other one still is: returns those
        left out, by path, with their errors (any other error is raised as
        without ``each``)."""
        failed: dict[Path, OSError] = {}
        if not self._pending and not self._verified:
            return failed
        items = [(edir, path, sha, raw) for path, (edir, sha, raw) in self._pending.items()]
        dirs = {edir for edir, _, _, _ in items} | {edir for edir, _ in self._verified.values()}
        started = time.time_ns()
        for edir in sorted({edir for edir, _, _, _ in items}):
            try:
                edir.mkdir(parents=True, exist_ok=True, mode=0o700)
            except OSError as exc:
                if not each:
                    raise
                failed.update((path, exc) for d, path, _, _ in items if d == edir)
        if each:
            items = [item for item in items if item[1] not in failed]
            parts, errors = _stage_each(items)
            failed.update((items[i][1], exc) for i, exc in errors.items())
            staged = [blob for blob in parts if blob is not None]
        else:
            staged = _stage_blobs(items)
        renamed: list[_StagedBlob] = []
        done = 0
        try:
            for blob in staged:
                try:
                    os.replace(blob.tmp, blob.path)
                except OSError as exc:
                    if not each:
                        raise
                    failed[blob.path] = exc
                    try:
                        blob.tmp.unlink()
                    except OSError:
                        pass
                else:
                    renamed.append(blob)
                done += 1
        except BaseException:
            for blob in staged[done:]:
                try:
                    blob.tmp.unlink()
                except OSError:
                    pass
            for edir in sorted({blob.path.parent for blob in renamed}):
                _fsync_dir(edir)
            raise
        for path in [p for p in failed if p in self._pending]:
            # Another request of the same transcript may have written it: its
            # stub went out with that request, so it goes with this one.
            _, sha, raw = self._pending[path]
            if _check_blob(path, sha, raw) is not None:
                del failed[path]  # its directory is fsynced below
        # The renames must survive power loss too, or an already-sent stub could
        # point at a directory entry the disk never persisted.
        for edir in sorted(dirs):
            _fsync_dir(edir)
        for blob in renamed:
            try:
                st = os.stat(blob.path)
            except OSError:
                continue
            if (st.st_dev, st.st_ino) == (blob.dev, blob.ino):
                # Settles only on a later check (see _settled): a written blob
                # is hashed once more before the memo vouches for its bytes.
                _remember_blob(blob.path, (_blob_identity(st), blob.sha, started))
        for path, (_, entry) in self._verified.items():
            _remember_blob(path, entry)
        self._pending.clear()
        self._verified.clear()
        return failed


def _persist_elided_bytes(
    elided_dir: Path,
    sha: str,
    ext: str,
    raw_bytes: bytes,
    *,
    store: Any = None,
    stats: dict[str, int] | None = None,
    batch: _BlobBatch | None = None,
) -> str | None:
    """Persist raw bytes atomically to ``<elided_dir>/<sha>.<ext>`` and optional
    CAS ``store`` BEFORE any stub replaces them. Returns ``blob:<short_id>`` or None.

    With ``batch``, a blob that needs writing (or a directory fsync) is queued
    instead, and the caller must :meth:`_BlobBatch.flush` it before sending any
    stub (:func:`apply_elision` does).

    A pre-existing blob is verified against ``sha`` and rewritten when truncated
    or corrupt, so the stub's file-backed address always resolves to the right
    bytes. File errors propagate (batched, from the flush: see :func:`apply_elision`).
    A failing ``store`` is not fatal because the file copy is still lossless,
    but it is counted in ``stats['store_errors']`` instead of vanishing."""
    path = elided_dir / f"{sha}.{ext}"
    if batch is None:  # apply_elision tightens once per call, not once per blob
        _tighten_elided_dir(elided_dir, stats)
    found = _check_blob(path, sha, raw_bytes)  # persist BEFORE replacing
    if found is None:
        if batch is None:
            _write_blob_atomic(elided_dir, path, sha, raw_bytes)
        else:
            batch.add(elided_dir, path, sha, raw_bytes)
    elif found.entry is not None:
        if found.durable:
            _remember_blob(path, found.entry)
        elif batch is None:
            _fsync_dir(elided_dir)
            _remember_blob(path, found.entry)
        else:
            batch.add_verified(elided_dir, path, found.entry)
    if store is not None:
        try:
            blob_id = store.put_blob(raw_bytes)
            return f"blob:{short_id(blob_id)}"
        except Exception:
            _bump(stats, "store_errors")
            return None
    return None


#: Later entries one frozen id may gain. An entry is added only on a branch
#: where none of the id's entries holds (a conversation rewound past the call
#: that made the block dead, which then gives it a new reason to go); past this
#: many, the block stays verbatim on such a branch.
MAX_FROZEN_ALTERNATES = 4


def _tool_use_ids_in(messages: list[dict]) -> set[str]:
    """The ids of every tool_use block in ``messages``."""
    out: set[str] = set()
    for msg in messages:
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    out.add(str(block.get("id") or ""))
    return out


def _entry_for(
    tid: str,
    notes: dict[str, str],
    proofs: dict[str, str],
    alternates: dict[str, Any],
    present: set[str],
) -> tuple[bool, str | None]:
    """Whether frozen id ``tid`` is elided in a transcript holding the tool_use
    ids ``present``, and under which note: its first entry (``notes`` /
    ``proofs``) if that entry's evidence call is present, else the first later
    entry (``alternates``: ``(note, evidence)`` pairs, oldest first) whose is.
    An entry without evidence always holds."""
    i = _entry_index(tid, proofs, alternates, present)
    if i is None:
        return False, None
    return True, notes.get(tid) if i == 0 else alternates[tid][i - 1][0]


def _entry_index(tid: str, proofs: dict[str, str], alternates: dict[str, Any], present: set[str]) -> int | None:
    """Which of frozen id ``tid``'s entries holds first in a transcript
    holding the tool_use ids ``present`` (see :func:`_entry_for`): 0 for its
    first, k for its k-th later one, None for none."""
    proof = proofs.get(tid)
    if not proof or proof in present:
        return 0
    for i, (_, evidence) in enumerate(alternates.get(tid, ()), 1):
        if not evidence or evidence in present:
            return i
    return None


def _gone_ids(
    frozen: Any, proofs: dict[str, str], alternates: dict[str, Any], present: set[str]
) -> set[str]:
    """The ids in ``frozen`` none of whose entries holds in a transcript
    holding the tool_use ids ``present`` (see :func:`_entry_for`): sent
    verbatim there, so free to be planned again."""
    return {
        tid for tid, proof in proofs.items()
        if proof and proof not in present and tid in frozen
        and not _entry_for(tid, {}, proofs, alternates, present)[0]
    }


def apply_elision(
    messages: list[dict],
    elide: set[int],
    state_dir: Path,
    *,
    store: Any = None,
    elide_tool_use: set[int] | None = None,
    result_notes: dict[int, str] | None = None,
    tool_use_notes: dict[int, str] | None = None,
    stats: dict[str, int] | None = None,
    elide_ids: set[str] | None = None,
    elide_tool_use_ids: set[str] | None = None,
    result_notes_by_id: dict[str, str] | None = None,
    tool_use_notes_by_id: dict[str, str] | None = None,
    result_evidence_by_id: dict[str, str] | None = None,
    tool_use_evidence_by_id: dict[str, str] | None = None,
    result_alternates_by_id: dict[str, Any] | None = None,
    tool_use_alternates_by_id: dict[str, Any] | None = None,
    compacted: dict[tuple, tuple[str | None, bool, bool]] | None = None,
    archive_errors: list[OSError] | None = None,
    stubbed_out: set[tuple[str, str]] | None = None,
    unarchived_out: set[tuple[str, str]] | None = None,
) -> tuple[list[dict], int]:
    """Replace the selected tool_result and edit tool_use blocks with stubs,
    persisting each block's verbatim bytes first. Returns
    ``(new_messages, blocks_elided)``. Pure with respect to the transcript:
    same input and frozen sets -> byte-identical output and byte-identical
    prefix as the transcript grows.

    A block is selected by ordinal (``elide`` / ``elide_tool_use``, counted from
    the start of ``messages``) or by id (``elide_ids`` holds tool_result
    ``tool_use_id`` values, ``elide_tool_use_ids`` tool_use ``id`` values); an
    empty id never matches. An ordinal note wins over an id note.

    A block selected by id that has an evidence id (``result_evidence_by_id``,
    ``tool_use_evidence_by_id``: the later call that made it dead) is elided
    only while a tool_use with that id is in ``messages``. A conversation
    rewound to before that call gets the block back verbatim, never a stub
    saying it was superseded by an edit it no longer has. Appending never
    removes a call, so a growing transcript keeps a byte-identical prefix.
    An id may also have later entries (``result_alternates_by_id``,
    ``tool_use_alternates_by_id``: ``(note, evidence)`` pairs, oldest first),
    frozen on a branch where the first did not hold; the first entry that
    holds in ``messages`` gives the note (see :func:`_entry_for`). An id's note
    applies only to a block selected by id.

    A block whose stub would not be smaller than the bytes it replaces is left
    verbatim (a pure function of content, so still deterministic). ``stats``,
    when given, accumulates ``skipped_not_smaller`` and ``store_errors``.

    ``compacted``, when given, keeps each edit tool_use's compacted input
    across calls, as JSON text, keyed by its id and everything the
    compaction reads (a digest of the input as sent, keys in their order;
    the archive handle; the note; the stub prefix), so an edit frozen for the
    rest of a session is diffed and redacted once, not on every request. For
    messages parsed from JSON, as the proxy's are, its output is the same
    with or without it, and shares nothing with it (a Python caller passing a
    tuple where JSON has a list would share that list's entry, since both are
    sent alike). Entries whose id is no longer in ``elide_tool_use_ids`` are
    dropped as it grows.

    An archive file error is raised (the caller then forwards the body
    unchanged), unless ``archive_errors`` is given: then only the blocks
    whose bytes could not be archived go as they are, every other block
    still goes as its stub (one already sent, archived before, stays
    byte-identical), and the errors are appended to it. ``stubbed_out``,
    when given, gains ``(kind, id)`` (kind "r" for a tool_result, "u" for a
    tool_use) for each block selected by id that goes as its stub, and
    ``unarchived_out`` for each that goes as it is because its bytes could
    not be archived."""
    elided_dir = Path(state_dir) / "elided"
    is_private = _is_private_state_dir(state_dir)
    prefix = _stub_prefix(state_dir)
    tu_set = elide_tool_use or set()
    tr_notes = result_notes or {}
    tu_notes = tool_use_notes or {}
    tr_ids = elide_ids or set()
    tu_ids = elide_tool_use_ids or set()
    if compacted is not None and len(compacted) >= 2 * len(tu_ids) + 64:
        for key in [k for k in list(compacted) if k[0] not in tu_ids]:
            compacted.pop(key, None)
        if len(compacted) >= len(tu_ids) + 32:
            compacted.clear()
    tr_id_notes = result_notes_by_id or {}
    tu_id_notes = tool_use_notes_by_id or {}
    tr_id_proof = result_evidence_by_id or {}
    tu_id_proof = tool_use_evidence_by_id or {}
    tr_id_alts = result_alternates_by_id or {}
    tu_id_alts = tool_use_alternates_by_id or {}
    # Ids of the tool_use blocks in this transcript, for the evidence checks.
    present: set[str] = (
        _tool_use_ids_in(messages)
        if (tr_id_proof and tr_ids) or (tu_id_proof and tu_ids) else set()
    )

    out_msgs: list[dict] = []
    tr_ordinal = 0
    tu_ordinal = 0
    n_elided = 0
    # Blobs this call must archive: written and fsynced together, below,
    # before any stub leaves this function.
    batch = _BlobBatch()
    # Each stub put in: its blob, where it sits, the block it replaces, and
    # its kind and id (empty when selected by ordinal alone).
    placed: list[tuple[Path, list, int, dict, str, str]] = []
    if elide or tu_set or tr_ids or tu_ids:
        _tighten_elided_dir(elided_dir, stats)
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            out_msgs.append(msg)
            continue
        new_content = []
        for block in content:
            if not isinstance(block, dict):
                new_content.append(block)
                continue
            btype = block.get("type")
            if btype == "tool_result":
                by_ordinal = tr_ordinal in elide
                tr_id = str(block.get("tool_use_id") or "") if tr_ids else ""
                by_id = bool(tr_id) and tr_id in tr_ids
                id_note = None
                if by_id:
                    by_id, id_note = _entry_for(tr_id, tr_id_notes, tr_id_proof, tr_id_alts, present)
                    if not by_id and not by_ordinal:
                        _bump(stats, "evidence_gone")  # rewound past what made it dead: live again
                if by_ordinal or by_id:
                    text = _content_text(block.get("content", ""))
                    if _is_rescue_stub(text):
                        new_content.append(block)
                    else:
                        raw_bytes = text.encode("utf-8")
                        sha = hashlib.sha256(raw_bytes).hexdigest()
                        blob_ref = _persist_elided_bytes(
                            elided_dir, sha, "txt", raw_bytes, store=store, stats=stats,
                            batch=batch,
                        )
                        note = tr_notes.get(tr_ordinal) if by_ordinal else None
                        if note is None and by_id:
                            note = id_note
                        stub = stub_for(
                            text,
                            sha,
                            prefix,
                            blob_ref=blob_ref,
                            private=is_private,
                            note=note,
                        )
                        # A resolved failed edit is elided for what it says, not for its
                        # size (its tool_use is force-stubbed the same way), so the guard
                        # does not apply to it.
                        resolved = bool(note and note.startswith("resolved_failed:"))
                        if not resolved and len(stub.encode("utf-8")) >= len(raw_bytes):
                            _bump(stats, "skipped_not_smaller")
                            new_content.append(block)
                        else:
                            new_block = dict(block)
                            new_block["content"] = stub
                            if not isinstance(new_block.get("cache_control"), dict):
                                mark = _nested_mark(block.get("content"))
                                if mark is not None:
                                    new_block["cache_control"] = mark
                            placed.append((elided_dir / f"{sha}.txt", new_content, len(new_content), block,
                                           "r", tr_id if by_id else ""))
                            new_content.append(new_block)
                            n_elided += 1
                else:
                    new_content.append(block)
                tr_ordinal += 1
            elif btype == "tool_use":
                tu_by_ordinal = tu_ordinal in tu_set
                tu_id = str(block.get("id") or "") if tu_ids else ""
                tu_by_id = bool(tu_id) and tu_id in tu_ids
                tu_id_note = None
                if tu_by_id:
                    tu_by_id, tu_id_note = _entry_for(tu_id, tu_id_notes, tu_id_proof, tu_id_alts, present)
                    if not tu_by_id and not tu_by_ordinal:
                        _bump(stats, "evidence_gone")  # rewound past what made it dead: live again
                if tu_by_ordinal or tu_by_id:
                    name = str(block.get("name") or "")
                    orig_input = block.get("input")
                    tu_note = tu_notes.get(tu_ordinal) if tu_by_ordinal else None
                    if tu_note is None and tu_by_id:
                        tu_note = tu_id_note
                    force_stub = bool(tu_note and tu_note.startswith("resolved_failed:"))
                    if (
                        isinstance(orig_input, dict)
                        and not _is_tool_use_already_compacted(name, orig_input)
                        and _edit_payload_bytes(
                            name, orig_input, include_small_multi=force_stub
                        )
                        > 0
                    ):
                        raw_bytes = _canonical_json_bytes(orig_input)
                        sha = hashlib.sha256(raw_bytes).hexdigest()
                        blob_ref = _persist_elided_bytes(
                            elided_dir, sha, "json", raw_bytes, store=store, stats=stats,
                            batch=batch,
                        )
                        memo = None
                        if compacted is not None and tu_by_id and not tu_by_ordinal:
                            # The input as sent, keys in its order: sha is
                            # over sorted keys, and the compaction keeps the
                            # input's order.
                            digest = hashlib.sha256(_json_text(orig_input).encode("utf-8")).digest()
                            memo = (tu_id, name, digest, blob_ref, tu_note, prefix, is_private)
                        got = compacted.get(memo) if memo is not None else None
                        if got is None:
                            compacted_input, changed = _compact_edit_input(
                                name,
                                orig_input,
                                sha,
                                prefix,
                                blob_ref=blob_ref,
                                private=is_private,
                                note=tu_note,
                            )
                            smaller = changed and len(_canonical_json_bytes(compacted_input)) < len(raw_bytes)
                            if memo is not None:
                                compacted[memo] = (
                                    _json_text(compacted_input) if changed else None, changed, smaller
                                )
                        else:
                            text, changed, smaller = got
                            compacted_input = json.loads(text) if changed and text is not None else orig_input
                        if changed and not force_stub and not smaller:
                            _bump(stats, "skipped_not_smaller")
                            new_content.append(block)
                        elif changed:
                            new_block = dict(block)
                            new_block["input"] = compacted_input
                            placed.append((elided_dir / f"{sha}.json", new_content, len(new_content), block,
                                           "u", tu_id if tu_by_id else ""))
                            new_content.append(new_block)
                            n_elided += 1
                        else:
                            new_content.append(block)
                    else:
                        new_content.append(block)
                else:
                    new_content.append(block)
                tu_ordinal += 1
            else:
                new_content.append(block)
        new_msg = dict(msg)
        new_msg["content"] = new_content
        out_msgs.append(new_msg)
    if archive_errors is None:
        batch.flush()  # raises like a direct write: the caller fails closed
        failed: dict[Path, OSError] = {}
    else:
        failed = batch.flush(each=True)
        archive_errors.extend(failed.values())
    for path, content, i, block, kind, tid in placed:
        if path in failed:
            content[i] = block  # its bytes are not archived: it goes as it is
            n_elided -= 1
            if tid and unarchived_out is not None:
                unarchived_out.add((kind, tid))
        elif tid and stubbed_out is not None:
            stubbed_out.add((kind, tid))
    return out_msgs, n_elided


def compact_transcript_edits(
    messages: list[dict],
    state_dir: Path,
    *,
    store: Any = None,
    keep_recent: int = 4,
    min_block_bytes: int = DEFAULT_MIN_BLOCK_BYTES,
    superseded_min_bytes: int = DEFAULT_SUPERSEDED_MIN_BYTES,
) -> tuple[list[dict], dict[str, int]]:
    """One-shot pure transcript compaction for explicit checkpoint/handoff
    boundaries. Does not read or write ``rescue.json``; persists all elided
    payloads verbatim under ``state_dir/elided/`` (and ``store`` if given).

    Returns ``(compacted_messages, stats)``. Deterministic and idempotent.
    """
    bytes_before = len(json.dumps(messages, ensure_ascii=False).encode("utf-8"))
    plan = plan_epoch_details(
        messages,
        keep_recent=keep_recent,
        min_block_bytes=min_block_bytes,
        superseded_min_bytes=superseded_min_bytes,
    )
    elide_tr = set(plan.elide_tool_results)
    elide_tu = set(plan.elide_tool_uses)
    if not elide_tr and not elide_tu:
        return list(messages), {
            "blocks_elided": 0,
            "tool_results_elided": 0,
            "tool_uses_elided": 0,
            "superseded_reads_elided": 0,
            "failed_edits_elided": 0,
            "bytes_before": bytes_before,
            "bytes_after": bytes_before,
            "bytes_saved": 0,
        }

    new_messages, total_elided = apply_elision(
        messages,
        elide_tr,
        Path(state_dir),
        store=store,
        elide_tool_use=elide_tu,
        result_notes=plan.result_notes,
        tool_use_notes=plan.tool_use_notes,
    )
    bytes_after = len(json.dumps(new_messages, ensure_ascii=False).encode("utf-8"))
    n_superseded_reads = sum(
        1
        for note in plan.result_notes.values()
        if note.startswith(("superseded_edit:", "superseded_read:"))
    )
    n_failed_edits = sum(
        1 for note in plan.result_notes.values() if note.startswith("resolved_failed:")
    )
    n_tr = len(elide_tr)
    n_tu = max(0, total_elided - n_tr)
    return new_messages, {
        "blocks_elided": total_elided,
        "tool_results_elided": n_tr,
        "tool_uses_elided": n_tu,
        "superseded_reads_elided": n_superseded_reads,
        "failed_edits_elided": n_failed_edits,
        "bytes_before": bytes_before,
        "bytes_after": bytes_after,
        "bytes_saved": max(0, bytes_before - bytes_after),
    }


# ------------------------------------------------------- break-even trigger
#: Requests a newly frozen elision is credited with paying for: the payback
#: horizon is ``min(turns so far, BREAK_EVEN_HORIZON)``: a session that has run
#: N turns is assumed to run about N more, up to 50. The cap is a judgment, not a
#: fitted value; the rescue_1m runner's break-even rows are measured at 50 only.
BREAK_EVEN_HORIZON = 50
#: How far back from a request's newest cache breakpoint the API looks for an
#: earlier cache entry: at most 20 positions, where a run of tool_use blocks is
#: one position and so is a run of tool_result blocks (Anthropic's
#: prompt-caching docs). A change further back than that from every cached end
#: rewrites the whole conversation, not just the part after the change.
CACHE_LOOKBACK_POSITIONS = 20
# COLD_MARGIN_S (seconds past a cache entry's time to live before the cache
# counts as cold), LONGEST_CACHE_TTL_S (a "1h" breakpoint) and
# SHORTEST_CACHE_TTL_S (a five-minute breakpoint) are defined once, in
# ctx.cachettl, and imported at the top of this module; the cache-aware job
# wait reads the same numbers.


class _GapWatch:
    """Counts the times the wall clock ran ahead of the monotonic clock by more
    than a second between two readings: the machine slept, or its clock was
    set forward. Either way the monotonic clock may have missed real time."""

    def __init__(self, mono: Any = time.monotonic, wall: Any = time.time) -> None:
        self._mono, self._wall = mono, wall
        self._lock = threading.Lock()
        self._last = (mono(), wall())
        self.count = 0

    def __call__(self) -> int:
        with self._lock:
            m, w = self._mono(), self._wall()
            if (w - self._last[1]) - (m - self._last[0]) > 1.0:
                self.count += 1
            self._last = (m, w)
            return self.count


def _cache_clock() -> tuple[Any, Any]:
    """A clock for cache lifetimes that never runs faster than real time, and
    a watch for the moments it may have run slower (None where it never does).
    The API's entries expire in real time, also while the machine sleeps:
    Linux's ``CLOCK_BOOTTIME`` and macOS's ``CLOCK_MONOTONIC`` count sleep.
    Elsewhere ``time.monotonic`` may stop during a suspend, and a jump of the
    wall clock past it may be a suspend or the clock set forward: so what may
    live is measured on the monotonic clock (never taken for dead too early),
    and after such a jump no entry counts as surely alive."""
    name = (
        "CLOCK_BOOTTIME" if sys.platform.startswith("linux")
        else "CLOCK_MONOTONIC" if sys.platform == "darwin"
        else ""
    )
    clk = getattr(time, name, None) if name else None
    if clk is not None:
        try:
            time.clock_gettime(clk)
        except OSError:
            pass
        else:
            return (lambda: time.clock_gettime(clk)), None
    return time.monotonic, _GapWatch()


#: The clock cache lifetimes are measured on, and its gap watch (see
#: _cache_clock).
_CACHE_CLOCK, _CACHE_GAPS = _cache_clock()
#: Cache write/read price ratio used, at least, for a model the price table
#: does not match, when its request writes for five minutes: the highest such
#: ratio in the shipped table (Fable's), so an unpriced model opens fewer
#: break-even epochs, not more.
UNPRICED_WRITE_READ_RATIO = 50.0
#: The same for a request that writes for an hour, at twice the base input
#: price: the highest such ratio in the shipped table (Fable's again).
UNPRICED_WRITE_READ_RATIO_1H = 80.0
#: With ``--rescue-pct T`` and break-even on, the threshold plan opens
#: regardless of cost once the working budget reaches
#: ``min(T + BREAK_EVEN_CEILING_POINTS, BREAK_EVEN_CEILING_MAX)`` (never below T).
BREAK_EVEN_CEILING_POINTS = 15.0
BREAK_EVEN_CEILING_MAX = 90.0
#: Estimated tokens a stub takes (a stub is a 300-450 character line).
_STUB_TOKENS = 110
#: Estimated tokens a compacted edit's payload fields take (a diff summary of
#: at most 320 characters, plus the stub's address).
_EDIT_STUB_TOKENS = 130
#: Frozen ids kept per kind; past this the oldest epochs' ids are dropped. One
#: 1M-token session freezes about a thousand, so only long-gone sessions' ids go.
MAX_FROZEN_IDS = 20_000
_MAX_TRACKED_CONVERSATIONS = 64
_MAX_TRACKED_ENDS = 32
#: Requests remembered per key, to tell a transcript whose last requests the
#: proxy never saw (see _ConvTrack.note); one forgotten only makes its
#: transcript's epochs dearer (and the guess of its previous request the
#: request's own: see RescueState._previous_end).
_MAX_SEEN_REQUESTS = 256
#: Spans of entries the proxy never saw (_Hidden) kept per key; past it the
#: oldest is folded into the key's last touch and lifetime, and the key's
#: transcripts are in doubt (see _ConvTrack.note).
_MAX_HIDDEN_SPANS = 16
#: Spans from before the proxy started (``fresh``) a key remembers having
#: folded away (:attr:`_ConvTrack.folded`); past it the oldest folds into one
#: time until which the key's transcripts are bounded as in doubt.
_MAX_FOLDED_SPANS = 4
#: The most entries a key remembers having dropped while they may live
#: (:attr:`_ConvTrack.gone`).
_MAX_GONE = 1024
#: The most prefixes under which a key remembers having forgotten such entries
#: (:attr:`_ConvTrack.forgot`); past it the oldest fold into
#: :data:`_ANY_PREFIX`, which stands for every prefix.
_MAX_FORGOT_PREFIXES = 256
_ANY_PREFIX = "*"
#: The prefixes a span from before the proxy started remembers having been
#: read under (:attr:`_Hidden.readers`); past it, any.
_MAX_SPAN_READERS = 16
#: Keys whose track was dropped, remembered so a recreated track is not taken
#: for one the proxy never saw (see _ConvTrack.note).
_MAX_EVICTED_KEYS = 4096
#: Dropped tracks an entry of which may still live, remembered for the other
#: keys of their transcript, and for their own once recreated where they held
#: an entry under another prefix (see RescueState._kept); past it the oldest
#: folds into one time until which every transcript is in doubt.
_MAX_LOST_TRACKS = 4096
_MAX_SAVINGS_MEMO = 4096


#: Characters an image block is counted as: images are billed by their pixels,
#: about 1,600 tokens for a full-size one, not by the length of their base64,
#: URL or file id.
_IMAGE_CHARS = 6_400
#: A base64 document (a PDF) is counted as one character per this many of its
#: base64 characters: a page is roughly 75 KB of base64 and 1,500-3,000 tokens.
_DOCUMENT_B64_PER_CHAR = 10


def _media_chars(value: dict) -> int | None:
    """Characters an image or document block is counted as, or None to count
    it as JSON. An image counts as :data:`_IMAGE_CHARS`, whatever its source.
    A base64 document (a PDF) counts by its base64 length
    (:data:`_DOCUMENT_B64_PER_CHAR`), and one sent by URL or file id, whose
    length the proxy cannot see, as a page; either at least an image's, plus
    its title and context. A plain-text document, or one of content blocks,
    counts as JSON: by its text, its blocks."""
    btype = value.get("type")
    source = value.get("source")
    if btype not in ("image", "document") or not isinstance(source, dict):
        return None
    if btype == "image":
        return _IMAGE_CHARS
    stype, data = source.get("type"), source.get("data")
    if stype == "base64" and isinstance(data, str):
        n = max(_IMAGE_CHARS, len(data) // _DOCUMENT_B64_PER_CHAR)
    elif stype in ("url", "file"):
        n = _IMAGE_CHARS
    else:
        return None
    return n + sum(len(v) for k in ("title", "context") if isinstance(v := value.get(k), str))


def _value_chars(value: Any, depth: int = 0) -> int:
    """Approximate serialized length of a JSON value, without serializing it.
    Images and documents count by :func:`_media_chars` (an image as a
    full-size one, a document by its size or as a page), not by their
    encoded length."""
    if isinstance(value, str):
        return len(value)
    if depth > 6:
        return 16
    if isinstance(value, dict):
        media = _media_chars(value)
        if media is not None:
            return media
        return 2 + sum(len(str(k)) + 4 + _value_chars(v, depth + 1) for k, v in value.items())
    if isinstance(value, list):
        return 2 + sum(_value_chars(v, depth + 1) + 1 for v in value)
    return 8


def _block_tokens(block: dict) -> int:
    """Estimated prompt tokens of one content block (characters / 4, the
    repo's convention; both sides of the break-even test use it, so the
    estimate's scale cancels)."""
    btype = block.get("type")
    if btype == "text":
        n = len(str(block.get("text") or ""))
    elif btype == "tool_result":
        content = block.get("content")
        n = len(content) if isinstance(content, str) else _value_chars(content)
    elif btype == "tool_use":
        n = _value_chars(block.get("input")) + len(str(block.get("name") or ""))
    elif btype == "thinking":
        n = len(str(block.get("thinking") or "")) + len(str(block.get("signature") or ""))
    elif btype == "redacted_thinking":
        n = len(str(block.get("data") or ""))
    else:
        n = _value_chars(block)
    return (n + 40) // 4


def _ttl_seconds(cache_control: Any) -> float | None:
    if not isinstance(cache_control, dict):
        return None
    return LONGEST_CACHE_TTL_S if str(cache_control.get("ttl") or "") == "1h" else SHORTEST_CACHE_TTL_S


def _breakpoint_ttls(doc: dict, messages: list[dict]) -> dict[int, tuple[float, float]]:
    """The message cache entries a request writes, or reads and so keeps,
    ``{end: (shortest, longest) ttl}``. A breakpoint on a block of message i,
    or on a block inside a tool_result's content there, caches the
    conversation through message i: an entry that ends at i + 1. Automatic
    caching's top-level ``cache_control`` caches through the last message.
    Empty when the request caches no message: a breakpoint on ``system`` or
    ``tools`` alone caches only those, and every message token is billed at
    the input price."""
    return _with_top_level_breakpoint(doc, messages, _scan_messages(messages)[2])


def _with_top_level_breakpoint(
    doc: dict, messages: list[dict], ends: dict[int, tuple[float, float]]
) -> dict[int, tuple[float, float]]:
    """``ends`` (the message breakpoints' entries) with automatic caching's
    top-level ``cache_control``, which caches through the last message."""
    t = _ttl_seconds(doc.get("cache_control"))
    if t is not None and messages:
        lo, hi = ends.get(len(messages), (t, t))
        ends[len(messages)] = (min(lo, t), max(hi, t))
    return ends


#: Request fields whose change invalidates every message cache entry
#: (Anthropic's prompt-caching docs): tool definitions, the system prompt,
#: ``tool_choice``, the thinking parameters, effort (``output_config``) and
#: ``speed``. ``mcp_servers`` defines tools too.
_PREFIX_FIELDS = ("tools", "system", "tool_choice", "thinking", "output_config", "speed", "mcp_servers")


def _prefix_fingerprint(doc: dict, media: tuple[int, int] | None = None) -> str:
    """A short fingerprint of what a request sends whose change invalidates
    every message cache entry: :data:`_PREFIX_FIELDS` without their
    breakpoints, and how many images and citation-enabled blocks its messages
    hold (``media``, from :func:`_scan_messages` when not given). A message
    cache entry written under one fingerprint does not serve a request sent
    under another. A tool loaded with ``defer_loading`` is not part of the
    cached prefix. Never sent anywhere; only compared."""
    head: dict[str, Any] = {}
    for k in _PREFIX_FIELDS:
        if k not in doc:
            continue
        v = doc[k]
        if k in ("tools", "system") and isinstance(v, list):
            # A breakpoint sits on a tool definition or a system block itself.
            v = [
                {kk: vv for kk, vv in b.items() if kk != "cache_control"} if isinstance(b, dict) else b
                for b in v
                if not (k == "tools" and isinstance(b, dict) and b.get("defer_loading") is True)
            ]
        head[k] = v
    head[" media"] = media if media is not None else _scan_messages(doc.get("messages"))[1]
    raw = json.dumps(head, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def _count_media(block: dict, media: list[int]) -> None:
    """Count ``block`` into ``media`` if it is an image, or enables citations:
    adding or removing an image anywhere in the prompt, or toggling
    citations, invalidates the messages cache."""
    if block.get("type") == "image":
        media[0] += 1
    c = block.get("citations")
    if isinstance(c, dict) and c.get("enabled"):
        media[1] += 1


def _bare_chars(value: Any, media: list[int] | None, depth: int = 0) -> int:
    """:func:`_value_chars` of ``value`` with its ``cache_control`` keys left
    out, at any depth, without copying it; each block it meets is counted
    into ``media`` (:func:`_count_media`)."""
    if isinstance(value, str):
        return len(value)
    if depth > 6:
        return 16
    if isinstance(value, dict):
        if media is not None:
            _count_media(value, media)
        billed = _media_chars(value)
        if billed is not None:
            return billed
        return 2 + sum(
            len(str(k)) + 4 + _bare_chars(v, media, depth + 1) for k, v in value.items() if k != "cache_control"
        )
    if isinstance(value, list):
        return 2 + sum(_bare_chars(v, media, depth + 1) + 1 for v in value)
    return 8


def _media_of(block: dict) -> list[int] | None:
    """The images and citation-enabled blocks a tool_result's content holds
    (see :func:`_count_media`), or None if it holds neither."""
    media = [0, 0]
    _bare_chars(block.get("content"), media)
    return media if media != [0, 0] else None


def _message_parts(
    msg: Any,
    media: list[int] | None = None,
    marks: list[float] | None = None,
    sent: Callable[[str, str, dict], tuple | None] | None = None,
) -> tuple:
    """What identifies one message for the cache tracker, as the proxy sends
    it: its role, and its blocks' types, ids and text, or sizes for blocks
    with no text (for an image or document, of its source; a cache entry
    ending there survives no change to it). A block the proxy sends as a stub
    also carries how (``sent``: see :meth:`RescueState._sent`), so a branch
    that sends the same block as it is, or under another note, never shares
    its entries. Two things a client changes from one request to the next
    without changing the message are left out: where its cache breakpoints
    sit (``cache_control``, on a block or nested in a tool_result's content),
    and whether a text-only message is a string or one text block (a client
    wraps its newest prompt in a block to mark it). Its images and
    citation-enabled blocks are counted into ``media``, except inside a
    tool_result sent as a stub, and the lifetimes of its cache breakpoints
    (on a block, or on a block in a tool_result's content) appended to
    ``marks``."""
    content = msg.get("content") if isinstance(msg, dict) else None
    role = msg.get("role") if isinstance(msg, dict) else None
    if isinstance(content, str):
        return (role, ("text", "", content))
    if not isinstance(content, list):
        return (role, type(content).__name__)
    parts: list[Any] = [role]
    append = parts.append
    for b in content:
        if not isinstance(b, dict):
            append(type(b).__name__)
            continue
        get = b.get
        btype = get("type")
        if media is not None:
            if btype == "image":
                media[0] += 1
            c = get("citations")
            if c is not None and isinstance(c, dict) and c.get("enabled"):
                media[1] += 1
        inner = get("content")
        if marks is not None:
            cc = get("cache_control")
            if cc is not None and (t := _ttl_seconds(cc)) is not None:
                marks.append(t)
            if btype == "tool_result" and isinstance(inner, list):
                for x in inner:
                    cc = x.get("cache_control") if isinstance(x, dict) else None
                    if cc is not None and (t := _ttl_seconds(cc)) is not None:
                        marks.append(t)
        bid = get("id") or get("tool_use_id") or ""
        form = None
        if sent is not None:
            # The ids apply_elision selects blocks by.
            if btype == "tool_result":
                form = sent("r", str(get("tool_use_id") or ""), b)
            elif btype == "tool_use":
                form = sent("u", str(get("id") or ""), b)
        text = get("text")
        if not isinstance(text, str):
            value = inner or get("input")
            if value is None:
                value = get("source")
            counted = media
            if btype == "tool_result":
                if form is not None:
                    counted = None
                one = _single_text(value)
                if one is not None:
                    value = one
            text = len(value) if isinstance(value, str) else _bare_chars(value, counted)
        append((btype, bid, text) if form is None else (btype, bid, text, form))
    return tuple(parts)


def _message_mark(msg: Any) -> str:
    """A short fingerprint of one message's :func:`_message_parts`. Never sent
    anywhere; only compared."""
    return hashlib.sha256(repr(_message_parts(msg)).encode("utf-8", "surrogatepass")).hexdigest()[:16]


def _scan_messages(
    messages: Any, sent: Callable[[str, str, dict], tuple | None] | None = None
) -> tuple[list[int], tuple[int, int], dict[int, tuple[float, float]]]:
    """In one pass over the messages, as the proxy sends them (``sent``: see
    :func:`_message_parts`): their :func:`_prefix_chain`; how many images and
    citation-enabled blocks they hold (for :func:`_prefix_fingerprint`); and
    the entries their breakpoints write, as :func:`_breakpoint_ttls` gives
    them, without a top-level one."""
    media = [0, 0]
    chain = [0]
    ends: dict[int, tuple[float, float]] = {}
    marks: list[float] = []
    h = 0
    for i, msg in enumerate(messages if isinstance(messages, list) else ()):
        parts = _message_parts(msg, media, marks, sent)
        if marks:
            ends[i + 1] = (min(marks), max(marks))
            marks.clear()
        try:
            h = hash((h, parts))
        except TypeError:  # an unhashable id or type in a malformed block
            h = hash((h, repr(parts)))
        chain.append(h)
    return chain, (media[0], media[1]), ends


def _prefix_chain(messages: list[dict]) -> list[int]:
    """``chain[e]`` identifies ``messages[:e]`` as :func:`_message_parts` sees
    each message (``len(messages) + 1`` entries), so a cache entry ending at e
    is matched by the whole conversation up to its end, not by its last
    message alone. Python's hash: stable within the process, which is all the
    tracker needs, since it is never stored or sent. Here as the client sent
    them; the tracker takes them as the proxy sends them (:func:`_cache_view`)."""
    return _scan_messages(messages)[0]


@dataclass(frozen=True)
class _CacheView:
    """What one request caches of its conversation."""

    #: :func:`_prefix_fingerprint` of the request.
    prefix: str
    #: :func:`_breakpoint_ttls` of the request.
    ends: dict[int, tuple[float, float]]
    #: :func:`_prefix_chain` of its messages.
    chain: list[int] = field(default_factory=list)
    #: The images and citation-enabled blocks its messages hold as sent.
    media: tuple[int, int] = (0, 0)

    @property
    def ttls(self) -> tuple[float, float] | None:
        """The shortest and the longest time to live of the request's message
        entries, or None when it caches no message."""
        if not self.ends:
            return None
        return min(lo for lo, _ in self.ends.values()), max(hi for _, hi in self.ends.values())


def _cache_view(
    doc: dict, messages: list[dict], sent: Callable[[str, str, dict], tuple | None] | None = None
) -> _CacheView:
    """What the request caches of its conversation, as the proxy sends it
    (``sent``: see :func:`_message_parts`): a stub, not the block it
    replaces, and none of that block's media."""
    chain, media, ends = _scan_messages(messages, sent)
    return _CacheView(
        _prefix_fingerprint(doc, media), _with_top_level_breakpoint(doc, messages, ends), chain, media
    )


#: Stands in for a block's sha256 when sizing its stub before any is written:
#: every sha256 is 64 hex characters, so the stub's length is the same.
_SIZING_SHA = "0" * 64


def _elision_saving(
    kind: str, block: dict, note: str | None, prefix: str, private: bool
) -> int | None:
    """Tokens eliding ``block`` would save (``kind`` "r": a tool_result, "u": an
    edit tool_use), sized as :func:`apply_elision` would send it, or None when
    it would send the block as it is (an edit with nothing to compact, a stub
    not smaller than the bytes it replaces, a block already a stub). A
    resolved failed edit is elided whatever its size, so its saving may be
    zero or less. The stub is sized with a file address, which is never
    shorter than a blob handle, so the saving is at most what is sent."""
    if kind == "r":
        text = _content_text(block.get("content", ""))
        if _is_rescue_stub(text):
            return None
        stub = stub_for(text, _SIZING_SHA, prefix, private=private, note=note)
        resolved = bool(note and note.startswith("resolved_failed:"))
        if not resolved and len(stub.encode("utf-8")) >= len(text.encode("utf-8")):
            return None
        return _block_tokens(block) - _block_tokens({**block, "content": stub})
    name = str(block.get("name") or "")
    inp = block.get("input")
    force = bool(note and note.startswith("resolved_failed:"))
    if (
        not isinstance(inp, dict)
        or _is_tool_use_already_compacted(name, inp)
        or _edit_payload_bytes(name, inp, include_small_multi=force) <= 0
    ):
        return None
    compacted, changed = _compact_edit_input(
        name, inp, _SIZING_SHA, prefix, private=private, note=note
    )
    if not changed:
        return None
    if not force and len(_canonical_json_bytes(compacted)) >= len(_canonical_json_bytes(inp)):
        return None
    return _block_tokens(block) - _block_tokens({**block, "input": compacted})


@dataclass
class _Layout:
    """Per-message token estimates of a request as it would be sent with the
    frozen sets applied, its cache positions, and where each block sits."""

    tokens: list[int]
    cumpos: list[int]  # positions before message i; len(messages) + 1 entries
    tr_at: dict[str, tuple[int, int]]  # tool_use_id -> (message index, tokens saved by a stub)
    tu_at: dict[str, tuple[int, int]]  # tool_use id -> (message index, tokens saved by compaction)
    #: The block of each id in ``tr_at`` (``("r", id)``) and ``tu_at`` (``("u", id)``).
    blocks: dict[tuple[str, str], dict] = field(default_factory=dict)


def _positions(content: Any) -> int:
    """Cache lookback positions one message takes: one per block, except that
    a run of tool_use blocks is one position and so is a run of tool_result
    blocks. A message with no block, or with string content, takes one."""
    if not isinstance(content, list):
        return 1
    pos = 0
    last = None
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if not (btype in ("tool_use", "tool_result") and btype == last):
            pos += 1
        last = btype
    return max(pos, 1)


def _cumpos(messages: list[dict]) -> list[int]:
    """Positions before each message (``len(messages) + 1`` entries)."""
    out = [0]
    for msg in messages:
        out.append(out[-1] + _positions(msg.get("content") if isinstance(msg, dict) else None))
    return out


def _layout(
    messages: list[dict], frozen_tr: Any, frozen_tu: Any, gone_tr: Any = (), gone_tu: Any = ()
) -> _Layout:
    """``frozen_tr`` / ``frozen_tu`` are the frozen ids; those in ``gone_tr`` /
    ``gone_tu`` (see :func:`_gone_ids`) are sent verbatim, so they count at
    full size and as candidates."""
    tokens: list[int] = []
    cumpos = [0]
    tr_at: dict[str, tuple[int, int]] = {}
    tu_at: dict[str, tuple[int, int]] = {}
    blocks: dict[tuple[str, str], dict] = {}
    for i, msg in enumerate(messages):
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            tokens.append(len(content) // 4 + 10 if isinstance(content, str) else 10)
            cumpos.append(cumpos[-1] + 1)
            continue
        total = 0
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            k = _block_tokens(block)
            if btype == "tool_result":
                tid = str(block.get("tool_use_id") or "")
                if tid and tid in frozen_tr and tid not in gone_tr:
                    k = min(k, _STUB_TOKENS)
                elif tid:
                    tr_at[tid] = (i, k - _STUB_TOKENS)
                    blocks[("r", tid)] = block
            elif btype == "tool_use":
                tid = str(block.get("id") or "")
                payload = _edit_payload_bytes(block.get("name"), block.get("input")) // 4
                if tid and tid in frozen_tu and tid not in gone_tu:
                    k = max(k - payload, 0) + _EDIT_STUB_TOKENS if payload > _EDIT_STUB_TOKENS else k
                elif tid:
                    # Compaction replaces the edit's payload fields, not the call.
                    tu_at[tid] = (i, payload - _EDIT_STUB_TOKENS)
                    blocks[("u", tid)] = block
            total += k
        tokens.append(total)
        cumpos.append(cumpos[-1] + _positions(content))
    return _Layout(tokens, cumpos, tr_at, tu_at, blocks)


def _estimate_prompt_tokens(
    doc: dict,
    messages: list[dict],
    frozen_tr: Any = (),
    frozen_tu: Any = (),
    gone_tr: Any = (),
    gone_tu: Any = (),
) -> int:
    """A request's prompt tokens, estimated before any response reports them:
    the messages as :func:`_layout` prices them as sent (frozen blocks at stub
    size; images and documents by :func:`_media_chars`, not their base64
    length), the rest (system, tools) at serialized characters / 4, leaving out
    tools marked ``defer_loading`` (not in the prompt until a search finds them)."""
    rest = {k: v for k, v in doc.items() if k != "messages"}
    tools = rest.get("tools")
    if isinstance(tools, list):
        rest["tools"] = [t for t in tools if not (isinstance(t, dict) and t.get("defer_loading") is True)]
    msg_tokens = sum(_layout(messages, frozen_tr, frozen_tu, gone_tr, gone_tu).tokens)
    return msg_tokens + len(json.dumps(rest, ensure_ascii=False)) // 4


def break_even_cut(
    tokens: list[int],
    cumpos: list[int],
    ends: list[int],
    savings: dict[int, int],
    *,
    ratio: float,
    horizon: float,
    lookback: int = CACHE_LOOKBACK_POSITIONS,
    reusable: list[int] | None = None,
    anchors: list[int] | None = None,
    keep: int = 0,
) -> tuple[float, int] | None:
    """The cut that makes eliding pay most, or None when none pays.

    ``tokens[i]`` is message i's size as it would be sent now; ``savings[i]`` is
    what eliding the candidate blocks in message i would remove. Eliding every
    candidate in messages ``>= c`` changes the prompt from message c on. The
    request then reads the newest still-valid cache entry at or before c that
    lies within ``lookback`` positions of its own end (``ends`` holds the
    message counts of earlier requests whose entries are still valid; none in
    range means everything is written) and writes the rest. Without the epoch
    it would read the newest valid entry within range of its end.

    In units of one cached token read, the epoch is worth
    ``horizon * D - ((written_with - written_without) * ratio + (read_with -
    read_without))``: ``D`` fewer tokens read on each of the next ``horizon``
    requests, against what this request writes instead of reading.
    ``ratio`` is the cache write price over the cache read price.
    ``reusable`` (default ``ends``) are the entries a cut may read: an entry
    whose life is uncertain counts as alive without the epoch and as gone with
    it, so the doubt never makes an epoch look cheaper. ``anchors`` are the
    request's cache breakpoints (message counts; default: its end alone).
    Without the epoch it reads the newest valid entry within ``lookback`` of
    any of them or of its end; with it, the newest reusable one within
    ``lookback`` of one of them (an entry at or before the cut is still found
    from a breakpoint past it). A cut that kills the entry the request would
    read without the epoch while its last breakpoint lies before that entry
    is never taken: its cost falls on a later request. Nor is a cut before
    ``keep``, the newest entry a request of the transcript under another
    model or fingerprint may still read (:meth:`RescueState._kept`). Pure."""
    n = len(tokens)
    prefix = [0]
    for t in tokens:
        prefix.append(prefix[-1] + t)
    tops = sorted({n, *(b for b in anchors or () if 0 < b <= n)})
    cut_tops = [n] if anchors is None else sorted({b for b in anchors if 0 < b <= n})

    def reach(es: list[int], frm: list[int]) -> list[int]:
        return [
            e for e in es
            if 0 < e <= n and any(e <= b and cumpos[b] - cumpos[e] <= lookback for b in frm)
        ]

    valid = reach(ends, tops)
    valid_cut = reach(ends if reusable is None else reusable, cut_tops)

    def hit(d: int, es: list[int]) -> int:
        return max((e for e in es if e <= d), default=0)

    h0 = hit(n, valid)
    # The request writes nothing past its last breakpoint. When that lies
    # before h0, a cut that kills h0 leaves the next request without the entry
    # it would have read near its end, and its rebuild to a request whose
    # breakpoints are not known yet: such a cut is not priced here.
    last = n if anchors is None else max((b for b in anchors if 0 < b <= n), default=0)
    best: tuple[float, int] | None = None
    removed = 0
    for c in sorted(savings, reverse=True):
        removed += savings[c]
        if removed <= 0 or (c < h0 and last < h0) or c < keep:
            continue
        h = hit(c, valid_cut)
        delta = (prefix[h0] - prefix[h] - removed) * ratio + (prefix[h] - prefix[h0])
        net = horizon * removed - delta
        if best is None or net > best[0]:
            best = (net, c)
    return best if best is not None and best[0] > 0 else None


@dataclass(slots=True)
class _Entry:
    """One message cache entry a request left, as far as the proxy can tell."""

    #: Last time a request may have written or read it.
    maybe: float
    #: Last time a request surely did, or None when none surely has.
    surely: float | None
    #: Its shortest and longest possible time to live, in seconds.
    lo: float
    hi: float
    #: The images and citation-enabled blocks of the request that wrote it, as
    #: sent (part of its prefix fingerprint; see :meth:`RescueState._kept`).
    media: tuple[int, int] = (0, 0)


def _note_reader(readers: dict[str, float], prefix: str, now: float) -> None:
    """Note in ``readers`` that a request under ``prefix`` may have read an
    entry now; past :data:`_MAX_SPAN_READERS` prefixes that may still keep
    one alive, every prefix may (:data:`_ANY_PREFIX`)."""
    readers[prefix] = max(now, readers.pop(prefix, now))
    if len(readers) > _MAX_SPAN_READERS:
        # Against the newest read, which a merged one's time may predate.
        newest = max(readers.values())
        for p in [p for p, t in readers.items() if newest - t > LONGEST_CACHE_TTL_S + COLD_MARGIN_S]:
            del readers[p]
        if len(readers) > _MAX_SPAN_READERS:
            readers.clear()
            readers[_ANY_PREFIX] = newest


def _read_by_other(readers: dict[str, float], prefix: str, now: float) -> bool:
    """Whether a request under a prefix other than ``prefix`` may have read
    an entry that may still live."""
    return any(p != prefix and now - t <= LONGEST_CACHE_TTL_S + COLD_MARGIN_S for p, t in readers.items())


@dataclass(slots=True)
class _Hidden:
    """Cache entries the proxy never saw may sit at any end up to ``end`` of
    the transcript whose prefix chain through ``end`` is ``chain``, written
    under any prefix and as long-lived as any. One may live
    :data:`LONGEST_CACHE_TTL_S` after ``last``: when the proxy first saw the
    transcript, or the last request since that may have read one (a read
    never shortens an entry's lifetime). ``fresh``: the proxy had seen no
    request of the transcript past its first message, so the span may hold
    entries written before the proxy started, under any model."""

    end: int
    chain: list[int]
    last: float
    fresh: bool = False
    #: The prefixes requests through the proxy that may have read one were
    #: sent under, each with the last such time: past the proxy's first hour
    #: the entries of another model from before it started have died, and
    #: only those a read kept alive may live.
    readers: dict[str, float] = field(default_factory=dict)

    def live(self, now: float) -> bool:
        """Whether an entry of the span may still live."""
        return now - self.last <= LONGEST_CACHE_TTL_S + COLD_MARGIN_S

    def read(self, prefix: str, now: float) -> None:
        """A request sent under ``prefix`` may have read one now."""
        self.last = max(self.last, now)
        _note_reader(self.readers, prefix, now)

    def shared(self, view: _CacheView) -> int:
        """The last end at which the transcript ``view`` describes may read
        such an entry: the longest prefix it shares with ``chain``, up to
        ``end`` (0: none). Chains are cumulative, so the shared ends are a
        prefix of both."""
        top = min(self.end, len(view.chain) - 1, len(self.chain) - 1)
        if top <= 0 or view.chain[1] != self.chain[1]:
            return 0
        lo, hi = 1, top
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if view.chain[mid] == self.chain[mid]:
                lo = mid
            else:
                hi = mid - 1
        return lo


@dataclass
class _ConvTrack:
    """What the proxy has seen of the conversations that share one key (model
    and first message): the cache entries their recent requests left, when
    the key's cache may last have been touched, the fullness the latest
    response reported, and the request it was measured on.

    An entry is keyed by its end (the message count it caches through), the
    identity of the conversation up to that end as the proxy sends it
    (:func:`_cache_view`), and the fingerprint of what the request sent that
    invalidates message entries (:func:`_prefix_fingerprint`). So transcripts
    that share a key (parallel subagents given the same prompt, a rewound
    branch) each see only their own entries (:meth:`mine`) and never
    overwrite each other's, and a changed system prompt, tool list, thinking
    or effort setting leaves none. After an epoch, the entries past its cut
    match no request that sends its stubs, under any model, and still match
    one that sends those blocks as they are (a branch rewound before the call
    that made them dead), which may still read them.

    What the tracker drops or never saw can only make an epoch look dearer:

    - Whether any tracked entry under the key may still live (:meth:`quiet`)
      is answered from the last request that carried a message breakpoint (it
      may have read or written any entry within reach) and the longest
      lifetime any entry may have, not entry by entry.
    - A transcript none of whose last requests the proxy saw (it restarted,
      dropped the key's track, or another client sent them) may hold entries
      it never saw, up to where the proxy first saw it (:meth:`note`). Such a
      span (:class:`_Hidden`) counts as possibly alive for each request that
      may read it, which also keeps it alive, until it has gone unread for
      longer than any entry lives.
    - An entry dropped while it may live (evicted past
      :data:`_MAX_TRACKED_ENDS`) leaves every transcript under the key in
      doubt (:meth:`vouched`) until the key is quiet: each is taken to have
      its previous request cached."""

    #: ``(end, chain id, prefix)`` -> the entry; least recently used first.
    entries: dict[tuple[int, int, str], _Entry] = field(default_factory=dict)
    #: This conversation's own fullness (percent of the working budget), as
    #: its latest response's usage reported it; see note_budget_pct.
    pct: float | None = None
    #: The message count and last message's mark of the request ``pct`` was
    #: measured on.
    pct_at: tuple[int, str] | None = None
    #: The first message's identity, without the model: the tracks of one
    #: transcript sent under two models share it.
    first: str = ""
    #: The last time a request may have read or written a tracked entry under
    #: the key, and the longest lifetime one may have (see :meth:`quiet`).
    last: float | None = None
    life: float = 0.0
    #: The requests seen, ``(end, chain id)``; least recently seen first.
    seen: dict[tuple[int, int], bool] = field(default_factory=dict)
    #: Past :data:`_MAX_SEEN_REQUESTS` the oldest seen request was forgotten.
    seen_lost: bool = False
    #: Spans of entries the proxy never saw (:class:`_Hidden`), oldest first.
    hidden: list[_Hidden] = field(default_factory=list)
    #: The newest end a request under the key reached: no entry it tracked or
    #: dropped, nor any span it noted, ends past it (see
    #: :meth:`RescueState._lose`).
    top: int = 0
    #: An entry was dropped (evicted) while it may still have lived: no
    #: transcript is vouched for until the key is quiet.
    dropped: bool = False
    #: The entries dropped while they may live: ``(end, chain id, prefix)`` ->
    #: (the shortest lifetime it surely had, the time past which it cannot
    #: live, its image and citation-block counts, its longest lifetime). A
    #: request of its prefix and chain with a breakpoint within the lookback
    #: after it may read it, and keep it alive as long as its own lifetime or
    #: that breakpoint's (see :meth:`record`). A breakpoint on one may have
    #: read it; under another prefix one bounds the cut as a tracked entry
    #: does (see RescueState._kept). Past :data:`_MAX_GONE` the oldest are
    #: forgotten (``forgot``). Reset with ``dropped``.
    gone: dict[tuple[int, int, str], tuple[float, float, tuple[int, int], float]] = field(default_factory=dict)
    #: Since the key was last quiet, it folded a span of entries it never saw
    #: (:meth:`_add_span`): one may sit at any end it reached.
    blind: bool = False
    #: For each prefix under which, since the key was last quiet, it forgot
    #: entries it dropped while they may live (past :data:`_MAX_GONE`), the
    #: newest end of one and the time past which none can live: until then,
    #: one may sit at any end up to that end. Pruned of those that cannot
    #: live as ``gone`` is; past :data:`_MAX_FORGOT_PREFIXES` the oldest fold
    #: into :data:`_ANY_PREFIX`, which counts under every prefix.
    forgot: dict[str, tuple[int, float]] = field(default_factory=dict)
    #: The ``fresh`` spans folded away (:meth:`_add_span`) that may live,
    #: oldest first: entries from before the proxy started, under any model,
    #: may still sit at their ends. Past :data:`_MAX_FOLDED_SPANS` the oldest
    #: folds into ``folded_all``, the newest ``last`` and ``end`` of one
    #: forgotten: until one could no longer live past that time, such an
    #: entry may sit at any end up to that end.
    folded: list[_Hidden] = field(default_factory=list)
    folded_all: tuple[float, int] | None = None
    #: The prefixes under which those folded into ``folded_all`` may have
    #: been read (see :attr:`_Hidden.readers`).
    folded_readers: dict[str, float] = field(default_factory=dict)
    #: Requests of the key the tracker has yet to record (see
    #: :meth:`RescueState._record_sent`): until then its entries are not
    #: known, so it is never dropped to make room.
    inflight: int = 0

    def pct_for(self, messages: list[dict]) -> float | None:
        """``pct``, if ``messages`` still holds the request it was measured on
        (an append-only extension of it); a rewound branch does not, nor a
        retry that changed that request's last message."""
        if self.pct is None or self.pct_at is None:
            return None
        n, mark = self.pct_at
        if n <= 0 or len(messages) < n or _message_mark(messages[n - 1]) != mark:
            return None
        return self.pct

    def mine(self, view: _CacheView) -> dict[int, _Entry]:
        """The entries the request ``view`` describes still holds,
        ``{end: entry}``: those whose end it reaches, whose conversation up to
        that end is its own, and which were written under the same prefix.
        Another transcript's entries never count."""
        n = len(view.chain) - 1
        return {
            e: entry for (e, chain, pre), entry in self.entries.items()
            if pre == view.prefix and 0 < e <= n and view.chain[e] == chain
        }

    def live(self, view: _CacheView, now: float) -> list[int]:
        """Ends of :meth:`mine` whose entry may still live, in order."""
        return sorted(
            e for e, entry in self.mine(view).items()
            if now - entry.maybe <= entry.hi + COLD_MARGIN_S
        )

    def quiet(self, now: float) -> bool:
        """Whether no tracked entry under the key may still live: none was
        touched for longer than the longest lifetime one may have, plus a
        margin."""
        return self.last is None or now - self.last > self.life + COLD_MARGIN_S

    def vouched(self, now: float) -> bool:
        """Whether every tracked entry that may still live is still held: none
        that may live was dropped since the key was last quiet."""
        return self.quiet(now) or not self.dropped

    def note(
        self,
        view: _CacheView,
        now: float,
        settled: bool = False,
        peers: tuple[dict[tuple[int, int], bool], ...] = (),
        peer_spans: tuple[list[_Hidden], ...] = (),
        as_it_came: Callable[[], list[int]] | None = None,
    ) -> None:
        """Before pricing a request: a transcript past its first message none
        of whose last requests (the previous one, or a retry) the proxy saw
        may hold entries it never saw, up to this request's end, as
        long-lived as any (:class:`_Hidden`). Not when ``settled``: the proxy
        has run longer than any entry lives and never dropped the key's
        track, so every request under the key in that time came by.
        ``peers`` are the requests the transcript's other keys saw (their
        ``seen``), given while the proxy never dropped this key's track: a
        request it relayed under another model (a plan step, a ``/model``
        switch) is one it saw, so it leaves no span, and a span after one is
        not ``fresh``. Where only another key saw the last requests, the key
        takes that key's spans (``peer_spans``) that may live: what they
        stand for (entries from before the proxy started, under any model)
        this key's requests may read too, and so keep alive. ``as_it_came``
        gives the transcript's chain as the client sent it, where the request
        is sent with stubs: a request the proxy forwarded as it came (its
        archive could not be written) is one it saw too."""
        n = len(view.chain) - 1
        self.hidden = [h for h in self.hidden if h.live(now)]
        self.folded = [h for h in self.folded if h.live(now)]
        if n <= 1 or settled:
            return
        last = range(max(n - 2, 1), n + 1)
        if any((m, view.chain[m]) in self.seen for m in last):
            return
        chains = [view.chain]
        if as_it_came is not None:
            chains.append(as_it_came())
            if any((m, chains[1][m]) in self.seen for m in last):
                return
        if any((m, ch[m]) in s for s in peers for ch in chains for m in last):
            for h in (h for spans in peer_spans for h in spans):
                if h.live(now) and h.shared(view) > 0 and not any(
                    x.end == h.end and x.chain == h.chain for x in self.hidden
                ):
                    self._add_span(_Hidden(h.end, list(h.chain), h.last, h.fresh))
            return
        fresh = not any(
            1 < m <= n and any(c[m] == ch for c in chains) for s in (self.seen, *peers) for m, ch in s
        )
        self._add_span(_Hidden(n, list(view.chain[: n + 1]), now, fresh))

    def _add_span(self, span: _Hidden) -> None:
        self.hidden.append(span)
        self.top = max(self.top, span.end)
        while len(self.hidden) > _MAX_HIDDEN_SPANS:
            # Too many to keep apart: the key as a whole may hold the oldest
            # span's entries, and no transcript's are all tracked.
            old = self.hidden.pop(0)
            self.last = old.last if self.last is None else max(self.last, old.last)
            if old.fresh:
                self.folded.append(old)
                if len(self.folded) > _MAX_FOLDED_SPANS:
                    gone = self.folded.pop(0)
                    was = self.folded_all or (gone.last, gone.end)
                    self.folded_all = (max(was[0], gone.last), max(was[1], gone.end))
                    for p, t in gone.readers.items():
                        _note_reader(self.folded_readers, p, max(t, self.folded_readers.get(p, t)))
            self.life = LONGEST_CACHE_TTL_S
            self.dropped = True
            self.blind = True

    def hidden_live(self, now: float) -> bool:
        """Whether any span of entries the proxy never saw may still live."""
        return any(h.live(now) for h in self.hidden)

    def folded_live(self, now: float) -> bool:
        """Whether an entry of a span forgotten in ``folded_all`` may still
        live: one may live an hour past the newest ``last`` of those, or past
        a request that may have read one since."""
        if self.folded_all is None:
            return False
        times = [self.folded_all[0], *self.folded_readers.values()]
        return any(now - t <= LONGEST_CACHE_TTL_S + COLD_MARGIN_S for t in times)

    def until(self) -> float | None:
        """The time past which no entry under the key may live, tracked
        (:meth:`quiet`) or never seen (:meth:`hidden_live`); None if none
        ever may."""
        ts = [h.last + LONGEST_CACHE_TTL_S for h in self.hidden]
        if self.last is not None:
            ts.append(self.last + self.life)
        return max(ts) + COLD_MARGIN_S if ts else None

    def hidden_reads(
        self, view: _CacheView, now: float, cumpos: Any, tops: Any = None, fresh: bool = False,
        spans: list[_Hidden] | None = None,
    ) -> tuple[set[int], list[_Hidden]]:
        """The ends at which the request ``view`` may read an entry the proxy
        never saw (for each of its breakpoints, or of ``tops`` when given, the
        newest end a live span may hold within reach of it), and the spans it
        may read; only ``fresh`` ones when asked. ``cumpos()`` gives the
        request's positions (:func:`_cumpos`). ``spans``: those to look at,
        if not the key's own."""
        ends: set[int] = set()
        reached: list[_Hidden] = []
        for h in self.hidden if spans is None else spans:
            if not h.live(now) or (fresh and not h.fresh):
                continue
            top = h.shared(view)
            if top <= 0:
                continue
            hit = False
            for b in view.ends if tops is None else tops:
                e = min(b, top)
                # Every message takes at least one position.
                if e <= 0 or b - e > CACHE_LOOKBACK_POSITIONS:
                    continue
                pos = cumpos()
                if pos[b] - pos[e] <= CACHE_LOOKBACK_POSITIONS:
                    ends.add(e)
                    hit = True
            if hit:
                reached.append(h)
        return ends, reached

    def doubt(self) -> None:
        """Time may have passed unseen (the clock may have stopped while the
        machine slept): no entry surely lives any more."""
        for entry in self.entries.values():
            entry.surely = None

    def _drop(self, key: tuple[int, int, str], entry: _Entry, now: float) -> None:
        dies = entry.maybe + entry.hi + COLD_MARGIN_S
        if now > dies:
            return
        self.dropped = True
        lo = entry.lo if entry.surely is not None else SHORTEST_CACHE_TTL_S
        hi = entry.hi
        old = self.gone.pop(key, None)
        if old is not None and now <= old[1]:
            # Dropped before and still remembered: keep what it knew.
            lo, dies, hi = min(lo, old[0]), max(dies, old[1]), max(hi, old[3])
        self.gone[key] = (lo, dies, entry.media, hi)
        if len(self.gone) > _MAX_GONE:
            self.gone = {k: v for k, v in self.gone.items() if v[1] >= now}
            self.forgot = {p: v for p, v in self.forgot.items() if v[1] >= now}
            while len(self.gone) > _MAX_GONE:
                k = next(iter(self.gone))
                self._forget(k[2], k[0], self.gone.pop(k)[1])

    def _forget(self, prefix: str, end: int, dies: float) -> None:
        """Remember, under ``prefix``, that an entry dropped while it may live
        ended at ``end`` and cannot live past ``dies`` (:attr:`forgot`)."""
        was = self.forgot.pop(prefix, (0, 0.0))
        self.forgot[prefix] = (max(was[0], end), max(was[1], dies))
        while len(self.forgot) > _MAX_FORGOT_PREFIXES:
            oldest = next(p for p in self.forgot if p != _ANY_PREFIX)
            e, d = self.forgot.pop(oldest)
            was = self.forgot.pop(_ANY_PREFIX, (0, 0.0))
            self.forgot[_ANY_PREFIX] = (max(was[0], e), max(was[1], d))

    def record(
        self,
        view: _CacheView,
        now: float,
        maybe: dict[int, tuple[float, float]] | None = None,
        surely: int | None = None,
        hidden: list[_Hidden] | None = None,
        unseen: set[int] | frozenset[int] = frozenset(),
    ) -> None:
        """After a request: each entry the request may have read (``maybe``,
        with the longest shortest and longest lifetimes of the breakpoints
        that reach it) may be fresh again, and the one it surely read
        (``surely``) is; and each entry one of its breakpoints sits on is
        surely written or refreshed. Reads must be entries of :meth:`mine`,
        never a guess.

        A read refreshes an entry under its own lifetime or the reading
        breakpoint's (which one is not documented) and never shortens it. So
        after a sure read it surely lives the shorter of its own shortest
        lifetime and the reading breakpoints' longest, unless what it had
        before lasts longer; and it may live the longest of all of them. An
        entry a breakpoint sits on that the key does not hold, but that may
        be one the proxy never saw (``unseen``: the ends of :meth:`hidden_reads`)
        or one it dropped while it may live (:attr:`gone`; any end the key
        reached once it folded a span, ``blind``, or up to the newest end of
        one it forgot under the request's prefix or under any, ``forgot``),
        may have been read rather than written, so it surely lives only as
        long as the shortest lifetime it may have been written with:
        :data:`SHORTEST_CACHE_TTL_S`, or the shortest the dropped one surely
        had; and a dropped one may live as long as it could have, or its own
        longest lifetime from this read. A dropped one the request may read
        by lookback lives on (:attr:`gone`).

        A request with a message breakpoint may have read or written any
        entry within reach, so the key is touched now, and an entry may live
        as long as the longest of its breakpoints, or of what may already
        live. Each span of entries the proxy never saw that the request may
        read (``hidden``; see :meth:`hidden_reads`) may be fresh again. The
        request is noted as seen. Past :data:`_MAX_TRACKED_ENDS`, entries that
        have surely died go first, then the least recently used of the
        request's own fingerprint that it did not touch, then the least
        recently used."""
        n = len(view.chain) - 1
        if view.ends:
            if self.quiet(now):
                self.life, self.dropped, self.gone, self.blind, self.forgot = 0.0, False, {}, False, {}
            self.last = now
            self.life = max(self.life, max(hi for _, hi in view.ends.values()))
        for h in hidden or ():
            h.read(view.prefix, now)
        readers: dict[int, list[tuple[float, float]]] = {}
        for e, ttl in (maybe or {}).items():
            readers.setdefault(e, []).append(ttl)
        for e, ttl in view.ends.items():
            readers.setdefault(e, []).append(ttl)
        for e, ttls in readers.items():
            if not 0 < e <= n:
                continue
            lo = max(t for t, _ in ttls)
            hi = max(t for _, t in ttls)
            sure = e == surely or e in view.ends
            key = (e, view.chain[e], view.prefix)
            entry = self.entries.pop(key, None)
            if entry is None:
                # A breakpoint on an entry the proxy never saw, or one it
                # dropped, may have read it rather than written it: it surely
                # lives only as long as the shortest lifetime it may have been
                # written with. One it dropped may live as long as it could
                # have, or its longest lifetime from this read.
                was = self.gone.pop(key, None)
                if was is not None and now <= was[1]:
                    lo = min(lo, was[0])
                    hi = max(hi, was[3], was[1] - COLD_MARGIN_S - now)
                forgot = [self.forgot.get(p) for p in (view.prefix, _ANY_PREFIX)]
                if (
                    e in unseen
                    or (self.blind and e <= self.top)
                    or any(f and e <= f[0] and now <= f[1] for f in forgot)
                ):
                    # It may also have been written for longer, and a read
                    # may keep it that long.
                    lo, hi = min(lo, SHORTEST_CACHE_TTL_S), max(hi, LONGEST_CACHE_TTL_S)
                entry = _Entry(now, now if sure else None, lo, hi, view.media)
            else:
                entry.maybe = max(entry.maybe, now)
                entry.hi = max(entry.hi, hi)
                if sure:
                    lo = min(entry.lo, lo)
                    if entry.surely is None or entry.surely + entry.lo < now + lo:
                        entry.surely, entry.lo = now, lo
            self.entries[key] = entry
        if self.gone and view.ends:
            # A dropped entry this request may have read by lookback lives on.
            # A read refreshes it under its own lifetime or the reading
            # breakpoint's, which one is not documented.
            for key, (lo, dies, media, hi) in list(self.gone.items()):
                e, ch, pre = key
                if now > dies:
                    del self.gone[key]
                elif pre == view.prefix and 0 < e <= n and view.chain[e] == ch:
                    his = [x for b, (_, x) in view.ends.items() if e <= b <= e + CACHE_LOOKBACK_POSITIONS]
                    if his:
                        hi = max(hi, *his)
                        self.gone[key] = (lo, max(dies, now + hi + COLD_MARGIN_S), media, hi)
        if view.ends and (self.forgot or self.folded_all is not None):
            # So does one it forgot, or forgot it folded away, that this
            # request may read: it may sit at any end up to the newest, and
            # its lifetime is not known.
            reach = min(view.ends) - CACHE_LOOKBACK_POSITIONS
            until = now + LONGEST_CACHE_TTL_S + COLD_MARGIN_S
            for p in (view.prefix, _ANY_PREFIX):
                f = self.forgot.get(p)
                if f is not None and now <= f[1] and reach <= f[0]:
                    self.forgot[p] = (f[0], max(f[1], until))
            if self.folded_all is not None and reach <= self.folded_all[1] and self.folded_live(now):
                _note_reader(self.folded_readers, view.prefix, now)
        if len(self.entries) > _MAX_TRACKED_ENDS:
            for key in [k for k, x in self.entries.items() if now - x.maybe > x.hi + COLD_MARGIN_S]:
                del self.entries[key]
        if len(self.entries) > _MAX_TRACKED_ENDS:
            # This request's fingerprint's own entries go first: it refreshes
            # them as it reads, while another fingerprint's (a side question
            # under another tool_choice, a one-turn thinking change) stay
            # least recently used, though they live and bound the cut.
            touched = {(e, view.chain[e], view.prefix) for e in readers if 0 < e <= n}
            while len(self.entries) > _MAX_TRACKED_ENDS:
                victim = next(
                    (k for k in self.entries if k[2] == view.prefix and k not in touched),
                    next(iter(self.entries)),
                )
                self._drop(victim, self.entries.pop(victim), now)
        if n > 0:
            self.top = max(self.top, n)
            key2 = (n, view.chain[n])
            self.seen.pop(key2, None)
            self.seen[key2] = True
            while len(self.seen) > _MAX_SEEN_REQUESTS:
                del self.seen[next(iter(self.seen))]
                self.seen_lost = True


class RescueState:
    """Epoch bookkeeping shared across proxy handler threads. Epochs only
    ever accumulate; each freezes elision sets by block id (a tool_result's
    ``tool_use_id``, an edit tool_use's ``id``) along with immutable per-id
    notes. Ids are unique to a conversation, so a frozen set elides only the
    blocks it was planned on: a subagent's transcript or a later session's in
    the same workspace never gets another conversation's stubs.

    Two triggers open epochs. The threshold trigger (the default) opens one
    whenever the working budget is at or above ``threshold_pct`` and the plan
    has a block not yet frozen. With ``break_even=True`` an epoch opens only
    when it pays for itself (:func:`break_even_cut`): dead content (superseded
    Reads and edit payloads, resolved failed edits) is a candidate at any
    fullness, old large blocks only at or above ``threshold_pct`` (never when it
    is 0), and the cut is chosen to pay most. Two cases skip the cost test: a
    cold cache (no cache entry of the conversation may still live, so
    everything is written or billed in full anyway) opens every candidate, and
    a request that caches no message opens nothing else; fullness
    at or above the ceiling opens the threshold plan. A candidate is weighed
    at what eliding it would remove (:func:`_elision_saving`); one that would
    be sent as it is never opens or joins an epoch.

    Fullness is per conversation: the fullness passed in, else the one its own
    last response reported (:meth:`note_budget_pct`) if this request extends
    the one it was measured on, else an estimate of the request as it will be
    sent (``estimate_budget``). A block frozen because a later call made it
    dead is stubbed only while that call is in the transcript, so a
    conversation rewound past the call gets the block back verbatim, and the
    block may be frozen again there under a later entry."""

    def __init__(
        self,
        state_dir: Path,
        threshold_pct: float,
        *,
        keep_recent: int = DEFAULT_KEEP_RECENT,
        min_block_bytes: int = DEFAULT_MIN_BLOCK_BYTES,
        superseded_min_bytes: int = DEFAULT_SUPERSEDED_MIN_BYTES,
        store: Any = None,
        workspace_id: str = "",
        break_even: bool = False,
        horizon: int = BREAK_EVEN_HORIZON,
        workspace_root: Path | None = None,
        clock: Any = None,
        gaps: Any = None,
        estimate_budget: Any = None,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.threshold_pct = float(threshold_pct)
        self.keep_recent = int(keep_recent)
        self.min_block_bytes = int(min_block_bytes)
        self.superseded_min_bytes = int(superseded_min_bytes)
        self.store = store
        self.workspace_id = workspace_id
        self.break_even = bool(break_even)
        self.horizon = int(horizon)
        t = self.threshold_pct
        self.ceiling_pct = t if t >= BREAK_EVEN_CEILING_MAX else min(
            t + BREAK_EVEN_CEILING_POINTS, BREAK_EVEN_CEILING_MAX
        )
        if workspace_root is None and self.state_dir.parent.name == LEDGER_DIR_NAME:
            workspace_root = self.state_dir.parent.parent  # the `ctx wrap` layout
        self.workspace_root = workspace_root
        # Cache lifetimes are measured on ``clock``; ``gaps`` counts the moments
        # it may have missed time (see _cache_clock).
        self._clock, self._gaps = (clock, gaps) if clock is not None else (_CACHE_CLOCK, _CACHE_GAPS)
        self._gap_count = self._gaps() if self._gaps is not None else 0
        # When this instance started, and the keys whose track it dropped (or
        # True once too many to keep): a key it never tracked, seen after
        # longer than any entry lives, holds no entry it did not see.
        self._started = self._clock()
        self._evicted: set[str] | bool = set()
        # Dropped tracks an entry of which may still live, key -> (first
        # message, the time past which none may, the newest end one may have),
        # oldest first; by first message; and, past _MAX_LOST_TRACKS, the time
        # until which any transcript may hold one (see _kept).
        # key -> (first message, until, top, prefixes its entries may be
        # under; None: any)
        self._lost: OrderedDict[str, tuple[str, float, int, frozenset[str] | None]] = OrderedDict()
        self._lost_by_first: dict[str, set[str]] = {}
        self._lost_all = float("-inf")
        # model -> working budget in tokens, used to estimate fullness from the
        # request's own size while no response has reported usage yet (a proxy
        # that just started, for a resumed session that may be past the window).
        self._estimate_budget = estimate_budget
        self._path = self.state_dir / "rescue.json"
        self._last_good_path = self.state_dir / "rescue.last_good.json"
        # Frozen ids -> the epoch that froze them (oldest are pruned first).
        self._elide_ids: dict[str, int] = {}
        self._elide_tool_use_ids: dict[str, int] = {}
        self._result_notes: dict[str, str] = {}
        self._tool_use_notes: dict[str, str] = {}
        # id -> the later call whose presence keeps that block dead (see
        # EpochPlan.result_evidence); a block without one is always elided.
        self._result_evidence: dict[str, str] = {}
        self._tool_use_evidence: dict[str, str] = {}
        # id -> later (note, evidence) entries, oldest first, each frozen on a
        # branch where none of the id's earlier entries held (see _entry_for).
        self._result_alts: dict[str, list[tuple[str | None, str | None]]] = {}
        self._tool_use_alts: dict[str, list[tuple[str | None, str | None]]] = {}
        self._epochs = 0
        # Break-even: requests in flight with the frozen view of each epoch
        # count, and the newest epoch whose stubs a request may have sent
        # (each one loaded may have been): see _unfreeze.
        self._holding: dict[int, int] = {}
        self._sent_through = 0
        # Each epoch whose opener went with none of its stubs, with its undo,
        # until it is undone (see _settle_undos) or may have gone out.
        self._undo_wanted: dict[int, list[tuple] | None] = {}
        # Each epoch this process opened none of whose stubs any request has
        # gone out with yet, with the entry it gave each ("r"|"u", id) it
        # froze (0 for its first, k for its k-th later one): the stubs of
        # such epochs go together or not at all (see maybe_rescue). One
        # loaded may have gone out.
        self._unsent: dict[int, dict[tuple[str, str], int]] = {}
        self._rewrite_legacy = False
        self._snapshot()
        # In memory only: what the break-even trigger has seen of each conversation.
        self._convs: OrderedDict[str, _ConvTrack] = OrderedDict()
        # Break-even candidates' savings, ("r"|"u", id, note, block tokens) ->
        # tokens saved or None; a candidate that does not pay is weighed again
        # on every request, and sizing an edit's compaction diffs its text.
        self._savings: OrderedDict[tuple[str, str, str | None, int], int | None] = OrderedDict()
        # Whether a frozen block is sent as a stub, by the same key: every
        # request sizes each of its frozen blocks, so these are kept for as
        # long as the id is frozen, apart from the candidates' memo.
        self._stubbed: dict[tuple[str, str, str | None, int], bool] = {}
        # Each frozen edit's compacted input, kept by apply_elision across
        # requests (see its ``compacted``); written outside _LOCK, one key at
        # a time, by whichever request computes it first.
        self._compacted: dict[tuple, tuple[str | None, bool, bool]] = {}
        self._prices: dict[str, tuple[Any, bool]] = {}
        self._price_table: Any = None
        # Explicit, named degradation: a comma-joined list of reasons, never a
        # silent reset. None means the state is exactly what was persisted.
        self.degraded_reason: str | None = None
        # True when another live RescueState holds rescue.lock: this instance
        # then observes only and never rewrites or persists anything.
        self.observe_only = False
        self._lock_fh: Any = None
        self._tls = threading.local()  # last_stats is per handler thread
        self.acquire_writer_lock()
        if self._lock_fh is not None and not self.observe_only:
            # Holding the single-writer lock: no live writer owns a hidden blob
            # temp file, so leftovers from a hard-killed run are garbage.
            _sweep_stale_blob_tmps(self.state_dir / "elided")
        self._load()
        if self._rewrite_legacy and self._lock_fh is not None and not self.observe_only:
            self._save()  # convert an older ctx's file once, so its notice is not repeated

    @property
    def last_stats(self) -> dict[str, int]:
        """Counters from this thread's latest ``maybe_rescue`` call
        (``skipped_not_smaller``, ``store_errors``; plus ``archive_errors`` only when
        an archive write failed); the first two are zero when idle."""
        stats = getattr(self._tls, "stats", None)
        return dict(stats) if stats else {"skipped_not_smaller": 0, "store_errors": 0}

    @property
    def last_model(self) -> str:
        """The model named by the body of this thread's latest
        ``maybe_rescue`` call ("" when it named none or did not parse)."""
        return getattr(self._tls, "model", "")

    @property
    def last_epoch(self) -> str | None:
        """What opened an epoch on this thread's latest ``maybe_rescue`` call
        (``threshold``, ``break_even``, ``cold`` or ``ceiling``), else None."""
        return getattr(self._tls, "epoch", None)

    def note_budget_pct(self, pct: float | None) -> None:
        """Record the fullness the response to this thread's latest
        ``maybe_rescue`` request reported, on that request's conversation. The
        next request of the same conversation that comes without a fullness
        uses it, so one conversation's fullness never triggers another's
        epoch (a subagent's, say, while the main session is nearly full), as
        long as it extends that request (a branch rewound to before it is
        estimated afresh). Nor does a request that went out as it came in
        place of its stubs (its archive could not be written): its fullness
        is not that of the stubs the next one goes with."""
        if pct is None or isinstance(pct, bool) or not isinstance(pct, (int, float)):
            return
        if not math.isfinite(pct) or pct < 0:
            return
        key = getattr(self._tls, "key", None)
        if key is None or getattr(self._tls, "at", None) is None:
            return
        with _LOCK:
            track = self._convs.get(key)
            if track is not None:
                track.pct = float(pct)
                track.pct_at = getattr(self._tls, "at", None)

    def note_cache_write(self, usage: Any) -> None:
        """Record what the response to this thread's latest ``maybe_rescue``
        request reported writing to the cache. Only an entry an hour-long
        breakpoint sits on can be raised (none surely lives less than five
        minutes), so only an hour-long write counts
        (``usage.cache_creation.ephemeral_1h_input_tokens``). A request whose
        breakpoints are all hour-long (their lifetimes may not grow towards
        the end) that wrote any of them read no entry at its last one, since
        that would have served its whole prefix: so it wrote that entry, which
        surely lives the hour from then on, though, being at an end where an
        entry the proxy never saw or dropped may sit, it was recorded as
        possibly read (see :meth:`_ConvTrack.record`). Server tools add
        five-minute writes of their own, which do not count; a response
        without the breakdown (``cache_creation``), a failed request (no
        usage), and a request that allows server-side ``fallbacks`` (its usage
        may be another model's) change nothing."""
        wrote = getattr(self._tls, "wrote", None)
        self._tls.wrote = None
        if wrote is None or not isinstance(usage, dict):
            return
        created = usage.get("cache_creation")
        hour = created.get("ephemeral_1h_input_tokens") if isinstance(created, dict) else None
        if not isinstance(hour, int) or isinstance(hour, bool) or hour <= 0:
            return
        key, at, then, lo = wrote
        with _LOCK:
            track = self._convs.get(key)
            entry = track.entries.get(at) if track is not None else None
            if entry is not None and entry.surely == then and entry.lo < lo:
                entry.lo = lo

    def _degrade(self, reason: str, detail: str = "") -> None:
        reasons = self.degraded_reason.split(",") if self.degraded_reason else []
        if reason in reasons:
            return  # already reported: one stderr line per reason, not one per epoch
        reasons.append(reason)
        self.degraded_reason = ",".join(reasons)
        suffix = f" ({detail})" if detail else ""
        print(f"ctx rescue: {reason}{suffix}", file=sys.stderr)

    # ------------------------------------------------------------ writer lock
    def acquire_writer_lock(self) -> None:
        """Take the single-writer ``flock`` on ``<state_dir>/rescue.lock`` and keep
        it for this object's lifetime. A second live holder becomes observe-only:
        two proxies writing one rescue.json would reorder frozen ordinals and
        change already-sent stub bytes. Same non-blocking pattern as
        surface_quarantine._flock, but held rather than scoped."""
        try:
            import fcntl
        except ImportError:  # Windows: no flock; rescue still works, unguarded, and says so
            self._degrade("rescue_lock_unavailable", "fcntl missing; concurrent writers are not excluded")
            return
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.state_dir / "rescue.lock", os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            self._degrade("rescue_lock_unavailable", str(exc))
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                self.observe_only = True
            else:
                self._degrade("rescue_lock_unavailable", str(exc))
            return
        # A file object closes (and so unlocks) when this state is collected.
        self._lock_fh = os.fdopen(fd, "rb")

    def close(self) -> None:
        """Release the writer lock (also happens when the object is collected)."""
        fh, self._lock_fh = self._lock_fh, None
        if fh is not None:
            fh.close()

    # ------------------------------------------------------------ persistence
    @staticmethod
    def _parse_text(text: str) -> dict[str, Any]:
        """Parse and validate one rescue state document; raises on any defect.
        Missing keys are fine. The ordinal keys an older ctx wrote (``elide``,
        ``elide_tool_use`` and their notes) are recognised but not used:
        positions are not unique to a conversation."""
        doc = json.loads(text)
        if not isinstance(doc, dict):
            raise ValueError("rescue state is not a JSON object")

        def frozen(key: str) -> dict[str, int]:
            raw = doc.get(key, {})
            if not isinstance(raw, dict):
                raise ValueError(f"{key} is not an object")
            for k, v in raw.items():
                if not k or type(v) is not int or v < 1:
                    raise ValueError(f"{key}[{k!r}] is not a positive epoch number")
            return dict(raw)

        def notes(key: str) -> dict[str, str]:
            raw = doc.get(key, {})
            if not isinstance(raw, dict):
                raise ValueError(f"{key} is not an object")
            for k, v in raw.items():
                if not isinstance(v, str):
                    raise ValueError(f"{key}[{k!r}] is not a string")
            return dict(raw)

        def alternates(key: str) -> dict[str, list[tuple[str | None, str | None]]]:
            raw = doc.get(key, {})
            if not isinstance(raw, dict):
                raise ValueError(f"{key} is not an object")
            out: dict[str, list[tuple[str | None, str | None]]] = {}
            for k, v in raw.items():
                if not isinstance(v, list):
                    raise ValueError(f"{key}[{k!r}] is not a list")
                entries: list[tuple[str | None, str | None]] = []
                for e in v:
                    if not (isinstance(e, list) and len(e) == 2
                            and all(x is None or isinstance(x, str) for x in e)):
                        raise ValueError(f"{key}[{k!r}] holds an entry that is not [note, evidence]")
                    entries.append((e[0], e[1]))
                out[k] = entries
            return out

        epochs = doc.get("epochs", 0)
        if type(epochs) is not int or epochs < 0:
            raise ValueError("epochs is not a non-negative integer")
        return {
            "elide_ids": frozen("elide_ids"),
            "elide_tool_use_ids": frozen("elide_tool_use_ids"),
            "result_notes": notes("result_notes_by_id"),
            "tool_use_notes": notes("tool_use_notes_by_id"),
            "result_evidence": notes("result_evidence_by_id"),
            "tool_use_evidence": notes("tool_use_evidence_by_id"),
            "result_alts": alternates("result_alternates_by_id"),
            "tool_use_alts": alternates("tool_use_alternates_by_id"),
            "epochs": epochs,
            "legacy": bool(doc.get("elide") or doc.get("elide_tool_use")),
            "legacy_keys": any(k in doc for k in ("elide", "elide_tool_use", "result_notes", "tool_use_notes")),
        }

    @classmethod
    def _parse_doc(cls, path: Path) -> dict[str, Any]:
        return cls._parse_text(path.read_text(encoding="utf-8"))

    def _adopt(self, parsed: dict[str, Any]) -> None:
        self._elide_ids = parsed["elide_ids"]
        self._elide_tool_use_ids = parsed["elide_tool_use_ids"]
        self._result_notes = parsed["result_notes"]
        self._tool_use_notes = parsed["tool_use_notes"]
        self._result_evidence = parsed["result_evidence"]
        self._tool_use_evidence = parsed["tool_use_evidence"]
        self._result_alts = parsed["result_alts"]
        self._tool_use_alts = parsed["tool_use_alts"]
        self._epochs = self._sent_through = parsed["epochs"]
        self._snapshot()
        self._rewrite_legacy = bool(parsed.get("legacy_keys"))
        if parsed["legacy"]:
            # Stubs an older ctx froze by position are not reapplied: the client
            # still holds every original block, so the cost is one cache rebuild
            # for a conversation that is resumed, never a wrong stub.
            self._degrade(
                "rescue_state_legacy_ordinals_ignored",
                f"{self._path.name} froze blocks by position; elisions restart by block id",
            )

    def _quarantine(self, path: Path) -> None:
        """Keep a damaged file for forensics instead of deleting it. An
        observe-only instance does not own the files, so it leaves them alone."""
        if self.observe_only:
            return
        try:
            os.replace(path, path.with_name(path.name + ".corrupt"))
        except OSError:
            pass

    def _load(self) -> None:
        if not self._path.exists() and not self._last_good_path.exists():
            return  # first run: empty state is the truth, nothing degraded
        try:
            self._adopt(self._parse_doc(self._path))
            return
        except FileNotFoundError:
            pass  # current file gone but a backup remains: recover below
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"
            self._quarantine(self._path)
            print(f"ctx rescue: unreadable {self._path.name} ({detail})", file=sys.stderr)
        try:
            self._adopt(self._parse_doc(self._last_good_path))
        except Exception as exc:
            if not isinstance(exc, FileNotFoundError):
                self._quarantine(self._last_good_path)
            # Epoch state is lost: stubs already sent are not reapplied, so the
            # client's original blocks go out again until a new epoch freezes them.
            self._degrade("rescue_state_reset", f"no usable {self._path.name} or {self._last_good_path.name}")
        else:
            self._degrade("rescue_state_recovered", f"restored from {self._last_good_path.name}")

    @staticmethod
    def _fsync_dir(directory: Path) -> None:
        _fsync_dir(directory)

    def _write_atomic(self, path: Path, data: bytes) -> None:
        tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        _atomic_write_shared(path, data, temp_path=tmp, fsync_directory=False)

    def _save(self) -> None:
        if self.observe_only:
            return
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            payload: dict[str, Any] = {
                "epochs": self._epochs,
                "elide_ids": self._elide_ids,
                "elide_tool_use_ids": self._elide_tool_use_ids,
            }
            if self._result_notes:
                payload["result_notes_by_id"] = self._result_notes
            if self._tool_use_notes:
                payload["tool_use_notes_by_id"] = self._tool_use_notes
            if self._result_evidence:
                payload["result_evidence_by_id"] = self._result_evidence
            if self._tool_use_evidence:
                payload["tool_use_evidence_by_id"] = self._tool_use_evidence
            if self._result_alts:
                payload["result_alternates_by_id"] = {
                    k: [list(e) for e in v] for k, v in self._result_alts.items()
                }
            if self._tool_use_alts:
                payload["tool_use_alternates_by_id"] = {
                    k: [list(e) for e in v] for k, v in self._tool_use_alts.items()
                }
            # Previous generation first: a torn or lost rescue.json then costs at
            # most the newest epoch, never the frozen ordinals stubs depend on.
            try:
                current = self._path.read_bytes()
                self._parse_text(current.decode("utf-8"))
            except Exception:
                current = None  # missing or already damaged: do not overwrite a good backup
            if current is not None:
                self._write_atomic(self._last_good_path, current)
            self._write_atomic(self._path, json.dumps(payload, sort_keys=True).encode("utf-8"))
            self._fsync_dir(self.state_dir)
        except OSError as exc:
            # In-memory state stays authoritative for this process; the disk copy is behind.
            self._degrade("rescue_state_save_failed", str(exc))

    def _wants_store(self) -> bool:
        return bool(
            self.store is None
            and self.workspace_id
            and self.workspace_id.startswith("ws_")
            and _is_private_state_dir(self.state_dir)
        )

    def store_unavailable(self) -> bool:
        """True when a workspace store is expected for blob handles but cannot be
        opened, so stubs fall back to file-backed addresses (still lossless)."""
        if not self._wants_store():
            return False
        try:
            from ctx.store import Store

            Store(self.workspace_id).close()
        except Exception:
            return True
        return False

    # ---------------------------------------------------------------- epochs
    def _new_ids(
        self, plan: EpochPlan, gone_tr: Any = (), gone_tu: Any = ()
    ) -> tuple[dict[str, str | None], dict[str, str | None], dict[tuple[str, str], str]]:
        """The plan's blocks as ``{id: note}`` for tool_results and tool_uses,
        leaving out ids already frozen, empty ids and ids that appear more than
        once in the transcript (freezing one would elide every copy); third, the
        evidence id of each that has one, keyed ``("r"|"u", id)``. A frozen id
        in ``gone_tr`` / ``gone_tu`` (none of its entries holds in this
        transcript: see :func:`_gone_ids`) counts as not frozen, up to
        :data:`MAX_FROZEN_ALTERNATES` later entries."""
        evidence: dict[tuple[str, str], str] = {}

        def pick(kind, ordinals, ids, notes, proofs, frozen, gone, alts):
            dup = {i for i, c in Counter(ids).items() if c > 1}
            out: dict[str, str | None] = {}
            for o in ordinals:
                tid = ids[o] if 0 <= o < len(ids) else ""
                if not tid or tid in dup:
                    continue
                if tid in frozen and not (
                    tid in gone and len(alts.get(tid, ())) < MAX_FROZEN_ALTERNATES
                ):
                    continue
                out[tid] = notes.get(o)
                if proofs.get(o):
                    evidence[(kind, tid)] = proofs[o]
            return out

        return (
            pick("r", plan.elide_tool_results, plan.tool_result_ids, plan.result_notes,
                 plan.result_evidence, self._elide_ids, gone_tr, self._result_alts),
            pick("u", plan.elide_tool_uses, plan.tool_use_ids, plan.tool_use_notes,
                 plan.tool_use_evidence, self._elide_tool_use_ids, gone_tu, self._tool_use_alts),
            evidence,
        )

    def _saving(
        self, kind: str, tid: str, block: dict, note: str | None, prefix: str, private: bool
    ) -> int | None:
        """:func:`_elision_saving`, memoized by id, note and size. Caller holds
        _LOCK."""
        memo = (kind, tid, note, _block_tokens(block))
        if memo in self._savings:
            self._savings.move_to_end(memo)
            return self._savings[memo]
        saved = _elision_saving(kind, block, note, prefix, private)
        self._savings[memo] = saved
        while len(self._savings) > _MAX_SAVINGS_MEMO:
            self._savings.popitem(last=False)
        return saved

    def _sent(self, messages: list[dict]) -> Callable[[str, str, dict], tuple | None] | None:
        """How the proxy sends ``messages``' frozen blocks, for the cache
        tracker (:func:`_message_parts`): a function of a block (kind "r" for a
        tool_result, "u" for a tool_use; its id; the block) that gives
        ``("stub", note)`` for one sent as a stub under that note, as
        :func:`apply_elision` would send it, and None for one sent as it is
        (not frozen, none of its entries holds here, or its stub would not be
        smaller). None when nothing is frozen. Valid until the frozen sets
        next change. Caller holds _LOCK."""
        if not self._elide_ids and not self._elide_tool_use_ids:
            return None
        tables = {
            "r": (self._elide_ids, self._result_notes, self._result_evidence, self._result_alts),
            "u": (self._elide_tool_use_ids, self._tool_use_notes, self._tool_use_evidence,
                  self._tool_use_alts),
        }
        prefix = _stub_prefix(self.state_dir)
        private = _is_private_state_dir(self.state_dir)
        present: list[set[str]] = []

        def sent(kind: str, tid: str, block: dict) -> tuple | None:
            frozen, notes, proofs, alts = tables[kind]
            if not tid or tid not in frozen:
                return None
            if not present:
                present.append(_tool_use_ids_in(messages))
            held, note = _entry_for(tid, notes, proofs, alts, present[0])
            if not held or not self._stubs(kind, tid, block, note, prefix, private):
                return None
            return ("stub", note)

        return sent

    def _planned_view(self, doc: dict, messages: list[dict]) -> tuple[_CacheView, bool]:
        """The request's :func:`_cache_view` as the frozen sets send it, and
        whether they send any of its blocks as a stub (if not, the view is
        that of the body as it comes). Caller holds _LOCK."""
        base = self._sent(messages)
        if base is None:
            return _cache_view(doc, messages, None), False
        stubbed = False

        def sent(kind: str, tid: str, block: dict) -> tuple | None:
            nonlocal stubbed
            form = base(kind, tid, block)
            if form is not None:
                stubbed = True
            return form

        return _cache_view(doc, messages, sent), stubbed

    def _stubs(
        self, kind: str, tid: str, block: dict, note: str | None, prefix: str, private: bool
    ) -> bool:
        """Whether the frozen block is sent as a stub (its stub is smaller; see
        :meth:`_saving`), memoized while its id is frozen. Caller holds
        _LOCK."""
        memo = (kind, tid, note, _block_tokens(block))
        got = self._stubbed.get(memo)
        if got is None:
            got = self._saving(kind, tid, block, note, prefix, private) is not None
            frozen = len(self._elide_ids) + len(self._elide_tool_use_ids)
            if len(self._stubbed) >= 2 * frozen + 64:
                ids = {"r": self._elide_ids, "u": self._elide_tool_use_ids}
                self._stubbed = {k: v for k, v in self._stubbed.items() if k[1] in ids[k[0]]}
                if len(self._stubbed) >= frozen + 32:
                    self._stubbed.clear()
            self._stubbed[memo] = got
        return got

    def _gone(self, messages: list[dict]) -> tuple[set[str], set[str]]:
        """The frozen ids none of whose entries holds in ``messages`` (see
        :func:`_gone_ids`), for tool_results and tool_uses. Caller holds _LOCK."""
        if not self._result_evidence and not self._tool_use_evidence:
            return set(), set()
        present = _tool_use_ids_in(messages)
        return (
            _gone_ids(self._elide_ids, self._result_evidence, self._result_alts, present),
            _gone_ids(self._elide_tool_use_ids, self._tool_use_evidence, self._tool_use_alts, present),
        )

    def _plan(self, messages: list[dict], *, dead_only: bool) -> EpochPlan:
        # The dead-content rules ignore keep_recent, so an unbounded keep_recent
        # leaves exactly them: superseded Reads and edits, resolved failed edits.
        return plan_epoch_details(
            messages,
            keep_recent=sys.maxsize if dead_only else self.keep_recent,
            min_block_bytes=self.min_block_bytes,
            superseded_min_bytes=self.superseded_min_bytes,
        )

    def _snapshot(self) -> None:
        """Immutable copies of the frozen sets for requests to read without the
        lock; rebuilt only when the sets change (an epoch, a load)."""
        self._frozen_view = (
            frozenset(self._elide_ids),
            frozenset(self._elide_tool_use_ids),
            dict(self._result_notes),
            dict(self._tool_use_notes),
            dict(self._result_evidence),
            dict(self._tool_use_evidence),
            {k: tuple(v) for k, v in self._result_alts.items()},
            {k: tuple(v) for k, v in self._tool_use_alts.items()},
        )

    def _freeze(
        self,
        new_tr: dict[str, str | None],
        new_tu: dict[str, str | None],
        evidence: dict[tuple[str, str], str] | None = None,
    ) -> list[tuple] | None:
        """Open one epoch. Notes and evidence are frozen ONLY for newly frozen
        ids, so stubs already sent stay byte-identical across epochs. An id
        frozen before (one :meth:`_new_ids` let through because none of its
        entries holds in this transcript) gains a later entry instead, so the
        stub a branch that still holds an earlier entry was sent stays
        byte-identical too. Returns what :meth:`_unfreeze` takes to undo the
        epoch, or None when it pruned older ids (they are not kept to put
        back)."""
        evidence = evidence or {}
        self._epochs += 1
        undo: list[tuple] | None = []
        entries = self._unsent[self._epochs] = {}
        for kind, new, frozen, notes, proofs, alts in (
            ("r", new_tr, self._elide_ids, self._result_notes, self._result_evidence, self._result_alts),
            ("u", new_tu, self._elide_tool_use_ids, self._tool_use_notes, self._tool_use_evidence,
             self._tool_use_alts),
        ):
            for tid, note in sorted(new.items()):
                proof = evidence.get((kind, tid))
                undo.append((frozen, notes, proofs, alts, tid, frozen.get(tid)))
                if tid in frozen:
                    alts.setdefault(tid, []).append((note or None, proof or None))
                    entries[(kind, tid)] = len(alts[tid])
                else:
                    entries[(kind, tid)] = 0
                    if note:
                        notes[tid] = note
                    if proof:
                        proofs[tid] = proof
                frozen[tid] = self._epochs  # pruning keeps the newest epochs' ids
        for frozen, notes, proofs, alts in (
            (self._elide_ids, self._result_notes, self._result_evidence, self._result_alts),
            (self._elide_tool_use_ids, self._tool_use_notes, self._tool_use_evidence, self._tool_use_alts),
        ):
            if len(frozen) > MAX_FROZEN_IDS:
                keep = sorted(frozen, key=lambda k: (-frozen[k], k))[:MAX_FROZEN_IDS]
                kept = set(keep)
                for tid in [k for k in frozen if k not in kept]:
                    del frozen[tid]
                    notes.pop(tid, None)
                    proofs.pop(tid, None)
                    alts.pop(tid, None)
                undo = None
                # A pruned id still in a live transcript goes back to verbatim:
                # one cache rebuild for that conversation, so say it once.
                self._degrade(
                    "rescue_frozen_ids_pruned",
                    f"kept the newest {MAX_FROZEN_IDS} frozen ids of a kind; older epochs' ids dropped",
                )
        if undo is None:
            tables = {"r": self._elide_ids, "u": self._elide_tool_use_ids}
            for epoch, given in list(self._unsent.items()):
                kept_ids = {key: i for key, i in given.items() if key[1] in tables[key[0]]}
                if kept_ids:
                    self._unsent[epoch] = kept_ids
                else:
                    del self._unsent[epoch]
        self._snapshot()
        self._save()
        return undo

    def _unfreeze(self, epoch: int, undo: list[tuple] | None) -> bool:
        """Undo ``epoch``, which the request that opened it went without (one
        of its blocks, or of an older unsent epoch's, could not be archived),
        if it is the newest epoch of any conversation (see
        :meth:`_settle_undos`) and no stub of it can have been sent: no request
        whose transcript holds one of its ids has gone out with its stubs, and
        none is in flight with them (requests of other conversations, or
        holding no frozen id, do not count). A later request then prices it
        again at its own transcript, bounded by the entries it may kill (a
        frozen epoch's stubs go out with the next request that archives,
        unpriced). True if undone. Caller holds _LOCK."""
        if (
            undo is None
            or epoch != self._epochs
            or self._sent_through >= epoch
            or any(held >= epoch for held in self._holding)
        ):
            return False
        for frozen, notes, proofs, alts, tid, before in reversed(undo):
            if before is None:
                del frozen[tid]
                notes.pop(tid, None)
                proofs.pop(tid, None)
            else:
                frozen[tid] = before
                alts[tid].pop()
                if not alts[tid]:
                    del alts[tid]
        self._unsent.pop(epoch, None)
        self._epochs -= 1
        self._snapshot()
        self._save()
        return True

    def _settle_undos(self) -> None:
        """Undo the wanted epochs, newest first, while the newest epoch is one
        of them and :meth:`_unfreeze` allows it: one whose undo was refused
        because a later epoch was open, or a request held it, is undone at
        the end of the request that undoes that later epoch or lets go of
        the last hold on it, whichever conversation's it is. One a request
        may have gone out with is no longer wanted. Caller holds _LOCK."""
        for epoch in [e for e in self._undo_wanted if e <= self._sent_through]:
            del self._undo_wanted[epoch]
        while self._epochs in self._undo_wanted:
            epoch = self._epochs
            if not self._unfreeze(epoch, self._undo_wanted[epoch]):
                break
            del self._undo_wanted[epoch]

    def _unsent_used(self, view: tuple, messages: list[dict]) -> list[tuple[int, str, str]]:
        """Each (epoch, "r"|"u", id) such that no request has gone out with
        stubs of the epoch, ``view`` (a frozen view) holds the id, and the
        transcript ``messages`` uses the entry the epoch gave it (see
        :func:`_entry_for`): a stub there is that epoch's. Caller holds _LOCK."""
        if not self._unsent:
            return []
        present = _tool_use_ids_in(messages)
        used = []
        for epoch, given in self._unsent.items():
            for (kind, tid), i in given.items():
                ids, proofs, alts = (view[0], view[4], view[6]) if kind == "r" else (view[1], view[5], view[7])
                if tid in ids and _entry_index(tid, proofs, alts, present) == i:
                    used.append((epoch, kind, tid))
        return used

    def _hold(self, messages: list[dict], view: tuple | None = None) -> int | None:
        """Count a request about to go with the frozen view (or ``view``, one
        with ids taken out) as holding the newest epoch among the frozen ids
        its transcript holds that the view has, and return it (None when it
        holds none): an epoch's stubs go only with a transcript that holds
        one of its ids, so another conversation's request, or one that holds
        no frozen id, carries none of them. Caller holds _LOCK."""
        present = _tool_use_ids_in(messages)
        held = max(
            (
                frozen.get(tid, 0)
                for frozen, ids in (
                    (self._elide_ids, None if view is None else view[0]),
                    (self._elide_tool_use_ids, None if view is None else view[1]),
                )
                for tid in present
                if ids is None or tid in ids
            ),
            default=0,
        ) or None
        if held is not None:
            self._holding[held] = self._holding.get(held, 0) + 1
        return held

    def _let_go(self, held: int, sent: int) -> None:
        """A request whose transcript holds frozen ids of epochs up to
        ``held`` (the newest of them) is done with its frozen view: it went
        out with stubs of epochs up to ``sent`` (the newest of those it sent;
        0 for none). Caller holds _LOCK."""
        left = self._holding[held] - 1
        if left:
            self._holding[held] = left
        else:
            del self._holding[held]
        self._sent_through = max(self._sent_through, sent)

    def _write_read_ratio(self, model: str, ttl: float | None, prompt_tokens: int) -> float:
        """Cache write price over cache read price for ``model``: the table's
        write rate is the 5-minute one, and a 1-hour write costs twice the
        base input price. A model the table does not match, or a price lookup
        that fails, gets at least :data:`UNPRICED_WRITE_READ_RATIO`, or
        :data:`UNPRICED_WRITE_READ_RATIO_1H` for an hour-long write."""
        hour = ttl is not None and ttl >= 3600
        floor = UNPRICED_WRITE_READ_RATIO_1H if hour else UNPRICED_WRITE_READ_RATIO
        try:
            if model not in self._prices:
                from ctx import pricing

                if self._price_table is None:
                    self._price_table = pricing.load_table(self.workspace_root)
                self._prices[model] = pricing.price_match(model, table=self._price_table)
            price, matched = self._prices[model]
            lc = price.long_context
            if lc is not None and prompt_tokens > lc.above_prompt_tokens:
                base_in, write, read = lc.input, lc.cache_write, lc.cache_read
            else:
                base_in, write, read = price.input, price.cache_write, price.cache_read
            if hour:
                write = 2.0 * base_in
            if read <= 0 or write <= 0:
                return floor
            ratio = write / read
            return ratio if matched else max(ratio, floor)
        except Exception:  # fail-open: price lookup must never stop rescue
            return floor

    @staticmethod
    def _first_key(messages: list[dict]) -> str:
        """The first message's identity, which an append-only transcript never
        changes. The client moves its cache breakpoints off the first message
        once the conversation grows, so ``cache_control`` is left out, and a
        string content counts the same as one text block."""
        first: Any = messages[0] if messages else None
        if isinstance(first, dict):
            content = first.get("content")
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            if isinstance(content, list):
                content = [
                    {k: v for k, v in b.items() if k != "cache_control"} if isinstance(b, dict) else b
                    for b in content
                ]
            first = {"role": first.get("role"), "content": content}
        raw = json.dumps(first, ensure_ascii=False, sort_keys=True) if messages else ""
        return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()[:20]

    @classmethod
    def _conversation_key(cls, doc: dict, messages: list[dict]) -> str:
        """A conversation's identity: its model (cache entries are per model)
        and its first message (:meth:`_first_key`)."""
        raw = f"{doc.get('model') or ''}\0{cls._first_key(messages)}".encode("utf-8", "surrogatepass")
        return hashlib.sha256(raw).hexdigest()[:20]

    def _evict(self, key: str, now: float) -> bool:
        """Drop one tracked conversation other than ``key``'s to make room:
        the least recently used one no entry of which may still live, so
        nothing it knew is lost; else the least recently used one no other
        tracked key shares the first message of (a helper call or a
        subagent's, rather than one model's of a transcript another model
        also sends, which bounds the other's cut: see :meth:`_kept`); else
        the least recently used. One dropped while an entry of it may live is
        remembered (:meth:`_lose`), and its key's next track counts what it
        dropped as never seen. A track with a request yet to be recorded is
        never dropped: what it holds is not known yet. False when there is
        none to drop. Caller holds _LOCK."""
        firsts: dict[str, int] = {}
        for other in self._convs.values():
            firsts[other.first] = firsts.get(other.first, 0) + 1
        dead = lone = oldest = None
        for k, other in self._convs.items():
            if k == key or other.inflight:
                continue
            until = other.until()
            if until is None or until < now:
                dead = k
                break
            if lone is None and firsts[other.first] == 1:
                lone = k
            if oldest is None:
                oldest = k
        if dead is not None:
            del self._convs[dead]
            return True
        old = lone if lone is not None else oldest
        if old is None:
            return False
        self._lose(old, self._convs.pop(old), now)
        if isinstance(self._evicted, set):
            self._evicted.add(old)
            if len(self._evicted) > _MAX_EVICTED_KEYS:
                self._evicted = True
        return True

    def _lose(self, key: str, track: _ConvTrack, now: float) -> None:
        """Remember a dropped track an entry of which may still live, for the
        other keys of its transcript, and for its own once recreated where it
        held an entry under a prefix other than the request's, or under one it
        cannot name (see :meth:`_kept`): the prefixes it held are remembered
        with it. Caller holds _LOCK."""
        until = track.until()
        if until is None or until < now:
            return
        top = track.top
        pres: frozenset[str] | None = None
        if not (track.blind or track.folded or track.hidden_live(now)):
            pres = frozenset(
                {pre for (_e, _ch, pre), x in track.entries.items() if now - x.maybe <= x.hi + COLD_MARGIN_S}
                | {pre for (_e, _ch, pre), (_lo, dies, _m, _hi) in track.gone.items() if now <= dies}
                | {pre for pre, (_e, dies) in track.forgot.items() if now <= dies}
            )
        old = self._lost.pop(key, None)
        if old is not None:
            until, top = max(until, old[1]), max(top, old[2])
            pres = None if pres is None or old[3] is None else pres | old[3]
        self._lost[key] = (track.first, until, top, pres)
        self._lost_by_first.setdefault(track.first, set()).add(key)
        if len(self._lost) > _MAX_LOST_TRACKS:
            for k in [k for k, (_f, t, _top, _p) in self._lost.items() if t < now]:
                self._found(k)
        while len(self._lost) > _MAX_LOST_TRACKS:
            k = next(iter(self._lost))
            self._lost_all = max(self._lost_all, self._lost[k][1])
            self._found(k)

    def _found(self, key: str) -> None:
        """Forget a dropped track: none of its entries may live any more, or
        it is one too many to remember (see :meth:`_lose`). Caller holds
        _LOCK."""
        lost = self._lost.pop(key, None)
        if lost is not None:
            keys = self._lost_by_first.get(lost[0])
            if keys is not None:
                keys.discard(key)
                if not keys:
                    del self._lost_by_first[lost[0]]

    def _previous_end(self, track: _ConvTrack, view: _CacheView) -> int:
        """Where the previous request of the transcript ``view`` describes
        ended, for the guess that an entry there is cached: the newest end, of
        the request's own (a retry) and the two before it (a request that
        appends one message to the transcript, such as a side question; the
        turn before), at which a track of the transcript (``track``'s, or one
        that shares its first message) saw a request of it; else the one
        before the request's own, which bounds both of the latter, or, once
        such a track forgot a request it saw, the request's own, which bounds
        all three: a forgotten request only makes the guess dearer."""
        n = len(view.chain) - 1
        kin = [track, *(o for o in self._convs.values() if o is not track and o.first == track.first)]
        for m in range(n, max(n - 2, 1) - 1, -1):
            if any((m, view.chain[m]) in o.seen for o in kin):
                return m
        return n if any(o.seen_lost for o in kin) else max(n - 1, 0)

    def _kept(self, key: str, track: _ConvTrack, view: _CacheView, now: float, cumpos: Any) -> int:
        """The newest end at which another request of the transcript ``view``
        describes, one that reads under another prefix, may read a live entry
        (0: none). Frozen blocks are stubbed under every model and prefix, so
        a cut also kills the entries the transcript holds under another model
        (a plan step, a ``/model`` switch) or under the same model with
        another fingerprint (a one-turn thinking or ``tool_choice`` change),
        and that request, which may come, would rebuild them. Measured from
        the request's breakpoints and its end, which stand for that
        request's. Such an entry may be:

        - a tracked one of the transcript, under any other prefix with the
          request's images and citation-enabled blocks, that may still live:
          the request's own key's (or one it dropped while it may live,
          :attr:`_ConvTrack.gone`), or another key's that shares its first
          message. Under other counts it serves no request that continues
          the transcript (they only come with its messages, and go with a
          stub), only a branch without them, which nothing else prices
          either: so an image's arrival, which leaves the request nothing to
          read, never stops its cut;
        - one another such key never saw (:class:`_Hidden`), or, if it
          dropped one that may live, one at the transcript's previous request
          (:meth:`_previous_end`) or, if older, the newest end that key reached, or at any of the
          request's breakpoints before that (where that end is out of their
          reach, an entry it dropped may still end at one); for the request's
          own key once it forgot an entry it dropped under another prefix
          that may live, one at any end up to the newest of one
          (:attr:`_ConvTrack.forgot`), the request's own included;
        - one another key the proxy dropped while one of its entries may live
          may hold (:meth:`_lose`; tracked again or not), or the request's own
          key if the dropped track may have held one under another prefix: at
          any end up to the newest it reached, the request's own included (the
          guess knows none of its requests, and it may have sent this one); or
          at the previous request for any once it has dropped too many to
          remember;
        - one the request's own key never saw, under any key, from before the
          proxy started: any it may hold of the request's own spans that began
          where the proxy had seen no request of the transcript past its first
          message (it cannot tell which model wrote them), those folded away
          while one may live (:attr:`_ConvTrack.folded`) included, and, past
          the few it remembers, any end up to the newest such a forgotten span
          reached; while the proxy has not yet run longer than any entry
          lives, and then only where a request under another prefix may have
          read one since (:attr:`_Hidden.readers`), as the read keeps it
          alive."""
        n = len(view.chain) - 1
        if n <= 0:
            return 0
        tops = sorted({n, *(b for b in view.ends if 0 < b <= n)})
        ends: set[int] = set()
        held: list[int] = []

        def previous() -> int:
            if not held:
                held.append(self._previous_end(track, view))
            return held[0]

        for other in self._convs.values():
            if other.first != track.first or (other.quiet(now) and not other.hidden_live(now)):
                continue
            own = other is track
            ends.update(
                e for (e, ch, pre), x in other.entries.items()
                if 0 < e <= n and view.chain[e] == ch and x.media == view.media
                and not (own and pre == view.prefix) and now - x.maybe <= x.hi + COLD_MARGIN_S
            )
            if own:
                # What the key dropped under another prefix while it may live
                # bounds the cut as it did while tracked.
                ends.update(
                    e for (e, ch, pre), (_lo, dies, media, _hi) in other.gone.items()
                    if 0 < e <= n and view.chain[e] == ch and media == view.media
                    and pre != view.prefix and now <= dies
                )
            young = now - self._started <= LONGEST_CACHE_TTL_S + COLD_MARGIN_S
            if not own and other.hidden:
                ends |= other.hidden_reads(view, now, cumpos, tops)[0]
            elif own and (other.hidden or other.folded):
                # The request's own spans from before the proxy started stand
                # for entries under any model, those folded away too; past
                # its first hour, only for those a request under another
                # prefix read since, which the read keeps alive.
                spans = [h for h in (*other.hidden, *other.folded) if young or _read_by_other(h.readers, view.prefix, now)]
                if spans:
                    ends |= other.hidden_reads(view, now, cumpos, tops, fresh=True, spans=spans)[0]
            if not own and not other.vouched(now):
                ends.update(min(previous(), other.top, b) for b in tops)
            elif own:
                # What the key forgot it dropped under another prefix, and
                # the spans from before the proxy started it forgot it folded:
                # one may sit at any end up to the newest, this request's own
                # included (it may be a retry of the one that wrote it).
                top = max((e for pre, (e, dies) in other.forgot.items() if pre != view.prefix and now <= dies), default=0)
                if other.folded_all is not None and (
                    (young and now - other.folded_all[0] <= LONGEST_CACHE_TTL_S + COLD_MARGIN_S)
                    or _read_by_other(other.folded_readers, view.prefix, now)
                ):
                    top = max(top, other.folded_all[1])
                if top:
                    ends.update(min(top, b) for b in tops)
        if self._lost_all >= now:
            ends.update(min(previous(), b) for b in tops)
        lost = self._lost_by_first.get(track.first)
        if lost:
            for k in [k for k in lost if self._lost[k][1] < now]:
                self._found(k)
            # The request's own key's dropped track counts when it may have
            # held an entry under another prefix.
            reach = [
                self._lost[k][2] for k in lost
                if k != key or (p := self._lost[k][3]) is None or p - {view.prefix}
            ]
            if reach:
                # The dropped track's requests are not in the guess
                # (:meth:`_previous_end`): one may have been this one (a
                # retry under another model) or gone past it.
                ends.update(min(max(reach), b) for b in tops)
        if not ends:
            return 0
        pos = cumpos()
        for e in sorted(ends, reverse=True):
            if 0 < e and any(e <= b and pos[b] - pos[e] <= CACHE_LOOKBACK_POSITIONS for b in tops):
                return e
        return 0

    def _break_even_epoch(
        self,
        doc: dict,
        messages: list[dict],
        window_pct: float | None,
        track: _ConvTrack,
        now: float,
        view: _CacheView,
        gone: tuple[set[str], set[str]] = (set(), set()),
        hidden: set[int] = frozenset(),  # type: ignore[assignment]
        keep: int = 0,
    ) -> tuple[
        dict[str, str | None], dict[str, str | None], dict[tuple[str, str], str],
        str | None, int | None, tuple[dict[int, tuple[float, float]], int | None], str | None,
    ]:
        """Decide this request's epoch in break-even mode. Returns the ids to
        freeze, their evidence (see _new_ids), the trigger, the first message the
        epoch changes, the tracked entries the request may read and the one
        it surely reads (see :meth:`_ConvTrack.record`; never the guessed one
        of a transcript not vouched for), and, when the epoch stubs an image or a
        citation-enabled block, the prefix fingerprint of the request as sent
        (it no longer reads the entries written before, and writes its own
        under that). ``gone``: see :meth:`_gone`. ``hidden``: the ends at which
        the request may read an entry the proxy never saw
        (:meth:`_ConvTrack.hidden_reads`). ``keep``: the newest entry a request
        of the transcript under another model or fingerprint may still read
        (:meth:`_kept`); the cache is not cold while there is one, and no cut
        kills it.

        Doubt never makes an epoch look cheaper: ``alive``, the entries the
        request may read without the epoch, counts every entry that may still
        live, and ``sure``, those a cut may read instead, only tracked ones
        that surely do. A request that caches no message reads nothing, and
        its transcript's next cached request, whose breakpoints are not known
        yet, pays for the cut: it opens only an epoch that costs nothing to
        rebuild (a cold cache) or the ceiling."""
        n = len(messages)
        ttls = view.ttls
        mine = track.mine(view)
        # An entry lives its time to live after the start of the last request
        # that read or wrote it; within COLD_MARGIN_S of that, its fate is
        # uncertain. A request that only may have read it leaves it uncertain.
        alive = sorted(e for e, x in mine.items() if now - x.maybe <= x.hi + COLD_MARGIN_S)
        sure = sorted(
            e for e, x in mine.items()
            if x.surely is not None and now - x.surely <= max(x.lo - COLD_MARGIN_S, 0.0)
        )
        # Cold: no tracked entry under the key may still live
        # (_ConvTrack.quiet), and the request may read no entry the proxy never
        # saw; one that caches no message leaves its next cached request to
        # read, so for it none of those may live at all. Nor may another
        # model's request of the transcript read one that a cut would kill.
        cold = track.quiet(now) and not (hidden if view.ends else track.hidden_live(now)) and not keep
        if hidden:
            # Entries the proxy never saw: never surely read, never recorded.
            alive = sorted({*alive, *hidden})
        if not cold and not track.vouched(now):
            # An entry that may live was dropped: assume the transcript's
            # previous request (_previous_end) is cached, as the request would read it without
            # the epoch. It is a guess: never surely read, and never recorded.
            alive = sorted({*alive, self._previous_end(track, view)})
        breakpoints = sorted(view.ends)
        positions: list[list[int]] = []

        def reads(limit: int) -> tuple[dict[int, tuple[float, float]], int | None]:
            """The tracked entries a request that reads the cache up to message
            ``limit`` may read, each with the longest shortest and longest
            lifetimes of the breakpoints within reach of it (one of them reads
            it), and the one it surely reads:
            the newest entry within reach of a breakpoint, when that is a
            tracked one (not the guess) that surely lives."""
            if cold or not breakpoints:
                return {}, None
            if not positions:
                positions.append(lay.cumpos if lay is not None else _cumpos(messages))
            pos = positions[0]
            within: dict[int, tuple[float, float]] = {}
            for e in alive:
                if e > limit:
                    continue
                by = [view.ends[b] for b in breakpoints if e <= b and pos[b] - pos[e] <= CACHE_LOOKBACK_POSITIONS]
                if by:
                    within[e] = (max(lo for lo, _ in by), max(hi for _, hi in by))
            if not within:
                return {}, None
            top = max(within)
            return (
                {e: ttl for e, ttl in within.items() if e in mine},
                top if top in mine and top in sure else None,
            )

        lay: _Layout | None = None
        t = self.threshold_pct
        known_pct = window_pct is not None
        old_ok = t > 0 and known_pct and window_pct >= t  # type: ignore[operator]
        must = t > 0 and known_pct and window_pct >= self.ceiling_pct  # type: ignore[operator]

        def none() -> tuple:
            return ({}, {}, {}, None, None, reads(n), None)

        if not (cold or must or breakpoints):
            return none()
        # The full plan already holds every dead block (those rules ignore keep_recent).
        cand_tr, cand_tu, cand_ev = self._new_ids(
            self._plan(messages, dead_only=not (old_ok or must)), *gone
        )
        if not cand_tr and not cand_tu:
            return none()
        lay = _layout(messages, self._elide_ids, self._elide_tool_use_ids, *gone)
        # Each candidate's saving as apply_elision would send it; one it would
        # send as it is never opens or joins an epoch.
        prefix = _stub_prefix(self.state_dir)
        private = _is_private_state_dir(self.state_dir)
        where: dict[tuple[str, str], tuple[int, int]] = {}
        # Stubbing an image or a citation-enabled block changes what every
        # message entry depends on: only a cold epoch, or the ceiling, takes
        # one, and the request then reads none of the entries written before.
        media: dict[tuple[str, str], list[int]] = {}
        for kind, cands, at in (("r", cand_tr, lay.tr_at), ("u", cand_tu, lay.tu_at)):
            for tid, note in cands.items():
                if tid not in at:
                    continue
                block = lay.blocks[(kind, tid)]
                saved = self._saving(kind, tid, block, note, prefix, private)
                if saved is not None:
                    where[(kind, tid)] = (at[tid][0], saved)
                    held = _media_of(block) if kind == "r" else None
                    if held is not None:
                        media[(kind, tid)] = held
        if not where:
            return none()

        def sent_prefix(keys: list[tuple[str, str]]) -> str | None:
            """The prefix fingerprint as sent once ``keys`` are stubbed, if they
            hold media."""
            held = [media[key] for key in keys if key in media]
            if not held:
                return None
            return _prefix_fingerprint(
                doc, (view.media[0] - sum(m[0] for m in held), view.media[1] - sum(m[1] for m in held))
            )

        def pick(keys) -> tuple[dict[str, str | None], dict[str, str | None], dict[tuple[str, str], str]]:
            keys = list(keys)
            return (
                {tid: cand_tr[tid] for (kind, tid) in keys if kind == "r"},
                {tid: cand_tu[tid] for (kind, tid) in keys if kind == "u"},
                {key: cand_ev[key] for key in keys if key in cand_ev},
            )

        if must:
            # The ceiling: the threshold plan, whatever it costs.
            cut = min(i for i, _k in where.values())
            post = sent_prefix(list(where))
            return (*pick(where), "cold" if cold else "ceiling", cut, ({}, None) if post else reads(cut), post)
        if not cold:
            where = {key: v for key, v in where.items() if key not in media}
        # Every block a cut freezes counts, a resolved failed edit that grows
        # included, so D is what the epoch really removes.
        savings: dict[int, int] = {}
        for i, k in where.values():
            savings[i] = savings.get(i, 0) + k
        if not any(k > 0 for k in savings.values()):
            return none()
        turns = sum(1 for m in messages if isinstance(m, dict) and m.get("role") == "assistant")
        horizon = min(turns, self.horizon)
        # The write price is that of the longest lifetime this request writes.
        longest = ttls[1] if ttls is not None else LONGEST_CACHE_TTL_S
        ratio = self._write_read_ratio(str(doc.get("model") or ""), longest, sum(lay.tokens))
        if cold:
            # Nothing is cached, so no cut rebuilds anything: the epoch pays
            # whenever what it removes is positive, and the cut that removes
            # most is best.
            got = break_even_cut(lay.tokens, lay.cumpos, [], savings, ratio=ratio, horizon=max(horizon, 1))
        elif horizon <= 0:
            return none()
        else:
            got = break_even_cut(
                lay.tokens, lay.cumpos, alive, savings, ratio=ratio, horizon=horizon, reusable=sure,
                anchors=breakpoints, keep=keep,
            )
        if got is None:
            return none()
        cut = got[1]
        keys = [key for key, (i, _k) in where.items() if i >= cut]
        post = sent_prefix(keys)
        return (*pick(keys), "cold" if cold else "break_even", cut, ({}, None) if post else reads(cut), post)

    def _record_sent(
        self,
        pending: tuple,
        doc: dict,
        messages: list[dict],
        planned: bool,
        sent_as: set[tuple[str, str]] | None = None,
    ) -> None:
        """Record a request with what it was sent as: the plan's view when its
        body went out as planned; with only the stubs ``sent_as`` names when
        some blocks' archives could not be written (those went as they are);
        else (no archive could be written, or nothing was elided after all)
        the body as it came. It reads and writes the entries of what it
        sends, not of the plan. An epoch it opened is undone if none of its
        stubs can have been sent (:meth:`_unfreeze`); else it stays frozen:
        its stubs go with the next request whose archive is written, and that
        one's view (its writes under the stubs) is recorded then."""
        key, track, view, now, maybe, surely, spans, unseen, cumpos = pending
        with _LOCK:
            track.inflight -= 1
            if not planned:
                base = self._sent(messages) if sent_as else None

                def only(kind: str, tid: str, block: dict) -> tuple | None:
                    return base(kind, tid, block) if base is not None and (kind, tid) in sent_as else None

                sent = _cache_view(doc, messages, only if base is not None else None)
                if sent.prefix != view.prefix or sent.chain != view.chain or sent.ends != view.ends:
                    unseen, spans = track.hidden_reads(sent, now, cumpos) if track.hidden else (set(), [])
                    if track.folded:
                        spans = [*spans, *track.hidden_reads(sent, now, cumpos, spans=track.folded)[1]]
                    maybe, surely = self._reads_as_sent(track, sent, now, unseen, cumpos)
                    view = sent
            track.record(view, now, maybe, surely, hidden=spans, unseen=unseen)
            if view.ends and "fallbacks" not in doc:
                # (With server-side fallbacks the response's usage may be
                # another model's: see note_cache_write.)
                last = max(view.ends)
                self._tls.wrote = (key, (last, view.chain[last], view.prefix), now, view.ends[last][0])

    def _reads_as_sent(
        self, track: _ConvTrack, view: _CacheView, now: float, unseen: set[int], cumpos: Any
    ) -> tuple[dict[int, tuple[float, float]], int | None]:
        """The tracked entries a request sent as ``view`` may read, and the
        one it surely reads, as :meth:`_break_even_epoch` finds them for a
        request it opens no epoch for (its ``reads``): within reach of a
        breakpoint, the newest of the entries that may live, those it never
        saw (``unseen``) and, in doubt, the previous request's guess."""
        if not view.ends:
            return {}, None
        mine = track.mine(view)
        alive = {e for e, x in mine.items() if now - x.maybe <= x.hi + COLD_MARGIN_S} | set(unseen)
        sure = {
            e for e, x in mine.items()
            if x.surely is not None and now - x.surely <= max(x.lo - COLD_MARGIN_S, 0.0)
        }
        if not track.vouched(now):
            alive.add(self._previous_end(track, view))
        pos = cumpos()
        within: dict[int, tuple[float, float]] = {}
        for e in alive:
            by = [t for b, t in view.ends.items() if e <= b and pos[b] - pos[e] <= CACHE_LOOKBACK_POSITIONS]
            if by:
                within[e] = (max(lo for lo, _ in by), max(hi for _, hi in by))
        if not within:
            return {}, None
        top = max(within)
        return {e: t for e, t in within.items() if e in mine}, top if top in mine and top in sure else None

    def maybe_rescue(
        self, body: bytes, window_pct: float | None
    ) -> tuple[bytes, int]:
        """Apply the frozen elision to a /messages request body; open a new
        epoch first when the trigger says so (see the class docstring). Returns
        (body, blocks_elided) — the original body on any parse problem. An
        observe-only instance (another proxy owns rescue.lock) never rewrites."""
        stats = {"skipped_not_smaller": 0, "store_errors": 0}
        self._tls.stats = stats
        self._tls.epoch = None
        self._tls.key = None
        self._tls.at = None
        self._tls.wrote = None
        self._tls.model = ""
        if self.observe_only:
            return body, 0
        # What the break-even tracker records of this request, once the body
        # it goes out with is known (see _record_sent).
        pending: tuple | None = None
        planned = False
        # The epoch this request opened, with its undo, and the newest epoch
        # whose stubs the frozen view it holds can put in its body
        # (break-even: see _unfreeze).
        opened: tuple[int, list[tuple] | None] | None = None
        took: int | None = None
        # The ids it went out with as stubs when only some of the plan's
        # could be (an archive write failed), else None.
        sent_as: set[tuple[str, str]] | None = None
        doc: Any = None
        messages: Any = None
        try:
            doc = json.loads(body)
            messages = doc.get("messages")
            if not isinstance(messages, list):
                return body, 0
            self._tls.model = str(doc.get("model") or "")
            key = self._conversation_key(doc, messages)
            with _LOCK:
                track = self._convs.pop(key, None) or _ConvTrack(first=self._first_key(messages))
                self._convs[key] = track  # most recently used last
                while len(self._convs) > _MAX_TRACKED_CONVERSATIONS and self._evict(key, self._clock()):
                    pass
                self._tls.key = key
                self._tls.at = (len(messages), _message_mark(messages[-1]) if messages else "")
                gone = self._gone(messages)
                if window_pct is None:
                    # This conversation's own last fullness (note_budget_pct),
                    # if this request extends the one it was measured on, else
                    # an estimate from the body as it will be sent: never
                    # another conversation's.
                    window_pct = track.pct_for(messages)
                if window_pct is None and self._estimate_budget is not None:
                    try:
                        budget = self._estimate_budget(str(doc.get("model") or ""))
                        if budget and budget > 0:
                            window_pct = 100.0 * _estimate_prompt_tokens(
                                doc, messages, self._elide_ids, self._elide_tool_use_ids, *gone
                            ) / budget
                    except Exception:  # fail-open: an estimate must never stop the request
                        window_pct = None
                if self.break_even:
                    now = self._clock()
                    if self._gaps is not None and (g := self._gaps()) != self._gap_count:
                        # Time may have passed that the clock did not count.
                        self._gap_count = g
                        for other in self._convs.values():
                            other.doubt()
                    view, stubbed = self._planned_view(doc, messages)
                    kept_track = isinstance(self._evicted, set) and key not in self._evicted
                    kin = (
                        [o for o in self._convs.values() if o is not track and o.first == track.first]
                        if kept_track
                        else []
                    )
                    track.note(
                        view,
                        now,
                        settled=kept_track and now - self._started > LONGEST_CACHE_TTL_S + COLD_MARGIN_S,
                        peers=tuple(o.seen for o in kin),
                        peer_spans=tuple(o.hidden for o in kin),
                        as_it_came=(lambda: _prefix_chain(messages)) if stubbed else None,
                    )
                    hidden: tuple[set[int], list[_Hidden]] = (set(), [])
                    held: list[list[int]] = []

                    def cumpos() -> list[int]:
                        if not held:
                            held.append(_cumpos(messages))
                        return held[0]

                    if track.hidden:
                        hidden = track.hidden_reads(view, now, cumpos)
                    # A span folded away that the request may read lives on
                    # as one kept apart does.
                    folds = track.hidden_reads(view, now, cumpos, spans=track.folded)[1] if track.folded else []
                    keep = self._kept(key, track, view, now, cumpos)
                    new_tr, new_tu, new_ev, trigger, cut, (maybe, surely), _post = self._break_even_epoch(
                        doc, messages, window_pct, track, now, view, gone, hidden[0], keep
                    )
                    if new_tr or new_tu:
                        opened = (self._epochs + 1, self._freeze(new_tr, new_tu, new_ev))
                        self._tls.epoch = trigger
                    else:
                        cut = None
                    if cut is not None:
                        # Its writes are under what it sends, the new stubs
                        # included, and so is every later request of a
                        # transcript that holds them, under any model: the
                        # entries past the cut match none of those.
                        view, stubbed = self._planned_view(doc, messages)
                    pending = (key, track, view, now, maybe, surely, [*hidden[1], *folds], hidden[0], cumpos)
                    track.inflight += 1
                    # A plan that stubs no block has the view of the body as
                    # it comes: nothing need be taken again once it is sent.
                    planned = not stubbed
                elif window_pct is not None and window_pct >= self.threshold_pct:
                    new_tr, new_tu, new_ev = self._new_ids(self._plan(messages, dead_only=False), *gone)
                    if new_tr or new_tu:
                        self._freeze(new_tr, new_tu, new_ev)
                        self._tls.epoch = "threshold"
                (elide_ids, elide_tool_use_ids, result_notes, tool_use_notes,
                 result_evidence, tool_use_evidence, result_alts, tool_use_alts) = self._frozen_view
                if self.break_even and (elide_ids or elide_tool_use_ids):
                    took = self._hold(messages)
            if not elide_ids and not elide_tool_use_ids:
                planned = True  # nothing frozen: the plan sends the body as it is
                return body, 0
            active_store = self.store
            owned_store = None
            if self._wants_store():
                try:
                    from ctx.store import Store

                    owned_store = Store(self.workspace_id)
                    active_store = owned_store
                except Exception:
                    active_store = None
                    stats["store_errors"] += 1  # file-backed stubs only; disclosed on the wire
            # Blocks whose bytes could not be archived go as they are; the
            # ids that go as stubs, and those that could not (see apply_elision).
            errors: list[OSError] = []
            sent_ids: set[tuple[str, str]] = set()
            unarchived: set[tuple[str, str]] = set()

            def elide(view: tuple) -> tuple[list[dict], int]:
                (v_tr, v_tu, v_rn, v_tn, v_re, v_te, v_ra, v_ta) = view
                return apply_elision(
                    messages,
                    set(),
                    self.state_dir,
                    store=active_store,
                    elide_ids=v_tr,
                    elide_tool_use_ids=v_tu,
                    result_notes_by_id=v_rn,
                    tool_use_notes_by_id=v_tn,
                    result_evidence_by_id=v_re,
                    tool_use_evidence_by_id=v_te,
                    result_alternates_by_id=v_ra,
                    tool_use_alternates_by_id=v_ta,
                    stats=stats,
                    compacted=self._compacted,
                    archive_errors=errors,
                    stubbed_out=sent_ids,
                    unarchived_out=unarchived,
                )

            whole = False
            # Whether blocks of the view went as they came on a later pass:
            # an epoch undone, or the unsent epochs' ids taken out.
            narrowed = False
            counted = dict(stats)
            view = (elide_ids, elide_tool_use_ids, result_notes, tool_use_notes,
                    result_evidence, tool_use_evidence, result_alts, tool_use_alts)
            try:
                new_messages, n = elide(view)
                retried = False
                while unarchived:
                    # The stubs of epochs none of whose stubs has gone out go
                    # together or not at all: sent in parts, each part would
                    # break the cache again where it starts. They go as they
                    # came if one of their blocks could not be archived, and
                    # go together with a later request that archives them
                    # all (an epoch whose stubs went out keeps them: only a
                    # block whose bytes could not be archived goes as it is).
                    again: tuple | None = None
                    with _LOCK:
                        used = self._unsent_used(view, messages)
                        if opened is not None and any(e == opened[0] and (k, t) in unarchived for e, k, t in used):
                            # The epoch this request opened is undone if none
                            # of its stubs can have gone out (this request's
                            # own hold does not count), and a later request
                            # prices it again at its own transcript.
                            if took is not None:
                                self._let_go(took, 0)
                            if self._unfreeze(*opened):
                                opened = None
                                self._tls.epoch = None  # no epoch was opened after all
                                again = view = self._frozen_view
                                narrowed = True
                                used = self._unsent_used(view, messages)
                            took = self._hold(messages) if took is not None else None
                        # An id an epoch froze again goes with that epoch
                        # only where this transcript uses the entry it gave
                        # it: an earlier entry went out with its own.
                        out = {(k, t) for _, k, t in used}
                        if any(key in unarchived for key in out):
                            again = view = (
                                view[0] - {t for k, t in out if k == "r"},
                                view[1] - {t for k, t in out if k == "u"},
                                *view[2:],
                            )
                            narrowed = True
                            if took is not None:
                                # It goes with none of those epochs' stubs, so
                                # it holds only those its view still has: the
                                # request that opened one may yet undo it.
                                self._let_go(took, 0)
                                took = self._hold(messages, view)
                        if again is None and not retried:
                            # An epoch that has gone out did so with a request
                            # that archived its blocks first: one this request
                            # could not write may be there now, and goes as a
                            # stub, as it went with that request.
                            again = view
                    if again is None:
                        break
                    retried = True
                    sent_ids.clear()
                    unarchived.clear()
                    stats.clear()
                    stats.update(counted)  # counted once, for the body that goes
                    new_messages, n = elide(again)
            except OSError as exc:
                errors.append(exc)  # none could be archived: the body goes as it came
                new_messages, n, whole = messages, 0, True
                sent_ids.clear()
            finally:
                if owned_store is not None:
                    try:
                        owned_store.close()
                    except Exception:
                        pass
            if errors and not (whole or unarchived or narrowed):
                # The pass once more found or wrote every blob it could not
                # write before: every block went as its stub, none as it
                # came, as if the first write had worked.
                errors.clear()
            if errors:
                # Lossless first: a block whose verbatim bytes could not be
                # archived is never stubbed. Said once per request.
                _bump(stats, "archive_errors")
                exc = errors[0]
                self._degrade(
                    "rescue_archive_write_failed",
                    f"{errno.errorcode.get(exc.errno or 0, 'OSError')}: {exc.strerror or exc}",
                )
                # What its response reports is the fullness of blocks sent as
                # they came, not of the stubs this conversation's requests go
                # with: none is recorded (see note_budget_pct).
                self._tls.at = None
            if took is not None or ((whole or narrowed) and opened is not None) or (sent_ids and self._unsent):
                with _LOCK:
                    if any(key in sent_ids for given in self._unsent.values() for key in given):
                        for epoch in {e for e, k, t in self._unsent_used(view, messages) if (k, t) in sent_ids}:
                            del self._unsent[epoch]  # its stubs go out with this request
                    if took is not None:
                        # The newest epoch whose stubs it went out with.
                        tables = {"r": self._elide_ids, "u": self._elide_tool_use_ids}
                        self._let_go(took, max((tables[k].get(t, 0) for k, t in sent_ids), default=0))
                        took = None
                    if (whole or narrowed) and opened is not None:
                        # None of its stubs went with this request: it is
                        # undone after all once no stub of it can have gone
                        # out and every later epoch is undone, here or at the
                        # end of the request that lets go of the last hold on
                        # it or undoes the epoch after it.
                        self._undo_wanted[opened[0]] = opened[1]
                    self._settle_undos()
                    if opened is not None and self._epochs < opened[0]:
                        self._tls.epoch = None  # no epoch was opened after all
            if stats.get("elided_dir_loose"):
                self._degrade(
                    "elided_dir_permissions",
                    "elided/ is group/other accessible and could not be tightened to 0700",
                )
            if n == 0:
                return body, 0
            out = json.dumps({**doc, "messages": new_messages}, ensure_ascii=False).encode("utf-8")
            if errors:
                sent_as = sent_ids  # neither the plan's view nor the body as it came
            else:
                planned = True
            return out, n
        except Exception:
            self._tls.at = None  # sent as it came (see the archive failure above)
            return body, 0
        finally:
            if took is not None:
                with _LOCK:
                    self._let_go(took, 0)
                    self._settle_undos()
            if pending is not None:
                try:
                    self._record_sent(pending, doc, messages, planned, sent_as)
                except Exception:  # fail-open: tracking must never stop the request
                    pass
