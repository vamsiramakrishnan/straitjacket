"""Carry what was said across Claude Code's ``/clear``.

``/clear`` empties the context, which is what makes the next request cheap: a
session is mostly files read and command output, and the model pays for all of
it again on every request. What was *said* is a few thousand tokens and holds
the decisions. So the new session starts with the old one's requests and the
agent's closing reply to each, and nothing else. In agent tests that kept a
wrong ``/clear`` almost harmless (evals/session-switch-2026-12-27.md).

Two hooks do it. ``SessionEnd`` with reason ``clear`` names the transcript that
just ended (:func:`leave`); ``SessionStart`` with source ``clear`` follows at
once and takes that note (:func:`arrive`). Nothing is guessed: without the note
nothing is carried. A second ``/clear`` drops it, because the new session holds
no request yet. ``[session] carry = "off"`` or ``CTX_SESSION_CARRY=off`` turns
it off. No model is asked and nothing leaves the machine except, as with any
context, in the host's own next request.
"""
from __future__ import annotations

import json
import os
import sys
import time

NOTE = "session-carry.json"
#: Claude Code cuts hook context at 10,000 characters and then shows only a preview.
MAX_CHARS = 9000
#: The note is for the SessionStart that follows at once, not for a later one.
NOTE_TTL_S = 60
#: Longest a reply, then a request, may be; the first pair whose text fits is used. Requests shrink
#: last: they hold the decisions, and dropping the oldest text lost those in the tests.
FITS = ((1200, 3000), (600, 3000), (300, 3000), (120, 3000), (0, 3000), (0, 1500), (0, 700), (0, 300))
_MAX_READ = 256 * 1024 * 1024
HEAD = ("[ctx] Background from the session before /clear: what was asked and the agent's closing replies. Files read and "
        "command output are left out. Decisions, rules and formats stated here still hold unless a later line changes "
        "them. The requests themselves are over: do not act on them again unless asked.")


def _on(ws: str) -> bool:
    if os.environ.get("CTX_SESSION_CARRY", "").strip().casefold() in ("off", "0", "false", "no", "none"):
        return False
    from pathlib import Path

    from ctx.config import load_config

    return load_config(Path(ws)).session.carry == "on"


def _workspace(payload: dict) -> str | None:
    from ctx.hook import _resolve_workspace_root

    root = _resolve_workspace_root(payload)
    return str(root) if root else None


def leave(payload: dict) -> bool:
    """``SessionEnd``: note which transcript ``/clear`` ended."""
    path = payload.get("transcript_path")
    if payload.get("reason") != "clear" or not isinstance(path, str) or not os.path.isfile(path):
        return False
    ws = _workspace(payload)
    if not ws or not _on(ws):
        return False
    from ctx.sessiondir import session_reads_dir

    note = session_reads_dir(ws, NOTE)
    os.makedirs(os.path.dirname(note), mode=0o700, exist_ok=True)
    tmp = f"{note}.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"transcript": path, "ts": time.time()}, fh)
    os.replace(tmp, note)
    return True


def arrive(payload: dict, ws: str, room: int = MAX_CHARS) -> tuple[str, int]:
    """``SessionStart``: (the text to open the session with, how many requests it holds), or ``("", 0)``."""
    if payload.get("source") != "clear":
        return "", 0
    from ctx.sessiondir import session_reads_dir

    path = session_reads_dir(ws, NOTE)
    try:
        with open(path, encoding="utf-8") as fh:
            body = fh.read()
        os.unlink(path)                              # used once, whatever comes of it
        note = json.loads(body)
    except (OSError, ValueError):
        return "", 0
    if not isinstance(note, dict) or not 0 <= time.time() - float(note.get("ts") or 0) <= NOTE_TTL_S or not _on(ws):
        return "", 0
    return render(turns(str(note.get("transcript"))), min(room, MAX_CHARS))


def turns(path: str) -> list[tuple[str, str]]:
    """Every typed request of a transcript with the agent's last words on it, oldest first."""
    from ctx.session_shadow import _PASTE, _prompt_of, _rows

    out: list[list[str]] = []
    if os.path.getsize(path) > _MAX_READ:
        return []
    for row in _rows(path):
        asked = _prompt_of(row)
        if asked is not None:
            out.append([_PASTE.sub("[pasted text left out]", asked), ""])
        elif out and row.get("type") == "assistant" and not row.get("isSidechain"):
            content = (row.get("message") or {}).get("content")
            for part in content if isinstance(content, list) else []:
                if isinstance(part, dict) and part.get("type") == "text" and str(part.get("text", "")).strip():
                    out[-1][1] = str(part["text"])
    return [(asked, done) for asked, done in out]


def render(said: list[tuple[str, str]], room: int) -> tuple[str, int]:
    """The background text in at most ``room`` characters, and how many requests it holds."""
    from ctx.decider import redact_short

    if not said:
        return "", 0
    for reply_max, ask_max in FITS:
        lines = []
        for asked, done in said:
            lines.append("USER: " + _one(redact_short(asked, ask_max)))
            if done and reply_max:
                lines.append("AGENT: " + _one(redact_short(done, reply_max)))
        text = "\n".join([HEAD, *lines])
        if len(text) <= room:
            return text, len(said)
    # Hundreds of requests: keep the newest, and say that the rest is missing.
    left = room - len(HEAD) - 80
    kept: list[str] = []
    for line in reversed(lines):
        if len(line) + 1 > left:
            break
        kept.append(line)
        left -= len(line) + 1
    if not kept:
        return "", 0
    gone = f"({len(said) - len(kept)} earlier requests are left out for length)"
    return "\n".join([HEAD, gone, *reversed(kept)]), len(kept)


def _one(text: str) -> str:
    return " ".join(text.split())


def run_leave(raw: str, *, cwd: str | None = None) -> str:
    try:
        payload = json.loads(raw)
        if isinstance(payload, dict):
            if cwd:
                payload.setdefault("cwd", cwd)
            leave(payload)
    except (OSError, ValueError, TypeError):         # nothing is carried, and /clear goes on
        pass
    return "{}\n"


def main_leave() -> int:
    """``ctx hook claude-code session-end``."""
    sys.stdout.write(run_leave(sys.stdin.read()))
    return 0


def main_ready() -> int:
    """``ctx hook claude-code carry-ready``: would ``/clear`` here carry anything over?

    Asked by the Claude Code plugin before it offers a new session. An older ctx answers any
    unknown stage with a plain allow, which the plugin reads as no."""
    try:
        ws = _workspace({"cwd": os.getcwd()})
        ready = bool(ws) and _on(str(ws))
    except (OSError, ValueError, TypeError):
        ready = False
    sys.stdout.write(json.dumps({"carry": ready}) + "\n")
    return 0
