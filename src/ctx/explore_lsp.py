"""Automatic warm-LSP exploration enrichment for PostToolUse Read and Grep.

This module sits outside the canonical digest path: it never alters
``digest_output`` bytes or identity. Instead, on exploration calls (`Read`,
`Grep`, `rg`/`grep`), it:

1. Triggers non-blocking background LSP warmup on the first code read or grep so
   the broker is warm before the agent edits.
2. When a warm broker is already listening, enriches bare-identifier searches
   and focused/diagnostic reads via compact sideband cards (<= 760 bytes) with
   strict per-session deduplication invalidated on workspace edits.
3. Emits 0 bytes on clean reads, non-identifier queries, missing servers, or
   repeated unchanged lookups.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import threading
import time
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Any

from ctx import lsp, task_context
from ctx.read_delta import _default_redaction, safe_workspace_rel
from ctx.sessiondir import LEDGER_DIR_NAME, session_reads_dir
from ctx.skeleton import language_for
from ctx.textutil import clip_redacting, sanitize_for_model
from ctx.workspace import Workspace, WorkspaceError, resolve_workspace

LEDGER_FILENAME = "explore-lsp.json"
MAX_CARD_BYTES = 760
DEFAULT_BUDGET_S = 0.30
DEDUP_TTL_S = 1800.0
MAX_DEDUP_ENTRIES = 128
PENDING_TTL_S = 15.0
_MAX_FILE_BYTES = 2 * 1024 * 1024
_MAX_SCAN_FILE_BYTES = 256 * 1024
_MAX_CONTENT_LINES = 120
_MAX_SCAN_FILES = 6
_DEF_PREFIX_LOOKBACK = 128
_MAX_SCAN_HITS = 24
_LOCK = threading.Lock()
_WARM_PRIORITY_SUBDIRS = ("src", "lib", "pkg", "app", ".")
_WARM_SKIP_DIRS = frozenset({
    ".git", "node_modules", ".venv", "venv", "__pycache__", ".ctx",
    LEDGER_DIR_NAME, "dist", "build", "target", ".tox", ".mypy_cache",
    ".pytest_cache", ".ruff_cache",
})
_WARM_SCAN_CAP = 200

_DISABLED_VALUES = frozenset({"0", "off", "false", "no"})
_GREP_LINE_RE = re.compile(r"^(.+?):(\d+):(?:\d+:)?(.*)$")
_LINE_ONLY_RE = re.compile(r"^(\d+):(.*)$")
_IMPORT_LINE_RE = re.compile(
    r"^\s*(?:from\s+\S+\s+import\b|import\s+\S+|use\s+\S+|require\(|#include\b)"
)
_DEF_PREFIX_RE = re.compile(
    r"(?:^|\s)(?:"
    r"(?:async\s+)?def"
    r"|class"
    r"|(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function\*?|interface|type|enum|const|let|var)"
    r"|func(?:\s+\([^)]{0,80}\))?"
    r"|(?:pub(?:\([^)]{0,40}\))?\s+)?(?:async\s+)?(?:unsafe\s+)?(?:extern(?:\s+\"[^\"]{0,24}\")?\s+)?(?:fn|struct|enum|trait|type|const|static|mod)"
    r"|protocol|fun"
    r")\s+$"
)
_IDENT_EXACT_RE = re.compile(r"^[A-Za-z_]\w{2,}$")
_TEST_PART_RE = re.compile(r"(?:^|/)(?:tests?|__tests__)(?:/|$)")
_TEST_FILE_RE = re.compile(r"(?:^test_.*\.py$|_test\.(?:py|go|rs|ts|tsx|js|jsx)$|\.(?:test|spec)\.[A-Za-z0-9]+$)")


@dataclass(frozen=True)
class GrepHit:
    """Resolved workspace code hit candidate for warm LSP symbol exploration."""

    rel: str
    line: int
    col: int
    text: str
    is_def_like: bool
    is_test: bool
    is_comment: bool


def budget_seconds() -> float:
    """Configured per-hook warm LSP budget in seconds, clamped to [0.03, 0.80]."""
    raw = os.environ.get("CTX_EXPLORE_LSP_BUDGET_MS", "").strip()
    if not raw:
        return DEFAULT_BUDGET_S
    try:
        ms = float(raw)
    except ValueError:
        return DEFAULT_BUDGET_S
    ms = max(30.0, min(800.0, ms))
    return ms / 1000.0


def lsp_env_disabled() -> bool:
    """Return True if LSP or exploration enrichment is explicitly disabled via env."""
    if os.environ.get("CTX_LSP", "").strip().lower() in _DISABLED_VALUES:
        return True
    return os.environ.get("CTX_EXPLORATION_LSP", "").strip().lower() in _DISABLED_VALUES


# ------------------------------------------------------------------ ledger
def _default_ledger() -> dict[str, Any]:
    return {"edit_epoch": 0, "seen": {}, "pending_ephemeral": None}


def _read_ledger_unlocked(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.loads(fh.read(262144))
    except (OSError, ValueError, json.JSONDecodeError):
        return _default_ledger()
    if not isinstance(doc, dict):
        return _default_ledger()
    epoch = doc.get("edit_epoch", 0)
    seen = doc.get("seen", {})
    pending = doc.get("pending_ephemeral")
    return {
        "edit_epoch": int(epoch) if isinstance(epoch, int) and not isinstance(epoch, bool) and epoch >= 0 else 0,
        "seen": (
            {str(k): float(v) for k, v in seen.items() if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool)}
            if isinstance(seen, dict)
            else {}
        ),
        "pending_ephemeral": pending if isinstance(pending, dict) else None,
    }


def _prune_seen(seen: dict[str, float], now: float) -> dict[str, float]:
    fresh = {k: v for k, v in seen.items() if now - v <= DEDUP_TTL_S}
    if len(fresh) <= MAX_DEDUP_ENTRIES:
        return fresh
    ordered = sorted(fresh.items(), key=lambda kv: kv[1], reverse=True)[:MAX_DEDUP_ENTRIES]
    return dict(ordered)


def _write_ledger_unlocked(path: str, doc: dict[str, Any]) -> None:
    parent = os.path.dirname(path)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.{os.urandom(4).hex()}"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(doc))
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _update_ledger(ws_root: str, mutator) -> Any:
    path = session_reads_dir(str(ws_root), LEDGER_FILENAME)
    with _LOCK:
        if os.name == "posix":
            import fcntl

            try:
                os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
                with open(f"{path}.lock", "a", encoding="utf-8") as lock_fh:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                    try:
                        doc = _read_ledger_unlocked(path)
                        result, changed = mutator(doc)
                        if changed:
                            _write_ledger_unlocked(path, doc)
                        return result
                    finally:
                        try:
                            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                        except OSError:
                            pass
            except OSError:
                pass
        doc = _read_ledger_unlocked(path)
        result, changed = mutator(doc)
        if changed:
            _write_ledger_unlocked(path, doc)
        return result


def _current_epoch(ws_root: str) -> int:
    path = session_reads_dir(str(ws_root), LEDGER_FILENAME)
    with _LOCK:
        return _read_ledger_unlocked(path)["edit_epoch"]


def _was_seen(ws_root: str, key: str) -> bool:
    path = session_reads_dir(str(ws_root), LEDGER_FILENAME)
    now = time.time()
    with _LOCK:
        doc = _read_ledger_unlocked(path)
    ts = doc["seen"].get(key)
    return ts is not None and (now - ts) <= DEDUP_TTL_S


def _mark_seen(ws_root: str, key: str) -> None:
    now = time.time()

    def _mut(doc: dict[str, Any]) -> tuple[None, bool]:
        seen = _prune_seen(doc["seen"], now)
        seen[key] = round(now, 3)
        doc["seen"] = _prune_seen(seen, now)
        return None, True

    try:
        _update_ledger(ws_root, _mut)
    except OSError:
        pass


def bump_edit_epoch(ws_root: str, session_id: str = "") -> None:
    """Invalidate exploration LSP dedup state after a workspace edit."""
    _ = session_id
    now = time.time()

    def _mut(doc: dict[str, Any]) -> tuple[None, bool]:
        doc["edit_epoch"] = int(doc.get("edit_epoch", 0)) + 1
        doc["seen"] = _prune_seen(doc["seen"], now)
        return None, True

    try:
        _update_ledger(ws_root, _mut)
    except OSError:
        pass


def stage_ephemeral(ws_root: str, session_id: str, text: str) -> None:
    """Store one-shot exploration LSP context for Antigravity PreInvocation."""
    clean = text.strip()
    if not clean:
        return
    now = time.time()

    def _mut(doc: dict[str, Any]) -> tuple[None, bool]:
        doc["pending_ephemeral"] = {
            "session_id": str(session_id or ""),
            "ts": round(now, 3),
            "text": clean,
        }
        return None, True

    try:
        _update_ledger(ws_root, _mut)
    except OSError:
        pass


def drain_ephemeral(ws_root: str, session_id: str = "") -> str | None:
    """Atomically return and clear staged Antigravity PreInvocation LSP context."""
    now = time.time()
    want_sid = str(session_id or "")

    def _mut(doc: dict[str, Any]) -> tuple[str | None, bool]:
        pending = doc.get("pending_ephemeral")
        if not isinstance(pending, dict):
            return None, False
        doc["pending_ephemeral"] = None
        ts = pending.get("ts")
        text = pending.get("text")
        stored_sid = str(pending.get("session_id") or "")
        if not isinstance(ts, (int, float)) or isinstance(ts, bool):
            return None, True
        if now - float(ts) > PENDING_TTL_S:
            return None, True
        if want_sid and stored_sid and stored_sid != want_sid:
            return None, True
        if not isinstance(text, str) or not text.strip():
            return None, True
        return text, True

    try:
        return _update_ledger(ws_root, _mut)
    except OSError:
        return None


# ------------------------------------------------------------------ helpers
def _utf16_col_1based(line_text: str, symbol: str) -> int | None:
    m = re.search(rf"\b{re.escape(symbol)}\b", line_text)
    if m is None:
        return None
    prefix = line_text[: m.start()]
    return 1 + len(prefix.encode("utf-16-le", "replace")) // 2


def _is_def_line(line_text: str, symbol: str) -> bool:
    m = re.search(rf"\b{re.escape(symbol)}\b", line_text)
    if m is None:
        return False
    before = line_text[: m.start()]
    if len(before) > _DEF_PREFIX_LOOKBACK:
        before = before[-_DEF_PREFIX_LOOKBACK:]
    return bool(_DEF_PREFIX_RE.search(before))


def _is_comment_line(line_text: str) -> bool:
    s = line_text.lstrip()
    return s.startswith(("#", "//", "/*", "*", "--", '"""', "'''"))


