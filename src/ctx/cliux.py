"""The shape of the CLI a human meets.

The central fact: **a human is not the main user of these commands.** Once
`ctx wrap` has hooked the harness into their coding agent, it is the *agent*
that runs `get`/`search`/`ask`/`refs` — through hooks and a single MCP tool.
The person goes back to working on their own code.

So the first screen is split by *audience*, not by task. A person needs three
commands: set it up, check it works, see what it saved. Everything else is
agent tooling, kept behind `ctx help --all` for the times a human wants to
drive it by hand.

`ctx` has three dozen commands (``len(all_commands())`` is the only count
that cannot go stale -- the hardcoded "34" here was two behind the dispatch
table, while the --help footer computed its own and printed 36). A handful are the product; the rest are machinery a
user grows into. Argparse showed all of them at equal weight in source order,
which reads as a wall and hides the one path that actually works. This module
holds the curated surface: what is shown first, in what groups, in what words.

Rules this file exists to enforce:

* **Say when, not what.** A one-liner answers "why would I reach for this?",
  never "which internal abstraction does this expose?". No coined vocabulary
  (no "birth gate", "cache epoch", "pipeline algebra") on the first screen.
* **One name per thing.** A pointer to stored evidence is a *handle*
  everywhere — not ref/reference/coordinate/address depending on the file.
* **Front door first.** The commands a new user needs are listed first and
  named as a path; everything else lives behind `ctx help --all`.

This is the presentation layer over the parser. Where a *name* itself was the
problem it was fixed at the source instead of described around: `eval` became
`py` (it runs a Python script, it is not shell-eval) and `investigate` was
folded into `plan run` (it was that same execution plus a replan ledger).
"""

from __future__ import annotations

import difflib

# The pointer word. Chosen once, used everywhere the user can see it.
HANDLE_METAVAR = "handle"

TAGLINE = "Cut context waste. Keep the evidence."

# ---------------------------------------------------------------- the surface
# (group title, [(command, one-line "when would I use this")])
GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "You run these",
        (
            ("setup", "detect, configure, and verify your coding agents — one command"),
            ("doctor", "check it is working: hooks, storage, which agents are set up"),
            ("gain", "estimate how much output stayed out of your agent's context"),
        ),
    ),
)

# Everything the *agent* drives once wrapped. A human can run them by hand, so
# they stay grouped by task under `ctx help --all` — but nobody needs to learn
# them to use the product.
AGENT_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "Capture",
        (
            ("run", "save command output locally and get a digest with a handle"),
            ("py", "run a Python script the same way"),
            ("seq", "run several commands as one step"),
            ("job", "inspect or stop one background run"),
            ("jobs", "list background runs in this repo"),
        ),
    ),
    (
        "Find and read",
        (
            ("get", "read the exact lines behind a digest, or any slice of a file"),
            ("search", "search files or saved output; results stay small"),
            ("stats", "size, shape and schema of a file or saved output"),
            ("map", "a ranked tour of the codebase that fits a token budget"),
            ("diff", "what changed between two saved runs"),
            ("capsule", "pack the evidence behind cited handles into one file "
                        "that still resolves on someone else's machine"),
            ("image", "inspect image/PDF structure or compare two image renders"),
            ("intake", "store a paste, file or clipboard once; the agent sees a short "
                       "digest and a handle"),
            ("view", "look at an image or video cheaply: an overview first, "
                     "then zoom into one cell or moment"),
        ),
    ),
    (
        "Ask about the code",
        (
            ("ask", "ask a question about this repo; get one evidence-backed answer"),
            ("q", "chain retrieval steps into one query"),
            ("pack", "where to look first for a task: ranked files, symbols and commits in one page"),
            ("plan", "build, price and run a multi-step evidence plan"),
            ("semantic", "ask a model about selected evidence, with explicit budgets and saved progress"),
            ("decide", "ask a decision model a yes/no, choice or score question about a log or "
                       "file (off unless your home config turns it on)"),
            ("index", "build a compiler-grade index so def/refs answer exactly"),
            ("def", "where a symbol is defined"),
            ("refs", "where a symbol is used"),
            ("lsp", "ask the language server where a name is defined or used, and what it is"),
            ("callers", "what calls this symbol"),
            ("callees", "what this symbol calls"),
            ("impact", "what breaks if this symbol changes"),
            ("impls", "what implements or extends this type"),
            ("cycles", "circular imports, or mutual recursion"),
            ("contracts", "discover and match HTTP, gRPC, GraphQL, topic and env API contracts across repos"),
            ("diag", "lint and type errors as a short digest"),
        ),
    ),
    (
        "Change code",
        (
            ("edit", "plan, preview, and apply anchored edits without guessing"),
            ("rewrite", "find and edit across many files in one transaction"),
        ),
    ),
    (
        "Across agents",
        (
            ("orchestrate", "split one task across your agents, cheapest model that fits "
                            "(usually a wrap mode, not something you type)"),
            ("relay", "tell another agent something between turns: a finished job, "
                      "a finding, or a stop"),
        ),
    ),
    (
        "Keep track",
        (
            ("checkpoint", "save task state so a fresh session can pick the work up"),
            ("task", "the task ledger: how your agents collaborated, and resume it"),
            ("collab", "manage isolated native agy sessions and completion events"),
            ("compress", "select local evidence with an original-content retrieval address"),
            ("debt", "track work you deliberately deferred"),
            ("ladders", "audit where the harness escalates, and what it measured"),
            ("coverage", "which tool calls ctx governs, by which route, and which escaped"),
            ("surface", "see and trim the tools your agent exposes (they cost tokens too)"),
            ("prune", "defer the tools, skills and agents this repo does not use, at setup"),
            ("skill", "find, load and build the hidden skills and MCP SDKs, by search"),
        ),
    ),
    (
        "Upkeep and internals",
        (
            ("init", "create ctx.toml and .ctxignore in this repo"),
            ("tools", "inspect and install companion CLI tools (ast-grep, semgrep, LSPs, SCIP)"),
            ("policy", "the steering rules ctx compiled from your own history"),
            ("replay", "replay recorded sessions to measure what ctx would have saved"),
            ("gc", "delete artifacts past their retention window"),
            ("pin", "keep one artifact forever"),
            ("proxy", "watch API traffic to measure what a session really spent"),
            ("antigravity", "install the Antigravity workspace plugin"),
            ("wrap", "advanced per-host setup and ephemeral launch modes"),
            ("agent", "run a task with ctx as the host: its own retrieval tools and a pack at turn one"),
        ),
    ),
)

