"""``ctx search runs:`` -- one search across every saved output.

Newest first, one block per run: its handle, exit status and command, then a
few matching lines. Runs that saved the same output are one block. What was
not read, and what was found but not shown, is always counted.
"""

from __future__ import annotations

import re

from ctx import bounds
from ctx.digest.base import result_status
from ctx.refs import Ref
from ctx.store import Store, StoreError
from ctx.textutil import EVIDENCE_LINE_CHARS, clip_redacting, fmt_int, short_id
from ctx.workspace import Workspace

from .common import RetrievalError, _emit
from .search import _blank_private_key_lines, _line_snippet
from .targets import _resolve_run_targets

#: Saved output one search reads at most, newest runs first.
SCAN_MAX_BYTES = 64 * 1024 * 1024
#: Manifests one search opens at most, newest first.
SCAN_MAX_RUNS = 5000
#: Runs shown, and matching lines shown for each, unless --max-matches is given.
SHOW_RUNS = 8
SHOW_LINES = 3
_COMMAND_CHARS = 80


def _command(manifest: dict) -> str:
    argv = [str(a) for a in manifest.get("argv") or []]
    return " ".join(" ".join(argv).split())


def _hit_lines(text: str, rxs: list[re.Pattern[str]]) -> list[int]:
    """Start offsets of the lines that match. Matches come in order, so the
    line start only moves forward: looking back from each match is quadratic
    on output with few newlines (tests/test_search_runs.py)."""
    found: set[int] = set()
    for rx in rxs:
        at, newline = 0, text.find("\n")
        for m in rx.finditer(text):
            while newline != -1 and newline < m.start():
                at = newline + 1
                newline = text.find("\n", at)
            found.add(at)
    return sorted(found)


def distinct_runs(store: Store) -> tuple[list[dict], bool]:
    """Runs newest first, those with the same command and output as one (the
    newest), with ``times`` and whether older ones were left out. A capture and
    its digested form are two manifests of one run."""
    ids = [r[0] for r in store.db.execute(
        "SELECT id FROM objects WHERE kind='run' ORDER BY created_at DESC, id LIMIT ?",
        (SCAN_MAX_RUNS + 1,))]
    seen: dict[tuple, dict] = {}
    for full in ids[:SCAN_MAX_RUNS]:
        try:
            m = store.get_manifest(full)
        except StoreError:
            continue                          # pruned between the two reads
        streams = m.get("streams") or {}
        key = (_command(m), result_status(m.get("result") or {}),
               *((streams.get(n) or {}).get("blob") for n in ("stdout", "stderr")))
        seen.setdefault(key, m)
    return list(seen.values()), len(ids) > SCAN_MAX_RUNS


