"""Per-session read ledger and lossless diff-since-last-read projection.

When a coding agent edits a file and immediately re-reads an overlapping range,
re-sending hundreds of unchanged lines wastes context budget. This module
tracks what each session has actually seen (bounded LRU, atomic persistence,
strict workspace confinement and secret-path refusal) and, whenever strictly
cheaper, projects either:

- a unified diff from the last-seen blob plus a refreshed ``L<start>:<end>@<anchor>``
  and lossless ``ctx get blob:<id> --lines <start>:<end>`` handle; or
- a concise unchanged pointer for large byte-identical re-reads.

Model-visible output is strictly deterministic: no timestamps, no absolute host
paths, no ANSI escape sequences, and no locale-dependent formatting.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Sequence

from ctx import anchors
from ctx._atomic import atomic_write
from ctx.secretpaths import CREDENTIAL_PATTERN, is_credential_file
from ctx.sessiondir import LEDGER_DIR_NAME, ensure_ledger_gitignore, session_reads_dir
from ctx.textutil import sanitize_for_model, short_id

LEDGER_SCHEMA = "ctx.read-ledger/v1"
MAX_LEDGER_ENTRIES = 64
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
DEFAULT_MIN_SAVINGS_BYTES = 512
DEFAULT_MAX_RATIO = 0.5
DEFAULT_UNCHANGED_MIN_BYTES = 2048

_SAFE_SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SECRET_PATH_RE = re.compile(
    r"(^|/)(\.env(\..*)?|\.aws|\.ssh|\.config/gcloud)(/|$)"
    r"|(?<![A-Za-z])(secrets?|credentials?)(?![A-Za-z])"
    r"|\.(pem|key)$|id_rsa|id_ed25519|" + CREDENTIAL_PATTERN
)


@dataclass(frozen=True)
class ReadDeltaResult:
    """Lossless diff or unchanged pointer replacing a redundant file read."""

    kind: Literal["unchanged", "diff"]
    path: str
    start_line: int
    end_line: int
    anchor: str
    blob_ref: str
    raw_bytes: int
    rendered_bytes: int
    saved_bytes: int
    edit_count: int
    rendered: str


def safe_session_id(session_id: str | None) -> str:
    """Normalize a session identifier into a safe single filename component."""
    raw = (session_id or "").strip()
    if not raw:
        return "default"
    if _SAFE_SESSION_RE.match(raw):
        return raw
    return "s-" + hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:16]


_DEFAULT_REDACTION_CACHE: Any = None


def _default_redaction():
    global _DEFAULT_REDACTION_CACHE
    if _DEFAULT_REDACTION_CACHE is None:
        from ctx.config import Redaction

        _DEFAULT_REDACTION_CACHE = Redaction()
    return _DEFAULT_REDACTION_CACHE


def _pos_one(value: int) -> int:
    """Clamp a 1-indexed line/column coordinate to at least 1."""
    return value if value > 0 else 1


def is_secret_or_internal_rel(rel: str) -> bool:
    """True when a repo-relative path is secret-bearing, git metadata, or a ledger."""
    norm = str(rel).replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm or norm.startswith("/"):
        return True
    parts = norm.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return True
    if parts[0] in (".git", LEDGER_DIR_NAME) or ".git" in parts or LEDGER_DIR_NAME in parts:
        return True
    if is_credential_file(norm):
        return True
    return bool(_SECRET_PATH_RE.search(norm))


def safe_workspace_rel(
    workspace_root: Path | str,
    rel_or_path: str | Path,
    *,
    ws: Any = None,
) -> str | None:
    """Validate workspace confinement, ignore policy, and secret-path rules.

    Returns the normalized repo-relative POSIX path if safe, or ``None`` when
    the path escapes the workspace (directly or via symlink), is ignored by
    workspace policy, or matches any secret/credential path rule.
    """
    raw_str = str(rel_or_path).removeprefix("repo:")
    if not raw_str or "\x00" in raw_str:
        return None

    base_root = ws.root if ws is not None else workspace_root
    root = Path(base_root).resolve()
    root_abs = Path(os.path.abspath(str(base_root)))
    cand = Path(raw_str)
    if cand.is_absolute():
        if cand.is_relative_to(root):
            raw_parts = list(cand.relative_to(root).parts)
        elif cand.is_relative_to(root_abs):
            raw_parts = list(cand.relative_to(root_abs).parts)
        else:
            return None
    else:
        raw_parts = list(cand.parts)

    # Step-by-step lexical confinement (never collapse `..` past root).
    lex_stack: list[str] = []
    for part in raw_parts:
        if part in ("", "."):
            continue
        if part == "..":
            if not lex_stack:
                return None
            lex_stack.pop()
        else:
            lex_stack.append(part)
    if not lex_stack:
        return None
    rel_asked = "/".join(lex_stack)

    # Step-by-step symlink walk: refuse any hop that climbs above root,
    # including relative or absolute symlinks that bounce outside and back in.
    cur = root
    hops = 0
    pending = list(raw_parts)
    while pending:
        part = pending.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            if cur == root:
                return None
            cur = cur.parent
            continue
        nxt = cur / part
        if nxt.is_symlink():
            hops += 1
            if hops > 40:
                return None
            try:
                target = Path(os.readlink(nxt))
            except OSError:
                return None
            if target.is_absolute():
                if target.is_relative_to(root):
                    target_parts = list(target.relative_to(root).parts)
                elif target.is_relative_to(root_abs):
                    target_parts = list(target.relative_to(root_abs).parts)
                else:
                    return None
                cur = root
                pending = target_parts + pending
            else:
                pending = list(target.parts) + pending
        else:
            cur = nxt

    if cur == root:
        return None
    try:
        rel_real = cur.relative_to(root).as_posix()
        resolved = (root / rel_asked).resolve(strict=False)
        if not resolved.is_relative_to(root):
            return None
    except (OSError, RuntimeError, ValueError):
        return None

    if ws is not None:
        try:
            ws_resolved = ws.confine(raw_str, must_exist=False)
            ws_rel_real = ws_resolved.relative_to(root).as_posix()
        except Exception:
            return None
        if ws.is_ignored(rel_asked) or ws.is_ignored(rel_real) or ws.is_ignored(ws_rel_real):
            return None

    if is_secret_or_internal_rel(rel_asked) or is_secret_or_internal_rel(rel_real):
        return None
    return rel_asked


def _norm_sha(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = str(value).removeprefix("sha256:").strip().lower()
    return cleaned or None


def _norm_blob_ref(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    if cleaned.startswith("blob:"):
        return cleaned
    if cleaned.startswith("sha256:"):
        return "blob:" + cleaned.removeprefix("sha256:")
    return "blob:" + cleaned


def _merge_ranges(ranges: Sequence[Sequence[int]], start: int, end: int) -> list[list[int]]:
    a = _pos_one(int(start))
    b = _pos_one(int(end))
    if b < a:
        a, b = b, a
    items: list[list[int]] = []
    for rng in ranges:
        if isinstance(rng, (list, tuple)) and len(rng) == 2:
            lo, hi = _pos_one(int(rng[0])), _pos_one(int(rng[1]))
            if hi < lo:
                lo, hi = hi, lo
            items.append([lo, hi])
    items.append([a, b])
    items.sort()
    merged: list[list[int]] = []
    for lo, hi in items:
        if not merged or lo > merged[-1][1] + 1:
            merged.append([lo, hi])
        else:
            merged[-1][1] = max(merged[-1][1], hi)
    return merged


def _ranges_cover(ranges: Sequence[Sequence[int]], start: int, end: int) -> bool:
    return any(
        isinstance(rng, (list, tuple))
        and len(rng) == 2
        and int(rng[0]) <= start
        and int(rng[1]) >= end
        for rng in ranges
    )


def _is_range_covered_after_edit(
    ranges: Sequence[Sequence[int]],
    last_read_total: int,
    before_lines: Sequence[str],
    after_lines: Sequence[str],
    start_line: int,
    end_line: int,
) -> bool:
    """True when the session's previous read ranges cover every pre-edit line
    contributing to ``[start_line, end_line]`` in ``after_lines``."""
    if not ranges:
        return False
    if last_read_total > 0 and _ranges_cover(ranges, 1, last_read_total):
        return True
    if not before_lines:
        return False

    req_j1 = max(0, start_line - 1)
    req_j2 = min(len(after_lines), max(req_j1, end_line))
    matcher = difflib.SequenceMatcher(a=before_lines, b=after_lines, autojunk=False)
    old_lo: int | None = None
    old_hi: int | None = None

    def _include(lo0: int, hi0: int) -> None:
        nonlocal old_lo, old_hi
        if hi0 <= lo0:
            return
        one_lo = lo0 + 1
        one_hi = hi0
        old_lo = one_lo if old_lo is None else min(old_lo, one_lo)
        old_hi = one_hi if old_hi is None else max(old_hi, one_hi)

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            if j2 > req_j1 and j1 < req_j2:
                ov_j1 = max(j1, req_j1)
                ov_j2 = min(j2, req_j2)
                _include(i1 + (ov_j1 - j1), i1 + (ov_j2 - j1))
        elif tag == "replace":
            if j2 > req_j1 and j1 < req_j2:
                _include(i1, i2)
        elif tag == "insert":
            if j2 > req_j1 and j1 < req_j2:
                # Pure insertion inside the requested span requires seeing the
                # boundary inside the previously read range.
                anchor_lo = max(0, i1 - 1)
                anchor_hi = min(len(before_lines), i1 + 1)
                _include(anchor_lo, anchor_hi)
        elif tag == "delete":
            if req_j1 < j1 < req_j2:
                _include(i1, i2)

    if old_lo is None or old_hi is None:
        return False
    return _ranges_cover(ranges, old_lo, old_hi)


def _format_unified_range(start0: int, stop0: int) -> str:
    beginning = start0 + 1
    length = stop0 - start0
    if length == 1:
        return str(beginning)
    if not length:
        beginning -= 1
    return f"{beginning},{length}"


def _render_range_unified_diff(
    before_lines: Sequence[str],
    after_lines: Sequence[str],
    rel: str,
    start_line: int,
    end_line: int,
    *,
    context: int = 2,
) -> str:
    """Render deterministic unified diff hunks overlapping ``[start_line, end_line]``
    using true 1-based file coordinates."""
    matcher = difflib.SequenceMatcher(a=before_lines, b=after_lines, autojunk=False)
    req_j1 = max(0, start_line - 1)
    req_j2 = min(len(after_lines), max(req_j1, end_line))
    out: list[str] = []
    started = False

    for group in matcher.get_grouped_opcodes(n=context):
        grp_i1, grp_i2 = group[0][1], group[-1][2]
        grp_j1, grp_j2 = group[0][3], group[-1][4]
        has_change_in_range = False
        for tag, _i1, _i2, j1, j2 in group:
            if tag == "equal":
                continue
            if j2 > j1:
                if j2 > req_j1 and j1 < req_j2:
                    has_change_in_range = True
                    break
            else:
                if req_j1 <= j1 <= req_j2:
                    has_change_in_range = True
                    break
        if not has_change_in_range:
            continue
        if not started:
            out.append(f"--- a/{rel}")
            out.append(f"+++ b/{rel}")
            started = True
        file1_range = _format_unified_range(grp_i1, grp_i2)
        file2_range = _format_unified_range(grp_j1, grp_j2)
        out.append(f"@@ -{file1_range} +{file2_range} @@")
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                for line in before_lines[i1:i2]:
                    out.append(" " + line)
            elif tag in ("replace", "delete"):
                for line in before_lines[i1:i2]:
                    out.append("-" + line)
                if tag == "replace":
                    for line in after_lines[j1:j2]:
                        out.append("+" + line)
            elif tag == "insert":
                for line in after_lines[j1:j2]:
                    out.append("+" + line)

    return "\n".join(out)


def _atomic_write_json(path: Path, doc: dict[str, Any]) -> None:
    payload = (
        json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
        + b"\n"
    )
    atomic_write(
        path,
        payload,
        prefix=".read-ledger-",
        mode=0o600,
        fsync_file=False,
        fsync_directory=False,
    )


class SessionReadLedger:
    """Bounded, atomic per-session ledger of seen file snapshots and line ranges."""

    def __init__(
        self,
        workspace_root: Path | str,
        session_id: str = "default",
        *,
        ws: Any = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.session_id = safe_session_id(session_id)
        self._ws = ws
        self._path = Path(
            session_reads_dir(self.workspace_root, "read-ledger", f"{self.session_id}.json")
        )

    @property
    def path(self) -> Path:
        return self._path

    def _load(self) -> dict[str, Any]:
        try:
            raw = self._path.read_text(encoding="utf-8")
            doc = json.loads(raw)
            if (
                isinstance(doc, dict)
                and doc.get("schema") == LEDGER_SCHEMA
                and isinstance(doc.get("entries"), dict)
            ):
                seq = doc.get("seq", 0)
                return {
                    "schema": LEDGER_SCHEMA,
                    "seq": int(seq) if isinstance(seq, int) else 0,
                    "entries": dict(doc["entries"]),
                }
        except (OSError, ValueError, TypeError):
            pass
        return {"schema": LEDGER_SCHEMA, "seq": 0, "entries": {}}

    def _save(self, state: dict[str, Any]) -> None:
        entries: dict[str, dict[str, Any]] = state["entries"]
        if len(entries) > MAX_LEDGER_ENTRIES:
            ordered = sorted(
                entries.items(),
                key=lambda kv: (int(kv[1].get("seq", 0)), kv[0]),
            )
            keep = dict(ordered[-MAX_LEDGER_ENTRIES:])
            state["entries"] = keep
        ensure_ledger_gitignore(self.workspace_root)
        _atomic_write_json(self._path, state)

    def get_entry(
        self,
        rel: str,
        *,
        ws: Any = None,
        safe_rel_validated: bool = False,
    ) -> dict[str, Any] | None:
        safe_rel = (
            rel
            if safe_rel_validated
            else safe_workspace_rel(self.workspace_root, rel, ws=ws or self._ws)
        )
        if safe_rel is None:
            return None
        state = self._load()
        entry = state["entries"].get(safe_rel)
        return json.loads(json.dumps(entry)) if isinstance(entry, dict) else None

    def record_read(
        self,
        rel: str,
        *,
        sha256: str,
        blob_ref: str | None,
        total_lines: int,
        start_line: int = 1,
        end_line: int | None = None,
        ws: Any = None,
        safe_rel_validated: bool = False,
    ) -> dict[str, Any] | None:
        """Record that the session observed ``[start_line, end_line]`` of ``rel``."""
        safe_rel = (
            rel
            if safe_rel_validated
            else safe_workspace_rel(self.workspace_root, rel, ws=ws or self._ws)
        )
        if safe_rel is None:
            return None
        norm_sha = _norm_sha(sha256)
        if not norm_sha:
            return None
        norm_blob = _norm_blob_ref(blob_ref)
        total = max(0, int(total_lines))
        s_line = _pos_one(int(start_line))
        e_line = max(s_line, int(end_line if end_line is not None else _pos_one(total)))

        state = self._load()
        entries = state["entries"]
        prev = entries.get(safe_rel)
        if (
            isinstance(prev, dict)
            and prev.get("lastReadSha256") == norm_sha
            and int(prev.get("editCountSinceRead", 0)) == 0
        ):
            merged_ranges = _merge_ranges(prev.get("ranges", []), s_line, e_line)
        else:
            merged_ranges = [[s_line, e_line]]

        seq = int(state.get("seq", 0)) + 1
        state["seq"] = seq
        entry: dict[str, Any] = {
            "sha256": norm_sha,
            "blobRef": norm_blob,
            "lastReadSha256": norm_sha,
            "lastReadBlobRef": norm_blob,
            "totalLines": total,
            "lastReadTotalLines": total,
            "ranges": merged_ranges,
            "editCountSinceRead": 0,
            "seq": seq,
        }
        entries[safe_rel] = entry
        self._save(state)
        return json.loads(json.dumps(entry))

    def note_edit(
        self,
        rel: str,
        *,
        before_sha256: str | None = None,
        before_blob_ref: str | None = None,
        after_sha256: str | None = None,
        after_blob_ref: str | None = None,
        total_lines: int | None = None,
        ws: Any = None,
        safe_rel_validated: bool = False,
    ) -> dict[str, Any] | None:
        """Record that ``rel`` was edited, incrementing ``editCountSinceRead``
        while preserving ``lastReadBlobRef`` for the next read-diff."""
        safe_rel = (
            rel
            if safe_rel_validated
            else safe_workspace_rel(self.workspace_root, rel, ws=ws or self._ws)
        )
        if safe_rel is None:
            return None
        norm_before_sha = _norm_sha(before_sha256)
        norm_before_blob = _norm_blob_ref(before_blob_ref)
        norm_after_sha = _norm_sha(after_sha256)
        norm_after_blob = _norm_blob_ref(after_blob_ref)

        state = self._load()
        entries = state["entries"]
        prev = entries.get(safe_rel)
        seq = int(state.get("seq", 0)) + 1
        state["seq"] = seq

        if isinstance(prev, dict):
            last_read_sha = prev.get("lastReadSha256")
            last_read_blob = prev.get("lastReadBlobRef")
            if (
                last_read_blob is None
                and norm_before_blob is not None
                and last_read_sha is not None
                and norm_before_sha == last_read_sha
            ):
                last_read_blob = norm_before_blob
            entry: dict[str, Any] = {
                "sha256": norm_after_sha or prev.get("sha256"),
                "blobRef": norm_after_blob or prev.get("blobRef"),
                "lastReadSha256": last_read_sha,
                "lastReadBlobRef": last_read_blob,
                "totalLines": (
                    max(0, int(total_lines))
                    if total_lines is not None
                    else int(prev.get("totalLines", 0))
                ),
                "lastReadTotalLines": int(
                    prev.get("lastReadTotalLines", prev.get("totalLines", 0))
                ),
                "ranges": list(prev.get("ranges", [])),
                "editCountSinceRead": int(prev.get("editCountSinceRead", 0)) + 1,
                "seq": seq,
            }
        else:
            entry = {
                "sha256": norm_after_sha,
                "blobRef": norm_after_blob,
                "lastReadSha256": None,
                "lastReadBlobRef": None,
                "totalLines": max(0, int(total_lines)) if total_lines is not None else 0,
                "lastReadTotalLines": 0,
                "ranges": [],
                "editCountSinceRead": 1,
                "seq": seq,
            }
        entries[safe_rel] = entry
        self._save(state)
        return json.loads(json.dumps(entry))

    def maybe_diff_read(
        self,
        store: Any,
        ws: Any,
        rel: str,
        *,
        current_text: str,
        start_line: int = 1,
        end_line: int | None = None,
        min_savings_bytes: int = DEFAULT_MIN_SAVINGS_BYTES,
        max_ratio: float = DEFAULT_MAX_RATIO,
        unchanged_min_bytes: int = DEFAULT_UNCHANGED_MIN_BYTES,
        record_on_miss: bool = True,
        record_on_hit: bool = True,
        safe_rel_validated: bool = False,
    ) -> ReadDeltaResult | None:
        """Project an overlapping re-read as a lossless diff or unchanged pointer.

        Returns ``None`` when the file is unsafe/secret/oversized, was never
        previously read over the requested span, or when the rendered delta does
        not beat the raw slice by both ``max_ratio`` and ``min_savings_bytes``.
        Updates the ledger whenever a delta/pointer is emitted and
        ``record_on_hit`` is True, or on a miss when ``record_on_miss`` is True
        (callers that may subsequently reject or narrow the emitted window
        should pass ``record_on_hit=False`` / ``record_on_miss=False`` and
        record the actual delivered span themselves).
        """
        safe_rel = rel if safe_rel_validated else safe_workspace_rel(ws.root, rel, ws=ws)
        if safe_rel is None:
            return None

        current_bytes = current_text.encode("utf-8")
        if len(current_bytes) > MAX_SNAPSHOT_BYTES:
            return None

        current_lines = current_text.splitlines()
        pieces = current_text.splitlines(keepends=True)
        total_lines = len(current_lines)
        total_hi = _pos_one(total_lines)
        s_line = _pos_one(int(start_line))
        if end_line is None:
            e_line = total_hi
        else:
            e_line = max(s_line, min(total_hi, int(end_line)))

        slice_lines = current_lines[s_line - 1 : e_line] if total_lines else []
        if pieces:
            raw_bytes = len("".join(pieces[s_line - 1 : e_line]).encode("utf-8"))
        else:
            raw_bytes = len(current_bytes)

        state = self._load()
        prev = state["entries"].get(safe_rel)
        if not isinstance(prev, dict) and not record_on_miss:
            return None

        current_sha = hashlib.sha256(current_bytes).hexdigest()
        after_blob_id = store.put_blob(current_bytes)
        after_blob_ref = f"blob:{after_blob_id}"
        short_blob = short_id(after_blob_id)
        span_anchor = anchors.anchor(slice_lines)
        span_label = f"L{s_line}:{e_line}@{span_anchor}"

        result: ReadDeltaResult | None = None

        if isinstance(prev, dict):
            prev_ranges = prev.get("ranges") or []
            edit_count = int(prev.get("editCountSinceRead", 0))
            last_read_sha = prev.get("lastReadSha256")
            prev_sha = prev.get("sha256")

            # Case 1: byte-identical to what the session already saw over [s_line, e_line].
            same_as_seen = (
                (edit_count == 0 and current_sha == prev_sha)
                or (last_read_sha is not None and current_sha == last_read_sha)
            )
            if same_as_seen and _ranges_cover(prev_ranges, s_line, e_line):
                if raw_bytes >= unchanged_min_bytes:
                    rendered = "\n".join(
                        [
                            f"[ctx read-delta repo:{safe_rel} {span_label} · unchanged since last read]",
                            f"{len(slice_lines)} lines ({raw_bytes} bytes, sha256:{short_id(current_sha)}) already in session context.",
                            f"next: ctx get blob:{short_blob} --lines {s_line}:{e_line}",
                        ]
                    )
                    rendered_bytes = len(rendered.encode("utf-8"))
                    if rendered_bytes < raw_bytes:
                        result = ReadDeltaResult(
                            kind="unchanged",
                            path=safe_rel,
                            start_line=s_line,
                            end_line=e_line,
                            anchor=span_anchor,
                            blob_ref=after_blob_ref,
                            raw_bytes=raw_bytes,
                            rendered_bytes=rendered_bytes,
                            saved_bytes=raw_bytes - rendered_bytes,
                            edit_count=edit_count,
                            rendered=rendered,
                        )
            # Case 2: edited since last read, diff directly from lastReadBlobRef.
            elif edit_count > 0 and prev.get("lastReadBlobRef"):
                last_blob_id = str(prev["lastReadBlobRef"]).removeprefix("blob:")
                before_bytes: bytes | None = None
                try:
                    before_bytes = store.get_blob(last_blob_id)
                except Exception:
                    before_bytes = None
                if (
                    before_bytes is not None
                    and len(before_bytes) <= MAX_SNAPSHOT_BYTES
                    and before_bytes.find(b"\x00", 0, 8192) == -1
                ):
                    try:
                        before_text = before_bytes.decode("utf-8")
                    except UnicodeDecodeError:
                        before_text = None
                    if before_text is not None:
                        before_lines = before_text.splitlines()
                        last_total = int(
                            prev.get("lastReadTotalLines", len(before_lines))
                        )
                        if _is_range_covered_after_edit(
                            prev_ranges,
                            last_total,
                            before_lines,
                            current_lines,
                            s_line,
                            e_line,
                        ):
                            diff_body = _render_range_unified_diff(
                                before_lines,
                                current_lines,
                                safe_rel,
                                s_line,
                                e_line,
                            )
                            redaction = getattr(
                                getattr(ws, "config", None), "redaction", None
                            )
                            if redaction is None:
                                redaction = _default_redaction()
                            if diff_body:
                                diff_body, _ = sanitize_for_model(diff_body, redaction)
                            else:
                                diff_body = (
                                    f"no line changes inside L{s_line}:{e_line} "
                                    "(file edited elsewhere; anchor refreshed)"
                                )
                            rendered = "\n".join(
                                [
                                    f"[ctx read-delta repo:{safe_rel} {span_label} · diff since last read ({edit_count} edit(s))]",
                                    diff_body,
                                    f"next: ctx get blob:{short_blob} --lines {s_line}:{e_line}",
                                ]
                            )
                            rendered_bytes = len(rendered.encode("utf-8"))
                            saved_bytes = raw_bytes - rendered_bytes
                            if (
                                rendered_bytes <= raw_bytes * max_ratio
                                and saved_bytes >= min_savings_bytes
                            ):
                                result = ReadDeltaResult(
                                    kind="diff",
                                    path=safe_rel,
                                    start_line=s_line,
                                    end_line=e_line,
                                    anchor=span_anchor,
                                    blob_ref=after_blob_ref,
                                    raw_bytes=raw_bytes,
                                    rendered_bytes=rendered_bytes,
                                    saved_bytes=saved_bytes,
                                    edit_count=edit_count,
                                    rendered=rendered,
                                )

        should_record = (result is not None and record_on_hit) or (
            result is None and record_on_miss
        )
        if should_record:
            self.record_read(
                safe_rel,
                sha256=current_sha,
                blob_ref=after_blob_ref,
                total_lines=total_lines,
                start_line=s_line,
                end_line=e_line,
                ws=ws,
                safe_rel_validated=True,
            )
        return result


def maybe_diff_read(
    store: Any,
    ws: Any,
    rel: str,
    *,
    current_text: str,
    start_line: int = 1,
    end_line: int | None = None,
    session_id: str = "default",
    min_savings_bytes: int = DEFAULT_MIN_SAVINGS_BYTES,
    max_ratio: float = DEFAULT_MAX_RATIO,
    unchanged_min_bytes: int = DEFAULT_UNCHANGED_MIN_BYTES,
    record_on_miss: bool = True,
    record_on_hit: bool = True,
) -> ReadDeltaResult | None:
    """Convenience wrapper around :meth:`SessionReadLedger.maybe_diff_read`."""
    ledger = SessionReadLedger(ws.root, session_id=session_id, ws=ws)
    return ledger.maybe_diff_read(
        store,
        ws,
        rel,
        current_text=current_text,
        start_line=start_line,
        end_line=end_line,
        min_savings_bytes=min_savings_bytes,
        max_ratio=max_ratio,
        unchanged_min_bytes=unchanged_min_bytes,
        record_on_miss=record_on_miss,
        record_on_hit=record_on_hit,
    )


__all__ = [
    "LEDGER_SCHEMA",
    "MAX_LEDGER_ENTRIES",
    "MAX_SNAPSHOT_BYTES",
    "ReadDeltaResult",
    "SessionReadLedger",
    "is_secret_or_internal_rel",
    "maybe_diff_read",
    "safe_session_id",
    "safe_workspace_rel",
]