def _is_test_path(rel: str) -> bool:
    norm = rel.replace("\\", "/")
    base = os.path.basename(norm)
    return bool(_TEST_PART_RE.search(norm) or _TEST_FILE_RE.search(base))


def _safe_code_rel(ws: Workspace, raw_path: str) -> tuple[str, Path] | None:
    if language_for(raw_path) is None:
        return None
    rel = safe_workspace_rel(ws.root, raw_path, ws=ws)
    if rel is None or language_for(rel) is None:
        return None
    link_path = ws.root / rel
    try:
        if link_path.is_symlink():
            return None
        abs_path = ws.confine(rel, must_exist=True)
        if abs_path.is_symlink() or not abs_path.is_file():
            return None
        real_rel = ws.relativize(abs_path)
        if ws.is_ignored(rel) or ws.is_ignored(real_rel):
            return None
        if abs_path.stat().st_size > _MAX_FILE_BYTES:
            return None
    except (WorkspaceError, OSError):
        return None
    return rel, abs_path


def _read_lines_cached(
    cache: dict[str, list[str] | None], abs_path: Path, rel: str
) -> list[str] | None:
    if rel in cache:
        return cache[rel]
    try:
        raw = abs_path.read_bytes()
    except OSError:
        cache[rel] = None
        return None
    if len(raw) > _MAX_FILE_BYTES or raw.find(b"\x00", 0, 8192) != -1:
        cache[rel] = None
        return None
    lines = lsp.lsp_splitlines(raw.decode("utf-8", "replace"), keepends=False)
    cache[rel] = lines
    return lines


