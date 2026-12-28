"""When a host plugin and ``ctx setup`` are both in place, only one of them acts.

The plugins under ``plugins/installable/`` call ``ctx hook <host> <stage> --plugin``.
If the user's own settings already run that same hook, the plugin's copy answers
"no opinion" and the other one does the work, provided the program it names
exists here. It is decided per stage: hooks set
up by an older ctx may lack one that the plugin has (``SessionEnd``), and that
one still runs from the plugin.

Stdlib only: this is on the hook path. An unreadable file counts as "no hooks
there": running a hook twice costs a little time, running it never costs the
containment.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil

#: What a hook that stands aside answers, where ``{}`` would not do. Antigravity reads a bare {} as a deny.
NEUTRAL = {("antigravity", "pre-tool-use"): '{"decision": "allow"}'}

_STAGES = {
    "UserPromptSubmit": "user-prompt-submit", "PreToolUse": "pre-tool-use", "PostToolUse": "post-tool-use",
    "PostToolUseFailure": "post-tool-use-failure", "SessionStart": "session-start", "SessionEnd": "session-end",
    "PreInvocation": "pre-invocation",
}
_NAMES = frozenset({"ctx", "ctx.exe", "ctx-client", "ctx-hook-native"})


def wired_elsewhere(host: str, stage: str) -> bool:
    """Does a settings file outside the plugin already run ``ctx hook <host> <stage>``?"""
    if host in os.environ.get("CTX_HOOKS_WIRED", "").split(","):    # `ctx wrap` keeps its hooks in a temporary file
        return True
    return any(stage in _stages(path, host) for path in _files(host))


def _files(host: str) -> list[str]:
    home = os.path.expanduser("~")
    if host == "claude-code":
        project = os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
        user = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(home, ".claude")
        return [os.path.join(project, ".claude", "settings.json"),
                os.path.join(project, ".claude", "settings.local.json"),
                os.path.join(user, "settings.json")]
    if host == "codex":
        user = os.environ.get("CODEX_HOME") or os.path.join(home, ".codex")
        return [*(os.path.join(d, ".codex", "hooks.json") for d in _up(os.getcwd(), home)),
                os.path.join(user, "hooks.json")]
    if host == "antigravity":
        # A workspace copy has the same plugin name, and Antigravity then loads only that one.
        return [os.path.join(home, ".gemini", "config", "hooks.json")]
    return []


def _up(start: str, home: str) -> list[str]:
    """``start`` and its parents up to the git root; just ``start`` outside a repository."""
    seen, d = [], start
    while d != home:
        seen.append(d)
        if os.path.exists(os.path.join(d, ".git")):
            return seen
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return [start]


def _stages(path: str, host: str) -> set[str]:
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return set()
    if not isinstance(doc, dict) or doc.get("disableAllHooks") is True:
        return set()
    # Claude Code and Codex keep events under "hooks"; Antigravity under each named group.
    if host == "antigravity":
        tables = [g for g in doc.values() if isinstance(g, dict) and g.get("enabled", True)]
    else:
        tables = [doc.get("hooks")]
    found = set()
    for table in tables:
        for event, entries in (table.items() if isinstance(table, dict) else ()):
            slug = _STAGES.get(event)
            for entry in entries if slug and isinstance(entries, list) else ():
                hooks = entry.get("hooks", [entry]) if isinstance(entry, dict) else []
                if any(isinstance(h, dict) and _is_ctx(h.get("command"), host, slug)
                       for h in (hooks if isinstance(hooks, list) else [])):
                    found.add(slug)
    return found


def _is_ctx(command: object, host: str, slug: str) -> bool:
    """``<path>/ctx hook <host> <slug>`` or ``<python> [-P] -m ctx hook <host> <slug>``, and nothing else."""
    try:
        words = shlex.split(command) if isinstance(command, str) else []
    except ValueError:
        return False
    if len(words) < 4 or words[-3:] != ["hook", host, slug]:
        return False
    exe, extra = words[0], words[1:-3]
    if extra not in ([], ["-m", "ctx"], ["-P", "-m", "ctx"]):
        return False
    if not extra and exe.replace("\\", "/").rsplit("/", 1)[-1] not in _NAMES:
        return False
    # A settings file a colleague committed can name a ctx that is not on this machine.
    return shutil.which(exe) is not None
