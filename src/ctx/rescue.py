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

from dataclasses import dataclass
import difflib
import errno
import hashlib
import json
import os
import posixpath
import re
import stat as _stat
import sys
import threading
import time
from pathlib import Path
from typing import Any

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


def _content_text(content: Any) -> str:
    """Canonical text of a tool_result content field (str or block list)."""
    if isinstance(content, str):
        return content
    return json.dumps(content, ensure_ascii=False, sort_keys=True)


def _canonical_json_bytes(obj: Any) -> bytes:
    """Deterministic canonical UTF-8 JSON bytes for content addressing."""
    return json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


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
    nbytes = len(text.encode("utf-8"))
    if note:
        if note.startswith("superseded_edit:"):
            basename = note[len("superseded_edit:"):]
            loc = _ref_location(
                sha, "txt", prefix, blob_ref=blob_ref, private=private, read_hint=True
            )
            return (
                f"[ctx rescue: tool_result elided ({nbytes} bytes, sha256:{short_id(sha)}) — "
                f"superseded by later edit to {basename}; pre-edit bytes {loc}]"
            )
        if note.startswith("superseded_read:"):
            basename = note[len("superseded_read:"):]
            loc = _ref_location(
                sha, "txt", prefix, blob_ref=blob_ref, private=private, read_hint=True
            )
            return (
                f"[ctx rescue: tool_result elided ({nbytes} bytes, sha256:{short_id(sha)}) — "
                f"superseded by later read of {basename}; prior bytes {loc}]"
            )
        if note.startswith("resolved_failed:"):
            clause = _format_note_clause(note)
            loc = _ref_location(
                sha, "txt", prefix, blob_ref=blob_ref, private=private, read_hint=True
            )
            return (
                f"[ctx rescue: tool_result elided ({nbytes} bytes, sha256:{short_id(sha)}) — "
                f"{clause}error bytes {loc}]"
            )

    head = head_line(text)
    head_part = f'first line: "{head}" — ' if head else ""
    if blob_ref:
        return (
            f"[ctx rescue: tool_result elided ({nbytes} bytes, sha256:{short_id(sha)}) — "
            f"{head_part}full content preserved verbatim as {blob_ref}; "
            f"retrieve with `ctx get {blob_ref}`]"
        )
    if private:
        return (
            f"[ctx rescue: tool_result elided ({nbytes} bytes, sha256:{short_id(sha)}) — "
            f"{head_part}full content preserved verbatim in private rescue archive "
            f"(elided/{sha}.txt); retrieve by sha256:{short_id(sha)}]"
        )
    return (
        f"[ctx rescue: tool_result elided ({nbytes} bytes, sha256:{short_id(sha)}) — "
        f"{head_part}full content preserved verbatim at "
        f"{prefix}/elided/{sha}.txt; read that file for any detail]"
    )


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
    for tu in tool_uses:
        if tu.paired_tr is None or tu.paired_tr.is_error:
            continue
        if tu.kind == "edit" and tu.is_mutating_edit:
            for p in tu.paths:
                if tu.seq > latest_success_edit_seq.get(p, -1):
                    latest_success_edit_seq[p] = tu.seq
        elif tu.kind == "read" and not tu.is_partial_read:
            for p in tu.paths:
                if tu.seq > latest_success_full_read_seq.get(p, -1):
                    latest_success_full_read_seq[p] = tu.seq

    effective_superseded_min = min(superseded_min_bytes, min_block_bytes)
    tr_cutoff = max(0, len(tool_results) - keep_recent)
    tu_cutoff = max(0, len(tool_uses) - keep_recent)

    elide_tr: list[int] = []
    result_notes: dict[int, str] = {}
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
                continue
            reread_path = next(
                (p for p in tu.paths if latest_success_full_read_seq.get(p, -1) > tu.seq),
                None,
            )
            if reread_path is not None:
                elide_tr.append(tr.tr_ordinal)
                result_notes[tr.tr_ordinal] = f"superseded_read:{_safe_basename(reread_path)}"
                continue

        # 3. Standard old large tool_result
        if tr.tr_ordinal < tr_cutoff and tr.size_bytes >= min_block_bytes:
            elide_tr.append(tr.tr_ordinal)

    elide_tu: list[int] = []
    tool_use_notes: dict[int, str] = {}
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
            continue

        # 3. Old bulky edit tool_use outside keep_recent
        if tu.tu_ordinal < tu_cutoff and tu.payload_bytes >= min_block_bytes:
            elide_tu.append(tu.tu_ordinal)

    return EpochPlan(
        elide_tool_results=tuple(elide_tr),
        elide_tool_uses=tuple(elide_tu),
        result_notes=result_notes,
        tool_use_notes=tool_use_notes,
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
    if os.name != "posix":
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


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


def _stage_blobs(items: list[tuple[Path, Path, str, bytes]]) -> list[_StagedBlob]:
    """Stage every blob, concurrently when there are several. Returns them all
    staged, or removes every temp file this call made and raises the first
    error. Temp names carry the flushing thread and the blob's index, so
    concurrent flushes and a sha queued twice (a .txt result and a .json edit
    input with the same bytes) never share one."""
    base = f"{os.getpid()}.{threading.get_ident()}"
    staged: list[_StagedBlob | None] = [None] * len(items)
    started = [False] * len(items)
    errors: list[BaseException] = []

    def stage(i: int) -> None:
        started[i] = True
        elided_dir, path, sha, raw = items[i]
        try:
            staged[i] = _stage_blob(elided_dir, path, sha, raw, f"{base}.{i}")
        except BaseException as exc:
            errors.append(exc)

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
        if errors:
            raise errors[0]
    except BaseException:
        for blob in staged:
            if blob is not None:
                try:
                    blob.tmp.unlink()
                except OSError:
                    pass
        raise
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

    def flush(self) -> None:
        """Make every queued blob durable. On any error, removes this batch's
        temp files, fsyncs the directory over any renames already made, and
        re-raises (the caller fails closed)."""
        if not self._pending and not self._verified:
            return
        items = [(edir, path, sha, raw) for path, (edir, sha, raw) in self._pending.items()]
        dirs = {edir for edir, _, _, _ in items} | {edir for edir, _ in self._verified.values()}
        started = time.time_ns()
        for edir in sorted({edir for edir, _, _, _ in items}):
            edir.mkdir(parents=True, exist_ok=True, mode=0o700)
        staged = _stage_blobs(items)
        renamed: list[_StagedBlob] = []
        try:
            for blob in staged:
                os.replace(blob.tmp, blob.path)
                renamed.append(blob)
        except BaseException:
            for blob in staged[len(renamed):]:
                try:
                    blob.tmp.unlink()
                except OSError:
                    pass
            for edir in sorted({blob.path.parent for blob in renamed}):
                _fsync_dir(edir)
            raise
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
    bytes. File errors propagate (the caller then forwards the body unchanged).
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
) -> tuple[list[dict], int]:
    """Replace the selected tool_result and edit tool_use blocks with stubs,
    persisting each block's verbatim bytes first. Returns
    ``(new_messages, blocks_elided)``. Pure with respect to the transcript:
    same input and frozen sets -> byte-identical output and byte-identical
    prefix as the transcript grows.

    A block whose stub would not be smaller than the bytes it replaces is left
    verbatim (a pure function of content, so still deterministic). ``stats``,
    when given, accumulates ``skipped_not_smaller`` and ``store_errors``."""
    elided_dir = Path(state_dir) / "elided"
    is_private = _is_private_state_dir(state_dir)
    prefix = _stub_prefix(state_dir)
    tu_set = elide_tool_use or set()
    tr_notes = result_notes or {}
    tu_notes = tool_use_notes or {}

    out_msgs: list[dict] = []
    tr_ordinal = 0
    tu_ordinal = 0
    n_elided = 0
    # Blobs this call must archive: written and fsynced together, below,
    # before any stub leaves this function.
    batch = _BlobBatch()
    if elide or tu_set:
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
                if tr_ordinal in elide:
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
                        note = tr_notes.get(tr_ordinal)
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
                            new_content.append(new_block)
                            n_elided += 1
                else:
                    new_content.append(block)
                tr_ordinal += 1
            elif btype == "tool_use":
                if tu_ordinal in tu_set:
                    name = str(block.get("name") or "")
                    orig_input = block.get("input")
                    tu_note = tu_notes.get(tu_ordinal)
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
                        compacted_input, changed = _compact_edit_input(
                            name,
                            orig_input,
                            sha,
                            prefix,
                            blob_ref=blob_ref,
                            private=is_private,
                            note=tu_note,
                        )
                        if (
                            changed
                            and not force_stub
                            and len(_canonical_json_bytes(compacted_input)) >= len(raw_bytes)
                        ):
                            _bump(stats, "skipped_not_smaller")
                            new_content.append(block)
                        elif changed:
                            new_block = dict(block)
                            new_block["input"] = compacted_input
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
    batch.flush()  # raises like a direct write: the caller fails closed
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