def _hint_from_tool_input(
    ws: Workspace, tool_input: dict[str, Any]
) -> tuple[tuple[str, Path] | None, str | None]:
    hint_raw: str | None = None
    for k in ("path", "file_path", "filePath", "SearchPath", "SearchDirectory"):
        v = tool_input.get(k)
        if isinstance(v, str) and v.strip():
            hint_raw = v.strip()
            break
    if hint_raw is None:
        cmd = ""
        for ck in ("command", "CommandLine", "Command", "cmd"):
            cv = tool_input.get(ck)
            if isinstance(cv, str) and cv.strip():
                cmd = cv
                break
        if cmd:
            try:
                argv = shlex.split(cmd)
            except ValueError:
                argv = cmd.split()
            for arg in reversed(argv[1:]):
                if arg.startswith("-") or arg in (".", "./"):
                    continue
                if language_for(arg) is not None or "/" in arg or "\\" in arg:
                    hint_raw = arg
                    break
    hint_safe = _safe_code_rel(ws, hint_raw) if hint_raw else None
    hint_dir: str | None = None
    if hint_raw and hint_safe is None:
        dir_rel = safe_workspace_rel(ws.root, hint_raw, ws=ws)
        if dir_rel:
            hint_dir = dir_rel.rstrip("/")
    return hint_safe, hint_dir