def search_runs(store: Store, ws: Workspace, tokens: list[str], *, fixed: bool = False,
                mode_all: bool = False, max_matches: int | None = None) -> str:
    """``tokens`` are patterns; ``cmd:TEXT`` keeps runs whose command holds
    TEXT, ``exit:0`` / ``exit:fail`` keeps runs that passed / failed."""
    policy = ws.config.redaction
    commands = [t[4:].lower() for t in tokens if t.startswith("cmd:") and t[4:]]
    exits = [t[5:] for t in tokens if t.startswith("exit:") and t[5:]]
    patterns = [t for t in tokens if not re.match(r"(?:cmd|exit):.", t)]
    try:
        rxs = [re.compile(re.escape(p) if fixed else p, re.MULTILINE) for p in patterns]
    except re.error as e:
        raise RetrievalError(f"invalid pattern: {e}") from e
    if any(e != "fail" and not e.isdigit() for e in exits):
        raise RetrievalError("exit: takes a number or 'fail', e.g. exit:0 or exit:fail")

    runs, older = distinct_runs(store)
    kept = []
    for m in runs:
        code = (m.get("result") or {}).get("exitCode")
        if all(c in _command(m).lower() for c in commands) and all(
                code != 0 if e == "fail" else code == int(e) for e in exits):
            kept.append(m)

    line_cap = bounds.count(bounds.explicit(max_matches, SHOW_RUNS * SHOW_LINES))
    blocks: list[tuple[dict, str, list[str], int]] = []
    read = searched = hits = hit_runs = binary = 0
    outputs: dict[tuple, str] = {}
    same: dict[str, int] = {}
    partial: list[str] = []                   # runs whose capture dropped its middle
    unread = 0
    for m in kept:
        streams = m.get("streams") or {}
        size = sum(int((streams.get(n) or {}).get("bytes") or 0) for n in ("stdout", "stderr"))
        rid = short_id(m["id"])
        if rxs:
            if read and read + size > SCAN_MAX_BYTES:
                break
            key = tuple((streams.get(n) or {}).get("blob") for n in ("stdout", "stderr"))
            if size and key in outputs:       # the same output under another command
                same[outputs[key]] = same.get(outputs[key], 0) + 1
                searched += 1
                continue
            outputs[key] = rid
            read += size
        searched += 1
        rows: list[str] = []
        n = 0
        if rxs:
            try:
                targets, skipped = _resolve_run_targets(store, Ref(kind="run", id=rid), policy=policy)
            except (StoreError, RetrievalError):
                unread += 1                   # its bytes were pruned
                searched -= 1
                continue
            binary += skipped
            if any(t.capture is not None for t in targets):
                partial.append(rid)
            if mode_all and not all(any(rx.search(t.text) for t in targets) for rx in rxs):
                continue
            for t in targets:
                starts = _hit_lines(t.text, rxs)
                n += len(starts)
                show = starts[:SHOW_LINES - len(rows)]
                if not show:
                    continue
                texts = _blank_private_key_lines(
                    t.text, show, [_line_snippet(t.text, at, EVIDENCE_LINE_CHARS, policy) for at in show], policy)
                mark = "stderr:" if t.label.endswith("#stderr") else ""
                for at, shown in zip(show, texts):
                    no = t.line_no_of(at)
                    if t.capture is not None:
                        no = t.capture.orig_line(no)
                    rows.append(f"  {mark}L{no}: {shown}")
            if not n:
                continue
        hits += n
        hit_runs += 1
        if len(blocks) < SHOW_RUNS:
            blocks.append((m, rid, rows, n))

    out = [f"[ctx search runs: {' '.join(repr(t) for t in tokens)}]"]
    # Few runs: a few lines of each. Many: one line each, to choose from.
    each = SHOW_LINES if len(blocks) <= SHOW_LINES else 1
    left = line_cap
    shown_runs = 0
    for m, rid, rows, n in blocks:
        rows = rows[:min(each, left)]
        if rxs and not rows:
            break
        left -= len(rows)
        shown_runs += 1
        parts = [f"run:{rid}", result_status(m.get("result") or {})]
        if n > len(rows):
            parts.append(f"{fmt_int(n)} matches")
        if rid in same:
            parts.append(f"same output in {fmt_int(same[rid])} more")
        parts.append(clip_redacting(_command(m), _COMMAND_CHARS, policy))
        out.append(" · ".join(parts))
        out.extend(rows)
    total = f"{fmt_int(hits)} matches in {fmt_int(hit_runs)}" if rxs else fmt_int(hit_runs)
    note = f"{total} of {fmt_int(searched)} runs searched"
    if hit_runs > shown_runs:
        note += f" · {fmt_int(hit_runs - shown_runs)} matching runs not shown"
    if searched + unread < len(kept):
        note += f" · {fmt_int(len(kept) - searched - unread)} older runs not read"
    if unread:
        note += f" · {fmt_int(unread)} runs no longer readable"
    if older:
        note += f" · only the newest {fmt_int(SCAN_MAX_RUNS)} saved runs are considered"
    if binary:
        note += f" · {fmt_int(binary)} binary outputs skipped"
    out.append(note)
    if partial:
        named = ", ".join(f"run:{p}" for p in partial[:3]) + (", …" if len(partial) > 3 else "")
        out.append(f"{fmt_int(len(partial))} searched only in part, the middle of the output was over the "
                   f"capture limit and not stored: {named}")
    if hit_runs > shown_runs:
        out.append("narrow it with cmd:TEXT, exit:fail or exit:0")
    return _emit(ws, "\n".join(out), ws.config.budgets.result_tokens)