# Shown only under `ctx help --all`. Still plain English — a user who goes
# looking deserves a sentence, not a research abstract.
ADVANCED: tuple[tuple[str, str], ...] = tuple(
    item for _, items in AGENT_GROUPS for item in items
)

QUICKSTART = (
    "Getting started:\n"
    "  ctx setup         detect, configure, and verify the agents you have installed\n"
    "\n"
    "On supported hosts, watch your agent's status line for\n"
    "`ctx NN%` (window used) and `ctx\u25c7 NNk kept out` (estimated savings).\n"
    "Run `ctx gain` for details. Check provider usage for actual cost.\n"
)

def _visible() -> dict[str, str]:
    return {cmd: line for _, items in GROUPS for cmd, line in items}


def all_commands() -> dict[str, str]:
    """Every command a user can type, with its plain-English line."""
    return {**_visible(), **dict(ADVANCED)}


def help_line(cmd: str) -> str:
    """The one-liner for a command (used as argparse `help=`)."""
    return all_commands().get(cmd, "")


def render_help(*, show_all: bool = False, width: int = 78) -> str:
    """The top-level help. A person needs three commands; say so plainly, and
    keep the agent's 31 verbs one keystroke away instead of on the first
    screen."""
    pad = max(len(c) for c in all_commands()) + 2
    out: list[str] = [
        "ctx — " + TAGLINE,
        "Straitjacket is a context sidecar for coding agents.",
        "Search saved output, trace callers and compare test runs.",
        "Save a checkpoint to pick up the investigation later.",
        "",
        "usage: ctx [--workspace PATH] <command> [args]",
        "",
    ]
    for title, items in GROUPS:
        out.append(f"{title}:")
        for cmd, line in items:
            out.append(f"  {cmd.ljust(pad)}{line}")
        out.append("")

    if show_all:
        out.append("Your agent runs these once wrapped — you do not need to learn them,")
        out.append("but you can drive any of them by hand:")
        out.append("")
        for title, items in AGENT_GROUPS:
            out.append(f"  {title}:")
            for cmd, line in items:
                out.append(f"    {cmd.ljust(pad)}{line}")
            out.append("")
    else:
        out.append(
            f"Run `ctx help --all` to see the {len(ADVANCED)} other commands your"
        )
        out.append("agent runs for you once wrapped.")
        out.append("")

    out.append(QUICKSTART)
    out.append("Flags for one command:  ctx <command> --help")
    out.append(
        "Workspace defaults to the git root above the current directory; "
        "override with --workspace."
    )
    return "\n".join(out)


_SUGGESTION_ALIASES: dict[str, tuple[str, ...]] = {
    "status": ("doctor", "gain", "stats"),
}


def did_you_mean(word: str) -> str:
    """`ctx summarise` should suggest, not dump the whole command list."""
    names = list(all_commands())
    aliased = _SUGGESTION_ALIASES.get(word.lower())
    if aliased:
        close = [c for c in aliased if c in names]
    else:
        close = difflib.get_close_matches(word, names, n=3, cutoff=0.55)
        if not close:
            # substring fallback: `ctx check` -> checkpoint
            close = [n for n in names if word in n or n in word][:3]
    lines = [f"ctx: there is no '{word}' command."]
    if close:
        lines.append("")
        lines.append("Did you mean:")
        pad = max(len(c) for c in close) + 2
        for c in close:
            lines.append(f"  {c.ljust(pad)}{all_commands()[c]}")
    lines.append("")
    lines.append("See all commands:  ctx help")
    return "\n".join(lines)


__all__ = [
    "HANDLE_METAVAR",
    "TAGLINE",
    "GROUPS",
    "ADVANCED",
    "QUICKSTART",
    "all_commands",
    "help_line",
    "render_help",
    "did_you_mean",
]