def _extract_grep_content_hits(
    ws: Workspace,
    symbol: str,
    tool_input: dict[str, Any],
    content_text: str,
) -> list[GrepHit]:
    hits: list[GrepHit] = []
    line_cache: dict[str, list[str] | None] = {}
    hint_safe, hint_dir = _hint_from_tool_input(ws, tool_input)
    heading_safe: tuple[str, Path] | None = None

    seen_coords: set[tuple[str, int]] = set()
    for raw_line in islice(content_text.splitlines(), _MAX_CONTENT_LINES):
        raw_rel: str | None = None
        line_no: int | None = None
        matched_text = ""

        m = _GREP_LINE_RE.match(raw_line)
        if m:
            raw_rel = m.group(1)
            line_no = int(m.group(2))
            matched_text = m.group(3)
        else:
            ml = _LINE_ONLY_RE.match(raw_line)
            active_hint = heading_safe or hint_safe
            if ml and active_hint is not None:
                raw_rel = active_hint[0]
                line_no = int(ml.group(1))
                matched_text = ml.group(2)
            elif not raw_line.strip():
                heading_safe = None
                continue
            else:
                cand_heading = raw_line.strip()
                if language_for(cand_heading) is not None:
                    resolved_h = _safe_code_rel(ws, cand_heading)
                    if resolved_h is None and hint_dir and not os.path.isabs(cand_heading):
                        resolved_h = _safe_code_rel(ws, f"{hint_dir}/{cand_heading}")
                    heading_safe = resolved_h
                continue

        if raw_rel is None or line_no is None or line_no < 1:
            continue
        safe = _safe_code_rel(ws, raw_rel)
        if safe is None and hint_dir and not os.path.isabs(raw_rel):
            safe = _safe_code_rel(ws, f"{hint_dir}/{raw_rel}")
        if safe is None:
            continue
        rel, abs_path = safe
        if (rel, line_no) in seen_coords:
            continue
        lines = _read_lines_cached(line_cache, abs_path, rel)
        if lines is None or line_no > len(lines):
            continue
        actual_line = lines[line_no - 1]
        col = _utf16_col_1based(actual_line, symbol)
        if col is None:
            # Guard against shifted/truncated line text in tool stdout.
            col = _utf16_col_1based(matched_text, symbol)
            if col is None:
                continue
        seen_coords.add((rel, line_no))
        hits.append(
            GrepHit(
                rel=rel,
                line=line_no,
                col=col,
                text=actual_line.strip(),
                is_def_like=_is_def_line(actual_line, symbol),
                is_test=_is_test_path(rel),
                is_comment=_is_comment_line(actual_line),
            )
        )
        if len(hits) >= _MAX_SCAN_HITS:
            break
    return hits


def _extract_grep_file_hits(
    ws: Workspace,
    symbol: str,
    filenames: list[Any],
) -> list[GrepHit]:
    hits: list[GrepHit] = []
    sym_re = re.compile(rf"\b{re.escape(symbol)}\b")
    scanned = 0
    for item in filenames:
        if not isinstance(item, str) or not item.strip():
            continue
        safe = _safe_code_rel(ws, item.strip())
        if safe is None:
            continue
        rel, abs_path = safe
        try:
            if abs_path.stat().st_size > _MAX_SCAN_FILE_BYTES:
                continue
            raw = abs_path.read_bytes()
        except OSError:
            continue
        if raw.find(b"\x00", 0, 8192) != -1:
            continue
        scanned += 1
        lines = lsp.lsp_splitlines(raw.decode("utf-8", "replace"), keepends=False)
        is_test = _is_test_path(rel)
        for idx, line_text in enumerate(lines, start=1):
            if sym_re.search(line_text) is None:
                continue
            col = _utf16_col_1based(line_text, symbol)
            if col is None:
                continue
            hits.append(
                GrepHit(
                    rel=rel,
                    line=idx,
                    col=col,
                    text=line_text.strip(),
                    is_def_like=_is_def_line(line_text, symbol),
                    is_test=is_test,
                    is_comment=_is_comment_line(line_text),
                )
            )
            if len(hits) >= _MAX_SCAN_HITS:
                return hits
        if scanned >= _MAX_SCAN_FILES:
            break
    return hits


