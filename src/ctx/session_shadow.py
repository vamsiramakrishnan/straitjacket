"""Shadow log: would the next request have been better off in a new session?

Opt-in (``[decider] sessions = "shadow"`` in the account-home config, see
:class:`ctx.config.DeciderPolicy`). At each Claude Code prompt a detached
process asks the decision model two things, whether the new request will change a
file this session already worked on and whether it depends on something said or
found here, and writes the answers down. Nobody is told: not the
agent, not the user. What the agent then did supplies the true answer, so
``ctx decide --session-report`` can say how good the advice would have been on
the user's own work before any advice exists.

Sent, and only when switched on: the typed words of the new prompt (pasted
blocks are cut out), the last three requests and how the agent summed each up,
and the names of files the session touched. All of it passes the decider's
redaction. File contents and command output are never sent.

Kept, in ctx's private state directory (``session-shadow.jsonl``): numbers, a
hash of the session id and the transcript's path. No prompt text, no file names.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from typing import Any

LEDGER = "session-shadow.jsonl"
SCHEMA = "ctx.session-shadow/v1"
#: Either yes means "stay". Files alone miss "use the format we agreed"; the
#: second question is what catches it (evals/session-switch-2026-12-27.md).
QUESTIONS = {
    "edit": "Will the code change for the new request touch at least one of the files touched in this session?",
    "depends": "Does doing the new request correctly depend on something said, decided or found earlier in this session?",
}
MAX_FILES = 20
WINDOW = 3
PROMPT_CHARS = 1500
SUMMARY_CHARS = 500
MAX_PROMPT_CHARS = 8000
#: Below this many tokens above a fresh start there is little to save.
MIN_EXTRA_TOKENS = 20_000
#: A turn with no newer prompt counts as finished after this long.
SETTLED_S = 600

_READ_TOOLS = frozenset({"Read", "NotebookRead"})
_EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
_SHELL_BREAKS = re.compile(r"[\s'\"`=:;,|&<>()]+")
_PASTE = re.compile(r"<pasted_content\b[^>]*>.*?</pasted_content\b[^>]*>", re.S)
_NOT_TYPED = ("<command-", "<local-command", "<system-reminder", "<task-notification", "Caveat: ", "[Request interrupted")


# ------------------------------------------------------------ the request
def evidence(requests: list[tuple[str, str]], files: list[str], request: str) -> str:
    """The text the model judges. The new request is last: the decider keeps the END of its input."""
    from ctx.decider import redact_short

    did = [_line(asked, PROMPT_CHARS // 3) + (f" ({_line(done, SUMMARY_CHARS)})" if done else "")
           for asked, done in requests[-WINDOW:]]
    return ("A coding agent's session so far.\nRequests, oldest first, and what was done:\n"
            + "\n".join(f"- {x}" for x in did)
            + "\nFiles touched in this session:\n" + "\n".join(f"- {f}" for f in files[:MAX_FILES])
            + f"\n\nThe engineer's new request:\n{redact_short(request, PROMPT_CHARS)}")


def questions() -> dict[str, dict[str, Any]]:
    return {k: {"type": "noul", "instructions": text} for k, text in QUESTIONS.items()}


def _line(text: str, limit: int) -> str:
    """One line of at most ``limit`` characters. Secrets are masked before the cut, so none is cut in half."""
    from ctx.decider import redact_short

    return " ".join(redact_short(text, limit).split())


def typed(prompt: str) -> str:
    """The prompt without pasted blocks; empty when a paste cannot be cut out cleanly."""
    text = _PASTE.sub(" ", prompt).strip()
    return "" if "pasted_content" in text else text


# --------------------------------------------------------- the transcript
def _prompt_of(row: dict) -> str | None:
    """The text of a row a person typed, else None."""
    if row.get("type") != "user" or row.get("isMeta") or row.get("isSidechain") or row.get("isCompactSummary"):
        return None
    content = (row.get("message") or {}).get("content")
    if isinstance(content, list):
        if any(isinstance(p, dict) and p.get("type") == "tool_result" for p in content):
            return None
        content = "\n".join(str(p.get("text", "")) for p in content if isinstance(p, dict) and p.get("type") == "text")
    if not isinstance(content, str) or not content.strip() or content.lstrip().startswith(_NOT_TYPED):
        return None
    return content


def _files_of(name: str, args: Any, root: str) -> set[str]:
    """Workspace files a tool call names. A shell command counts when the path exists."""
    from ctx.read_delta import is_secret_or_internal_rel

    if not isinstance(args, dict):
        return set()
    if name in _READ_TOOLS or name in _EDIT_TOOLS:
        raw, must_exist = [args.get("file_path") or args.get("notebook_path")], False
    else:
        raw, must_exist = [t for t in _SHELL_BREAKS.split(str(args.get("command", ""))) if "." in t], True
    out = set()
    for p in raw:
        if not isinstance(p, str) or not p:
            continue
        rel = os.path.relpath(os.path.join(root, p), root).replace(os.sep, "/")
        if is_secret_or_internal_rel(rel) or (must_exist and not os.path.isfile(os.path.join(root, rel))):
            continue
        out.add(rel)
    return out


def _rows(path: str, start: int = 0, end: int | None = None):
    """Whole JSON rows of ``path`` that begin in ``[start, end)``."""
    with open(path, "rb") as fh:
        fh.seek(start)
        while end is None or fh.tell() < end:
            line = fh.readline()
            if not line:
                return
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


class Session:
    """What a stretch of transcript shows: turns, files, and token counts."""

    def __init__(self, root: str) -> None:
        self.root = root
        self.turns: list[dict[str, Any]] = []
        self.first = self.last = 0
        self.model, self.last_ts, self.hour_cache = "", 0.0, False
        self._seen: set[str] = set()

    def add(self, row: dict) -> None:
        if row.get("subtype") == "compact_boundary":     # the window starts over from a summary
            for t in self.turns:
                t["files"] = []
            return
        asked = _prompt_of(row)
        if asked is not None:
            self.turns.append({"asked": asked, "done": "", "files": [], "edited": set(), "requests": 0})
            return
        msg = row.get("message")
        if row.get("type") != "assistant" or row.get("isSidechain") or not isinstance(msg, dict) or not self.turns:
            return
        turn = self.turns[-1]
        self.last_ts = _seconds(row.get("timestamp")) or self.last_ts
        use = msg.get("usage")
        # one request is written as several rows, one per content block, with the same id
        if isinstance(use, dict) and msg.get("id") not in self._seen:
            self._seen.add(msg.get("id"))
            size = sum(int(use.get(k) or 0) for k in
                       ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            if size:
                self.first, self.last = self.first or size, size
                self.model = str(msg.get("model") or self.model)
                turn["requests"] += 1
            written = use.get("cache_creation")
            if isinstance(written, dict) and written.get("ephemeral_1h_input_tokens"):
                self.hour_cache = True
        for part in msg.get("content") if isinstance(msg.get("content"), list) else []:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text" and str(part.get("text", "")).strip():
                turn["done"] = part["text"]                # the last text of a turn sums it up
            elif part.get("type") == "tool_use":
                name = str(part.get("name", ""))
                got = _files_of(name, part.get("input"), self.root)
                turn["files"] += sorted(got)
                if name in _EDIT_TOOLS:
                    turn["edited"] |= got

    def files(self) -> list[str]:
        """Files touched, edited ones first, most recent first."""
        order, edited = [], set()
        for t in self.turns:
            order += t["files"]
            edited |= t["edited"]
        recent = list(dict.fromkeys(reversed(order)))
        return [f for f in recent if f in edited] + [f for f in recent if f not in edited]


def _seconds(stamp: Any) -> float:
    from datetime import datetime

    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def read_session(path: str, root: str, end: int | None = None) -> Session:
    s = Session(root)
    for row in _rows(path, 0, end):
        s.add(row)
    return s


# ------------------------------------------------------------ one prompt
def spawn(payload: dict) -> None:
    """Called by the prompt hook: hand the prompt to a detached process and return."""
    import subprocess

    from ctx.selfcmd import module_argv

    if len(payload["prompt"]) > MAX_PROMPT_CHARS:      # skipped, not cut: a cut can hide half a secret
        return
    path = payload["transcript_path"]
    note = {"transcript": path, "at": os.path.getsize(path), "ts": time.time(),
            "session": str(payload.get("session_id") or path), "cwd": payload.get("cwd") or os.getcwd(),
            "prompt": payload["prompt"]}
    child = subprocess.Popen(module_argv("ctx.session_shadow"), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
    child.stdin.write(json.dumps(note).encode())
    child.stdin.close()


def break_even(s: Session, idle: float) -> float | None:
    """Later requests needed before a new session is cheaper; 0 when the cache is cold, None when never."""
    from ctx.pricing import price_for

    extra = s.last - s.first
    if extra <= 0:
        return None
    if idle > (3600 if s.hour_cache else 300):
        return 0.0
    price = price_for(s.model)
    write = 2 * price.input if s.hour_cache else price.cache_write
    return round(write / price.cache_read * s.first / extra, 1) if price.cache_read else None


def observe(ws: Any, note: dict) -> dict | None:
    """Ask about one prompt and record the answer. None when there is nothing to ask."""
    pol = ws.config.decider
    if pol.mode not in ("shadow", "on") or pol.sessions != "shadow":
        return None
    root = str(ws.root)
    s = read_session(note["transcript"], root, note["at"])
    # The host may have written the new prompt to the transcript already.
    written = bool(s.turns) and not s.turns[-1]["requests"] and s.turns[-1]["asked"].strip() == note["prompt"].strip()
    if written:
        s.turns.pop()
    files, request = s.files(), typed(note["prompt"])
    if not files or not request or s.last - s.first < MIN_EXTRA_TOKENS:
        return None
    idle = max(0.0, note["ts"] - s.last_ts) if s.last_ts else 0.0
    row = {"schema": SCHEMA, "ts": note["ts"], "transcript": note["transcript"], "at": note["at"], "written": written,
           "session": hashlib.sha256(note["session"].encode()).hexdigest()[:16], "files": len(files),
           "tokens": s.last, "start_tokens": s.first, "idle_s": round(idle), "break_even": break_even(s, idle)}
    from ctx.decider import decide

    got = decide(ws, pol, evidence([(t["asked"], t["done"]) for t in s.turns], files, request), questions(),
                 op="session-shadow", acted=False)
    row["answers"] = {k: round(got.answers[k]["p"], 4) for k in QUESTIONS} if got else None
    row["p"] = max(row["answers"].values()) if got else None
    _append(root, row)
    return row


def _append(root: str, row: dict) -> None:
    from ctx.sessiondir import session_reads_dir

    path = session_reads_dir(root, LEDGER)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")


# ------------------------------------------------------------- the truth
def outcome(row: dict, root: str, now: float | None = None) -> dict | None:
    """What the agent did with the prompt of ``row``, or None when that cannot be told: the transcript is gone, the
    turn is still running, or it touched no file. ``need`` is whether it changed a file the session already had
    (or, when it changed nothing, read one)."""
    path = row["transcript"]
    try:
        before = read_session(path, root, row["at"])
        age = (now or time.time()) - os.path.getmtime(path)
        after = Session(root)
        if row.get("written"):
            after.turns.append({"asked": "", "done": "", "files": [], "edited": set(), "requests": 0})
        for r in _rows(path, row["at"]):
            after.add(r)
    except OSError:
        return None
    if not after.turns or (len(after.turns) == 1 and age < SETTLED_S):
        return None
    turn, old = after.turns[0], set(before.files())
    if not turn["files"]:
        return None
    return {"need": bool(turn["edited"] & old) if turn["edited"] else bool(set(turn["files"]) & old),
            "later": sum(t["requests"] for t in after.turns)}


def report(ws: Any) -> str:
    """How good the advice would have been so far, on this workspace."""
    from ctx.sessiondir import session_reads_dir

    root, rows = str(ws.root), []
    try:
        with open(session_reads_dir(root, LEDGER), encoding="utf-8") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("schema") == SCHEMA:
                    rows.append(row)
    except OSError:
        pass
    if not rows:
        return ('no session advice recorded here; it needs [decider] mode = "shadow" (or "on") and '
                'sessions = "shadow" in the account-home config (docs/CONFIGURATION.md)')
    known = [(r, o) for r in rows if r.get("p") is not None and (o := outcome(r, root))]
    lines = [f"{len(rows)} prompts recorded, {sum(r.get('p') is None for r in rows)} without an answer, "
             f"{len(known)} with a known outcome"]
    yes = [r["p"] for r, o in known if o["need"]]
    no = [r["p"] for r, o in known if not o["need"]]
    if known:
        lines.append(f"the agent went back to the session's files in {len(yes)} of {len(known)}")
    if yes and no:
        wins = sum((a > b) + 0.5 * (a == b) for a in yes for b in no)
        lines.append(f"ranking (AUC): {wins / (len(yes) * len(no)):.2f}  (0.5 is chance, 1.0 is perfect)")
    for cut in (0.1, 0.2, 0.3):
        told = [(r, o) for r, o in known if r["p"] < cut]
        paid = [1 for r, o in told if r["break_even"] is not None and o["later"] > r["break_even"]]
        if told:
            lines.append(f"advising a new session below p={cut}: {len(told)} times, wrong {sum(o['need'] for _, o in told)}, "
                         f"past break-even {len(paid)}")
    if known:
        lines.append("the outcome sees files only: a request that needed something said earlier counts as not needing it")
    if known and len(known) < 50:
        lines.append("fewer than 50 outcomes: too few to choose a threshold from")
    return "\n".join(lines)


def main() -> int:
    """The detached process: one note on stdin, at most one ledger row, never an error anyone sees."""
    from pathlib import Path

    from ctx.workspace import WorkspaceError, resolve_workspace

    try:
        note = json.loads(sys.stdin.buffer.read())
        ws = resolve_workspace(cwd=Path(note["cwd"]))
    except (OSError, ValueError, KeyError, TypeError, WorkspaceError):
        return 0
    try:
        observe(ws, note)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:   # a transcript in another shape
        from ctx.decider import note_failure

        note_failure(ws, "session-shadow", f"error: {type(exc).__name__}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