class RescueState:
    """Epoch bookkeeping shared across proxy handler threads. Epochs only
    ever accumulate; each freezes elision sets by tool_result and edit
    tool_use ordinal along with immutable per-ordinal notes."""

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
    ) -> None:
        self.state_dir = Path(state_dir)
        self.threshold_pct = float(threshold_pct)
        self.keep_recent = int(keep_recent)
        self.min_block_bytes = int(min_block_bytes)
        self.superseded_min_bytes = int(superseded_min_bytes)
        self.store = store
        self.workspace_id = workspace_id
        self._path = self.state_dir / "rescue.json"
        self._last_good_path = self.state_dir / "rescue.last_good.json"
        self._elide: set[int] = set()
        self._elide_tool_use: set[int] = set()
        self._result_notes: dict[int, str] = {}
        self._tool_use_notes: dict[int, str] = {}
        self._epochs = 0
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

    @property
    def last_stats(self) -> dict[str, int]:
        """Counters from this thread's latest ``maybe_rescue`` call
        (``skipped_not_smaller``, ``store_errors``; plus ``archive_errors`` only when
        an archive write failed); the first two are zero when idle."""
        stats = getattr(self._tls, "stats", None)
        return dict(stats) if stats else {"skipped_not_smaller": 0, "store_errors": 0}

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
        Missing keys are fine (older files predate elide_tool_use and notes)."""
        doc = json.loads(text)
        if not isinstance(doc, dict):
            raise ValueError("rescue state is not a JSON object")
        return {
            "elide": {int(x) for x in doc.get("elide") or []},
            "elide_tool_use": {int(x) for x in doc.get("elide_tool_use") or []},
            "result_notes": {int(k): str(v) for k, v in (doc.get("result_notes") or {}).items()},
            "tool_use_notes": {int(k): str(v) for k, v in (doc.get("tool_use_notes") or {}).items()},
            "epochs": int(doc.get("epochs") or 0),
        }

    @classmethod
    def _parse_doc(cls, path: Path) -> dict[str, Any]:
        return cls._parse_text(path.read_text(encoding="utf-8"))

    def _adopt(self, parsed: dict[str, Any]) -> None:
        self._elide = parsed["elide"]
        self._elide_tool_use = parsed["elide_tool_use"]
        self._result_notes = parsed["result_notes"]
        self._tool_use_notes = parsed["tool_use_notes"]
        self._epochs = parsed["epochs"]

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
            # Epoch state is lost: earlier stubs keep their bytes (they are in the
            # transcript already) but new epochs may freeze different ordinals.
            self._degrade("rescue_state_reset", f"no usable {self._path.name} or {self._last_good_path.name}")
        else:
            self._degrade("rescue_state_recovered", f"restored from {self._last_good_path.name}")

    @staticmethod
    def _fsync_dir(directory: Path) -> None:
        _fsync_dir(directory)

    def _write_atomic(self, path: Path, data: bytes) -> None:
        tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            with open(tmp, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    def _save(self) -> None:
        if self.observe_only:
            return
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            payload: dict[str, Any] = {
                "epochs": self._epochs,
                "elide": sorted(self._elide),
                "elide_tool_use": sorted(self._elide_tool_use),
            }
            if self._result_notes:
                payload["result_notes"] = {
                    str(k): v for k, v in sorted(self._result_notes.items())
                }
            if self._tool_use_notes:
                payload["tool_use_notes"] = {
                    str(k): v for k, v in sorted(self._tool_use_notes.items())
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

    def maybe_rescue(
        self, body: bytes, window_pct: float | None
    ) -> tuple[bytes, int]:
        """Apply the current epoch's elision to a /messages request body; open
        a new epoch first when pressure has crossed the threshold. Returns
        (body, blocks_elided) — the original body on any parse problem. An
        observe-only instance (another proxy owns rescue.lock) never rewrites."""
        stats = {"skipped_not_smaller": 0, "store_errors": 0}
        self._tls.stats = stats
        if self.observe_only:
            return body, 0
        try:
            doc = json.loads(body)
            messages = doc.get("messages")
            if not isinstance(messages, list):
                return body, 0
            with _LOCK:
                if (
                    window_pct is not None
                    and window_pct >= self.threshold_pct
                ):
                    plan = plan_epoch_details(
                        messages,
                        keep_recent=self.keep_recent,
                        min_block_bytes=self.min_block_bytes,
                        superseded_min_bytes=self.superseded_min_bytes,
                    )
                    new_tr = set(plan.elide_tool_results) - self._elide
                    new_tu = set(plan.elide_tool_uses) - self._elide_tool_use
                    if new_tr or new_tu:
                        # Freeze notes ONLY for newly-frozen ordinals so already-
                        # frozen prefix stubs remain byte-identical across epochs.
                        for o in new_tr:
                            if o in plan.result_notes:
                                self._result_notes[o] = plan.result_notes[o]
                        for o in new_tu:
                            if o in plan.tool_use_notes:
                                self._tool_use_notes[o] = plan.tool_use_notes[o]
                        self._elide |= new_tr
                        self._elide_tool_use |= new_tu
                        self._epochs += 1
                        self._save()
                elide = set(self._elide)
                elide_tool_use = set(self._elide_tool_use)
                result_notes = dict(self._result_notes)
                tool_use_notes = dict(self._tool_use_notes)
            if not elide and not elide_tool_use:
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
            try:
                new_messages, n = apply_elision(
                    messages,
                    elide,
                    self.state_dir,
                    store=active_store,
                    elide_tool_use=elide_tool_use,
                    result_notes=result_notes,
                    tool_use_notes=tool_use_notes,
                    stats=stats,
                )
            except OSError as exc:
                # The verbatim archive could not be written, so nothing may be
                # elided: fail closed (forward the body unchanged) but say so.
                _bump(stats, "archive_errors")
                self._degrade(
                    "rescue_archive_write_failed",
                    f"{errno.errorcode.get(exc.errno or 0, 'OSError')}: {exc.strerror or exc}",
                )
                return body, 0
            finally:
                if owned_store is not None:
                    try:
                        owned_store.close()
                    except Exception:
                        pass
            if stats.get("elided_dir_loose"):
                self._degrade(
                    "elided_dir_permissions",
                    "elided/ is group/other accessible and could not be tightened to 0700",
                )
            if n == 0:
                return body, 0
            doc["messages"] = new_messages
            return json.dumps(doc, ensure_ascii=False).encode("utf-8"), n
        except Exception:
            return body, 0