def extract_best_grep_hit(
    ws: Workspace,
    symbol: str,
    tool_input: dict[str, Any],
    tool_response: Any,
    stdout: str,
) -> GrepHit | None:
    """Resolve and rank the highest-signal grep hit for ``symbol``."""
    if not _IDENT_EXACT_RE.match(symbol):
        return None
    hits: list[GrepHit] = []
    if isinstance(tool_response, dict) and isinstance(tool_response.get("filenames"), list):
        mode = str(tool_response.get("mode") or "")
        content = tool_response.get("content")
        if mode == "content" and isinstance(content, str) and content.strip():
            hits = _extract_grep_content_hits(ws, symbol, tool_input, content)
        if not hits and tool_response["filenames"]:
            hits = _extract_grep_file_hits(ws, symbol, tool_response["filenames"])
    if not hits and stdout:
        hits = _extract_grep_content_hits(ws, symbol, tool_input, stdout)
    if not hits:
        return None
    hits.sort(key=lambda h: (not h.is_def_like, h.is_comment, h.is_test, h.rel, h.line))
    return hits[0]


# ------------------------------------------------------------------ formatting
def _sanitize_clip(text: str, limit: int, policy: Any = None) -> str:
    pol = policy if policy is not None else _default_redaction()
    clean, _ = sanitize_for_model(text, pol)
    return clip_redacting(clean, limit, policy=pol)


def _compact_hover(hover: str | None, policy: Any = None) -> str:
    if not hover:
        return ""
    paragraphs: list[list[str]] = []
    current: list[str] = []
    for raw in hover.splitlines():
        s = raw.strip()
        if s.startswith("```"):
            continue
        if not s or s == "---":
            if current:
                paragraphs.append(current)
                current = []
                if len(paragraphs) >= 2:
                    break
            continue
        current.append(s)
    if current:
        paragraphs.append(current)
    if not paragraphs:
        return ""
    first = " ".join(paragraphs[0])
    if first.startswith("(") and first.endswith(")") and len(first) <= 24 and len(paragraphs) > 1:
        first = " ".join(paragraphs[1])
    joined = " ".join(first.split())
    joined = re.sub(r"\(\s+", "(", joined)
    joined = re.sub(r"\s+\)", ")", joined)
    joined = re.sub(r"\s+,", ",", joined)
    return _sanitize_clip(joined, 140, policy)


def _cap_card(lines: list[str], max_bytes: int = MAX_CARD_BYTES, policy: Any = None) -> str:
    pol = policy if policy is not None else _default_redaction()
    clean_lines = [sanitize_for_model(ln, pol)[0] for ln in lines]
    text = "\n".join(clean_lines).strip()
    if not text:
        return ""
    if len(text.encode("utf-8", "replace")) <= max_bytes:
        return text
    kept: list[str] = []
    used = 0
    for line in clean_lines:
        line_bytes = len(line.encode("utf-8", "replace"))
        sep = 1 if kept else 0
        if used + sep + line_bytes <= max_bytes:
            kept.append(line)
            used += sep + line_bytes
        elif not kept:
            return clip_redacting(line, max_bytes - 4, policy=pol)
        else:
            rem = max_bytes - used - sep - 4
            if rem >= 24:
                kept.append(clip_redacting(line, rem, policy=pol))
            break
    out = "\n".join(kept).strip()
    if len(out.encode("utf-8", "replace")) > max_bytes:
        return clip_redacting(out, max_bytes - 4, policy=pol)
    return out


def _format_symbol_card(
    server: str,
    symbol: str,
    hit: GrepHit,
    answer: dict[str, Any],
    *,
    redaction_policy: Any = None,
) -> str | None:
    definitions = answer.get("definitions") or []
    sig = _compact_hover(answer.get("hover"), redaction_policy)
    raw_refs = answer.get("refs") or []
    total_refs = int(answer.get("total_refs") or 0)
    ref_files = int(answer.get("ref_files") or 0)

    has_cross_def = False
    def_coords: set[tuple[str, int]] = set()
    for row in definitions:
        if isinstance(row, (list, tuple)) and len(row) >= 2:
            def_coords.add((str(row[0]), int(row[1])))
    if definitions and isinstance(definitions[0], (list, tuple)) and len(definitions[0]) >= 2:
        d_rel = str(definitions[0][0])
        d_line = int(definitions[0][1])
        d_text = str(definitions[0][2]) if len(definitions[0]) > 2 else ""
        has_cross_def = (d_rel != hit.rel or d_line != hit.line)
    else:
        d_rel, d_line, d_text = hit.rel, hit.line, hit.text

    caller_refs = [
        r for r in raw_refs
        if isinstance(r, (list, tuple)) and len(r) >= 2 and (str(r[0]), int(r[1])) not in def_coords
    ]
    removed = sum(
        1 for r in raw_refs
        if isinstance(r, (list, tuple)) and len(r) >= 2 and (str(r[0]), int(r[1])) in def_coords
    )
    adj_total = max(len(caller_refs), total_refs - removed)
    adj_files = len({str(r[0]) for r in caller_refs}) if adj_total == len(caller_refs) else ref_files

    if not sig and adj_total == 0 and not has_cross_def:
        return None

    lines = [f"[ctx lsp:{server} {symbol}]"]
    desc = sig or _sanitize_clip(" ".join(d_text.split()), 120, redaction_policy)
    if desc:
        lines.append(f"def: {d_rel}:{d_line} — {desc}")
    else:
        lines.append(f"def: {d_rel}:{d_line}")

    if caller_refs:
        non_imports: list[Any] = []
        imports: list[Any] = []
        for row in caller_refs:
            raw_line_txt = str(row[2]) if len(row) > 2 else ""
            if raw_line_txt and _IMPORT_LINE_RE.match(raw_line_txt):
                imports.append(row)
            else:
                non_imports.append(row)

        selected_refs: list[Any] = []
        seen_files: set[str] = set()
        used_coords: set[tuple[str, int]] = set()
        for bucket in (non_imports, imports):
            for row in bucket:
                coord = (str(row[0]), int(row[1]))
                if coord[0] not in seen_files:
                    seen_files.add(coord[0])
                    used_coords.add(coord)
                    selected_refs.append(row)
                    if len(selected_refs) >= 6:
                        break
            if len(selected_refs) >= 6:
                break
        if len(selected_refs) < 6:
            for bucket in (non_imports, imports):
                for row in bucket:
                    coord = (str(row[0]), int(row[1]))
                    if coord not in used_coords:
                        used_coords.add(coord)
                        selected_refs.append(row)
                        if len(selected_refs) >= 6:
                            break
                if len(selected_refs) >= 6:
                    break

        sites = [f"{row[0]}:{int(row[1])}" for row in selected_refs]
        shown = len(sites)
        more = f", +{adj_total - shown} more" if adj_total > shown else ""
        lines.append(f"refs: {adj_total} semantic ({adj_files} files): {', '.join(sites)}{more}")
        snip_count = 0
        for row in selected_refs:
            if snip_count >= 4:
                break
            if len(row) > 2:
                raw_snip = " ".join(str(row[2]).split())
                if raw_snip and not _IMPORT_LINE_RE.match(raw_snip):
                    clipped = _sanitize_clip(raw_snip, 88, redaction_policy)
                    if clipped:
                        lines.append(f"  {row[0]}:{int(row[1])}: {clipped}")
                        snip_count += 1
    elif adj_total == 0 and (sig or has_cross_def):
        lines.append("refs: 0 semantic callers")

    return _cap_card(lines, policy=redaction_policy)


# ------------------------------------------------------------------ public API
def warm_workspace(ws_root: str) -> bool:
    """Trigger non-blocking background LSP warmup for the first workspace code file."""
    if not ws_root or lsp_env_disabled():
        return False
    try:
        ws = resolve_workspace(ws_root)
    except (WorkspaceError, OSError, ValueError):
        return False

    cache_key = (
        str(ws.root),
        os.environ.get("CTX_LSP", ""),
        os.environ.get("CTX_LSP_SERVERS", ""),
    )
    if not isinstance(getattr(warm_workspace, "_seeds", None), dict):
        warm_workspace._seeds = {}  # type: ignore[attr-defined]
    seeds: dict[tuple[str, str, str], str] = warm_workspace._seeds  # type: ignore[attr-defined]
    cached_rel = seeds.get(cache_key)
    if cached_rel is not None and (ws.root / cached_rel).is_file():
        return lsp.warm_for_file(ws.root, cached_rel)

    scanned = 0
    chosen_rel: str | None = None
    fallback_rel: str | None = None
    for sub in _WARM_PRIORITY_SUBDIRS:
        start_dir = ws.root if sub == "." else (ws.root / sub)
        if not start_dir.is_dir() or start_dir.is_symlink():
            continue
        for dirpath, dirnames, filenames in os.walk(start_dir, followlinks=False):
            dp = Path(dirpath)
            rel_dir = "." if dp == ws.root else dp.relative_to(ws.root).as_posix()
            # Keep priority subdirs scanned once even when walking '.' later.
            dirnames[:] = sorted(
                dn
                for dn in dirnames
                if dn not in _WARM_SKIP_DIRS
                and not (dp / dn).is_symlink()
                and not (rel_dir == "." and sub == "." and dn in ("src", "lib", "pkg", "app"))
                and not ws.is_ignored((dp / dn).relative_to(ws.root).as_posix())
            )
            for fname in sorted(filenames):
                scanned += 1
                if scanned > _WARM_SCAN_CAP:
                    break
                fpath = dp / fname
                if fpath.is_symlink():
                    continue
                rel = fpath.relative_to(ws.root).as_posix()
                if ws.is_ignored(rel):
                    continue
                lang = language_for(rel)
                if lang and lsp.server_for(lang) is not None:
                    try:
                        st = fpath.stat()
                    except OSError:
                        continue
                    if st.st_size > 0 and fname != "__init__.py":
                        chosen_rel = rel
                        break
                    if fallback_rel is None:
                        fallback_rel = rel
            if chosen_rel is not None or scanned > _WARM_SCAN_CAP:
                break
        if chosen_rel is not None or scanned > _WARM_SCAN_CAP:
            break

    if chosen_rel is None:
        chosen_rel = fallback_rel
    if chosen_rel is None:
        return False
    started = lsp.warm_for_file(ws.root, chosen_rel)
    if started:
        if len(seeds) >= 64:
            seeds.clear()
        seeds[cache_key] = chosen_rel
    return started


def enrich_grep(
    ws_root: str,
    symbol: str,
    *,
    tool_input: dict[str, Any],
    tool_response: Any,
    stdout: str,
    session_id: str = "",
    budget_s: float | None = None,
) -> str | None:
    """Enrich a bare-identifier grep/rg call with warm LSP def, signature & refs."""
    if not ws_root or lsp_env_disabled():
        return None
    try:
        ws = resolve_workspace(ws_root)
    except (WorkspaceError, OSError, ValueError):
        return None
    hit = extract_best_grep_hit(ws, symbol, tool_input, tool_response, stdout)
    if hit is None:
        return None
    lang = language_for(hit.rel)
    if lsp.server_for(lang) is None:
        return None
    epoch = _current_epoch(ws_root)
    dedup_key = f"{session_id}:grep:{symbol}:{epoch}"
    if _was_seen(ws_root, dedup_key):
        return None
    budget = budget_seconds() if budget_s is None else budget_s
    report = lsp.explore_symbol(
        ws.root,
        hit.rel,
        hit.line,
        hit.col,
        timeout=budget,
        max_refs=20,
        include_diagnostics=False,
        warm_only=True,
        warm_background=True,
    )
    if not report:
        return None
    answer = report.get("answer") or {}
    if not isinstance(answer, dict):
        return None
    server = str(report.get("server") or "lsp")
    card = _format_symbol_card(
        server, symbol, hit, answer, redaction_policy=ws.config.redaction
    )
    if not card:
        return None
    _mark_seen(ws_root, dedup_key)
    return card


def _in_range_diagnostics(
    report: dict[str, Any],
    abs_path: Path,
    start_line: int,
    end_line: int | None,
    redaction_policy: Any = None,
) -> tuple[list[tuple[str, int, str]], str]:
    if not report.get("cached"):
        return [], ""
    items = report.get("items") or []
    if not isinstance(items, list) or not items:
        return [], ""
    expected_digest = report.get("digest")
    if isinstance(expected_digest, str) and expected_digest:
        try:
            disk_digest = hashlib.sha256(abs_path.read_bytes()).hexdigest()
        except OSError:
            return [], ""
        if disk_digest != expected_digest:
            return [], ""

    selected: list[tuple[int, int, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        sev = item.get("severity", 1)
        if not isinstance(sev, int) or isinstance(sev, bool) or sev not in (1, 2):
            continue
        rng = item.get("range") or {}
        start = rng.get("start") or {}
        raw_line = start.get("line")
        if not isinstance(raw_line, int) or isinstance(raw_line, bool):
            continue
        line_no = raw_line + 1
        if line_no < start_line or (end_line is not None and line_no > end_line):
            continue
        msg = _sanitize_clip(" ".join(str(item.get("message") or "").split()), 120, redaction_policy)
        if not msg:
            continue
        selected.append((sev, line_no, msg))
    if not selected:
        return [], ""
    selected.sort(key=lambda row: (row[0], row[1], row[2]))
    top = selected[:3]
    out = [(("err" if sev == 1 else "warn"), ln, msg) for sev, ln, msg in top]
    h = hashlib.sha256(json.dumps(selected[:6], sort_keys=True).encode("utf-8")).hexdigest()[:12]
    return out, h


def enrich_read(
    ws_root: str,
    raw_path: str,
    *,
    start_line: int,
    end_line: int | None,
    content: str,
    session_id: str = "",
    budget_s: float | None = None,
) -> str | None:
    """Pre-warm LSP on Read and inject in-range cached diagnostics or focused symbol info."""
    if not ws_root or not raw_path or lsp_env_disabled():
        return None
    if content.find("\x00", 0, 8192) != -1:
        return None
    try:
        ws = resolve_workspace(ws_root)
    except (WorkspaceError, OSError, ValueError):
        return None
    safe = _safe_code_rel(ws, raw_path)
    if safe is None:
        return None
    rel, abs_path = safe
    if lsp.server_for(language_for(rel)) is None:
        return None

    total_budget = budget_seconds() if budget_s is None else budget_s
    deadline = time.monotonic() + total_budget
    diag_timeout = min(0.06, max(0.02, deadline - time.monotonic()))
    try:
        diag_res = lsp.semantic_request(
            ws.root,
            rel,
            "cached_diagnostics",
            timeout=diag_timeout,
            warm_only=True,
            warm_background=True,
        )
    except (lsp.LspError, OSError, ValueError):
        return None
    if not diag_res:
        # Cold broker -> ensure_warm_background was triggered cleanly; emit 0 bytes.
        return None

    server = str(diag_res.get("server") or "lsp")
    diag_report = diag_res.get("answer") or {}
    diags, diag_hash = _in_range_diagnostics(
        diag_report if isinstance(diag_report, dict) else {},
        abs_path,
        max(1, start_line),
        end_line,
        ws.config.redaction,
    )
    diag_key = f"{session_id}:read_diag:{rel}:{start_line}:{end_line or 0}:{diag_hash}"
    if diags and _was_seen(ws_root, diag_key):
        diags = []

    sym_card: str | None = None
    sym_dedup_key: str | None = None
    rem = deadline - time.monotonic()
    if rem > 0.03:
        ws_doc = task_context.read_working_set(ws_root)
        raw_syms = ws_doc.get("symbols") if isinstance(ws_doc, dict) else None
        focus_syms = [
            s for s in (raw_syms or [])
            if isinstance(s, str) and _IDENT_EXACT_RE.match(s)
        ]
        if focus_syms and (content or abs_path.is_file()):
            epoch = _current_epoch(ws_root)
            start_1 = max(1, start_line)
            disk_lines = _read_lines_cached({}, abs_path, rel)
            if disk_lines is not None:
                stop_1 = len(disk_lines) if end_line is None else min(len(disk_lines), max(start_1, end_line))
                lines = disk_lines[start_1 - 1 : stop_1]
            else:
                lines = lsp.lsp_splitlines(content, keepends=False)
            for sym in focus_syms:
                grep_key = f"{session_id}:grep:{sym}:{epoch}"
                read_key = f"{session_id}:read_sym:{sym}:{epoch}"
                if _was_seen(ws_root, grep_key) or _was_seen(ws_root, read_key):
                    continue
                found_coord: tuple[int, int] | None = None
                for offset, line_text in enumerate(lines):
                    if _is_def_line(line_text, sym):
                        col = _utf16_col_1based(line_text, sym)
                        if col is not None:
                            found_coord = (start_1 + offset, col)
                            break
                if found_coord is None:
                    continue
                sym_rem = deadline - time.monotonic()
                if sym_rem <= 0.03:
                    break
                sym_res = lsp.explore_symbol(
                    ws.root,
                    rel,
                    found_coord[0],
                    found_coord[1],
                    timeout=sym_rem,
                    max_refs=12,
                    include_diagnostics=False,
                    warm_only=True,
                    warm_background=False,
                )
                if not sym_res:
                    break
                ans = sym_res.get("answer") or {}
                if isinstance(ans, dict):
                    hit = GrepHit(
                        rel=rel,
                        line=found_coord[0],
                        col=found_coord[1],
                        text=lines[found_coord[0] - start_1].strip(),
                        is_def_like=True,
                        is_test=_is_test_path(rel),
                        is_comment=False,
                    )
                    sym_card = _format_symbol_card(
                        str(sym_res.get("server") or server),
                        sym,
                        hit,
                        ans,
                        redaction_policy=ws.config.redaction,
                    )
                    if sym_card:
                        sym_dedup_key = read_key
                        break

    if not diags and not sym_card:
        return None

    card_lines: list[str] = []
    if diags:
        card_lines.append(f"[ctx lsp:{server} {rel}]")
        for label, ln, msg in diags:
            card_lines.append(f"L{ln} {label}: {msg}")
    if sym_card:
        if card_lines:
            card_lines.extend(sym_card.splitlines())
        else:
            card_lines = sym_card.splitlines()

    card = _cap_card(card_lines, policy=ws.config.redaction)
    if not card:
        return None
    if diags:
        _mark_seen(ws_root, diag_key)
    if sym_dedup_key:
        _mark_seen(ws_root, sym_dedup_key)
    return card
